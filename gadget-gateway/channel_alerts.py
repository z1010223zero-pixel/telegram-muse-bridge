"""Cross-process SQLite WAL alert queue for inter-channel operational notifications.

Zero external dependencies (Python 3.10+ stdlib + sqlite3 WAL with BEGIN IMMEDIATE).
Allows independent channel processes (e.g. ``wechat-bridge`` and ``tg-muse-gateway``)
to exchange sanitized operational alerts (such as session expiry, continuous poll
outages, and recovery) without sharing channel credentials or bot tokens, and
without modifying the shared ``turns.sqlite3`` Schema v4 ledger.
"""

from __future__ import annotations

import logging
import os
import random
import re
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

log = logging.getLogger("tg_muse_gateway.alerts")

MAX_DETAIL_CHARS = 500
_MAX_FIELD_CHARS = 128
_MAX_DEDUP_KEY_CHARS = 256

_URL_RE = re.compile(r"(?i)\b(?:https?|wss?|ftp)://[^\s<>\"'`]+")
_BEARER_OR_BASIC_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_TG_BOT_TOKEN_RE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b")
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
    CREATE TABLE IF NOT EXISTS channel_alerts (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        source_channel TEXT NOT NULL,
        account        TEXT NOT NULL,
        event          TEXT NOT NULL,
        detail         TEXT NOT NULL,
        dedup_key      TEXT,
        created_at     REAL NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_channel_alerts_dedup_key"
    " ON channel_alerts(dedup_key) WHERE dedup_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_channel_alerts_created_at"
    " ON channel_alerts(created_at)",
    """
    CREATE TABLE IF NOT EXISTS channel_alert_deliveries (
        alert_id       INTEGER NOT NULL,
        target_channel TEXT NOT NULL,
        delivered_at   REAL NOT NULL,
        PRIMARY KEY (alert_id, target_channel),
        FOREIGN KEY (alert_id) REFERENCES channel_alerts(id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_channel_alert_deliveries_target"
    " ON channel_alert_deliveries(target_channel, alert_id)",
)


def default_alert_db_path(turn_db: str | Path) -> str:
    """Derive a deterministic sibling SQLite alert DB path from a shared turn_db."""
    raw = str(turn_db)
    if raw == ":memory:":
        return ":memory:"
    p = Path(raw)
    return str(p.with_name(f"{p.stem}.alerts.sqlite3"))


def sanitize_alert_detail(detail: str, *, max_len: int = MAX_DETAIL_CHARS) -> str:
    """Sanitize alert detail text by stripping URLs, secrets, control chars, and bounding length."""
    limit = max(1, int(max_len))
    cleaned = _CTRL_WS_RE.sub(" ", str(detail or ""))
    cleaned = _URL_RE.sub("[redacted-url]", cleaned)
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


def _clean_identifier(raw: object, field_name: str, *, max_len: int = _MAX_FIELD_CHARS) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a non-empty string")
    value = _MULTI_SPACE_RE.sub(" ", _CTRL_WS_RE.sub(" ", raw)).strip()
    if not value:
        raise ValueError(f"{field_name} must be a non-empty string")
    if len(value) > max_len:
        value = value[:max_len]
    return value


def _clean_optional_dedup_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("dedup_key must be a string or None")
    value = _MULTI_SPACE_RE.sub(" ", _CTRL_WS_RE.sub(" ", raw)).strip()
    if not value:
        return None
    if len(value) > _MAX_DEDUP_KEY_CHARS:
        value = value[:_MAX_DEDUP_KEY_CHARS]
    return value


def _harden_alert_directory(parent: Path) -> None:
    existed = parent.exists()
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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
        raise ValueError(f"refusing symlink for alert database: {path}")
    existed = target.exists()
    parent = target.parent
    default_mode = 0o600
    try:
        if not existed and (stat.S_IMODE(parent.stat().st_mode) & 0o020):
            default_mode = 0o660
    except OSError:
        pass
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, default_mode)
    os.close(fd)
    try:
        if not existed:
            os.chmod(path, default_mode)
        else:
            mode = stat.S_IMODE(os.stat(path).st_mode)
            if mode & 0o007:
                os.chmod(path, mode & ~0o007)
    except OSError:
        pass


def _strip_world_bits_best_effort(path: str) -> None:
    try:
        if os.path.exists(path) and not os.path.islink(path):
            mode = stat.S_IMODE(os.stat(path).st_mode)
            if mode & 0o007:
                os.chmod(path, mode & ~0o007)
    except OSError:
        pass


def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class ChannelAlertStore:
    """SQLite WAL cross-process alert store using BEGIN IMMEDIATE transactions."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_ms: int = 5000,
    ) -> None:
        self.path = str(db_path)
        self.busy_timeout_ms = max(500, int(busy_timeout_ms))
        self._lock = threading.Lock()
        self._closed = False

        if self.path != ":memory:":
            _harden_alert_directory(Path(self.path).parent)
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
            self._db.execute("PRAGMA foreign_keys = ON")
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

    def _run_immediate_unlocked(self, fn: Callable[[], Any], max_retries: int = 12) -> Any:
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

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._db.close()
            except Exception:
                pass

    def __enter__(self) -> "ChannelAlertStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def record_alert(
        self,
        *,
        source_channel: str,
        account: str,
        event: str,
        detail: str,
        dedup_key: str | None = None,
        now: float | None = None,
    ) -> int | None:
        """Persist a sanitized alert row; returns new alert id or None if deduplicated."""
        src = _clean_identifier(source_channel, "source_channel")
        acct = _clean_identifier(account, "account")
        ev = _clean_identifier(event, "event")
        clean_detail = sanitize_alert_detail(detail)
        dkey = _clean_optional_dedup_key(dedup_key)
        ts = time.time() if now is None else float(now)

        def _op() -> int | None:
            if dkey is not None:
                cur = self._db.execute(
                    "INSERT OR IGNORE INTO channel_alerts"
                    " (source_channel, account, event, detail, dedup_key, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (src, acct, ev, clean_detail, dkey, ts),
                )
                if cur.rowcount == 0:
                    return None
                return int(cur.lastrowid)
            cur = self._db.execute(
                "INSERT INTO channel_alerts"
                " (source_channel, account, event, detail, dedup_key, created_at)"
                " VALUES (?, ?, ?, ?, NULL, ?)",
                (src, acct, ev, clean_detail, ts),
            )
            return int(cur.lastrowid)

        with self._lock:
            return self._run_immediate_unlocked(_op)

    def list_undelivered(
        self,
        target_channel: str = "telegram",
        limit: int = 20,
        accounts: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return oldest undelivered alerts for ``target_channel`` (up to ``limit``).

        When ``accounts`` is provided, only alerts belonging to those accounts are
        returned so unroutable/foreign accounts cannot starve routable ones.
        """
        target = _clean_identifier(target_channel, "target_channel")
        lim = max(0, min(int(limit), 1000))
        if lim == 0:
            return []

        acct_filter: list[str] | None = None
        if accounts is not None:
            acct_filter = []
            for raw in accounts:
                s = str(raw or "").strip()
                if s and s not in acct_filter:
                    acct_filter.append(s)
            if not acct_filter:
                return []

        if acct_filter is not None:
            placeholders = ",".join("?" for _ in acct_filter)
            sql = (
                "SELECT a.id, a.source_channel, a.account, a.event, a.detail,"
                " a.dedup_key, a.created_at"
                " FROM channel_alerts a"
                " LEFT JOIN channel_alert_deliveries d"
                "   ON d.alert_id = a.id AND d.target_channel = ?"
                f" WHERE d.alert_id IS NULL AND a.account IN ({placeholders})"
                " ORDER BY a.id ASC"
                " LIMIT ?"
            )
            params: tuple[Any, ...] = (target, *acct_filter, lim)
        else:
            sql = (
                "SELECT a.id, a.source_channel, a.account, a.event, a.detail,"
                " a.dedup_key, a.created_at"
                " FROM channel_alerts a"
                " LEFT JOIN channel_alert_deliveries d"
                "   ON d.alert_id = a.id AND d.target_channel = ?"
                " WHERE d.alert_id IS NULL"
                " ORDER BY a.id ASC"
                " LIMIT ?"
            )
            params = (target, lim)

        with self._lock:
            rows = self._db.execute(sql, params).fetchall()

        return [
            {
                "id": int(row["id"]),
                "source_channel": str(row["source_channel"]),
                "account": str(row["account"]),
                "event": str(row["event"]),
                "detail": str(row["detail"]),
                "dedup_key": str(row["dedup_key"]) if row["dedup_key"] is not None else None,
                "created_at": float(row["created_at"]),
            }
            for row in rows
        ]

    def mark_delivered(
        self,
        alert_id: int,
        target_channel: str = "telegram",
        *,
        now: float | None = None,
    ) -> None:
        """Mark ``alert_id`` as delivered for ``target_channel`` (idempotent)."""
        aid = int(alert_id)
        target = _clean_identifier(target_channel, "target_channel")
        ts = time.time() if now is None else float(now)

        def _op() -> None:
            self._db.execute(
                "INSERT OR IGNORE INTO channel_alert_deliveries"
                " (alert_id, target_channel, delivered_at)"
                " SELECT id, ?, ? FROM channel_alerts WHERE id = ?",
                (target, ts, aid),
            )

        with self._lock:
            self._run_immediate_unlocked(_op)

    def prune_old(
        self,
        max_age_days: int = 30,
        *,
        now: float | None = None,
    ) -> int:
        """Delete alerts older than ``max_age_days`` days; returns number of rows deleted."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(0.0, float(max_age_days)) * 86400.0

        def _op() -> int:
            cur = self._db.execute(
                "DELETE FROM channel_alerts WHERE created_at < ?",
                (cutoff,),
            )
            deleted = int(cur.rowcount or 0)
            self._db.execute(
                "DELETE FROM channel_alert_deliveries"
                " WHERE alert_id NOT IN (SELECT id FROM channel_alerts)"
            )
            return deleted

        with self._lock:
            return int(self._run_immediate_unlocked(_op))
