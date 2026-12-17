"""Offline tests for channel-neutral models and the compatible SQLite ledger."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

import muse_delivery as ledger
from channel_models import (
    ChannelCapabilities,
    ChannelIdentity,
    DeliveryStatus,
    IncomingMessage,
    OutgoingMessage,
    external_id_to_legacy_int,
    legacy_int_id,
)
from channel_store import backup_database


LEGACY_SCHEMA = """
CREATE TABLE turns (
    turn_id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    session_id TEXT,
    session_key TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    thread_id INTEGER,
    user_tg_msg_id INTEGER,
    muse_user_msg_ids TEXT NOT NULL DEFAULT '',
    submit_state TEXT NOT NULL DEFAULT 'pending',
    status TEXT NOT NULL DEFAULT 'submitting',
    task_id TEXT,
    task_result TEXT,
    activity_text TEXT,
    reply_text TEXT NOT NULL DEFAULT '',
    delivered_msgs TEXT NOT NULL DEFAULT '',
    delivered_tg_ids TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_event_at REAL
);
CREATE TABLE turn_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id TEXT NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE delivered_messages (
    account TEXT NOT NULL,
    muse_msg_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (account, muse_msg_id)
);
CREATE TABLE subscription_gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    session_id TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE turn_replies (
    account TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    muse_msg_id TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (account, muse_msg_id)
);
CREATE TABLE processed_updates (
    account TEXT NOT NULL,
    upd_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (account, upd_id)
);
CREATE TABLE callbacks (
    account TEXT NOT NULL,
    callback_query_id TEXT NOT NULL,
    approval_id TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL,
    PRIMARY KEY (account, callback_query_id)
);
"""


class ChannelStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="channel-store-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "turns.sqlite3"

    def open_store(self) -> ledger.TaskStore:
        store = ledger.TaskStore(self.path)
        self.addCleanup(store.close)
        return store

    def make_legacy_db(self, *, extra_sql: str = "") -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(LEGACY_SCHEMA + extra_sql)
            db.execute(
                "INSERT INTO turns (turn_id, account, session_id, session_key, chat_id,"
                " thread_id, user_tg_msg_id, created_at, updated_at)"
                " VALUES ('old-turn','bot',NULL,'7',7,NULL,11,1,1)"
            )

    def scalar(self, sql: str, args: tuple = ()):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql, args).fetchone()[0]

    def test_models_are_channel_neutral_and_ids_are_strings(self) -> None:
        identity = ChannelIdentity("wechat", "account-a", "user-1", "chat-1")
        incoming = IncomingMessage(
            channel="wechat", account="account-a", external_event_id="event-1",
            external_message_id="message-1", sender=identity, text="hello",
        )
        outgoing = OutgoingMessage(
            channel="wechat", account="account-a", destination="chat-1",
            idempotency_key="turn-1:0", text="world",
        )
        self.assertEqual(incoming.sender.external_user_id, "user-1")
        self.assertEqual(outgoing.destination, "chat-1")
        self.assertFalse(ChannelCapabilities().supports_buttons)
        self.assertEqual(legacy_int_id("telegram", "42"), 42)
        self.assertIsNone(legacy_int_id("wechat", None))
        projected = external_id_to_legacy_int("任意渠道 ID")
        self.assertEqual(projected, external_id_to_legacy_int("任意渠道 ID"))
        self.assertGreater(projected, 0)
        self.assertLessEqual(projected, (1 << 63) - 1)
        self.assertNotEqual(
            legacy_int_id("telegram", "same"), legacy_int_id("wechat", "same")
        )

    def test_legacy_schema_upgrades_and_old_telegram_paths_keep_working(self) -> None:
        self.make_legacy_db()
        store = self.open_store()

        old = store.get("old-turn")
        self.assertEqual(old["channel"], "telegram")
        self.assertIsNone(old["external_chat_id"])
        self.assertIsNone(old["external_message_id"])
        self.assertEqual(store.turn_by_user_msg("bot", 7, 11)["turn_id"], "old-turn")
        self.assertFalse(store.was_processed("bot", 5))
        store.note_processed("bot", 5)
        self.assertTrue(store.was_processed("bot", 5))

        new_turn = store.create_turn(
            account="bot", session_id=None, session_key="7", chat_id=7,
            thread_id=None, user_tg_msg_id=12,
        )
        self.assertEqual(store.get(new_turn)["channel"], "telegram")
        self.assertEqual(self.scalar("PRAGMA user_version"), ledger.SCHEMA_VERSION)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM schema_migrations"), 1)
        with closing(sqlite3.connect(self.path)) as db:
            checksum = db.execute(
                "SELECT checksum FROM schema_migrations WHERE version=?",
                (ledger.SCHEMA_VERSION,),
            ).fetchone()[0]
        self.assertEqual(checksum, ledger.SCHEMA_CHECKSUM)

    def test_repeated_migration_is_idempotent(self) -> None:
        self.make_legacy_db()
        first = self.open_store()
        first.close()
        second = self.open_store()
        self.assertEqual(second.get("old-turn")["channel"], "telegram")
        self.assertEqual(self.scalar("PRAGMA user_version"), ledger.SCHEMA_VERSION)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM schema_migrations"), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM turns"), 1)

    def test_schema_checksum_mismatch_fails_closed(self) -> None:
        store = self.open_store()
        store.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE schema_migrations SET checksum='tampered' WHERE version=?",
                (ledger.SCHEMA_VERSION,),
            )
        with self.assertRaises(RuntimeError):
            ledger.TaskStore(self.path)

    def test_failed_migration_rolls_back_all_ddl_and_version_stamp(self) -> None:
        self.make_legacy_db(extra_sql="CREATE TABLE inbound_events (wrong TEXT);")
        with self.assertRaises(sqlite3.OperationalError):
            ledger.TaskStore(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(turns)")}
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
        self.assertNotIn("channel", columns)
        self.assertNotIn("outbound_deliveries", tables)
        self.assertNotIn("schema_migrations", tables)
        self.assertEqual(self.scalar("PRAGMA user_version"), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM turns"), 1)

    def test_external_turn_and_inbound_event_dedup_are_scoped_and_durable(self) -> None:
        store = self.open_store()
        kwargs = dict(
            channel="wechat", account="account-a", session_id="muse-side",
            session_key="wechat:account-a:chat-1", external_chat_id="chat-1",
            external_message_id="message-1",
        )
        first = store.create_channel_turn(**kwargs)
        self.assertEqual(store.create_channel_turn(**kwargs), first)
        self.assertEqual(store.turn_by_external_message(
            "wechat", "account-a", "chat-1", "message-1"
        )["turn_id"], first)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM turns"), 1)

        payload = {"text": "private", "token": "do-not-log"}
        self.assertTrue(store.record_inbound_event(
            channel="wechat", account="account-a", external_event_id="event-1",
            external_message_id="message-1", cursor="cursor-1", payload=payload,
        ))
        self.assertFalse(store.record_inbound_event(
            channel="wechat", account="account-a", external_event_id="event-1",
            external_message_id="message-1", cursor="cursor-1", payload=payload,
        ))
        event = store.get_inbound_event("wechat", "account-a", "event-1")
        self.assertEqual(json.loads(event["payload_json"]), payload)
        self.assertEqual(event["cursor"], "cursor-1")
        self.assertEqual(store.pending_inbound_events()[0]["external_event_id"], "event-1")
        self.assertTrue(store.mark_inbound_processed("wechat", "account-a", "event-1"))
        self.assertEqual(store.pending_inbound_events(), [])
        self.assertEqual(
            store.get_inbound_event("wechat", "account-a", "event-1")["status"],
            "processed",
        )

    def test_same_message_id_on_two_channels_does_not_conflict(self) -> None:
        store = self.open_store()
        telegram = store.create_channel_turn(
            channel="telegram", account="shared", session_id=None, session_key="7",
            external_chat_id="7", external_message_id="99",
        )
        wechat = store.create_channel_turn(
            channel="wechat", account="shared", session_id="side", session_key="wechat:7",
            external_chat_id="7", external_message_id="99",
        )
        self.assertNotEqual(telegram, wechat)
        self.assertEqual(store.get(telegram)["chat_id"], 7)
        self.assertEqual(store.get(telegram)["user_tg_msg_id"], 99)
        self.assertEqual(store.turn_by_external_message(
            "telegram", "shared", "7", "99"
        )["turn_id"], telegram)
        self.assertEqual(store.turn_by_external_message(
            "wechat", "shared", "7", "99"
        )["turn_id"], wechat)
        for channel in ("telegram", "wechat"):
            self.assertTrue(store.record_inbound_event(
                channel=channel, account="shared", external_event_id="event-same",
                external_message_id="99",
            ))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM inbound_events"), 2)

    def test_legacy_projection_collision_fails_closed(self) -> None:
        store = self.open_store()
        with patch.object(ledger, "legacy_int_id", return_value=123):
            first = store.create_channel_turn(
                channel="wechat", account="account-a", session_id="side",
                session_key="wechat:chat-1", external_chat_id="chat-1",
                external_message_id="message-1",
            )
            with self.assertRaises(ledger.LegacyIdCollision):
                store.create_channel_turn(
                    channel="wechat", account="account-a", session_id="side",
                    session_key="wechat:chat-1", external_chat_id="chat-1",
                    external_message_id="message-2",
                )
        self.assertEqual(store.get(first)["external_message_id"], "message-1")
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM turns"), 1)

    def test_cross_channel_projection_collision_fails_closed(self) -> None:
        store = self.open_store()
        with patch.object(ledger, "legacy_int_id", return_value=123):
            store.create_channel_turn(
                channel="wechat", account="account-a", session_id="side",
                session_key="wechat:chat-1", external_chat_id="chat-1",
                external_message_id="message-1",
            )
            self.assertIsNone(store.turn_by_user_msg("account-a", 123, 123))
            with self.assertRaises(ledger.LegacyIdCollision):
                store.create_turn(
                    account="account-a", session_id=None, session_key="123",
                    chat_id=123, thread_id=None, user_tg_msg_id=123,
                )
            with self.assertRaises(ledger.LegacyIdCollision):
                store.create_channel_turn(
                    channel="telegram", account="account-a", session_id=None,
                    session_key="123", external_chat_id="123",
                    external_message_id="123",
                )

    def test_channel_reply_and_delivery_ids_are_isolated(self) -> None:
        store = self.open_store()
        telegram = store.create_turn(
            account="bot", session_id=None, session_key="7", chat_id=7,
            thread_id=None, user_tg_msg_id=11,
        )
        wechat = store.create_channel_turn(
            channel="wechat", account="bot", session_id="side", session_key="wechat:7",
            external_chat_id="7", external_message_id="11",
        )
        from muse_delivery import Reply

        store.save_reply("bot", telegram, Reply("same-id", "telegram text", "", True, True))
        store.save_reply(
            "bot", wechat, Reply("same-id", "wechat text", "", True, True), channel="wechat"
        )
        self.assertTrue(store.note_delivered("bot", "same-id", telegram))
        self.assertFalse(store.was_delivered("bot", "same-id", channel="wechat"))
        self.assertEqual(store.load_replies(telegram)[0]["text"], "telegram text")
        self.assertEqual(store.load_replies(wechat, channel="wechat")[0]["text"], "wechat text")
        store.update(wechat, status="finished")
        self.assertEqual(store.undelivered_channel_replies("wechat")[0]["text"], "wechat text")

    def test_open_turn_and_reply_queries_are_channel_scoped(self) -> None:
        store = self.open_store()
        telegram = store.create_turn(
            account="bot", session_id=None, session_key="7", chat_id=7,
            thread_id=None, user_tg_msg_id=11,
        )
        wechat = store.create_channel_turn(
            channel="wechat", account="bot", session_id="side", session_key="wechat:7",
            external_chat_id="7", external_message_id="11",
        )
        from muse_delivery import Reply

        store.save_reply("bot", telegram, Reply("same-id", "private Telegram text", "", True, True))
        store.save_reply(
            "bot", wechat, Reply("same-id", "private WeChat text", "", True, True),
            channel="wechat",
        )
        self.assertEqual(
            [row["turn_id"] for row in store.open_turns(channel="telegram")], [telegram]
        )
        self.assertEqual(
            [row["turn_id"] for row in store.open_turns(channel="wechat")], [wechat]
        )
        self.assertTrue(store.has_replies(telegram, channel="telegram"))
        self.assertFalse(store.has_replies(wechat, channel="telegram"))
        self.assertTrue(store.has_replies(wechat, channel="wechat"))
        self.assertFalse(store.has_replies(telegram, channel="wechat"))

        store.update(
            telegram, status="finished", submit_state="acked", reply_text="Telegram fallback"
        )
        store.update(
            wechat, status="finished", submit_state="acked", reply_text="private WeChat text"
        )
        telegram_fallback = store.undelivered_finished()
        self.assertEqual([row["turn_id"] for row in telegram_fallback], [telegram])
        store.note_delivered("bot", "same-id", telegram)
        self.assertEqual(store.undelivered_finished(), [])

    def test_v2_database_migrates_to_v3_without_losing_outbox_rows(self) -> None:
        from muse_delivery import Reply

        store = self.open_store()
        wechat = store.create_channel_turn(
            channel="wechat", account="bot", session_id="side", session_key="wechat:user",
            external_chat_id="user", external_message_id="incoming",
        )
        store.save_reply(
            "bot", wechat, Reply("old-message", "old reply", "", False, False),
            channel="wechat",
        )
        store.note_delivered("bot", "already-sent", wechat, channel="wechat")
        store.update(wechat, status="finished", submit_state="acked")
        store.record_outbound_delivery(
            channel="wechat", account="bot", destination="user", turn_id="old-turn",
            muse_msg_id="old-message", idempotency_key="old-key", payload_text="old payload",
        )
        store.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO turn_replies SELECT account, turn_id, muse_msg_id, text, done,"
                " sent_chars, sent_prefix, updated_at FROM channel_turn_replies"
            )
            db.execute(
                "INSERT INTO delivered_messages SELECT account, muse_msg_id, turn_id, ts"
                " FROM channel_delivered_messages"
            )
            db.execute("ALTER TABLE outbound_deliveries DROP COLUMN payload_kind")
            db.execute("ALTER TABLE outbound_deliveries DROP COLUMN media_path")
            db.execute("ALTER TABLE outbound_deliveries DROP COLUMN media_name")
            db.execute("DROP TABLE channel_turn_replies")
            db.execute("DROP TABLE channel_delivered_messages")
            db.execute("DELETE FROM schema_migrations")
            db.execute("PRAGMA user_version=2")

        migrated = self.open_store()
        row = migrated.get_outbound_delivery("wechat", "bot", "user", "old-key")
        self.assertEqual(row["payload_text"], "old payload")
        self.assertEqual(row["payload_kind"], "text")
        self.assertIsNone(row["media_path"])
        self.assertEqual(self.scalar("PRAGMA user_version"), ledger.SCHEMA_VERSION)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM schema_migrations"), 1)
        self.assertEqual(migrated.load_replies(wechat, channel="wechat")[0]["text"], "old reply")
        self.assertTrue(migrated.was_delivered("bot", "already-sent", channel="wechat"))
        self.assertEqual(
            migrated.undelivered_channel_replies("wechat")[0]["muse_msg_id"], "old-message"
        )

    def test_database_health_reports_integrity_and_scoped_queue_counts(self) -> None:
        store = self.open_store()
        store.record_inbound_event(
            channel="wechat", account="bot", external_event_id="pending",
        )
        store.record_inbound_event(
            channel="wechat", account="other", external_event_id="other",
        )
        store.record_outbound_delivery(
            channel="wechat", account="bot", destination="user",
            idempotency_key="pending", payload_text="pending",
        )
        store.record_outbound_delivery(
            channel="wechat", account="bot", destination="user",
            idempotency_key="sent", payload_text="sent", status=DeliveryStatus.DELIVERED,
        )

        self.assertEqual(store.database_health(channel="wechat", account="bot"), {
            "integrity": ["ok"],
            "inbound": {"pending": 1},
            "outbound": {"pending": 1, "delivered": 1},
        })

    def test_outbound_payload_and_receipt_persist(self) -> None:
        store = self.open_store()
        kwargs = dict(
            channel="wechat", account="bot", destination="user", turn_id="turn",
            idempotency_key="key", muse_msg_id="muse-1",
        )
        self.assertTrue(store.record_outbound_delivery(**kwargs, payload_text="hello"))
        self.assertTrue(store.update_outbound_delivery(
            "wechat", "bot", "user", "key", status=DeliveryStatus.DELIVERED,
            attempts=1, receipt_id="receipt-1",
        ))
        row = store.get_outbound_delivery("wechat", "bot", "user", "key")
        self.assertEqual(row["payload_text"], "hello")
        self.assertEqual(row["receipt_id"], "receipt-1")

    def test_inbound_processing_claim_and_restart_reset(self) -> None:
        store = self.open_store()
        store.record_inbound_event(
            channel="wechat", account="account-a", external_event_id="event-1",
        )
        self.assertTrue(store.mark_inbound_processing("wechat", "account-a", "event-1"))
        self.assertFalse(store.mark_inbound_processing("wechat", "account-a", "event-1"))
        self.assertEqual(store.pending_inbound_events(), [])
        self.assertTrue(store.release_inbound_event("wechat", "account-a", "event-1"))
        self.assertEqual(
            store.pending_inbound_events()[0]["external_event_id"], "event-1"
        )
        self.assertTrue(store.mark_inbound_processing("wechat", "account-a", "event-1"))
        self.assertEqual(store.reset_inbound_processing(
            channel="wechat", account="account-a"
        ), 1)
        self.assertEqual(
            store.pending_inbound_events()[0]["external_event_id"], "event-1"
        )

    def test_inbound_pending_and_failed_states(self) -> None:
        store = self.open_store()
        for event_id in ("a", "b", "c"):
            self.assertTrue(store.record_inbound_event(
                channel="wechat", account="account-a", external_event_id=event_id,
            ))
        self.assertTrue(store.mark_inbound_processed("wechat", "account-a", "a"))
        self.assertTrue(store.mark_inbound_failed("wechat", "account-a", "b"))
        self.assertEqual(
            [row["external_event_id"] for row in store.pending_inbound_events()], ["c"]
        )
        self.assertEqual(
            store.get_inbound_event("wechat", "account-a", "b")["status"], "failed"
        )

    def test_outbound_idempotency_includes_chunk_and_never_resets_state(self) -> None:
        store = self.open_store()
        kwargs = dict(
            channel="wechat", account="account-a", destination="chat-1",
            muse_msg_id="muse-1", turn_id="turn-1", idempotency_key="turn-1:body",
        )
        self.assertTrue(store.record_outbound_delivery(**kwargs, chunk_index=0))
        self.assertFalse(store.record_outbound_delivery(
            **kwargs, chunk_index=0, status=DeliveryStatus.REJECTED
        ))
        self.assertTrue(store.update_outbound_delivery(
            "wechat", "account-a", "chat-1", "turn-1:body", 0,
            status=DeliveryStatus.DELIVERED, attempts=1,
        ))
        row = store.get_outbound_delivery(
            "wechat", "account-a", "chat-1", "turn-1:body", 0
        )
        self.assertEqual(row["status"], "delivered")
        self.assertEqual(row["attempts"], 1)
        self.assertTrue(store.record_outbound_delivery(**kwargs, chunk_index=1))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM outbound_deliveries"), 2)

    def test_outbound_status_matrix_and_pending_query(self) -> None:
        store = self.open_store()
        statuses = (
            DeliveryStatus.DELIVERED,
            DeliveryStatus.REJECTED,
            DeliveryStatus.UNCERTAIN,
            DeliveryStatus.PENDING_REFRESH,
            DeliveryStatus.DEAD_LETTER,
            DeliveryStatus.PENDING,
        )
        for index, status in enumerate(statuses):
            key = f"key-{index}"
            self.assertTrue(store.record_outbound_delivery(
                channel="wechat", account="account-a", destination="chat-1",
                muse_msg_id="muse-1", turn_id="turn-1", idempotency_key=key,
            ))
            self.assertTrue(store.update_outbound_delivery(
                "wechat", "account-a", "chat-1", key, status=status,
                attempts=index, last_error="" if status is DeliveryStatus.DELIVERED else status.value,
            ))
            self.assertEqual(
                store.get_outbound_delivery(
                    "wechat", "account-a", "chat-1", key
                )["status"], status.value,
            )
        pending = store.pending_outbound_deliveries()
        self.assertEqual([row["idempotency_key"] for row in pending], ["key-5"])
        refresh = store.pending_outbound_deliveries(
            statuses=("pending", "pending_refresh")
        )
        self.assertEqual(
            [row["idempotency_key"] for row in refresh], ["key-3", "key-5"]
        )
        with self.assertRaises(ValueError):
            store.update_outbound_delivery(
                "wechat", "account-a", "chat-1", "key-5", status="invented"
            )

    @unittest.skipUnless(os.name == "posix", "POSIX mode bits are not available on Windows")
    def test_database_and_backup_files_are_private(self) -> None:
        store = self.open_store()
        store.record_inbound_event(
            channel="wechat", account="account-a", external_event_id="event-1",
            payload={"secret": "metadata"},
        )
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        destination = Path(self.tmp.name) / "backup.sqlite3"
        backup_database(self.path, destination)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def test_sensitive_payload_is_not_logged(self) -> None:
        store = self.open_store()
        with self.assertNoLogs(ledger.log, level="DEBUG"):
            store.record_inbound_event(
                channel="wechat", account="account-a", external_event_id="event-1",
                payload={"authorization": "Bearer very-secret", "text": "private"},
            )

    def test_online_backup_recovers_committed_wal_data(self) -> None:
        store = self.open_store()
        store._db.execute("PRAGMA journal_mode=WAL")
        store._db.execute("PRAGMA wal_autocheckpoint=0")
        store.record_inbound_event(
            channel="wechat", account="account-a", external_event_id="event-wal",
            payload={"body": "committed in WAL"},
        )
        wal = Path(str(self.path) + "-wal")
        self.assertTrue(wal.exists())
        self.assertGreater(wal.stat().st_size, 0)

        destination = Path(self.tmp.name) / "backup.sqlite3"
        backup_database(self.path, destination)
        with closing(sqlite3.connect(destination)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT payload_json FROM inbound_events WHERE external_event_id='event-wal'"
            ).fetchone()
            self.assertEqual(json.loads(row["payload_json"])["body"], "committed in WAL")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], ledger.SCHEMA_VERSION)
        self.assertIsNotNone(store.get_inbound_event("wechat", "account-a", "event-wal"))
        with self.assertRaises(ValueError):
            backup_database(self.path, self.path)


if __name__ == "__main__":
    unittest.main()
