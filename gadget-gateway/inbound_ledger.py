"""Persistent inbox operations shared by Telegram and WeChat."""
import json
import time
from typing import Any

from channel_models import InboundEventStatus

INBOUND_STATUSES = frozenset(status.value for status in InboundEventStatus)


class InboundLedger:
    def record_inbound_event(
        self, *, channel: str, account: str, external_event_id: str,
        external_message_id: str | None = None, cursor: str | None = None,
        payload: Any = None, status: str | InboundEventStatus = InboundEventStatus.PENDING,
    ) -> bool:
        """Persist an inbound event before any side effect; duplicates are ignored.

        ``payload`` is serialized only to SQLite and is deliberately never
        included in logs or exception messages by this ledger.
        """
        for name, value in (
            ("channel", channel), ("account", account),
            ("external_event_id", external_event_id),
        ):
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")
        status_value = status.value if isinstance(status, InboundEventStatus) else str(status)
        if status_value not in INBOUND_STATUSES:
            raise ValueError(f"invalid inbound status: {status_value}")
        payload_json = json.dumps(
            {} if payload is None else payload, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), default=str,
        )
        now = time.time()
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO inbound_events (channel, account, external_event_id,"
                " external_message_id, cursor, payload_json, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (channel, account, external_event_id, external_message_id,
                 None if cursor is None else str(cursor), payload_json, status_value, now, now),
            )
            return cur.rowcount == 1

    def get_inbound_event(
        self, channel: str, account: str, external_event_id: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM inbound_events WHERE channel=? AND account=?"
                " AND external_event_id=?",
                (channel, account, external_event_id),
            ).fetchone()
        return dict(row) if row else None

    def mark_inbound_processing(
        self, channel: str, account: str, external_event_id: str,
    ) -> bool:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE inbound_events SET status='processing', updated_at=?"
                " WHERE channel=? AND account=? AND external_event_id=? AND status='pending'",
                (time.time(), channel, account, external_event_id),
            )
            return cur.rowcount == 1

    def reset_inbound_processing(
        self, *, channel: str, account: str,
    ) -> int:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE inbound_events SET status='pending', updated_at=?"
                " WHERE channel=? AND account=? AND status='processing'",
                (time.time(), channel, account),
            )
            return cur.rowcount

    def release_inbound_event(
        self, channel: str, account: str, external_event_id: str,
    ) -> bool:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE inbound_events SET status='pending', updated_at=?"
                " WHERE channel=? AND account=? AND external_event_id=? AND status='processing'",
                (time.time(), channel, account, external_event_id),
            )
            return cur.rowcount == 1

    def mark_inbound_processed(
        self, channel: str, account: str, external_event_id: str,
    ) -> bool:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE inbound_events SET status='processed', updated_at=?"
                " WHERE channel=? AND account=? AND external_event_id=?",
                (time.time(), channel, account, external_event_id),
            )
            return cur.rowcount == 1

    def mark_inbound_failed(
        self, channel: str, account: str, external_event_id: str,
    ) -> bool:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE inbound_events SET status='failed', updated_at=?"
                " WHERE channel=? AND account=? AND external_event_id=?",
                (time.time(), channel, account, external_event_id),
            )
            return cur.rowcount == 1

    def database_health(
        self, *, channel: str, account: str,
    ) -> dict[str, Any]:
        with self._lock:
            integrity = [row[0] for row in self._db.execute("PRAGMA integrity_check")]
            inbound = {
                row[0]: row[1]
                for row in self._db.execute(
                    "SELECT status, COUNT(*) FROM inbound_events"
                    " WHERE channel=? AND account=? GROUP BY status",
                    (channel, account),
                )
            }
            outbound = {
                row[0]: row[1]
                for row in self._db.execute(
                    "SELECT status, COUNT(*) FROM outbound_deliveries"
                    " WHERE channel=? AND account=? GROUP BY status",
                    (channel, account),
                )
            }
        return {
            "integrity": integrity,
            "inbound": inbound,
            "outbound": outbound,
        }

    def pending_inbound_events(
        self, limit: int = 100, *, channel: str | None = None,
        account: str | None = None,
    ) -> list[dict[str, Any]]:
        if limit < 1:
            return []
        where = ["status='pending'"]
        args: list[Any] = []
        if channel is not None:
            where.append("channel=?")
            args.append(channel)
        if account is not None:
            where.append("account=?")
            args.append(account)
        args.append(limit)
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM inbound_events WHERE " + " AND ".join(where)
                + " ORDER BY created_at, rowid LIMIT ?", args,
            ).fetchall()
        return [dict(row) for row in rows]
