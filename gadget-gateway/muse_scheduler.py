"""Pure-stdlib On-Demand Wake Cron Scheduler engine for tg-muse-gateway.

Zero external dependencies (Python 3.10+ stdlib: ``zoneinfo``, ``sqlite3``,
``asyncio``).

Design invariants:
- Default disabled / fail-closed: empty or missing ``scheduled_jobs`` yields
  ``()``; every job's ``chat_id`` MUST be explicitly authorized in the target
  account's ``allowed_user_ids`` (for private chats, ``chat_id > 0``) or
  ``allowed_chat_ids`` (for group chats, ``chat_id < 0``).
- Sibling SQLite WAL store (``<stem>.scheduler.sqlite3``) so ``turns.sqlite3``
  Schema v4 remains untouched.
- Atomic ``INSERT OR IGNORE`` minute-slot claiming so restarts and concurrent
  ticks never double-fire a slot.
- Private file permissions (``0600`` / ``0660``) and strict symlink refusal.
- Never logs secrets or raw job prompts; sanitizes error details before
  logging or persisting to SQLite.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger("tg_muse_gateway.scheduler")

JOB_ID_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$"
_JOB_ID_RE = re.compile(JOB_ID_PATTERN)

MAX_PROMPT_CHARS = 4000
MAX_DETAIL_CHARS = 500
MAX_STATUS_CHARS = 64
VALID_SESSION_MODES: frozenset[str] = frozenset(("main", "side"))
DEFAULT_TICK_INTERVAL_SEC = 15.0
DEFAULT_PRUNE_MAX_AGE_DAYS = 30
DEFAULT_PRUNE_INTERVAL_SEC = 3600.0

_URL_RE = re.compile(r"(?i)\b(?:https?|wss?|ftp)://[^\s<>\"'`]+")
_BEARER_OR_BASIC_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_TG_BOT_URL_TOKEN_RE = re.compile(r"(/bot)([^/\s?#]+)")
_TG_BOT_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])\d{6,15}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")
_API_KEY_PREFIX_RE = re.compile(
    r"\b(?:sk|pk|ghp|gho|ghu|ghs|ghr|xox[baprs])-[A-Za-z0-9_-]{10,}\b"
)
_SECRET_KV_RE = re.compile(
    r"(?i)\b((?:authorization|bot_token|token|api[_-]?key|secret|password|passwd|"
    r"cookie|session[_-]?id|context_token|typing_ticket|verify_code|pin|aeskey|"
    r"vm_auth_token|webhook[_-]?secret)\s*[\"']?\s*[:=]\s*[\"']?)[^\s,;\"'\}&]+"
)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:token|key|secret|sig|signature|code|qrcode|verify_code|auth)=)[^&\s]+"
)
_CTRL_WS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MULTI_SPACE_RE = re.compile(r"\s+")

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS scheduler_runs (
        job_id     TEXT NOT NULL,
        slot_key   TEXT NOT NULL,
        status     TEXT NOT NULL DEFAULT 'claimed',
        detail     TEXT NOT NULL DEFAULT '',
        claimed_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (job_id, slot_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_scheduler_runs_claimed_at"
    " ON scheduler_runs(claimed_at)",
)

TriggerCallback = Callable[["ScheduledJobConfig"], Awaitable[None]]


def sanitize_scheduler_detail(detail: str, *, max_len: int = MAX_DETAIL_CHARS) -> str:
    """Strip URLs, secret patterns, and control characters; bound length."""
    limit = max(1, int(max_len))
    cleaned = _CTRL_WS_RE.sub(" ", str(detail or ""))
    cleaned = _URL_RE.sub("[redacted-url]", cleaned)
    cleaned = _TG_BOT_URL_TOKEN_RE.sub(r"\1***", cleaned)
    cleaned = _BEARER_OR_BASIC_RE.sub(lambda m: f"{m.group(1)} ***", cleaned)
    cleaned = _TG_BOT_TOKEN_RE.sub("***", cleaned)
    cleaned = _API_KEY_PREFIX_RE.sub("***", cleaned)
    cleaned = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}***", cleaned)
    cleaned = _QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}***", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 3:
        return cleaned[:limit]
    return cleaned[: limit - 3].rstrip() + "..."


def _parse_ascii_uint(raw: str, field_name: str) -> int:
    if not raw or not raw.isascii() or not raw.isdigit():
        raise ValueError(f"invalid integer {raw!r} in cron {field_name}")
    return int(raw)


def _parse_cron_field(
    raw: str,
    lo: int,
    hi: int,
    field_name: str,
    *,
    is_dow: bool = False,
) -> frozenset[int]:
    if not raw:
        raise ValueError(f"empty cron {field_name} field")

    wildcard_hi = 6 if is_dow else hi
    values: set[int] = set()

    for part in raw.split(","):
        if not part:
            raise ValueError(f"empty list item in cron {field_name}: {raw!r}")

        if "/" in part:
            pieces = part.split("/")
            if len(pieces) != 2:
                raise ValueError(f"invalid step syntax in cron {field_name}: {part!r}")
            base, step_raw = pieces
            step = _parse_ascii_uint(step_raw, field_name)
            if step <= 0:
                raise ValueError(f"cron step must be >= 1 in {field_name}: {part!r}")
            if base == "*":
                start, end = lo, wildcard_hi
            elif "-" in base:
                bounds = base.split("-")
                if len(bounds) != 2:
                    raise ValueError(f"invalid range in cron {field_name}: {part!r}")
                start = _parse_ascii_uint(bounds[0], field_name)
                end = _parse_ascii_uint(bounds[1], field_name)
                if start < lo or end > hi or start > end:
                    raise ValueError(
                        f"out-of-range or inverted range in cron {field_name}: {part!r}"
                    )
            else:
                raise ValueError(
                    f"step base must be '*' or 'a-b' in cron {field_name}: {part!r}"
                )
            for val in range(start, end + 1, step):
                values.add(0 if (is_dow and val == 7) else val)
        elif part == "*":
            for val in range(lo, wildcard_hi + 1):
                values.add(val)
        elif "-" in part:
            bounds = part.split("-")
            if len(bounds) != 2:
                raise ValueError(f"invalid range in cron {field_name}: {part!r}")
            start = _parse_ascii_uint(bounds[0], field_name)
            end = _parse_ascii_uint(bounds[1], field_name)
            if start < lo or end > hi or start > end:
                raise ValueError(
                    f"out-of-range or inverted range in cron {field_name}: {part!r}"
                )
            for val in range(start, end + 1):
                values.add(0 if (is_dow and val == 7) else val)
        else:
            val = _parse_ascii_uint(part, field_name)
            if val < lo or val > hi:
                raise ValueError(
                    f"value {val} out of range [{lo}, {hi}] in cron {field_name}"
                )
            values.add(0 if (is_dow and val == 7) else val)

    if not values:
        raise ValueError(f"cron {field_name} matched no values: {raw!r}")
    return frozenset(values)


@dataclass(frozen=True)
class CronExpr:
    """Pure-stdlib 5-field cron expression (minute hour dom month dow)."""

    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_wildcard: bool = True
    dow_wildcard: bool = True

    @classmethod
    def parse(cls, expr: str) -> "CronExpr":
        """Parse a standard 5-field cron expression.

        Supports ``*``, ``*/n``, ``a``, ``a-b``, ``a-b/n``, comma lists, and
        ``0`` or ``7`` for Sunday in ``day_of_week``. Raises ``ValueError`` on
        any invalid expression.
        """
        if not isinstance(expr, str):
            raise ValueError("cron expression must be a string")
        normalized = " ".join(expr.strip().split())
        fields = normalized.split(" ") if normalized else []
        if len(fields) != 5:
            raise ValueError(
                f"cron expression must have exactly 5 fields, got {len(fields)}: {expr!r}"
            )
        min_raw, hour_raw, dom_raw, mon_raw, dow_raw = fields
        minutes = _parse_cron_field(min_raw, 0, 59, "minute")
        hours = _parse_cron_field(hour_raw, 0, 23, "hour")
        days_of_month = _parse_cron_field(dom_raw, 1, 31, "day_of_month")
        months = _parse_cron_field(mon_raw, 1, 12, "month")
        days_of_week = _parse_cron_field(dow_raw, 0, 7, "day_of_week", is_dow=True)
        return cls(
            expression=normalized,
            minutes=minutes,
            hours=hours,
            days_of_month=days_of_month,
            months=months,
            days_of_week=days_of_week,
            # Per Vixie cron semantics, both '*' and '*/n' count as wildcard
            # (so e.g. '0 9 */1 * 1-5' ANDs DOM with DOW instead of ORing).
            dom_wildcard=(dom_raw == "*" or dom_raw.startswith("*/")),
            dow_wildcard=(dow_raw == "*" or dow_raw.startswith("*/")),
        )

    def matches(self, dt: datetime) -> bool:
        """Return True if ``dt`` matches this cron expression."""
        if not isinstance(dt, datetime):
            raise TypeError("dt must be a datetime instance")
        if (
            dt.minute not in self.minutes
            or dt.hour not in self.hours
            or dt.month not in self.months
        ):
            return False
        dom_match = dt.day in self.days_of_month
        # Python weekday(): Monday=0..Sunday=6 -> cron DOW: Sunday=0..Saturday=6
        cron_dow = (dt.weekday() + 1) % 7
        dow_match = cron_dow in self.days_of_week
        if not self.dom_wildcard and not self.dow_wildcard:
            return dom_match or dow_match
        return dom_match and dow_match

    @staticmethod
    def slot_key(dt: datetime) -> str:
        """Return the canonical minute-resolution slot key ``YYYY-MM-DDTHH:MM``."""
        if not isinstance(dt, datetime):
            raise TypeError("dt must be a datetime instance")
        return dt.strftime("%Y-%m-%dT%H:%M")


def _validate_timezone(tz_name: Any, field_label: str = "timezone") -> ZoneInfo:
    if not isinstance(tz_name, str) or not tz_name.strip():
        raise ValueError(f"{field_label} must be a non-empty IANA timezone string")
    if tz_name != tz_name.strip():
        raise ValueError(f"{field_label} must not contain leading/trailing whitespace")
    if tz_name.startswith("/") or ".." in tz_name.split("/"):
        raise ValueError(f"invalid {field_label}: {tz_name!r}")
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"unknown {field_label} {tz_name!r}: {exc}") from exc


def _validate_strict_int(value: Any, field_label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_label} must be an integer")
    return value


@dataclass(frozen=True)
class ScheduledJobConfig:
    """Validated configuration for a single scheduled on-demand wake job."""

    job_id: str
    account: str
    cron: str
    prompt: str
    chat_id: int
    timezone: str = "UTC"
    thread_id: int | None = None
    session_mode: str = "main"
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.job_id, str) or not _JOB_ID_RE.fullmatch(self.job_id):
            raise ValueError(
                f"invalid job_id {self.job_id!r}; must match {JOB_ID_PATTERN}"
            )
        if not isinstance(self.account, str) or not self.account.strip() or self.account != self.account.strip():
            raise ValueError(f"invalid account {self.account!r}")
        CronExpr.parse(self.cron)
        _validate_timezone(self.timezone, "timezone")
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        if len(self.prompt) > MAX_PROMPT_CHARS:
            raise ValueError(f"prompt exceeds max length ({MAX_PROMPT_CHARS} chars)")
        chat_id = _validate_strict_int(self.chat_id, "chat_id")
        if chat_id == 0:
            raise ValueError("chat_id must be non-zero")
        if self.thread_id is not None:
            tid = _validate_strict_int(self.thread_id, "thread_id")
            if tid <= 0:
                raise ValueError("thread_id must be a positive integer")
        if not isinstance(self.session_mode, str) or self.session_mode not in VALID_SESSION_MODES:
            raise ValueError(
                f"session_mode must be one of {sorted(VALID_SESSION_MODES)}, got {self.session_mode!r}"
            )
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be a boolean")

    def parsed_cron(self) -> CronExpr:
        return CronExpr.parse(self.cron)

    def zone_info(self) -> ZoneInfo:
        return _validate_timezone(self.timezone, "timezone")


def parse_scheduled_jobs(
    raw: Any,
    *,
    allowed_accounts: AbstractSet[str],
    allowed_user_ids_by_account: Mapping[str, AbstractSet[int]],
    allowed_chat_ids_by_account: Mapping[str, AbstractSet[int]],
) -> tuple[ScheduledJobConfig, ...]:
    """Parse and fail-closed validate ``scheduled_jobs`` configuration.

    Returns ``()`` when ``raw`` is ``None`` or ``[]``.
    Rejects duplicate ``job_id``, unknown ``account``, invalid cron/timezone/
    session_mode/prompt/thread_id/enabled, and any ``chat_id`` not authorized
    in the target account's ``allowed_user_ids`` (``chat_id > 0``) or
    ``allowed_chat_ids`` (``chat_id < 0``).
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("scheduled_jobs must be a list")
    if not raw:
        return ()

    seen_ids: set[str] = set()
    jobs: list[ScheduledJobConfig] = []

    for idx, item in enumerate(raw):
        prefix = f"scheduled_jobs[{idx}]"
        if not isinstance(item, Mapping):
            raise ValueError(f"{prefix} must be an object")

        job_id = item.get("job_id")
        if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
            raise ValueError(
                f"{prefix}.job_id {job_id!r} must match {JOB_ID_PATTERN}"
            )
        if job_id in seen_ids:
            raise ValueError(f"duplicate scheduled_jobs job_id: {job_id!r}")
        seen_ids.add(job_id)

        account = item.get("account")
        if not isinstance(account, str) or not account.strip():
            raise ValueError(f"{prefix}.account must be a non-empty string")
        if account not in allowed_accounts:
            raise ValueError(f"{prefix}.account {account!r} is not a configured account")

        cron = item.get("cron")
        try:
            CronExpr.parse(cron)  # type: ignore[arg-type]
        except ValueError as exc:
            raise ValueError(f"{prefix}.cron: {exc}") from exc

        tz_name = item.get("timezone", "UTC")
        try:
            _validate_timezone(tz_name, f"{prefix}.timezone")
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

        prompt = item.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"{prefix}.prompt must be a non-empty string")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise ValueError(
                f"{prefix}.prompt exceeds max length ({MAX_PROMPT_CHARS} chars)"
            )

        if "chat_id" not in item or item.get("chat_id") is None:
            raise ValueError(f"{prefix}.chat_id is required")
        chat_id = _validate_strict_int(item.get("chat_id"), f"{prefix}.chat_id")
        if chat_id == 0:
            raise ValueError(f"{prefix}.chat_id must be non-zero")
        if chat_id > 0:
            allowed_users = allowed_user_ids_by_account.get(account) or frozenset()
            if chat_id not in allowed_users:
                raise ValueError(
                    f"Fail-Closed: {prefix}.chat_id {chat_id} is not authorized in "
                    f"account {account!r} allowed_user_ids"
                )
        else:
            allowed_chats = allowed_chat_ids_by_account.get(account) or frozenset()
            if chat_id not in allowed_chats:
                raise ValueError(
                    f"Fail-Closed: {prefix}.chat_id {chat_id} is not authorized in "
                    f"account {account!r} allowed_chat_ids"
                )

        thread_id = item.get("thread_id", None)
        if thread_id is not None:
            thread_id = _validate_strict_int(thread_id, f"{prefix}.thread_id")
            if thread_id <= 0:
                raise ValueError(f"{prefix}.thread_id must be a positive integer")

        default_session_mode = "side" if chat_id < 0 else "main"
        session_mode = item.get("session_mode", default_session_mode)
        if not isinstance(session_mode, str) or session_mode not in VALID_SESSION_MODES:
            raise ValueError(
                f"{prefix}.session_mode must be one of {sorted(VALID_SESSION_MODES)}, "
                f"got {session_mode!r}"
            )

        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"{prefix}.enabled must be a boolean")

        jobs.append(
            ScheduledJobConfig(
                job_id=job_id,
                account=account,
                cron=cron,
                timezone=tz_name,
                prompt=prompt,
                chat_id=chat_id,
                thread_id=thread_id,
                session_mode=session_mode,
                enabled=enabled,
            )
        )

    return tuple(jobs)


def default_scheduler_db_path(turn_db: str | Path) -> str:
    """Derive a deterministic sibling SQLite scheduler DB path from ``turn_db``.

    Uses ``<stem>.scheduler.sqlite3`` (or ``":memory:"``) so ``turns.sqlite3``
    Schema v4 stays untouched.
    """
    raw = str(turn_db)
    if raw == ":memory:":
        return ":memory:"
    p = Path(raw)
    return str(p.with_name(f"{p.stem}.scheduler.sqlite3"))


def _harden_scheduler_directory(parent: Path) -> None:
    if parent.is_symlink():
        raise ValueError(f"refusing symlink for scheduler directory: {parent}")
    existed = parent.exists()
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parent.is_symlink():
        raise ValueError(f"refusing symlink for scheduler directory: {parent}")
    try:
        if not existed:
            parent.chmod(0o700)
        else:
            mode = stat.S_IMODE(parent.stat().st_mode)
            if mode & 0o007:
                parent.chmod(mode & ~0o007)
    except OSError:
        pass


def _ensure_private_file(path: str) -> None:
    target = Path(path)
    if target.is_symlink():
        raise ValueError(f"refusing symlink for scheduler database: {path}")
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.is_symlink():
            raise ValueError(
                f"refusing symlink for scheduler database sidecar: {sidecar}"
            )

    existed = target.exists()
    parent = target.parent
    default_mode = 0o600
    try:
        if not existed and (stat.S_IMODE(parent.stat().st_mode) & 0o020):
            default_mode = 0o660
    except OSError:
        pass

    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, default_mode)
    except OSError as exc:
        if target.is_symlink():
            raise ValueError(f"refusing symlink for scheduler database: {path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"scheduler database path is not a regular file: {path}")
    finally:
        os.close(fd)

    try:
        if not existed:
            os.chmod(path, default_mode)
        else:
            mode = stat.S_IMODE(os.lstat(path).st_mode)
            if mode & 0o117:
                os.chmod(path, mode & ~0o117)
    except OSError:
        pass


def _strip_world_bits_best_effort(path: str) -> None:
    try:
        if os.path.exists(path) and not os.path.islink(path):
            mode = stat.S_IMODE(os.lstat(path).st_mode)
            if mode & 0o007:
                os.chmod(path, mode & ~0o007)
    except OSError:
        pass


def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _clean_text_key(raw: str, field_name: str, *, max_len: int = 128) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a non-empty string")
    cleaned = _MULTI_SPACE_RE.sub(" ", _CTRL_WS_RE.sub(" ", raw)).strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be a non-empty string")
    return cleaned[:max_len]


class SchedulerStore:
    """SQLite WAL store for atomic cron minute-slot idempotency & outcome logs."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_ms: int = 5000,
    ) -> None:
        self.path = str(db_path)
        if not self.path.strip():
            raise ValueError("db_path must be a non-empty path or ':memory:'")
        self.busy_timeout_ms = max(500, int(busy_timeout_ms))
        self._lock = threading.Lock()
        self._closed = False

        if self.path != ":memory:":
            _harden_scheduler_directory(Path(self.path).parent)
            _ensure_private_file(self.path)

        self._db = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._db.row_factory = sqlite3.Row
        try:
            self._init_db()
        except Exception:
            self._db.close()
            self._closed = True
            raise

    def _init_db(self) -> None:
        with self._lock:
            self._db.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            if self.path != ":memory:":
                for attempt in range(12):
                    try:
                        self._db.execute("PRAGMA journal_mode = WAL")
                        self._db.execute("PRAGMA synchronous = NORMAL")
                        break
                    except sqlite3.OperationalError as exc:
                        if _is_locked_error(exc) and attempt + 1 < 12:
                            time.sleep(
                                min(0.25, 0.01 * (2 ** min(attempt, 5)))
                                + random.uniform(0.0, 0.015)
                            )
                            continue
                        raise
            self._run_immediate_unlocked(self._create_schema_unlocked)
            if self.path != ":memory:":
                _strip_world_bits_best_effort(f"{self.path}-wal")
                _strip_world_bits_best_effort(f"{self.path}-shm")

    def _create_schema_unlocked(self) -> None:
        for stmt in _SCHEMA_STATEMENTS:
            self._db.execute(stmt)

    def _run_immediate_unlocked(
        self,
        fn: Callable[[], Any],
        max_retries: int = 12,
    ) -> Any:
        if self._closed:
            raise RuntimeError("SchedulerStore is closed")
        for attempt in range(max_retries):
            try:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    result = fn()
                    self._db.execute("COMMIT")
                    return result
                except Exception:
                    try:
                        self._db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
            except sqlite3.OperationalError as exc:
                if _is_locked_error(exc) and attempt + 1 < max_retries:
                    time.sleep(
                        min(0.25, 0.01 * (2 ** min(attempt, 5)))
                        + random.uniform(0.0, 0.015)
                    )
                    continue
                raise

    def claim_slot(
        self,
        job_id: str,
        slot_key: str,
        *,
        now: float | None = None,
    ) -> bool:
        """Atomically claim ``(job_id, slot_key)``.

        Returns ``True`` iff this call inserted the row (won the slot), or
        ``False`` if the slot was already claimed earlier (including across
        process restarts).
        """
        clean_job_id = _clean_text_key(job_id, "job_id")
        clean_slot = _clean_text_key(slot_key, "slot_key")
        ts = time.time() if now is None else float(now)

        def _op() -> bool:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO scheduler_runs"
                " (job_id, slot_key, status, detail, claimed_at, updated_at)"
                " VALUES (?, ?, 'claimed', '', ?, ?)",
                (clean_job_id, clean_slot, ts, ts),
            )
            return cur.rowcount == 1

        with self._lock:
            return bool(self._run_immediate_unlocked(_op))

    def record_outcome(
        self,
        job_id: str,
        slot_key: str,
        status: str,
        detail: str = "",
        *,
        now: float | None = None,
    ) -> None:
        """Record sanitized execution outcome for ``(job_id, slot_key)``."""
        clean_job_id = _clean_text_key(job_id, "job_id")
        clean_slot = _clean_text_key(slot_key, "slot_key")
        clean_status = _clean_text_key(status, "status", max_len=MAX_STATUS_CHARS)
        clean_detail = sanitize_scheduler_detail(detail) if detail else ""
        ts = time.time() if now is None else float(now)

        def _op() -> None:
            self._db.execute(
                "INSERT INTO scheduler_runs"
                " (job_id, slot_key, status, detail, claimed_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(job_id, slot_key) DO UPDATE SET"
                " status = excluded.status,"
                " detail = excluded.detail,"
                " updated_at = excluded.updated_at",
                (clean_job_id, clean_slot, clean_status, clean_detail, ts, ts),
            )

        with self._lock:
            self._run_immediate_unlocked(_op)

    def get_run(self, job_id: str, slot_key: str) -> dict[str, Any] | None:
        """Fetch a single slot run record (read-only), or ``None`` if absent."""
        clean_job_id = _clean_text_key(job_id, "job_id")
        clean_slot = _clean_text_key(slot_key, "slot_key")
        with self._lock:
            if self._closed:
                raise RuntimeError("SchedulerStore is closed")
            row = self._db.execute(
                "SELECT job_id, slot_key, status, detail, claimed_at, updated_at"
                " FROM scheduler_runs WHERE job_id = ? AND slot_key = ?",
                (clean_job_id, clean_slot),
            ).fetchone()
            return dict(row) if row is not None else None

    def prune_old(
        self,
        max_age_days: int = DEFAULT_PRUNE_MAX_AGE_DAYS,
        *,
        now: float | None = None,
    ) -> int:
        """Delete slot records older than ``max_age_days``; return rows deleted."""
        if isinstance(max_age_days, bool) or not isinstance(max_age_days, (int, float)):
            raise ValueError("max_age_days must be a non-negative number")
        if max_age_days < 0:
            raise ValueError("max_age_days must be >= 0")
        ts = time.time() if now is None else float(now)
        cutoff = ts - (float(max_age_days) * 86400.0)

        def _op() -> int:
            cur = self._db.execute(
                "DELETE FROM scheduler_runs WHERE claimed_at < ?",
                (cutoff,),
            )
            return int(cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0)

        with self._lock:
            return int(self._run_immediate_unlocked(_op))

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._db.close()
            except Exception:
                pass

    def __enter__(self) -> "SchedulerStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class CronScheduler:
    """Lightweight async cron coordinator with atomic slot dedup & error isolation."""

    def __init__(
        self,
        jobs: Sequence[ScheduledJobConfig],
        store: SchedulerStore,
        on_trigger: TriggerCallback,
        *,
        prune_interval_sec: float = DEFAULT_PRUNE_INTERVAL_SEC,
        max_age_days: int = DEFAULT_PRUNE_MAX_AGE_DAYS,
        max_concurrent_jobs: int = 8,
    ) -> None:
        self.jobs: tuple[ScheduledJobConfig, ...] = tuple(jobs)
        self._store = store
        self._on_trigger = on_trigger
        self._prune_interval_sec = max(60.0, float(prune_interval_sec))
        self._max_age_days = max(0, int(max_age_days))
        self._max_concurrent_jobs = max(1, int(max_concurrent_jobs))
        self._semaphore: asyncio.Semaphore | None = None
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._running_jobs: set[str] = set()
        self._compiled: tuple[tuple[ScheduledJobConfig, CronExpr, ZoneInfo], ...] = tuple(
            (job, job.parsed_cron(), job.zone_info())
            for job in self.jobs
            if job.enabled
        )

    def _get_semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._max_concurrent_jobs)
        return self._semaphore

    async def _execute_job(self, job: ScheduledJobConfig, slot: str) -> None:
        sem = self._get_semaphore()
        try:
            async with sem:
                await self._on_trigger(job)
        except asyncio.CancelledError:
            try:
                await asyncio.to_thread(
                    self._store.record_outcome,
                    job.job_id,
                    slot,
                    "cancelled",
                    "scheduler task cancelled",
                    now=time.time(),
                )
            except Exception:
                pass
            raise
        except Exception as exc:
            err_detail = sanitize_scheduler_detail(f"{type(exc).__name__}: {exc}")
            log.warning(
                "cron job failed job_id=%s account=%s slot=%s err=%s",
                job.job_id,
                job.account,
                slot,
                err_detail,
            )
            try:
                await asyncio.to_thread(
                    self._store.record_outcome,
                    job.job_id,
                    slot,
                    "error",
                    err_detail,
                    now=time.time(),
                )
            except Exception:
                pass
        else:
            try:
                await asyncio.to_thread(
                    self._store.record_outcome,
                    job.job_id,
                    slot,
                    "ok",
                    "",
                    now=time.time(),
                )
            except Exception:
                pass
        finally:
            self._running_jobs.discard(job.job_id)

    async def wait_pending(self) -> None:
        """Wait for all currently dispatched background job tasks to finish."""
        if self._active_tasks:
            await asyncio.gather(*list(self._active_tasks), return_exceptions=True)

    async def shutdown(self) -> None:
        """Cancel and drain any in-flight background job tasks."""
        tasks = list(self._active_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def tick_once(
        self,
        now_utc: datetime | None = None,
        *,
        wait: bool = True,
    ) -> list[tuple[str, str]]:
        """Evaluate all enabled jobs for ``now_utc`` and fire unclaimed matches.

        Returns a list of ``(job_id, slot_key)`` pairs that were claimed and
        dispatched during this tick. When ``wait=False`` (used by ``run()``),
        jobs are dispatched as managed background tasks with per-job re-entrancy
        protection and bounded concurrency so a slow cold-start job never causes
        head-of-line blocking for other scheduled jobs.
        """
        if now_utc is None:
            utc_dt = datetime.now(timezone.utc)
        elif not isinstance(now_utc, datetime):
            raise TypeError("now_utc must be a datetime instance or None")
        elif now_utc.tzinfo is None:
            utc_dt = now_utc.replace(tzinfo=timezone.utc)
        else:
            utc_dt = now_utc.astimezone(timezone.utc)

        now_ts = utc_dt.timestamp()
        triggered: list[tuple[str, str]] = []
        batch_tasks: list[asyncio.Task[None]] = []

        for job, expr, tz in self._compiled:
            local_dt = utc_dt.astimezone(tz)
            if not expr.matches(local_dt):
                continue
            if job.job_id in self._running_jobs:
                log.info(
                    "cron job skipped (previous run still active) job_id=%s account=%s",
                    job.job_id,
                    job.account,
                )
                continue
            slot = expr.slot_key(local_dt)
            try:
                claimed = await asyncio.to_thread(
                    self._store.claim_slot, job.job_id, slot, now=now_ts
                )
            except Exception as exc:
                log.error(
                    "cron scheduler failed to claim slot job_id=%s account=%s slot=%s err=%s",
                    job.job_id,
                    job.account,
                    slot,
                    sanitize_scheduler_detail(f"{type(exc).__name__}: {exc}"),
                )
                continue

            if not claimed:
                continue

            triggered.append((job.job_id, slot))
            log.info(
                "cron job triggered job_id=%s account=%s chat_id=%s session_mode=%s slot=%s",
                job.job_id,
                job.account,
                job.chat_id,
                job.session_mode,
                slot,
            )
            self._running_jobs.add(job.job_id)
            task = asyncio.create_task(self._execute_job(job, slot))
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)
            batch_tasks.append(task)

        if wait and batch_tasks:
            try:
                await asyncio.gather(*batch_tasks)
            except asyncio.CancelledError:
                for task in batch_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*batch_tasks, return_exceptions=True)
                raise

        return triggered

    async def run(
        self,
        stop_event: asyncio.Event,
        interval_sec: float = DEFAULT_TICK_INTERVAL_SEC,
    ) -> None:
        """Run periodic scheduler ticks until ``stop_event`` is set."""
        if isinstance(interval_sec, bool) or not isinstance(interval_sec, (int, float)):
            raise ValueError("interval_sec must be a positive number")
        interval = float(interval_sec)
        if interval <= 0:
            raise ValueError("interval_sec must be positive")

        last_prune = time.monotonic()
        try:
            while not stop_event.is_set():
                try:
                    await self.tick_once(wait=False)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.error(
                        "cron scheduler tick failed: %s",
                        sanitize_scheduler_detail(f"{type(exc).__name__}: {exc}"),
                    )

                now_mono = time.monotonic()
                if now_mono - last_prune >= self._prune_interval_sec:
                    last_prune = now_mono
                    try:
                        await asyncio.to_thread(self._store.prune_old, self._max_age_days)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.warning(
                            "cron scheduler prune failed: %s",
                            sanitize_scheduler_detail(f"{type(exc).__name__}: {exc}"),
                        )

                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    continue
        finally:
            await self.shutdown()


__all__ = [
    "CronExpr",
    "CronScheduler",
    "DEFAULT_PRUNE_INTERVAL_SEC",
    "DEFAULT_PRUNE_MAX_AGE_DAYS",
    "DEFAULT_TICK_INTERVAL_SEC",
    "JOB_ID_PATTERN",
    "MAX_DETAIL_CHARS",
    "MAX_PROMPT_CHARS",
    "ScheduledJobConfig",
    "SchedulerStore",
    "TriggerCallback",
    "VALID_SESSION_MODES",
    "default_scheduler_db_path",
    "parse_scheduled_jobs",
    "sanitize_scheduler_detail",
]
