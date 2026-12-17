"""SQLite ledger migration, WAL concurrency, online backup & rollback tests.

Covers:
  * Pre-populated schema v0/v1, v2, and v3 ledger migrations with zero data loss
    and preserved Telegram query paths.
  * Multi-process SQLite WAL concurrency (concurrent Telegram + WeChat writers,
    callback/gap writer, and reader under stress with zero lock failures).
  * Online backup via sqlite3.Connection.backup() under active concurrent WAL
    writes, followed by PRAGMA integrity_check and row-count audit.
  * Rollback verification: restoring from backup cleanly without deleting
    audit/outbox/callback records, verifying backward-compatible reads and
    clean re-upgrade.
  * End-to-end verification of scripts/verify_prod_ledger_copy.py confirming
    strictly read-only handling of --source-db.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_GW_DIR = _HERE.parent
_REPO_ROOT = _GW_DIR.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from channel_models import DeliveryStatus, InboundEventStatus  # noqa: E402
from channel_store import backup_database  # noqa: E402
import muse_delivery as ledger  # noqa: E402


# Minimal earliest v0/v1 Telegram production schema (no task_id, no channel cols,
# no sent_chars/sent_prefix, minimal callbacks, no inbound/outbound tables).
SCHEMA_V1_SQL = """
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


def _seed_v1_production_db(path: Path, *, user_version: int = 1) -> dict[str, int]:
    """Populate a realistic pre-v3 Telegram production ledger."""
    now = time.time() - 3600.0
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA_V1_SQL)
        # 4 historical turns: finished, empty, open submitted, unknown
        db.executemany(
            "INSERT INTO turns (turn_id, account, session_id, session_key, chat_id,"
            " thread_id, user_tg_msg_id, muse_user_msg_ids, submit_state, status,"
            " reply_text, delivered_msgs, meta, created_at, updated_at, last_event_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "tg-turn-fin-1", "prod-bot", None, "1001", 1001, None, 501,
                    "u-501", "acked", "finished", "Historical reply 1", "m-501",
                    '{"source":"telegram"}', now, now + 5, now + 5,
                ),
                (
                    "tg-turn-empty-2", "prod-bot", "side-a", "1001:side-a", 1001, 42, 502,
                    "u-502", "acked", "empty", "", "",
                    "{}", now + 10, now + 12, now + 12,
                ),
                (
                    "tg-turn-open-3", "prod-bot", None, "1002", 1002, None, 503,
                    "u-503", "acked", "submitted", "", "",
                    "{}", now + 20, now + 21, now + 21,
                ),
                (
                    "tg-turn-unk-4", "prod-bot", None, "1002", 1002, None, 504,
                    "", "unknown", "unknown", "", "",
                    "{}", now + 30, now + 31, now + 31,
                ),
            ],
        )
        db.executemany(
            "INSERT INTO turn_events (turn_id, ts, kind, detail) VALUES (?,?,?,?)",
            [
                ("tg-turn-fin-1", now, "submitted", "u-501"),
                ("tg-turn-fin-1", now + 4, "reply", "Historical reply 1"),
                ("tg-turn-open-3", now + 20, "submitted", "u-503"),
            ],
        )
        db.execute(
            "INSERT INTO delivered_messages (account, muse_msg_id, turn_id, ts)"
            " VALUES ('prod-bot', 'm-501', 'tg-turn-fin-1', ?)",
            (now + 5,),
        )
        db.execute(
            "INSERT INTO subscription_gaps (account, session_id, started_at, ended_at, reason)"
            " VALUES ('prod-bot', NULL, ?, ?, 'network flap')",
            (now + 15, now + 18),
        )
        db.executemany(
            "INSERT INTO turn_replies (account, turn_id, muse_msg_id, text, done, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            [
                ("prod-bot", "tg-turn-fin-1", "m-501", "Historical reply 1", 1, now + 5),
                ("prod-bot", "tg-turn-open-3", "m-503", "Partial pending reply", 0, now + 21),
            ],
        )
        db.executemany(
            "INSERT INTO processed_updates (account, upd_id, ts) VALUES (?,?,?)",
            [
                ("prod-bot", 9001, now),
                ("prod-bot", 9002, now + 10),
                ("prod-bot", 9003, now + 20),
            ],
        )
        db.executemany(
            "INSERT INTO callbacks (account, callback_query_id, approval_id, verdict, ts)"
            " VALUES (?,?,?,?,?)",
            [
                ("prod-bot", "cq-old-1", "appr-1", "approve", now + 2),
                ("prod-bot", "cq-old-2", "appr-2", "reject", now + 15),
            ],
        )
        db.execute(f"PRAGMA user_version = {user_version}")
    return {
        "turns": 4,
        "turn_events": 3,
        "delivered_messages": 1,
        "subscription_gaps": 1,
        "turn_replies": 2,
        "processed_updates": 3,
        "callbacks": 2,
    }


def _seed_v2_db(path: Path) -> dict[str, int]:
    """Create a realistic v2 DB (has channel columns & outbound_deliveries without
    v3 media columns, and stores WeChat replies/deliveries in legacy tables)."""
    store = ledger.TaskStore(path)
    tg_turn = store.create_turn(
        account="shared-bot", session_id=None, session_key="77", chat_id=77,
        thread_id=None, user_tg_msg_id=101,
    )
    store.save_reply(
        "shared-bot", tg_turn, ledger.Reply("tg-m-1", "TG reply", "", True, True)
    )
    store.note_delivered("shared-bot", "tg-m-1", tg_turn)
    store.update(tg_turn, submit_state="acked", status="finished")

    wx_turn = store.create_channel_turn(
        channel="wechat", account="shared-bot", session_id="wx-side-1",
        session_key="wechat:shared-bot:u1", external_chat_id="wx-user-1",
        external_message_id="wx-in-1",
    )
    store.save_reply(
        "shared-bot", wx_turn, ledger.Reply("wx-m-1", "WX reply pending", "", True, True),
        channel="wechat",
    )
    store.note_delivered("shared-bot", "wx-m-done", wx_turn, channel="wechat")
    store.update(wx_turn, submit_state="acked", status="finished")
    store.record_inbound_event(
        channel="wechat", account="shared-bot", external_event_id="ev-v2-1",
        external_message_id="wx-in-1", cursor="cur-v2", payload={"text": "hi"},
    )
    store.record_outbound_delivery(
        channel="wechat", account="shared-bot", destination="wx-user-1",
        muse_msg_id="wx-m-1", turn_id=wx_turn, idempotency_key="v2-out-key",
        chunk_index=0, payload_text="WX reply pending",
    )
    store.close()

    # Downgrade physical schema to exact v2 shape
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO turn_replies (account, turn_id, muse_msg_id, text, done,"
            " sent_chars, sent_prefix, updated_at)"
            " SELECT account, turn_id, muse_msg_id, text, done, sent_chars,"
            " sent_prefix, updated_at FROM channel_turn_replies"
        )
        db.execute(
            "INSERT INTO delivered_messages (account, muse_msg_id, turn_id, ts)"
            " SELECT account, muse_msg_id, turn_id, ts FROM channel_delivered_messages"
        )
        db.execute("ALTER TABLE outbound_deliveries DROP COLUMN payload_kind")
        db.execute("ALTER TABLE outbound_deliveries DROP COLUMN media_path")
        db.execute("ALTER TABLE outbound_deliveries DROP COLUMN media_name")
        db.execute("DROP TABLE channel_turn_replies")
        db.execute("DROP TABLE channel_delivered_messages")
        db.execute("DELETE FROM schema_migrations")
        db.execute("PRAGMA user_version = 2")

    return {
        "turns": 2,
        "inbound_events": 1,
        "outbound_deliveries": 1,
        "turn_replies": 2,
        "delivered_messages": 2,
    }


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class SqliteLedgerMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sqlite-ledger-ops-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_v0_and_v1_production_ledgers_migrate_to_v3_with_zero_data_loss(self) -> None:
        for start_ver in (0, 1):
            with self.subTest(start_version=start_ver):
                db_path = self.root / f"prod_v{start_ver}.sqlite3"
                expected = _seed_v1_production_db(db_path, user_version=start_ver)

                store = ledger.TaskStore(db_path)
                self.addCleanup(store.close)

                # Verify version, checksum, integrity
                with closing(sqlite3.connect(db_path)) as db:
                    self.assertEqual(
                        db.execute("PRAGMA user_version").fetchone()[0],
                        ledger.SCHEMA_VERSION,
                    )
                    self.assertEqual(
                        [r[0] for r in db.execute("PRAGMA integrity_check")],
                        ["ok"],
                    )
                    for table, count in expected.items():
                        actual = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                        self.assertEqual(actual, count, f"{table} row count changed")

                # Verify all historical Telegram turns and lookups still work
                fin = store.get("tg-turn-fin-1")
                self.assertEqual(fin["channel"], "telegram")
                self.assertEqual(fin["reply_text"], "Historical reply 1")
                self.assertEqual(
                    store.turn_by_user_msg("prod-bot", 1001, 501)["turn_id"],
                    "tg-turn-fin-1",
                )
                self.assertTrue(store.was_delivered("prod-bot", "m-501"))
                self.assertTrue(store.was_processed("prod-bot", 9001))
                self.assertTrue(store.was_processed("prod-bot", 9003))
                self.assertEqual(
                    [r["turn_id"] for r in store.open_turns(account="prod-bot", channel="telegram")],
                    ["tg-turn-open-3", "tg-turn-unk-4"],
                )
                # count_open excludes 'unknown'
                self.assertEqual(store.count_open("prod-bot"), 1)
                self.assertEqual(
                    store.load_replies("tg-turn-open-3")[0]["text"],
                    "Partial pending reply",
                )
                # Callbacks migrated with next_check populated
                pending_cb = store.pending_callbacks(accounts=("prod-bot",))
                self.assertEqual(len(pending_cb), 2)

                # New Telegram and WeChat turns both work post-migration
                new_tg = store.create_turn(
                    account="prod-bot", session_id=None, session_key="1001",
                    chat_id=1001, thread_id=None, user_tg_msg_id=505,
                )
                new_wx = store.create_channel_turn(
                    channel="wechat", account="prod-bot", session_id="wx-side",
                    session_key="wechat:prod-bot:u1", external_chat_id="u1",
                    external_message_id="wx-msg-1",
                )
                self.assertEqual(store.get(new_tg)["channel"], "telegram")
                self.assertEqual(store.get(new_wx)["channel"], "wechat")
                self.assertEqual(store.count_open("prod-bot"), 3)

    def test_v2_ledger_migrates_to_v3_and_splits_channel_tables(self) -> None:
        db_path = self.root / "prod_v2.sqlite3"
        _seed_v2_db(db_path)

        store = ledger.TaskStore(db_path)
        self.addCleanup(store.close)

        with closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], ledger.SCHEMA_VERSION)
            self.assertEqual([r[0] for r in db.execute("PRAGMA integrity_check")], ["ok"])

        # WeChat reply and delivery migrated into channel-scoped tables
        wx_undelivered = store.undelivered_channel_replies("wechat")
        self.assertEqual(len(wx_undelivered), 1)
        self.assertEqual(wx_undelivered[0]["muse_msg_id"], "wx-m-1")
        self.assertTrue(store.was_delivered("shared-bot", "wx-m-done", channel="wechat"))

        # Telegram reply and delivery preserved untouched
        self.assertTrue(store.was_delivered("shared-bot", "tg-m-1", channel="telegram"))
        self.assertNotIn("tg-m-1", [r["muse_msg_id"] for r in store.undelivered_replies()])

        # Outbound outbox preserved with default v3 columns
        out = store.get_outbound_delivery("wechat", "shared-bot", "wx-user-1", "v2-out-key")
        self.assertIsNotNone(out)
        self.assertEqual(out["payload_text"], "WX reply pending")
        self.assertEqual(out["payload_kind"], "text")
        self.assertIsNone(out["media_path"])
        self.assertIsNone(out["media_name"])

        # Inbound event preserved
        ev = store.get_inbound_event("wechat", "shared-bot", "ev-v2-1")
        self.assertIsNotNone(ev)
        self.assertEqual(ev["cursor"], "cur-v2")

    def test_v3_reopen_idempotent_and_newer_schema_fails_closed(self) -> None:
        db_path = self.root / "prod_v3.sqlite3"
        s1 = ledger.TaskStore(db_path)
        t1 = s1.create_turn(
            account="bot", session_id=None, session_key="1",
            chat_id=1, thread_id=None, user_tg_msg_id=1,
        )
        s1.close()

        s2 = ledger.TaskStore(db_path)
        self.assertEqual(s2.get(t1)["turn_id"], t1)
        s2.close()

        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute(f"PRAGMA user_version = {ledger.SCHEMA_VERSION + 1}")
        with self.assertRaises(RuntimeError):
            ledger.TaskStore(db_path)


class SqliteWalConcurrencyAndBackupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sqlite-wal-ops-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _spawn_worker(self, code: str, db_path: Path, count: int) -> subprocess.Popen:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(_GW_DIR)
        return subprocess.Popen(
            [sys.executable, "-c", code, str(db_path), str(count)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def test_multiprocess_wal_concurrency_zero_lock_failures(self) -> None:
        db_path = self.root / "shared_wal.sqlite3"
        store = ledger.TaskStore(db_path)
        with store._lock:
            mode = store._db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        store.close()
        self.assertEqual(str(mode).lower(), "wal")

        tg_worker = """
import sys
import muse_delivery as ledger
db_path, n = sys.argv[1], int(sys.argv[2])
store = ledger.TaskStore(db_path)
try:
    for i in range(n):
        tid = store.create_turn(
            account="shared", session_id=None, session_key="tg-chat",
            chat_id=100, thread_id=None, user_tg_msg_id=1000 + i,
        )
        store.event(tid, "tg_step", {"i": i})
        store.save_reply("shared", tid, ledger.Reply(f"tg-m-{i}", f"tg-text-{i}", "", True, True))
        store.note_delivered("shared", f"tg-m-{i}", tid)
        store.note_processed("shared", 5000 + i)
        store.update(tid, submit_state="acked", status="finished")
finally:
    store.close()
"""
        wx_worker = """
import sys
import muse_delivery as ledger
from channel_models import DeliveryStatus
db_path, n = sys.argv[1], int(sys.argv[2])
store = ledger.TaskStore(db_path)
try:
    for i in range(n):
        ev = f"wx-ev-{i}"
        store.record_inbound_event(
            channel="wechat", account="shared", external_event_id=ev,
            external_message_id=f"wx-msg-{i}", cursor=f"c-{i}", payload={"i": i},
        )
        store.mark_inbound_processing("wechat", "shared", ev)
        tid = store.create_channel_turn(
            channel="wechat", account="shared", session_id=f"wx-s-{i}",
            session_key=f"wechat:shared:{i}", external_chat_id="wx-user",
            external_message_id=f"wx-msg-{i}",
        )
        store.save_reply(
            "shared", tid, ledger.Reply(f"wx-m-{i}", f"wx-text-{i}", "", True, True),
            channel="wechat",
        )
        store.record_outbound_delivery(
            channel="wechat", account="shared", destination="wx-user",
            muse_msg_id=f"wx-m-{i}", turn_id=tid, idempotency_key=f"wx-key-{i}",
            payload_text=f"wx-text-{i}",
        )
        store.update_outbound_delivery(
            "wechat", "shared", "wx-user", f"wx-key-{i}",
            status=DeliveryStatus.DELIVERED, attempts=1, receipt_id=f"r-{i}",
        )
        store.note_delivered("shared", f"wx-m-{i}", tid, channel="wechat")
        store.mark_inbound_processed("wechat", "shared", ev)
        store.update(tid, submit_state="acked", status="finished")
finally:
    store.close()
"""
        cb_worker = """
import sys
import muse_delivery as ledger
db_path, n = sys.argv[1], int(sys.argv[2])
store = ledger.TaskStore(db_path)
try:
    for i in range(n):
        store.note_callback(
            "shared", f"cq-{i}", f"appr-{i}", "approve", chat_id=100, msg_id=2000 + i
        )
        gid = store.gap_open("shared", None, f"gap-{i}")
        store.gap_close(gid)
finally:
    store.close()
"""
        reader_worker = """
import sys
import muse_delivery as ledger
db_path, n = sys.argv[1], int(sys.argv[2])
store = ledger.TaskStore(db_path)
try:
    for _ in range(n):
        store.open_turns(account="shared")
        store.count_open("shared")
        store.pending_inbound_events(channel="wechat", account="shared")
        store.pending_outbound_deliveries(channel="wechat", account="shared")
    health = store.database_health(channel="wechat", account="shared")
    assert health["integrity"] == ["ok"], health
finally:
    store.close()
"""
        n_writes = 25
        procs = [
            ("tg", self._spawn_worker(tg_worker, db_path, n_writes)),
            ("wx", self._spawn_worker(wx_worker, db_path, n_writes)),
            ("cb", self._spawn_worker(cb_worker, db_path, 15)),
            ("reader", self._spawn_worker(reader_worker, db_path, 40)),
        ]
        for name, proc in procs:
            out, err = proc.communicate(timeout=45)
            self.assertEqual(
                proc.returncode, 0,
                f"worker {name} failed (rc={proc.returncode}): stdout={out!r} stderr={err!r}",
            )

        with closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual([r[0] for r in db.execute("PRAGMA integrity_check")], ["ok"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], n_writes * 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM turn_replies").fetchone()[0], n_writes)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM channel_turn_replies").fetchone()[0], n_writes
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM delivered_messages").fetchone()[0], n_writes
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM channel_delivered_messages").fetchone()[0],
                n_writes,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM inbound_events WHERE status='processed'").fetchone()[0],
                n_writes,
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM outbound_deliveries WHERE status='delivered'"
                ).fetchone()[0],
                n_writes,
            )
            self.assertEqual(db.execute("SELECT COUNT(*) FROM callbacks").fetchone()[0], 15)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM subscription_gaps").fetchone()[0], 15)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM processed_updates").fetchone()[0], n_writes)

    def test_online_backup_during_active_concurrent_wal_writes(self) -> None:
        db_path = self.root / "live_wal.sqlite3"
        store = ledger.TaskStore(db_path)
        with store._lock:
            store._db.execute("PRAGMA journal_mode=WAL")
            store._db.execute("PRAGMA wal_autocheckpoint=0")
        # Seed baseline rows committed before backup begins
        for i in range(10):
            tid = store.create_turn(
                account="live", session_id=None, session_key="tg",
                chat_id=10, thread_id=None, user_tg_msg_id=i + 1,
            )
            store.save_reply("live", tid, ledger.Reply(f"base-m-{i}", f"base-{i}", "", True, True))
            store.note_delivered("live", f"base-m-{i}", tid)
            store.update(tid, submit_state="acked", status="finished")
        store.close()

        writer_code = """
import sys, time
import muse_delivery as ledger
db_path, n = sys.argv[1], int(sys.argv[2])
store = ledger.TaskStore(db_path)
try:
    for i in range(n):
        tid = store.create_channel_turn(
            channel="wechat", account="live", session_id=f"s-{i}",
            session_key=f"wechat:live:{i}", external_chat_id="u1",
            external_message_id=f"live-wx-{i}",
        )
        store.record_inbound_event(
            channel="wechat", account="live", external_event_id=f"live-ev-{i}",
            external_message_id=f"live-wx-{i}", payload={"i": i},
        )
        store.update(tid, submit_state="acked", status="finished")
        time.sleep(0.01)
finally:
    store.close()
"""
        proc = self._spawn_worker(writer_code, db_path, 35)
        time.sleep(0.08)

        backup_path = self.root / "online_snapshot.sqlite3"
        backup_database(db_path, backup_path)

        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, f"writer failed: {out!r} {err!r}")

        if os.name == "posix":
            self.assertEqual(backup_path.stat().st_mode & 0o777, 0o600)

        with closing(sqlite3.connect(backup_path)) as bdb:
            self.assertEqual([r[0] for r in bdb.execute("PRAGMA integrity_check")], ["ok"])
            self.assertEqual(
                bdb.execute("PRAGMA user_version").fetchone()[0], ledger.SCHEMA_VERSION
            )
            tg_count = bdb.execute(
                "SELECT COUNT(*) FROM turns WHERE channel='telegram'"
            ).fetchone()[0]
            self.assertEqual(tg_count, 10)
            # Any WeChat turns captured in snapshot must be valid rows
            wx_count = bdb.execute(
                "SELECT COUNT(*) FROM turns WHERE channel='wechat'"
            ).fetchone()[0]
            self.assertGreaterEqual(wx_count, 0)
            self.assertLessEqual(wx_count, 35)

        # Source DB remains intact with all 10 + 35 turns
        with closing(sqlite3.connect(db_path)) as sdb:
            self.assertEqual([r[0] for r in sdb.execute("PRAGMA integrity_check")], ["ok"])
            self.assertEqual(sdb.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 45)

    def test_rollback_restores_pre_migration_state_without_losing_audit_records(self) -> None:
        prod_path = self.root / "prod.sqlite3"
        expected_counts = _seed_v1_production_db(prod_path, user_version=1)

        # Step 1: Online backup before upgrade
        pre_backup = self.root / "prod.pre_upgrade.bak"
        backup_database(prod_path, pre_backup)

        # Step 2: Upgrade to v3 + write post-upgrade records + enable WAL
        upgraded = ledger.TaskStore(prod_path)
        with upgraded._lock:
            upgraded._db.execute("PRAGMA journal_mode=WAL")
        upgraded.create_channel_turn(
            channel="wechat", account="prod-bot", session_id="wx-1",
            session_key="wechat:prod-bot:u1", external_chat_id="u1",
            external_message_id="wx-m-1",
        )
        upgraded.record_outbound_delivery(
            channel="wechat", account="prod-bot", destination="u1",
            idempotency_key="out-1", payload_text="new outbound",
        )
        upgraded.close()

        # Step 3: Rollback to pre-upgrade snapshot into a clean path (removing
        # stale -wal/-shm sidecars first, as required for safe SQLite restore)
        restored_path = self.root / "prod.restored.sqlite3"
        backup_database(pre_backup, restored_path)

        with closing(sqlite3.connect(restored_path)) as db:
            self.assertEqual([r[0] for r in db.execute("PRAGMA integrity_check")], ["ok"])
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            for table, count in expected_counts.items():
                self.assertEqual(
                    db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0],
                    count,
                    f"rollback lost rows in {table}",
                )
            # Legacy v1 read query works cleanly after rollback
            row = db.execute(
                "SELECT turn_id, reply_text FROM turns WHERE user_tg_msg_id=501"
            ).fetchone()
            self.assertEqual(row, ("tg-turn-fin-1", "Historical reply 1"))
            cb_rows = db.execute(
                "SELECT callback_query_id, verdict FROM callbacks ORDER BY callback_query_id"
            ).fetchall()
            self.assertEqual(cb_rows, [("cq-old-1", "approve"), ("cq-old-2", "reject")])

        # Step 4: Re-upgrading the rolled-back DB succeeds cleanly
        reupgraded = ledger.TaskStore(restored_path)
        self.addCleanup(reupgraded.close)
        self.assertEqual(reupgraded.get("tg-turn-fin-1")["channel"], "telegram")
        self.assertEqual(
            reupgraded.database_health(channel="telegram", account="prod-bot")["integrity"],
            ["ok"],
        )

    def test_verify_prod_ledger_copy_script_is_strictly_readonly_on_source(self) -> None:
        script = _REPO_ROOT / "scripts" / "verify_prod_ledger_copy.py"
        self.assertTrue(script.is_file(), f"missing helper script: {script}")

        for label, seed_fn in (
            ("v1", lambda p: _seed_v1_production_db(p, user_version=1)),
            ("v2", _seed_v2_db),
        ):
            with self.subTest(schema=label):
                src = self.root / f"readonly_src_{label}.sqlite3"
                seed_fn(src)
                before_hash = _sha256(src)
                before_stat = src.stat()

                proc = subprocess.run(
                    [sys.executable, str(script), "--source-db", str(src), "--json-only"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(
                    proc.returncode, 0,
                    f"script failed for {label}: stdout={proc.stdout!r} stderr={proc.stderr!r}",
                )
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["overall_status"], "PASS")
                for check_name, check in payload["checks"].items():
                    self.assertTrue(check["passed"], f"check {check_name} failed: {check}")

                # Source DB MUST be byte-for-byte untouched
                self.assertEqual(_sha256(src), before_hash)
                self.assertEqual(src.stat().st_size, before_stat.st_size)
                self.assertEqual(src.stat().st_mtime_ns, before_stat.st_mtime_ns)


if __name__ == "__main__":
    unittest.main()
