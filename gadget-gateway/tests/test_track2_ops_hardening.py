"""Unit tests for Track 2 (v3.6.0): SQLite retention, doctor worker checks, and deploy.sh."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

_GW_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _GW_DIR.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from muse_delivery import (
    DEFAULT_RETENTION_DAYS,
    SCHEMA_VERSION,
    TaskStore,
)
from muse_doctor import (
    EXIT_OK,
    _check_web_control_worker_access,
    main as doctor_main,
    run_preflight,
)
from muse_native_approvals import (
    STATE_APPROVAL_CONFIRMED,
    STATE_APPROVAL_DENIED,
    STATE_APPROVAL_EXPIRED,
    STATE_APPROVAL_SUBMITTING,
    STATE_WAITING_APPROVAL,
)


def _write_private_json(path: Path, payload: dict, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, mode)
    return path


class TaskStoreRetentionAndMaintenanceTests(unittest.TestCase):
    def test_prune_expired_deletes_old_terminal_and_preserves_live_and_recent_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "turns.sqlite3"
            store = TaskStore(db_path, retention_days=30, maintenance_interval_sec=99999.0)
            now = 2_000_000_000.0
            old_ts = now - (45 * 86400.0)
            recent_ts = now - (5 * 86400.0)

            # 1. Expired finished turns + events + orphan event
            old_finished_ids: list[str] = []
            for idx, status in enumerate(("finished", "failed", "empty", "abandoned"), start=1):
                tid = store.create_turn(
                    account="bot-a",
                    session_id="s1",
                    session_key="k1",
                    chat_id=100,
                    thread_id=None,
                    user_tg_msg_id=idx,
                )
                store.update(tid, status=status)
                store.event(tid, "done", f"status={status}")
                old_finished_ids.append(tid)

            # 2. Expired open/in-flight/unknown turns + their events (MUST NEVER be deleted)
            old_open_ids: list[str] = []
            for idx, status in enumerate(
                ("submitting", "submitted", "resumed", "unknown", "running"), start=10
            ):
                tid = store.create_turn(
                    account="bot-a",
                    session_id="s1",
                    session_key="k1",
                    chat_id=100,
                    thread_id=None,
                    user_tg_msg_id=idx,
                )
                store.update(tid, status=status)
                store.event(tid, "progress", f"status={status}")
                old_open_ids.append(tid)

            # 3. Recent finished turn + event (MUST NEVER be deleted)
            recent_turn = store.create_turn(
                account="bot-a",
                session_id="s1",
                session_key="k1",
                chat_id=100,
                thread_id=None,
                user_tg_msg_id=50,
            )
            store.update(recent_turn, status="finished")
            store.event(recent_turn, "done", "recent")

            # 4. Finished turns older than cutoff but still referenced by pending outbound or open/unclosed approval
            turn_with_pending_out = store.create_turn(
                account="bot-a",
                session_id="s1",
                session_key="k1",
                chat_id=100,
                thread_id=None,
                user_tg_msg_id=60,
            )
            store.update(turn_with_pending_out, status="finished")

            turn_with_unclosed_card = store.create_turn(
                account="bot-a",
                session_id="s1",
                session_key="k1",
                chat_id=100,
                thread_id=None,
                user_tg_msg_id=61,
            )
            store.update(turn_with_unclosed_card, status="finished")

            turn_with_waiting_approval = store.create_turn(
                account="bot-a",
                session_id="s1",
                session_key="k1",
                chat_id=100,
                thread_id=None,
                user_tg_msg_id=62,
            )
            store.update(turn_with_waiting_approval, status="finished")

            # 5. Outbound deliveries (expired terminal, expired live, recent terminal)
            for status in ("delivered", "rejected", "dead_letter", "uncertain"):
                store.record_outbound_delivery(
                    channel="telegram",
                    account="bot-a",
                    destination="100",
                    turn_id=old_finished_ids[0],
                    idempotency_key=f"old-{status}",
                    status=status,
                )
            for status in ("pending", "pending_refresh"):
                store.record_outbound_delivery(
                    channel="telegram",
                    account="bot-a",
                    destination="100",
                    turn_id=turn_with_pending_out,
                    idempotency_key=f"live-{status}",
                    status=status,
                )
            store.record_outbound_delivery(
                channel="telegram",
                account="bot-a",
                destination="100",
                turn_id=recent_turn,
                idempotency_key="recent-delivered",
                status="delivered",
            )

            # 6. Native approval_requests covering every state & card closure invariant
            def _add_approval(
                aid: str,
                *,
                state: str,
                dispatch_state: str,
                card_chat_id: str | None = None,
                card_message_id: int | None = None,
                turn_id: str | None = None,
                updated_at: float = old_ts,
            ) -> None:
                store.upsert_native_approval(
                    account="bot-a",
                    native_approval_id=aid,
                    request_hash=f"hash-{aid}",
                    sanitized_summary=f"summary-{aid}",
                    turn_id=turn_id,
                    now=updated_at,
                )
                with store._lock, store._db:
                    store._db.execute(
                        "UPDATE approval_requests SET state=?, dispatch_state=?,"
                        " card_chat_id=?, card_message_id=?, updated_at=?"
                        " WHERE account='bot-a' AND native_approval_id=?",
                        (state, dispatch_state, card_chat_id, card_message_id, updated_at, aid),
                    )

            # Deletable expired approvals
            _add_approval(
                "ap-old-confirmed-nocard",
                state=STATE_APPROVAL_CONFIRMED,
                dispatch_state="confirmed",
                turn_id=old_finished_ids[0],
                updated_at=old_ts,
            )
            _add_approval(
                "ap-old-denied-closed",
                state=STATE_APPROVAL_DENIED,
                dispatch_state="card_closed",
                card_chat_id="100",
                card_message_id=901,
                turn_id=old_finished_ids[1],
                updated_at=old_ts,
            )
            _add_approval(
                "ap-old-expired-closed",
                state=STATE_APPROVAL_EXPIRED,
                dispatch_state="card_closed",
                card_chat_id="100",
                card_message_id=902,
                turn_id=old_finished_ids[2],
                updated_at=old_ts,
            )
            # Protected approvals (MUST NEVER be deleted)
            _add_approval(
                "ap-old-waiting",
                state=STATE_WAITING_APPROVAL,
                dispatch_state="card_pending",
                turn_id=turn_with_waiting_approval,
                updated_at=old_ts,
            )
            _add_approval(
                "ap-old-submitting",
                state=STATE_APPROVAL_SUBMITTING,
                dispatch_state="submitting",
                card_chat_id="100",
                card_message_id=903,
                updated_at=old_ts,
            )
            _add_approval(
                "ap-old-unclosed-card",
                state=STATE_APPROVAL_CONFIRMED,
                dispatch_state="confirmed",
                card_chat_id="100",
                card_message_id=904,
                turn_id=turn_with_unclosed_card,
                updated_at=old_ts,
            )
            _add_approval(
                "ap-recent-closed",
                state=STATE_APPROVAL_CONFIRMED,
                dispatch_state="card_closed",
                card_chat_id="100",
                card_message_id=905,
                turn_id=recent_turn,
                updated_at=recent_ts,
            )

            # Backdate timestamps directly to simulate 45-day-old vs 5-day-old ledger rows
            with store._lock, store._db:
                store._db.execute(
                    "INSERT INTO turn_events (turn_id, ts, kind, detail) VALUES (?,?,?,?)",
                    ("orphan-turn-id", old_ts, "orphan", "old"),
                )
                for tid in (
                    old_finished_ids
                    + old_open_ids
                    + [turn_with_pending_out, turn_with_unclosed_card, turn_with_waiting_approval]
                ):
                    store._db.execute(
                        "UPDATE turns SET created_at=?, updated_at=? WHERE turn_id=?",
                        (old_ts, old_ts, tid),
                    )
                    store._db.execute(
                        "UPDATE turn_events SET ts=? WHERE turn_id=?",
                        (old_ts, tid),
                    )
                store._db.execute(
                    "UPDATE turns SET created_at=?, updated_at=? WHERE turn_id=?",
                    (recent_ts, recent_ts, recent_turn),
                )
                store._db.execute(
                    "UPDATE turn_events SET ts=? WHERE turn_id=?",
                    (recent_ts, recent_turn),
                )
                store._db.execute(
                    "UPDATE outbound_deliveries SET created_at=?, updated_at=?"
                    " WHERE idempotency_key != 'recent-delivered'",
                    (old_ts, old_ts),
                )
                store._db.execute(
                    "UPDATE outbound_deliveries SET created_at=?, updated_at=?"
                    " WHERE idempotency_key = 'recent-delivered'",
                    (recent_ts, recent_ts),
                )

            # Also populate child/large tables (expired terminal vs protected live/recent)
            with store._lock, store._db:
                # turn_replies: old terminal (prune) + old open (keep) + recent (keep)
                store._db.execute(
                    "INSERT INTO turn_replies (account, turn_id, muse_msg_id, text, done, updated_at)"
                    " VALUES (?,?,?,?,?,?)",
                    ("bot-a", old_finished_ids[0], "rm-old", "x" * 1024, 1, old_ts),
                )
                store._db.execute(
                    "INSERT INTO turn_replies (account, turn_id, muse_msg_id, text, done, updated_at)"
                    " VALUES (?,?,?,?,?,?)",
                    ("bot-a", old_open_ids[0], "rm-open", "live", 0, old_ts),
                )
                store._db.execute(
                    "INSERT INTO turn_replies (account, turn_id, muse_msg_id, text, done, updated_at)"
                    " VALUES (?,?,?,?,?,?)",
                    ("bot-a", recent_turn, "rm-recent", "recent", 1, recent_ts),
                )
                # channel_turn_replies
                store._db.execute(
                    "INSERT INTO channel_turn_replies"
                    " (channel, account, turn_id, muse_msg_id, text, done, updated_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    ("wechat", "bot-a", old_finished_ids[0], "crm-old", "y" * 1024, 1, old_ts),
                )
                store._db.execute(
                    "INSERT INTO channel_turn_replies"
                    " (channel, account, turn_id, muse_msg_id, text, done, updated_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    ("wechat", "bot-a", old_open_ids[0], "crm-open", "live", 0, old_ts),
                )
                # delivered_messages & channel_delivered_messages
                store._db.execute(
                    "INSERT INTO delivered_messages (account, muse_msg_id, turn_id, ts)"
                    " VALUES (?,?,?,?)",
                    ("bot-a", "dm-old", old_finished_ids[0], old_ts),
                )
                store._db.execute(
                    "INSERT INTO delivered_messages (account, muse_msg_id, turn_id, ts)"
                    " VALUES (?,?,?,?)",
                    ("bot-a", "dm-open", old_open_ids[0], old_ts),
                )
                store._db.execute(
                    "INSERT INTO channel_delivered_messages (channel, account, muse_msg_id, turn_id, ts)"
                    " VALUES (?,?,?,?,?)",
                    ("wechat", "bot-a", "cdm-old", old_finished_ids[0], old_ts),
                )
                # inbound_events: old processed (prune) vs old pending/processing (keep)
                store._db.execute(
                    "INSERT INTO inbound_events"
                    " (channel, account, external_event_id, payload_json, status, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    ("wechat", "bot-a", "ev-old-done", '{"big": 1}', "processed", old_ts, old_ts),
                )
                store._db.execute(
                    "INSERT INTO inbound_events"
                    " (channel, account, external_event_id, payload_json, status, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    ("wechat", "bot-a", "ev-old-pending", '{"live": 1}', "pending", old_ts, old_ts),
                )
                # callbacks: old submitted w/o notice_due (prune) vs unsubmitted/notice_due (keep)
                store._db.execute(
                    "INSERT INTO callbacks"
                    " (account, callback_query_id, approval_id, verdict, ts, submitted, notice_due)"
                    " VALUES (?,?,?,?,?,?,?)",
                    ("bot-a", "cb-old-done", "ap1", "allow", old_ts, 1, None),
                )
                store._db.execute(
                    "INSERT INTO callbacks"
                    " (account, callback_query_id, approval_id, verdict, ts, submitted, notice_due)"
                    " VALUES (?,?,?,?,?,?,?)",
                    ("bot-a", "cb-old-pending", "ap2", "allow", old_ts, 0, None),
                )
                store._db.execute(
                    "INSERT INTO callbacks"
                    " (account, callback_query_id, approval_id, verdict, ts, submitted, notice_due)"
                    " VALUES (?,?,?,?,?,?,?)",
                    ("bot-a", "cb-old-notice", "ap3", "allow", old_ts, 2, old_ts),
                )
                # subscription_gaps: old closed (prune) vs open (keep)
                store._db.execute(
                    "INSERT INTO subscription_gaps (account, session_id, started_at, ended_at, reason)"
                    " VALUES (?,?,?,?,?)",
                    ("bot-a", "s1", old_ts - 10, old_ts, "closed-old"),
                )
                store._db.execute(
                    "INSERT INTO subscription_gaps (account, session_id, started_at, ended_at, reason)"
                    " VALUES (?,?,?,?,?)",
                    ("bot-a", "s1", old_ts, None, "still-open"),
                )
                # processed_updates & issued_approvals
                store._db.execute(
                    "INSERT INTO processed_updates (account, upd_id, ts) VALUES (?,?,?)",
                    ("bot-a", 1, old_ts),
                )
                store._db.execute(
                    "INSERT INTO processed_updates (account, upd_id, ts) VALUES (?,?,?)",
                    ("bot-a", 2, recent_ts),
                )
                store._db.execute(
                    "INSERT INTO issued_approvals"
                    " (approval_id, account, chat_id, status, created_at, expires_at)"
                    " VALUES (?,?,?,?,?,?)",
                    ("ia-old-done", "bot-a", 10, "approved", old_ts, old_ts),
                )
                store._db.execute(
                    "INSERT INTO issued_approvals"
                    " (approval_id, account, chat_id, status, created_at, expires_at)"
                    " VALUES (?,?,?,?,?,?)",
                    ("ia-old-pending", "bot-a", 10, "pending", old_ts, old_ts),
                )
                store._db.execute(
                    "INSERT INTO issued_approvals"
                    " (approval_id, account, chat_id, status, created_at, expires_at)"
                    " VALUES (?,?,?,?,?,?)",
                    ("ia-live-pending", "bot-a", 10, "pending", now, now + 900),
                )

            counts = store.prune_expired(now=now)
            self.assertEqual(counts["turns"], len(old_finished_ids))
            self.assertEqual(counts["turn_events"], len(old_finished_ids) + 1)  # +1 orphan
            self.assertEqual(counts["turn_replies"], 1)
            self.assertEqual(counts["channel_turn_replies"], 1)
            self.assertEqual(counts["delivered_messages"], 1)
            self.assertEqual(counts["channel_delivered_messages"], 1)
            self.assertEqual(counts["inbound_events"], 1)
            self.assertEqual(counts["callbacks"], 1)
            self.assertEqual(counts["subscription_gaps"], 1)
            self.assertEqual(counts["processed_updates"], 1)
            self.assertEqual(counts["issued_approvals"], 2)
            self.assertEqual(counts["outbound_deliveries"], 4)
            self.assertEqual(counts["approval_requests"], 3)

            # Verify protected rows remain intact
            for tid in old_finished_ids:
                self.assertIsNone(store.get(tid))
            for tid in (
                old_open_ids
                + [recent_turn, turn_with_pending_out, turn_with_unclosed_card, turn_with_waiting_approval]
            ):
                self.assertIsNotNone(store.get(tid), f"protected turn {tid} should survive")

            with store._lock:
                remaining_event_turns = {
                    r[0] for r in store._db.execute("SELECT DISTINCT turn_id FROM turn_events")
                }
                remaining_outbound_keys = {
                    r[0] for r in store._db.execute("SELECT idempotency_key FROM outbound_deliveries")
                }
                remaining_approvals = {
                    r[0] for r in store._db.execute("SELECT native_approval_id FROM approval_requests")
                }
                remaining_replies = {
                    r[0] for r in store._db.execute("SELECT muse_msg_id FROM turn_replies")
                }
                remaining_ch_replies = {
                    r[0] for r in store._db.execute("SELECT muse_msg_id FROM channel_turn_replies")
                }
                remaining_delivered = {
                    r[0] for r in store._db.execute("SELECT muse_msg_id FROM delivered_messages")
                }
                remaining_inbound = {
                    r[0] for r in store._db.execute("SELECT external_event_id FROM inbound_events")
                }
                remaining_callbacks = {
                    r[0] for r in store._db.execute("SELECT callback_query_id FROM callbacks")
                }
                remaining_gaps = {
                    r[0] for r in store._db.execute("SELECT reason FROM subscription_gaps")
                }
                remaining_updates = {
                    r[0] for r in store._db.execute("SELECT upd_id FROM processed_updates")
                }
                remaining_issued = {
                    r[0] for r in store._db.execute("SELECT approval_id FROM issued_approvals")
                }
            self.assertEqual(remaining_event_turns, set(old_open_ids) | {recent_turn})
            self.assertEqual(
                remaining_outbound_keys,
                {"live-pending", "live-pending_refresh", "recent-delivered"},
            )
            self.assertEqual(
                remaining_approvals,
                {"ap-old-waiting", "ap-old-submitting", "ap-old-unclosed-card", "ap-recent-closed"},
            )
            self.assertEqual(remaining_replies, {"rm-open", "rm-recent"})
            self.assertEqual(remaining_ch_replies, {"crm-open"})
            self.assertEqual(remaining_delivered, {"dm-open"})
            self.assertEqual(remaining_inbound, {"ev-old-pending"})
            self.assertEqual(remaining_callbacks, {"cb-old-pending", "cb-old-notice"})
            self.assertEqual(remaining_gaps, {"still-open"})
            self.assertEqual(remaining_updates, {2})
            self.assertEqual(remaining_issued, {"ia-live-pending"})
            store.close()

    def test_retention_disabled_env_override_and_never_prunes_in_init(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "turns.sqlite3"
            store = TaskStore(db_path, retention_days=30, maintenance_interval_sec=99999.0)
            tid = store.create_turn(
                account="bot-a",
                session_id="s1",
                session_key="k1",
                chat_id=100,
                thread_id=None,
                user_tg_msg_id=1,
            )
            store.update(tid, status="finished")
            with store._lock, store._db:
                store._db.execute(
                    "UPDATE turns SET created_at=100.0, updated_at=100.0 WHERE turn_id=?",
                    (tid,),
                )
            # Schema version remains v4 untouched
            ver = int(store._db.execute("PRAGMA user_version").fetchone()[0])
            self.assertEqual(ver, SCHEMA_VERSION)
            self.assertEqual(SCHEMA_VERSION, 4)
            store.close()

            # Re-opening existing DB with aggressive retention MUST NOT prune during __init__()
            reopened = TaskStore(db_path, retention_days=1, maintenance_interval_sec=0.0)
            self.assertIsNotNone(reopened.get(tid))
            # Explicit retention_days <= 0 disables pruning
            for disabled_days in (0, -10):
                disabled_counts = reopened.prune_expired(retention_days=disabled_days)
                self.assertTrue(all(v == 0 for v in disabled_counts.values()))
                self.assertGreaterEqual(len(disabled_counts), 13)
            self.assertIsNotNone(reopened.get(tid))
            reopened.close()

            # Env overrides
            with mock.patch.dict(os.environ, {"MUSE_LEDGER_RETENTION_DAYS": "0"}):
                s_zero = TaskStore(db_path)
                self.assertEqual(s_zero.retention_days, 0)
                self.assertEqual(s_zero.prune_expired()["turns"], 0)
                s_zero.close()

            with mock.patch.dict(os.environ, {"MUSE_LEDGER_RETENTION_DAYS": "14"}):
                s_14 = TaskStore(db_path)
                self.assertEqual(s_14.retention_days, 14)
                s_14.close()
                # Explicit constructor arg overrides env
                s_arg = TaskStore(db_path, retention_days=7)
                self.assertEqual(s_arg.retention_days, 7)
                s_arg.close()

            with mock.patch.dict(os.environ, {"MUSE_LEDGER_RETENTION_DAYS": "not-an-int"}):
                s_bad = TaskStore(db_path)
                self.assertEqual(s_bad.retention_days, DEFAULT_RETENTION_DAYS)
                s_bad.close()

    def test_checkpoint_wal_modes_memory_and_busy_error(self):
        mem = TaskStore(":memory:")
        res_mem = mem.checkpoint_wal("TRUNCATE")
        self.assertTrue(res_mem["ok"])
        self.assertTrue(res_mem["skipped"])
        self.assertEqual(res_mem["reason"], "memory_db")
        with self.assertRaises(ValueError):
            mem.checkpoint_wal("TRUNCATE; DROP TABLE turns;")
        mem.close()

        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "wal.sqlite3"
            store = TaskStore(db_path)
            tid = store.create_turn(
                account="bot-a",
                session_id="s1",
                session_key="k1",
                chat_id=1,
                thread_id=None,
                user_tg_msg_id=1,
            )
            store.update(tid, status="finished")
            for mode in ("TRUNCATE", "PASSIVE", "FULL", "RESTART"):
                res = store.checkpoint_wal(mode)
                self.assertTrue(res["ok"], f"mode={mode}: {res}")
                self.assertFalse(res["skipped"])

            with self.assertRaises(ValueError):
                store.checkpoint_wal("INVALID_MODE")

            # Simulated SQLite OperationalError (busy/locked) must never raise
            class _LockedDB:
                def execute(self, *_args, **_kwargs):
                    raise sqlite3.OperationalError("database is locked")

            real_db = store._db
            store._db = _LockedDB()  # type: ignore[assignment]
            try:
                busy_res = store.checkpoint_wal("TRUNCATE")
            finally:
                store._db = real_db
            self.assertFalse(busy_res["ok"])
            self.assertEqual(busy_res["busy"], 1)
            self.assertIn("locked", busy_res["error"])
            store.close()

    def test_run_maintenance_throttling_thread_safety_and_auto_triggers(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "maint.sqlite3"
            store = TaskStore(db_path, retention_days=30, maintenance_interval_sec=3600.0)

            # Immediately after __init__, non-forced run_maintenance is throttled
            self.assertIsNone(store.run_maintenance(force=False))

            # Forced maintenance runs immediately
            forced = store.run_maintenance(force=True)
            self.assertIsNotNone(forced)
            assert forced is not None
            self.assertIn("pruned", forced)
            self.assertTrue(forced["checkpoint"]["ok"])

            # Concurrent threads racing after interval elapsed: prune_expired runs ONCE
            prune_calls = 0
            prune_lock = threading.Lock()
            orig_prune = store.prune_expired

            def _counting_prune(**kwargs):
                nonlocal prune_calls
                with prune_lock:
                    prune_calls += 1
                time.sleep(0.02)
                return orig_prune(**kwargs)

            store._last_maintenance_mono = time.monotonic() - 7200.0
            barrier = threading.Barrier(6)
            results: list[dict | None] = []
            res_lock = threading.Lock()

            def _worker():
                barrier.wait()
                r = store.run_maintenance(force=False)
                with res_lock:
                    results.append(r)

            with mock.patch.object(store, "prune_expired", side_effect=_counting_prune):
                threads = [threading.Thread(target=_worker) for _ in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

            self.assertEqual(prune_calls, 1)
            self.assertEqual(sum(1 for r in results if r is not None), 1)
            self.assertEqual(sum(1 for r in results if r is None), 5)

            # Hot write paths MUST NOT synchronously run WAL checkpoint/prune on the
            # asyncio event loop thread; background run_maintenance handles OperationalError safely.
            trigger_count = 0

            def _failing_prune(**_kwargs):
                nonlocal trigger_count
                trigger_count += 1
                raise sqlite3.OperationalError("database is locked")

            with mock.patch.object(store, "prune_expired", side_effect=_failing_prune):
                store._last_maintenance_mono = time.monotonic() - 7200.0
                tid1 = store.create_turn(
                    account="bot-a",
                    session_id="s1",
                    session_key="k1",
                    chat_id=10,
                    thread_id=None,
                    user_tg_msg_id=101,
                )
                self.assertIsNotNone(store.get(tid1))

                store._last_maintenance_mono = time.monotonic() - 7200.0
                tid2 = store.create_channel_turn(
                    channel="wechat",
                    account="wx-a",
                    session_id="s2",
                    session_key="k2",
                    external_chat_id="wx-chat-1",
                    external_message_id="wx-msg-1",
                )
                self.assertIsNotNone(store.get(tid2))

                store._last_maintenance_mono = time.monotonic() - 7200.0
                inserted = store.record_outbound_delivery(
                    channel="wechat",
                    account="wx-a",
                    destination="wx-chat-1",
                    turn_id=tid2,
                    idempotency_key="out-1",
                )
                self.assertTrue(inserted)

                self.assertEqual(trigger_count, 0)
                # Explicit background maintenance still runs and swallows OperationalError
                res_err = store.run_maintenance(force=False)
                self.assertIsNotNone(res_err)
                assert res_err is not None
                self.assertIn("locked", str(res_err["pruned"].get("error", "")))

            self.assertEqual(trigger_count, 1)
            store.close()


class MuseDoctorCrossUserWorkerTests(unittest.TestCase):
    def _make_configs(
        self,
        root: Path,
        *,
        enable_web: bool = True,
        profile: str | None = "muse-wake-demo",
        worker_py: str | None = None,
    ) -> tuple[Path, Path, Path]:
        wp = worker_py or sys.executable
        tg_acct: dict = {
            "name": "bot-a",
            "bot_token": "999999:TG_SECRET_TOKEN_DO_NOT_LEAK",
            "socket_path": str(root / "bot-a.sock"),
            "systemd_unit": "musegadget-bot-a.service",
            "enable_browser_screenshots": enable_web,
        }
        if profile is not None:
            tg_acct["web_wake_profile"] = profile
            tg_acct["web_wake_vm_sha256"] = "a" * 64
        tg_cfg = _write_private_json(
            root / "tg.json",
            {
                "turn_db": str(root / "turns.sqlite3"),
                "state_file": str(root / "tg_state.json"),
                "allowed_user_ids": [12345],
                "web_control_python": wp,
                "accounts": [tg_acct],
            },
        )

        cred_dir = root / "creds"
        cred_file = _write_private_json(
            cred_dir / "wx-a" / "credentials.json",
            {
                "token": "WX_SECRET_TOKEN_DO_NOT_LEAK",
                "bot_id": "wx-1",
                "user_id": "owner-1",
                "baseurl": "https://ilinkai.weixin.qq.com",
            },
        )
        if os.name == "posix":
            os.chmod(cred_dir, 0o700)
            os.chmod(cred_file.parent, 0o700)
        wc_acct: dict = {
            "name": "wx-a",
            "muse_account": "bot-a",
            "socket_path": str(root / "bot-a.sock"),
            "systemd_unit": "musegadget-bot-a.service",
            "enable_native_approvals": enable_web,
        }
        if profile is not None:
            wc_acct["web_wake_profile"] = profile
            wc_acct["web_wake_vm_sha256"] = "a" * 64
        wc_cfg = _write_private_json(
            root / "wechat.json",
            {
                "turn_db": str(root / "turns.sqlite3"),
                "state_file": str(root / "wc_state.json"),
                "credential_dir": str(cred_dir),
                "inbox_dir": str(root / "inbox"),
                "web_control_python": wp,
                "accounts": [wc_acct],
            },
        )
        good_unit = root / "wechat-muse-bridge.service"
        good_unit.write_text("[Service]\nUser=root\n", encoding="utf-8")
        return tg_cfg, wc_cfg, good_unit

    def test_disabled_web_control_emits_skip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg, wc_cfg, unit = self._make_configs(root, enable_web=False, profile=None)
            items = run_preflight(
                tg_config=tg_cfg,
                wechat_config=wc_cfg,
                wechat_service_unit=unit,
            )
            by_name = {i.name: i for i in items}
            self.assertEqual(by_name["tg.web_control_worker"].status, "skip")
            self.assertEqual(by_name["wechat.web_control_worker"].status, "skip")

    @unittest.skipIf(os.name != "posix", "POSIX permission mode checks")
    def test_non_world_readable_and_symlink_script_are_crit_on_both_channels(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg, wc_cfg, unit = self._make_configs(root, enable_web=True)

            script_0600 = root / "muse_web_control_0600.py"
            script_0600.write_text("VALUE = 1\n", encoding="utf-8")
            os.chmod(script_0600, 0o600)

            with mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0600):
                items = run_preflight(
                    tg_config=tg_cfg,
                    wechat_config=wc_cfg,
                    wechat_service_unit=unit,
                )
            by_name = {i.name: i for i in items}
            self.assertEqual(by_name["tg.web_control_worker"].status, "crit")
            self.assertEqual(by_name["wechat.web_control_worker"].status, "crit")
            self.assertIn("world-readable", by_name["tg.web_control_worker"].detail)

            script_sym = root / "muse_web_control_sym.py"
            script_sym.symlink_to(script_0600)
            with mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_sym):
                sym_items = run_preflight(tg_config=tg_cfg)
            sym_by = {i.name: i for i in sym_items}
            self.assertEqual(sym_by["tg.web_control_worker"].status, "crit")
            self.assertIn("symlink", sym_by["tg.web_control_worker"].detail)

    @unittest.skipIf(os.name != "posix", "POSIX root runuser checks")
    def test_root_runuser_probe_pass_fail_missing_dep_and_missing_user(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg, wc_cfg, unit = self._make_configs(root, enable_web=True)
            script_ok = root / "muse_web_control.py"
            script_ok.write_text("MARKER = 'ok'\n", encoding="utf-8")
            os.chmod(script_ok, 0o644)

            fake_pw = types.SimpleNamespace(pw_dir="/var/lib/muse-wake-demo")
            seen_calls: list[tuple[list[str], dict[str, str]]] = []

            def _fake_run_ok(cmd, **kwargs):
                seen_calls.append((list(cmd), dict(kwargs.get("env") or {})))
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "playwright": True, "musegadget": True}) + "\n",
                    stderr="",
                )

            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_ok),
                mock.patch("muse_doctor.os.geteuid", return_value=0),
                mock.patch("muse_doctor.shutil.which", return_value="/usr/sbin/runuser"),
                mock.patch("pwd.getpwnam", return_value=fake_pw),
                mock.patch("muse_doctor.subprocess.run", side_effect=_fake_run_ok),
            ):
                items_ok = run_preflight(
                    tg_config=tg_cfg,
                    wechat_config=wc_cfg,
                    wechat_service_unit=unit,
                )
            by_ok = {i.name: i for i in items_ok}
            self.assertEqual(by_ok["tg.web_control_worker"].status, "ok")
            self.assertEqual(by_ok["wechat.web_control_worker"].status, "ok")
            self.assertTrue(len(seen_calls) >= 2)
            cmd0, env0 = seen_calls[0]
            self.assertEqual(cmd0[:4], ["/usr/sbin/runuser", "-u", "muse-wake-demo", "--"])
            self.assertIn("-B", cmd0)
            self.assertIn("-s", cmd0)
            self.assertEqual(cmd0[-1], str(script_ok))
            self.assertEqual(env0.get("PYTHONDONTWRITEBYTECODE"), "1")
            self.assertEqual(env0.get("HOME"), "/var/lib/muse-wake-demo")

            # Missing playwright/musegadget under root runuser -> crit
            def _fake_run_missing_dep(cmd, **_kwargs):
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "playwright": True, "musegadget": False}) + "\n",
                    stderr="",
                )

            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_ok),
                mock.patch("muse_doctor.os.geteuid", return_value=0),
                mock.patch("muse_doctor.shutil.which", return_value="/usr/sbin/runuser"),
                mock.patch("pwd.getpwnam", return_value=fake_pw),
                mock.patch("muse_doctor.subprocess.run", side_effect=_fake_run_missing_dep),
            ):
                items_dep = run_preflight(tg_config=tg_cfg)
            by_dep = {i.name: i for i in items_dep}
            self.assertEqual(by_dep["tg.web_control_worker"].status, "crit")
            self.assertIn("musegadget.link_client", by_dep["tg.web_control_worker"].detail)

            # Unreadable / ImportError under root runuser -> crit
            def _fake_run_fail(cmd, **_kwargs):
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="PermissionError: [Errno 13] Permission denied\n"
                )

            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_ok),
                mock.patch("muse_doctor.os.geteuid", return_value=0),
                mock.patch("muse_doctor.shutil.which", return_value="/usr/sbin/runuser"),
                mock.patch("pwd.getpwnam", return_value=fake_pw),
                mock.patch("muse_doctor.subprocess.run", side_effect=_fake_run_fail),
            ):
                items_fail = run_preflight(tg_config=tg_cfg)
            by_fail = {i.name: i for i in items_fail}
            self.assertEqual(by_fail["tg.web_control_worker"].status, "crit")
            self.assertIn("PermissionError", by_fail["tg.web_control_worker"].detail)

            # Missing OS user in pwd -> warn (no crash) when local import succeeds
            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_ok),
                mock.patch("muse_doctor.os.geteuid", return_value=0),
                mock.patch("muse_doctor.shutil.which", return_value="/usr/sbin/runuser"),
                mock.patch("pwd.getpwnam", side_effect=KeyError("muse-wake-demo")),
            ):
                items_nouser = run_preflight(tg_config=tg_cfg)
            by_nu = {i.name: i for i in items_nouser}
            self.assertEqual(by_nu["tg.web_control_worker"].status, "warn")
            self.assertIn("not found on host", by_nu["tg.web_control_worker"].detail)

    @unittest.skipIf(os.name != "posix", "POSIX non-root local probe checks")
    def test_non_root_local_probe_ok_no_pycache_and_zero_secrets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg, wc_cfg, unit = self._make_configs(root, enable_web=True)
            script_dir = root / "worker_mod"
            script_dir.mkdir()
            script_ok = script_dir / "muse_web_control.py"
            script_ok.write_text("X = 42\n", encoding="utf-8")
            os.chmod(script_ok, 0o644)

            buf = io.StringIO()
            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_ok),
                mock.patch("muse_doctor.os.geteuid", return_value=1000),
                mock.patch("muse_doctor.importlib.util.find_spec", return_value=object()),
                redirect_stdout(buf),
            ):
                rc = doctor_main(
                    [
                        "preflight",
                        "--tg-config",
                        str(tg_cfg),
                        "--wechat-config",
                        str(wc_cfg),
                        "--wechat-python",
                        sys.executable,
                        "--wechat-service-unit",
                        str(unit),
                        "--json",
                    ]
                )
            self.assertEqual(rc, EXIT_OK, msg=buf.getvalue())
            out = buf.getvalue()
            self.assertNotIn("TG_SECRET_TOKEN_DO_NOT_LEAK", out)
            self.assertNotIn("WX_SECRET_TOKEN_DO_NOT_LEAK", out)
            parsed = json.loads(out)
            checks = {c["name"]: c for c in parsed["checks"]}
            self.assertEqual(checks["tg.web_control_worker"]["status"], "ok")
            self.assertEqual(checks["wechat.web_control_worker"]["status"], "ok")
            # Strictly read-only: -B -s + PYTHONDONTWRITEBYTECODE=1 writes zero __pycache__
            self.assertFalse((script_dir / "__pycache__").exists())

            # Broken script failing spec_from_file_location/exec_module -> crit
            script_broken = script_dir / "broken_worker.py"
            script_broken.write_text("raise RuntimeError('import boom')\n", encoding="utf-8")
            os.chmod(script_broken, 0o644)
            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_broken),
                mock.patch("muse_doctor.os.geteuid", return_value=1000),
            ):
                broken_items = run_preflight(tg_config=tg_cfg)
            broken_by = {i.name: i for i in broken_items}
            self.assertEqual(broken_by["tg.web_control_worker"].status, "crit")
            self.assertIn("import boom", broken_by["tg.web_control_worker"].detail)

    @unittest.skipIf(os.name != "posix", "POSIX permission mode checks")
    def test_worker_profile_rejects_surrounding_whitespace_and_newlines(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script_ok = root / "muse_web_control.py"
            script_ok.write_text("X = 1\n", encoding="utf-8")
            os.chmod(script_ok, 0o644)

            for bad_profile in ("muse-wake-a\n", " muse-wake-a ", "\tmuse-wake-a"):
                with self.subTest(bad_profile=bad_profile):
                    acct = types.SimpleNamespace(name="bot-a", web_wake_profile=bad_profile)
                    with mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_ok):
                        item = _check_web_control_worker_access(
                            channel_prefix="tg",
                            worker_python=Path(sys.executable),
                            accounts=[acct],
                        )
                    self.assertEqual(item.status, "crit")
                    self.assertIn("invalid web_wake_profile", item.detail)


class DeployScriptTests(unittest.TestCase):
    DEPLOY_SCRIPT = _REPO_ROOT / "scripts" / "deploy.sh"

    def test_deploy_script_syntax_and_static_safety_invariants(self):
        self.assertTrue(self.DEPLOY_SCRIPT.is_file())
        if os.name == "posix":
            self.assertTrue(os.access(self.DEPLOY_SCRIPT, os.X_OK))

        syntax = subprocess.run(
            ["bash", "-n", str(self.DEPLOY_SCRIPT)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(syntax.returncode, 0, msg=syntax.stderr)

        raw = self.DEPLOY_SCRIPT.read_text(encoding="utf-8")
        # Hard production guardrail: NEVER use --delete anywhere in deploy.sh
        self.assertNotIn("--delete", raw)
        self.assertIn("--chmod=D755,F644", raw)
        # Forward --wechat-python to muse_doctor.py preflight and validate --check before rsync
        self.assertIn("--wechat-python", raw)
        self.assertLess(raw.index("--check"), raw.index('rsync "${RSYNC_BASE_ARGS[@]}"'))

    @unittest.skipIf(os.name != "posix", "POSIX deploy.sh execution tests")
    def test_deploy_script_end_to_end_preserves_host_only_and_guards(self):
        if not shutil.which("rsync"):
            self.skipTest("rsync not installed")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fake_repo = root / "repo"
            target = root / "target"

            # Copy gadget-gateway and scripts into temp repo so we can set source file to 0600 safely
            shutil.copytree(
                _REPO_ROOT / "gadget-gateway",
                fake_repo / "gadget-gateway",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            (fake_repo / "scripts").mkdir(parents=True)
            shutil.copy2(self.DEPLOY_SCRIPT, fake_repo / "scripts" / "deploy.sh")
            # Force source muse_web_control.py to 0600 to prove deploy.sh enforces 0644 on target
            os.chmod(fake_repo / "gadget-gateway" / "muse_web_control.py", 0o600)

            tg_cfg = _write_private_json(
                root / "tg.json",
                {
                    "turn_db": str(root / "turns.sqlite3"),
                    "state_file": str(root / "tg_state.json"),
                    "allowed_user_ids": [12345],
                    "accounts": [
                        {
                            "name": "bot-a",
                            "bot_token": "999999:DEPLOY_SECRET_DO_NOT_LEAK",
                            "socket_path": str(root / "bot-a.sock"),
                            "systemd_unit": "musegadget-bot-a.service",
                        }
                    ],
                },
                mode=0o600,
            )

            # 1. Self-sync guard (--repo == --target) -> rejected
            self_sync = subprocess.run(
                [
                    "bash",
                    str(self.DEPLOY_SCRIPT),
                    "--repo",
                    str(fake_repo),
                    "--target",
                    str(fake_repo),
                    "--tg-config",
                    str(tg_cfg),
                    "--skip-wechat",
                    "--no-restart",
                    "--no-chown",
                    "--tg-python",
                    sys.executable,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(self_sync.returncode, 0)
            self.assertIn("self-sync", self_sync.stderr.lower())

            # 2. --dry-run on nonexistent/empty target -> succeeds and does NOT create target
            dry_target = root / "dry_target"
            dry_proc = subprocess.run(
                [
                    "bash",
                    str(self.DEPLOY_SCRIPT),
                    "--repo",
                    str(fake_repo),
                    "--target",
                    str(dry_target),
                    "--tg-config",
                    str(tg_cfg),
                    "--skip-wechat",
                    "--dry-run",
                    "--tg-python",
                    sys.executable,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(dry_proc.returncode, 0, msg=dry_proc.stdout + dry_proc.stderr)
            self.assertFalse(dry_target.exists())

            # 3. Pre-place host-only sentinel files and a pre-existing 0600 sibling module
            #    in target/gadget-gateway/ to verify deploy.sh repairs synced sibling modes
            #    to 0644 while leaving host-only files completely untouched.
            (target / "gadget-gateway").mkdir(parents=True)
            os.chmod(target / "gadget-gateway", 0o700)
            voice_entry = target / "gadget-gateway" / "voice_entry.py"
            voice_worker = target / "gadget-gateway" / "voice_live_worker.py"
            voice_entry.write_text("# HOST_ONLY_VOICE_ENTRY_SENTINEL\n", encoding="utf-8")
            voice_worker.write_text("# HOST_ONLY_VOICE_WORKER_SENTINEL\n", encoding="utf-8")
            os.chmod(voice_entry, 0o640)
            stale_sibling = target / "gadget-gateway" / "muse_artifacts.py"
            shutil.copy2(fake_repo / "gadget-gateway" / "muse_artifacts.py", stale_sibling)
            os.chmod(stale_sibling, 0o600)

            # Run deploy.sh twice to verify idempotency
            for run_idx in range(2):
                proc = subprocess.run(
                    [
                        "bash",
                        str(self.DEPLOY_SCRIPT),
                        "--repo",
                        str(fake_repo),
                        "--target",
                        str(target),
                        "--tg-config",
                        str(tg_cfg),
                        "--skip-wechat",
                        "--no-restart",
                        "--no-chown",
                        "--tg-python",
                        sys.executable,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    msg=f"run {run_idx} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
                )
                self.assertNotIn("DEPLOY_SECRET_DO_NOT_LEAK", proc.stdout + proc.stderr)

            # Host-only files MUST survive byte-for-byte intact with original mode untouched
            self.assertEqual(
                voice_entry.read_text(encoding="utf-8"),
                "# HOST_ONLY_VOICE_ENTRY_SENTINEL\n",
            )
            self.assertEqual(stat.S_IMODE(voice_entry.stat().st_mode), 0o640)
            self.assertEqual(
                voice_worker.read_text(encoding="utf-8"),
                "# HOST_ONLY_VOICE_WORKER_SENTINEL\n",
            )

            # Permissions enforced: gadget-gateway/ 0755, muse_web_control.py 0644,
            # pre-existing 0600 sibling muse_artifacts.py repaired to 0644, deploy.sh 0755
            self.assertEqual(stat.S_IMODE((target / "gadget-gateway").stat().st_mode), 0o755)
            self.assertEqual(
                stat.S_IMODE((target / "gadget-gateway" / "muse_web_control.py").stat().st_mode),
                0o644,
            )
            self.assertEqual(
                stat.S_IMODE(stale_sibling.stat().st_mode),
                0o644,
            )
            self.assertEqual(
                stat.S_IMODE((target / "scripts" / "deploy.sh").stat().st_mode),
                0o755,
            )
            # tests/ excluded from synced target
            self.assertFalse((target / "gadget-gateway" / "tests").exists())

            # 4. Insecure 0644 config must be rejected with nonzero exit code and no secret leak
            os.chmod(tg_cfg, 0o644)
            bad_cfg_proc = subprocess.run(
                [
                    "bash",
                    str(self.DEPLOY_SCRIPT),
                    "--repo",
                    str(fake_repo),
                    "--target",
                    str(target),
                    "--tg-config",
                    str(tg_cfg),
                    "--skip-wechat",
                    "--no-restart",
                    "--no-chown",
                    "--tg-python",
                    sys.executable,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(bad_cfg_proc.returncode, 0)
            self.assertIn("600", bad_cfg_proc.stderr)
            self.assertNotIn("DEPLOY_SECRET_DO_NOT_LEAK", bad_cfg_proc.stdout + bad_cfg_proc.stderr)

            # 5. Pre-sync --check failure MUST abort BEFORE overwriting $TARGET
            os.chmod(tg_cfg, 0o600)
            broken_cfg = _write_private_json(
                root / "broken_tg.json",
                {"turn_db": str(root / "turns.sqlite3"), "accounts": []},
                mode=0o600,
            )
            marker = fake_repo / "gadget-gateway" / "NEW_UNSYNCED_MARKER.py"
            marker.write_text("# must not reach target on failed --check\n", encoding="utf-8")
            bad_check = subprocess.run(
                [
                    "bash",
                    str(self.DEPLOY_SCRIPT),
                    "--repo",
                    str(fake_repo),
                    "--target",
                    str(target),
                    "--tg-config",
                    str(broken_cfg),
                    "--skip-wechat",
                    "--no-restart",
                    "--no-chown",
                    "--tg-python",
                    sys.executable,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(bad_check.returncode, 0)
            self.assertFalse((target / "gadget-gateway" / "NEW_UNSYNCED_MARKER.py").exists())

            # 6. --dry-run upgrading over a legacy < v3.6.1 target muse_doctor.py MUST NOT invoke
            #    the legacy target muse_doctor.py (which would fail on new CLI flags like --wechat-python).
            marker.unlink()
            legacy_target = root / "legacy_target"
            (legacy_target / "gadget-gateway").mkdir(parents=True)
            legacy_doctor = legacy_target / "gadget-gateway" / "muse_doctor.py"
            legacy_doctor.write_text(
                "import sys; sys.stderr.write('legacy doctor should not run\\n'); raise SystemExit(2)\n",
                encoding="utf-8",
            )
            legacy_dry = subprocess.run(
                [
                    "bash",
                    str(self.DEPLOY_SCRIPT),
                    "--repo",
                    str(fake_repo),
                    "--target",
                    str(legacy_target),
                    "--tg-config",
                    str(tg_cfg),
                    "--skip-wechat",
                    "--dry-run",
                    "--tg-python",
                    sys.executable,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(legacy_dry.returncode, 0, msg=legacy_dry.stdout + legacy_dry.stderr)
            self.assertNotIn("legacy doctor should not run", legacy_dry.stderr)


if __name__ == "__main__":
    unittest.main()
