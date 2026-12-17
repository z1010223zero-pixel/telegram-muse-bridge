"""Cross-process SQLite WAL runtime coordination & lease store.

Zero external dependencies (Python 3.10+ stdlib + sqlite3 WAL with BEGIN IMMEDIATE).
Coordinates on-demand Muse wake, idle/manual sleep gating, turn-submission windows,
and shared session serialization across independent OS processes (e.g. Telegram
gateway and WeChat bridge sharing a Muse account and SQLite ledger).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import socket
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable

log = logging.getLogger("tg_muse_gateway.lease")

LEASE_WAKE = "wake"
LEASE_SLEEP = "sleep"
LEASE_SESSION = "session"
LEASE_TURN_SUBMIT = "turn_submit"
LEASE_APPROVAL_PENDING = "approval_pending"
LEASE_BROWSER_SESSION = "browser_session"

SLEEP_BLOCKING_KINDS: frozenset[str] = frozenset(
    (
        LEASE_WAKE,
        LEASE_TURN_SUBMIT,
        LEASE_SESSION,
        LEASE_APPROVAL_PENDING,
        LEASE_BROWSER_SESSION,
    )
)
WAKE_CONFLICTING_KINDS: frozenset[str] = frozenset((LEASE_SLEEP,))
TURN_SUBMIT_CONFLICTING_KINDS: frozenset[str] = frozenset((LEASE_SLEEP,))
SESSION_CONFLICTING_KINDS: frozenset[str] = frozenset((LEASE_SLEEP,))

ACTIVE_TURN_STATUSES: tuple[str, ...] = ("submitting", "submitted", "resumed", "running")

DEFAULT_WAKE_LEASE_TTL_SEC = 45.0
DEFAULT_SLEEP_LEASE_TTL_SEC = 30.0
DEFAULT_TURN_SUBMIT_LEASE_TTL_SEC = 60.0
DEFAULT_SESSION_LEASE_TTL_SEC = 90.0

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS runtime_leases (
        resource_key TEXT NOT NULL,
        lease_kind   TEXT NOT NULL,
        account      TEXT NOT NULL,
        holder_id    TEXT NOT NULL,
        holder_pid   INTEGER NOT NULL,
        holder_host  TEXT NOT NULL DEFAULT '',
        channel      TEXT NOT NULL DEFAULT '',
        acquired_at  REAL NOT NULL,
        heartbeat_at REAL NOT NULL,
        expires_at   REAL NOT NULL,
        metadata     TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY (resource_key, lease_kind)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_runtime_leases_account"
    " ON runtime_leases(account, lease_kind, expires_at)",
)


class LeaseTimeoutError(TimeoutError):
    """Raised when a cross-process lease cannot be acquired within the timeout."""


@dataclass(frozen=True)
class LeaseRecord:
    resource_key: str
    lease_kind: str
    account: str
    holder_id: str
    holder_pid: int
    holder_host: str
    channel: str
    acquired_at: float
    heartbeat_at: float
    expires_at: float
    metadata: dict[str, Any]

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "LeaseRecord":
        raw_meta = row["metadata"]
        try:
            parsed = json.loads(raw_meta) if raw_meta else {}
            if not isinstance(parsed, dict):
                parsed = {}
        except (TypeError, ValueError):
            parsed = {}
        return cls(
            resource_key=str(row["resource_key"]),
            lease_kind=str(row["lease_kind"]),
            account=str(row["account"]),
            holder_id=str(row["holder_id"]),
            holder_pid=int(row["holder_pid"]),
            holder_host=str(row["holder_host"] or ""),
            channel=str(row["channel"] or ""),
            acquired_at=float(row["acquired_at"]),
            heartbeat_at=float(row["heartbeat_at"]),
            expires_at=float(row["expires_at"]),
            metadata=parsed,
        )


def default_lease_db_path(turn_db: str | Path) -> str:
    """Derive a deterministic sibling SQLite lease DB path from a shared turn_db."""
    raw = str(turn_db)
    if raw == ":memory:":
        return ":memory:"
    p = Path(raw)
    return str(p.with_name(f"{p.stem}.leases.sqlite3"))


def session_resource_key(account: str, session_id: str | None) -> str:
    """Canonical cross-process resource key for a Muse account session."""
    return f"{account}:{session_id or '__main__'}"


def can_retry_turn_submission(submit_state: str | None, status: str | None) -> bool:
    """Return True only when positive evidence shows Muse did NOT accept the turn.

    Never blindly retry a turn submission whose outcome is unknown or already acked.
    """
    delivered = status in ("submitted", "running", "resumed", "finished", "empty")
    if submit_state == "unknown" or status == "unknown" or (submit_state == "rejected" and delivered):
        return False
    if submit_state == "acked" or delivered:
        return False
    if submit_state == "rejected":
        return True
    if status == "failed":
        return False
    return False


def is_local_pid_dead(pid: int) -> bool:
    """Best-effort check whether a local OS PID has exited.

    Returns True only on positive evidence of process death (ProcessLookupError
    or Linux zombie state 'Z'). PermissionError means the process exists under
    another UID and is treated as alive.
    """
    if pid <= 0:
        return False
    if pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return False
    # On Linux, an unreaped zombie still responds to os.kill(pid, 0).
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        if stat_path.is_file():
            content = stat_path.read_text(encoding="ascii", errors="ignore")
            rparen = content.rfind(")")
            if rparen != -1 and rparen + 2 < len(content):
                state = content[rparen + 2]
                if state in ("Z", "X"):
                    return True
    except OSError:
        pass
    return False


def _harden_lease_directory(parent: Path) -> None:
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
    existed = os.path.exists(path)
    parent = Path(path).parent
    default_mode = 0o600
    try:
        if not existed and (stat.S_IMODE(parent.stat().st_mode) & 0o020):
            default_mode = 0o660
    except OSError:
        pass
    fd = os.open(path, os.O_CREAT | os.O_RDWR, default_mode)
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


def _is_locked_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class RuntimeLeaseStore:
    """SQLite WAL cross-process lease coordinator using BEGIN IMMEDIATE transactions."""

    def __init__(
        self,
        path: str | Path,
        *,
        turn_db_path: str | Path | None = None,
        hostname: str | None = None,
        check_dead_pid: bool = True,
        busy_timeout_ms: int = 5000,
    ) -> None:
        self.path = str(path)
        self.turn_db_path = str(turn_db_path) if turn_db_path is not None else None
        self.hostname = hostname if hostname is not None else socket.gethostname()
        self.check_dead_pid = check_dead_pid
        self.busy_timeout_ms = max(500, int(busy_timeout_ms))
        self._lock = threading.Lock()
        self._closed = False

        if self.path != ":memory:":
            _harden_lease_directory(Path(self.path).parent)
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
                            time.sleep(min(0.25, 0.01 * (2 ** min(attempt, 5))) + random.uniform(0.0, 0.015))
                            continue
                        raise
            self._run_immediate_unlocked(self._create_schema_unlocked)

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
                    time.sleep(min(0.25, 0.01 * (2 ** min(attempt, 5))) + random.uniform(0.0, 0.015))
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

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _is_stale_row(self, row: sqlite3.Row, now: float) -> bool:
        if float(row["expires_at"]) <= now:
            return True
        if self.check_dead_pid:
            row_host = str(row["holder_host"] or "")
            row_pid = int(row["holder_pid"])
            if row_host == self.hostname and is_local_pid_dead(row_pid):
                return True
        return False

    def _reclaim_stale_unlocked(
        self,
        now: float,
        *,
        account: str | None = None,
        resource_key: str | None = None,
        lease_kind: str | None = None,
    ) -> int:
        where: list[str] = []
        args: list[Any] = []
        if account is not None:
            where.append("account = ?")
            args.append(account)
        if resource_key is not None:
            where.append("resource_key = ?")
            args.append(resource_key)
        if lease_kind is not None:
            where.append("lease_kind = ?")
            args.append(lease_kind)
        sql = "SELECT resource_key, lease_kind, holder_id, holder_pid, holder_host, expires_at FROM runtime_leases"
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = self._db.execute(sql, args).fetchall()
        stale_keys = [
            (row["resource_key"], row["lease_kind"], row["holder_id"])
            for row in rows
            if self._is_stale_row(row, now)
        ]
        if not stale_keys:
            return 0
        self._db.executemany(
            "DELETE FROM runtime_leases WHERE resource_key = ? AND lease_kind = ? AND holder_id = ?",
            stale_keys,
        )
        return len(stale_keys)

    def reclaim_stale(self, *, now: float | None = None, account: str | None = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._lock:
            return int(
                self._run_immediate_unlocked(
                    lambda: self._reclaim_stale_unlocked(ts, account=account)
                )
            )

    def try_acquire(
        self,
        resource_key: str,
        lease_kind: str,
        *,
        account: str | None = None,
        holder_id: str | None = None,
        holder_pid: int | None = None,
        channel: str = "",
        ttl_sec: float = 60.0,
        metadata: dict[str, Any] | None = None,
        conflict_kinds: Iterable[str] = (),
        now: float | None = None,
    ) -> LeaseRecord | None:
        if not resource_key or not lease_kind:
            raise ValueError("resource_key and lease_kind must be non-empty strings")
        acct = account if account is not None else resource_key
        hid = holder_id or uuid.uuid4().hex
        pid = os.getpid() if holder_pid is None else int(holder_pid)
        ttl = max(0.05, float(ttl_sec))
        ts = time.time() if now is None else float(now)
        expires = ts + ttl
        meta_dict = dict(metadata) if metadata else {}
        meta_json = json.dumps(meta_dict, ensure_ascii=False, sort_keys=True, default=str)
        conflicts = tuple(dict.fromkeys(conflict_kinds))

        def _op() -> LeaseRecord | None:
            self._reclaim_stale_unlocked(ts, account=acct)
            self._reclaim_stale_unlocked(ts, resource_key=resource_key, lease_kind=lease_kind)

            existing = self._db.execute(
                "SELECT * FROM runtime_leases WHERE resource_key = ? AND lease_kind = ?",
                (resource_key, lease_kind),
            ).fetchone()
            if existing is not None:
                if existing["holder_id"] != hid:
                    return None
                self._db.execute(
                    "UPDATE runtime_leases SET heartbeat_at = ?, expires_at = ?, metadata = ?"
                    " WHERE resource_key = ? AND lease_kind = ? AND holder_id = ?",
                    (ts, expires, meta_json, resource_key, lease_kind, hid),
                )
                refreshed = self._db.execute(
                    "SELECT * FROM runtime_leases WHERE resource_key = ? AND lease_kind = ?",
                    (resource_key, lease_kind),
                ).fetchone()
                return LeaseRecord.from_row(refreshed) if refreshed is not None else None

            if conflicts:
                marks = ",".join("?" for _ in conflicts)
                blocker = self._db.execute(
                    f"SELECT 1 FROM runtime_leases WHERE account = ? AND lease_kind IN ({marks})"
                    " AND holder_id != ? LIMIT 1",
                    (acct, *conflicts, hid),
                ).fetchone()
                if blocker is not None:
                    return None

            self._db.execute(
                "INSERT INTO runtime_leases (resource_key, lease_kind, account, holder_id,"
                " holder_pid, holder_host, channel, acquired_at, heartbeat_at, expires_at, metadata)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    resource_key,
                    lease_kind,
                    acct,
                    hid,
                    pid,
                    self.hostname,
                    channel,
                    ts,
                    ts,
                    expires,
                    meta_json,
                ),
            )
            return LeaseRecord(
                resource_key=resource_key,
                lease_kind=lease_kind,
                account=acct,
                holder_id=hid,
                holder_pid=pid,
                holder_host=self.hostname,
                channel=channel,
                acquired_at=ts,
                heartbeat_at=ts,
                expires_at=expires,
                metadata=meta_dict,
            )

        with self._lock:
            return self._run_immediate_unlocked(_op)

    def heartbeat(
        self,
        resource_key: str,
        lease_kind: str,
        holder_id: str,
        *,
        ttl_sec: float = 60.0,
        metadata: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> bool:
        ttl = max(0.05, float(ttl_sec))
        ts = time.time() if now is None else float(now)
        expires = ts + ttl

        def _op() -> bool:
            if metadata is not None:
                meta_json = json.dumps(metadata, ensure_ascii=False, sort_keys=True, default=str)
                cur = self._db.execute(
                    "UPDATE runtime_leases SET heartbeat_at = ?, expires_at = ?, metadata = ?"
                    " WHERE resource_key = ? AND lease_kind = ? AND holder_id = ?",
                    (ts, expires, meta_json, resource_key, lease_kind, holder_id),
                )
            else:
                cur = self._db.execute(
                    "UPDATE runtime_leases SET heartbeat_at = ?, expires_at = ?"
                    " WHERE resource_key = ? AND lease_kind = ? AND holder_id = ?",
                    (ts, expires, resource_key, lease_kind, holder_id),
                )
            return cur.rowcount == 1

        with self._lock:
            return bool(self._run_immediate_unlocked(_op))

    def release(self, resource_key: str, lease_kind: str, holder_id: str) -> bool:
        def _op() -> bool:
            cur = self._db.execute(
                "DELETE FROM runtime_leases WHERE resource_key = ? AND lease_kind = ? AND holder_id = ?",
                (resource_key, lease_kind, holder_id),
            )
            return cur.rowcount == 1

        with self._lock:
            return bool(self._run_immediate_unlocked(_op))

    def get_lease(
        self,
        resource_key: str,
        lease_kind: str,
        *,
        reclaim: bool = True,
        now: float | None = None,
    ) -> LeaseRecord | None:
        ts = time.time() if now is None else float(now)

        def _op() -> LeaseRecord | None:
            if reclaim:
                self._reclaim_stale_unlocked(ts, resource_key=resource_key, lease_kind=lease_kind)
            row = self._db.execute(
                "SELECT * FROM runtime_leases WHERE resource_key = ? AND lease_kind = ?",
                (resource_key, lease_kind),
            ).fetchone()
            return LeaseRecord.from_row(row) if row is not None else None

        with self._lock:
            if reclaim:
                return self._run_immediate_unlocked(_op)
            row = self._db.execute(
                "SELECT * FROM runtime_leases WHERE resource_key = ? AND lease_kind = ?",
                (resource_key, lease_kind),
            ).fetchone()
            return LeaseRecord.from_row(row) if row is not None else None

    def list_active(
        self,
        account: str | None = None,
        *,
        lease_kinds: Iterable[str] | None = None,
        reclaim: bool = True,
        now: float | None = None,
    ) -> list[LeaseRecord]:
        ts = time.time() if now is None else float(now)
        kinds = tuple(dict.fromkeys(lease_kinds)) if lease_kinds is not None else None

        def _query() -> list[LeaseRecord]:
            where: list[str] = []
            args: list[Any] = []
            if account is not None:
                where.append("account = ?")
                args.append(account)
            if kinds is not None:
                if not kinds:
                    return []
                marks = ",".join("?" for _ in kinds)
                where.append(f"lease_kind IN ({marks})")
                args.extend(kinds)
            sql = "SELECT * FROM runtime_leases"
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY acquired_at ASC"
            rows = self._db.execute(sql, args).fetchall()
            return [LeaseRecord.from_row(row) for row in rows]

        def _op() -> list[LeaseRecord]:
            if reclaim:
                self._reclaim_stale_unlocked(ts, account=account)
            return _query()

        with self._lock:
            if reclaim:
                return self._run_immediate_unlocked(_op)
            return _query()

    def count_open_turns(self, account: str) -> int:
        """Read active open turns directly from turn_db_path (read-only) if configured."""
        if not self.turn_db_path or self.turn_db_path == ":memory:":
            return 0
        p = Path(self.turn_db_path)
        if not p.is_file():
            return 0
        marks = ",".join("?" for _ in ACTIVE_TURN_STATUSES)
        conn = sqlite3.connect(
            p.as_uri() + "?mode=ro",
            uri=True,
            timeout=self.busy_timeout_ms / 1000.0,
        )
        try:
            row = conn.execute(
                f"SELECT COUNT(*) FROM turns WHERE account = ? AND status IN ({marks})",
                (account, *ACTIVE_TURN_STATUSES),
            ).fetchone()
            return int(row[0]) if row else 0
        except sqlite3.OperationalError as exc:
            # Only an uninitialized DB without the turns table is safely 0.
            # Any other OperationalError (e.g. database is locked / busy) MUST fail closed.
            if "no such table" in str(exc).lower():
                return 0
            return 1
        finally:
            conn.close()

    def sleep_blockers(
        self,
        account: str,
        *,
        open_turns_checker: Callable[[str], int] | None = None,
        now: float | None = None,
    ) -> list[str]:
        """Return human-readable reasons why sleeping ``account`` is currently unsafe."""
        blockers: list[str] = []
        active = self.list_active(
            account=account,
            lease_kinds=SLEEP_BLOCKING_KINDS | {LEASE_SLEEP},
            reclaim=True,
            now=now,
        )
        for lease in active:
            who = lease.channel or lease.holder_id[:8]
            blockers.append(f"active_lease:{lease.lease_kind}:{who}")
        checker = open_turns_checker if open_turns_checker is not None else self.count_open_turns
        try:
            open_count = int(checker(account))
        except Exception as exc:
            blockers.append(f"open_turns_check_error:{type(exc).__name__}")
        else:
            if open_count > 0:
                blockers.append(f"open_turns:{open_count}")
        return blockers

    def try_acquire_sleep_gate(
        self,
        account: str,
        *,
        holder_id: str | None = None,
        channel: str = "",
        ttl_sec: float = DEFAULT_SLEEP_LEASE_TTL_SEC,
        open_turns_checker: Callable[[str], int] | None = None,
        metadata: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> tuple[LeaseRecord | None, str | None]:
        """Atomically acquire the sleep gate for ``account``.

        Refuses sleep if ANY active blocking lease (wake, turn_submit, session,
        approval_pending, browser_session, or another sleep) exists OR if any
        active open turn exists in the ledger. Fails closed on ledger read errors.
        """
        hid = holder_id or uuid.uuid4().hex
        ttl = max(0.05, float(ttl_sec))
        ts = time.time() if now is None else float(now)
        expires = ts + ttl
        meta_dict = dict(metadata) if metadata else {}
        meta_json = json.dumps(meta_dict, ensure_ascii=False, sort_keys=True, default=str)
        blocking_kinds = tuple(SLEEP_BLOCKING_KINDS | {LEASE_SLEEP})
        marks = ",".join("?" for _ in blocking_kinds)

        def _claim_sleep_lease() -> tuple[LeaseRecord | None, str | None]:
            self._reclaim_stale_unlocked(ts, account=account)
            blocker = self._db.execute(
                f"SELECT lease_kind, channel, holder_id FROM runtime_leases"
                f" WHERE account = ? AND lease_kind IN ({marks}) LIMIT 1",
                (account, *blocking_kinds),
            ).fetchone()
            if blocker is not None:
                who = blocker["channel"] or str(blocker["holder_id"])[:8]
                return None, f"active_lease:{blocker['lease_kind']}:{who}"
            self._db.execute(
                "INSERT INTO runtime_leases (resource_key, lease_kind, account, holder_id,"
                " holder_pid, holder_host, channel, acquired_at, heartbeat_at, expires_at, metadata)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    account,
                    LEASE_SLEEP,
                    account,
                    hid,
                    os.getpid(),
                    self.hostname,
                    channel,
                    ts,
                    ts,
                    expires,
                    meta_json,
                ),
            )
            return (
                LeaseRecord(
                    resource_key=account,
                    lease_kind=LEASE_SLEEP,
                    account=account,
                    holder_id=hid,
                    holder_pid=os.getpid(),
                    holder_host=self.hostname,
                    channel=channel,
                    acquired_at=ts,
                    heartbeat_at=ts,
                    expires_at=expires,
                    metadata=meta_dict,
                ),
                None,
            )

        with self._lock:
            lease, reason = self._run_immediate_unlocked(_claim_sleep_lease)
        if lease is None:
            return None, reason

        # While holding the exclusive sleep lease (which blocks any new wake or
        # turn_submit), verify there are no active open turns in the ledger.
        checker = open_turns_checker if open_turns_checker is not None else self.count_open_turns
        try:
            open_count = int(checker(account))
        except Exception as exc:
            self.release(account, LEASE_SLEEP, lease.holder_id)
            return None, f"open_turns_check_error:{type(exc).__name__}"
        if open_count > 0:
            self.release(account, LEASE_SLEEP, lease.holder_id)
            return None, f"open_turns:{open_count}"
        return lease, None

    # -- async helpers ------------------------------------------------------
    async def acquire_wait(
        self,
        resource_key: str,
        lease_kind: str,
        *,
        account: str | None = None,
        holder_id: str | None = None,
        channel: str = "",
        ttl_sec: float = 60.0,
        wait_timeout_sec: float = 30.0,
        poll_interval_sec: float = 0.05,
        conflict_kinds: Iterable[str] = (),
        metadata: dict[str, Any] | None = None,
    ) -> LeaseRecord:
        hid = holder_id or uuid.uuid4().hex
        deadline = time.monotonic() + max(0.0, float(wait_timeout_sec))
        while True:
            lease = self.try_acquire(
                resource_key,
                lease_kind,
                account=account,
                holder_id=hid,
                channel=channel,
                ttl_sec=ttl_sec,
                conflict_kinds=conflict_kinds,
                metadata=metadata,
            )
            if lease is not None:
                return lease
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LeaseTimeoutError(
                    f"Timed out waiting for {lease_kind} lease on {resource_key}"
                )
            await asyncio.sleep(min(poll_interval_sec, remaining))

    async def _heartbeat_loop(
        self,
        resource_key: str,
        lease_kind: str,
        holder_id: str,
        ttl_sec: float,
        stop: asyncio.Event,
    ) -> None:
        interval = max(0.2, min(15.0, float(ttl_sec) / 3.0))
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                pass
            try:
                still_held = self.heartbeat(
                    resource_key, lease_kind, holder_id, ttl_sec=ttl_sec
                )
                if not still_held:
                    log.warning(
                        "Lost %s lease on %s (holder=%s)",
                        lease_kind,
                        resource_key,
                        holder_id[:8],
                    )
                    return
            except Exception as exc:
                log.warning(
                    "Lease heartbeat failed for %s/%s: %s",
                    resource_key,
                    lease_kind,
                    exc,
                )

    @asynccontextmanager
    async def hold_lease(
        self,
        resource_key: str,
        lease_kind: str,
        *,
        account: str | None = None,
        holder_id: str | None = None,
        channel: str = "",
        ttl_sec: float = 60.0,
        wait_timeout_sec: float = 30.0,
        poll_interval_sec: float = 0.05,
        conflict_kinds: Iterable[str] = (),
        metadata: dict[str, Any] | None = None,
    ) -> AsyncIterator[LeaseRecord]:
        lease = await self.acquire_wait(
            resource_key,
            lease_kind,
            account=account,
            holder_id=holder_id,
            channel=channel,
            ttl_sec=ttl_sec,
            wait_timeout_sec=wait_timeout_sec,
            poll_interval_sec=poll_interval_sec,
            conflict_kinds=conflict_kinds,
            metadata=metadata,
        )
        stop = asyncio.Event()
        hb_task = asyncio.create_task(
            self._heartbeat_loop(resource_key, lease_kind, lease.holder_id, ttl_sec, stop)
        )
        try:
            yield lease
        finally:
            stop.set()
            hb_task.cancel()
            await asyncio.gather(hb_task, return_exceptions=True)
            try:
                self.release(resource_key, lease_kind, lease.holder_id)
            except Exception:
                log.warning(
                    "Failed to release %s lease on %s", lease_kind, resource_key, exc_info=True
                )

    @asynccontextmanager
    async def sleep_gate(
        self,
        account: str,
        *,
        channel: str = "",
        ttl_sec: float = DEFAULT_SLEEP_LEASE_TTL_SEC,
        open_turns_checker: Callable[[str], int] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AsyncIterator[tuple[LeaseRecord | None, str | None]]:
        lease, reason = self.try_acquire_sleep_gate(
            account,
            channel=channel,
            ttl_sec=ttl_sec,
            open_turns_checker=open_turns_checker,
            metadata=metadata,
        )
        if lease is None:
            yield None, reason
            return
        stop = asyncio.Event()
        hb_task = asyncio.create_task(
            self._heartbeat_loop(account, LEASE_SLEEP, lease.holder_id, ttl_sec, stop)
        )
        try:
            yield lease, None
        finally:
            stop.set()
            hb_task.cancel()
            await asyncio.gather(hb_task, return_exceptions=True)
            try:
                self.release(account, LEASE_SLEEP, lease.holder_id)
            except Exception:
                log.warning("Failed to release sleep lease on %s", account, exc_info=True)
