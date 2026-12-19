"""Approval outbox integration tests: real gateway/sweep/SQLite, local fake services."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent if (_HERE.parent / "muse_delivery.py").is_file() else _HERE))
import muse_delivery as ledger
import tg_muse_ondemand_gateway as gw


class ApprovalSweepTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory()) if hasattr(self, "enterContext") else None
        if self.tmp is None:  # Python 3.10
            td = tempfile.TemporaryDirectory()
            self.addCleanup(td.cleanup)
            self.tmp = td.name
        self.now = 10_000.0
        self.use_patch(patch.object(ledger.time, "time", side_effect=lambda: self.now))
        self.cfg = gw.GatewayConfig(
            {1}, {7}, [], state_file=str(Path(self.tmp) / "state.json"),
            turn_db=str(Path(self.tmp) / "turns.sqlite3"),
            allow_legacy_text_approvals=True,
        )
        self.tg = AsyncMock()
        self.sock = AsyncMock()
        self.sock.probe_ready.return_value = (True, "fake")
        self.rt = gw.AccountRuntime(gw.AccountConfig("bot", "unused", "unused", "unused"),
                                    self.tg, self.sock)
        self.start_gateway()
        self.results = []
        self.submits = []
        owner = self

        class FakeMuse:
            def __init__(self, **kwargs):
                self.store, self.turn = kwargs["store"], kwargs["turn_id"]

            async def submit(self, prompt, **kwargs):
                owner.submits.append((self.store.get(self.turn)["user_tg_msg_id"], prompt))
                outcome = owner.results.pop(0) if owner.results else "acked"
                status = {"rejected": "failed", "unknown": "unknown", "acked": "submitted"}[outcome]
                self.store.update(self.turn, status=status, submit_state=outcome)
                return outcome == "acked", outcome

            async def close_tracking(self):
                pass

            async def run(self):
                self.store.update(self.turn, status="finished")
                return "finished"

        self.use_patch(patch.object(gw, "TurnDriver", FakeMuse))

    def use_patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def start_gateway(self):
        self.g = gw.Gateway(self.cfg)
        self.g.runtimes = [self.rt]
        self.addCleanup(self.g.store.close)

    def issue(self, approval_id="approval-tap", *, account="bot", chat_id=7,
              thread_id=9, card=44, ttl_sec=900):
        return self.g.store.register_approval(
            approval_id=approval_id, account=account, chat_id=chat_id,
            thread_id=thread_id, card_message_id=card, ttl_sec=ttl_sec,
        )

    def seed(self, cq="tap", *, account="bot", card=44):
        self.g.store.note_callback(account, cq, "approval-" + cq, "approve",
                                   chat_id=7, thread_id=9, msg_id=card, actor="1")

    def tap(self, cq="tap"):
        return {"id": cq, "from": {"id": 1}, "data": "approve:approval-" + cq,
                "message": {"message_id": 44, "chat": {"id": 7}, "message_thread_id": 9}}

    def row(self, cq="tap"):
        with closing(sqlite3.connect(self.cfg.turn_db)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM callbacks WHERE account='bot' AND callback_query_id=?",
                             (cq,)).fetchone()
            return dict(row) if row is not None else None

    def seed_turn(self, cq, state, status, *, legacy=False, card=44):
        self.seed(cq, card=card)
        turn = self.g.store.create_turn(account="bot", chat_id=7, session_id=None, session_key="7",
                                        thread_id=9, user_tg_msg_id=(card if legacy else
                                                                     gw.approval_dedup_id(cq, 0)))
        self.g.store.update(turn, submit_state=state, status=status)
        return turn

    async def sweep(self):
        await self.g._sweep_pending_callbacks()
        if self.g._handler_tasks:
            await asyncio.gather(*list(self.g._handler_tasks))

    async def test_revoked_actor_cannot_replay_legacy_approval(self):
        self.seed()
        self.rt.cfg.allowed_users = {2}
        self.rt.cfg.allowed_chats = {7}
        await self.sweep()
        self.assertEqual(self.submits, [])
        self.assertEqual(self.row()["submitted"], 3)
        self.assertIsNone(self.row()["claim"])

    async def test_unknown_notice_retries_across_restart_but_verdict_never_replays(self):
        self.seed()
        self.results = ["unknown"]
        self.tg.send_message.side_effect = OSError("fake Telegram unavailable")
        await self.sweep()
        self.assertEqual(len(self.submits), 1)
        row = self.row()
        self.assertEqual(row["submitted"], 2)
        self.assertGreater(row["notice_due"], self.now)
        await self.g._process_callback(self.rt, self.tap())
        await self.sweep()
        self.tg.send_message.assert_awaited_once()
        self.g.store.close()
        self.start_gateway()
        self.now = row["notice_due"]
        self.tg.send_message.side_effect = None
        await self.g._resume_open_turns()
        await self.sweep()
        self.assertIsNone(self.row()["notice_due"])
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(self.tg.send_message.await_count, 2)
        self.assertEqual(self.tg.send_message.await_args.args[0], 7)
        self.assertIn("approval-tap", self.tg.send_message.await_args.args[1])
        self.assertEqual(self.tg.send_message.await_args.kwargs["thread_id"], 9)

    async def test_rejected_retries_are_bounded_and_duplicate_taps_respect_backoff(self):
        self.issue("approval-tap")
        self.results = ["rejected"] * ledger.CALLBACK_MAX_ATTEMPTS
        # A real fresh callback and subsequent sweeps share the same budget.
        await self.g._process_callback(self.rt, self.tap())
        for index in range(1, ledger.CALLBACK_MAX_ATTEMPTS):
            row = self.row()
            self.assertEqual(row["attempt"], index)
            self.assertEqual(row["next_check"] - self.now, ledger.CALLBACK_RETRY_BASE * 2 ** (index-1))
            await self.g._process_callback(self.rt, self.tap())
            self.now = row["next_check"] - 1
            await self.sweep()
            self.assertEqual(len(self.submits), index)
            self.now += 1
            await self.sweep()
        self.assertEqual(self.row()["submitted"], 3)
        self.assertIsNone(self.row()["notice_due"])
        await self.g._process_callback(self.rt, self.tap())
        self.now += 86400
        await self.sweep()
        self.assertEqual([k for k, _ in self.submits],
                         [gw.approval_dedup_id("tap", i) for i in range(ledger.CALLBACK_MAX_ATTEMPTS)])
        self.tg.send_message.assert_awaited_once()
        self.assertIn("已停止自动重试", self.tg.send_message.await_args.args[1])

    async def test_distinct_callback_ids_for_same_approval_submit_once(self):
        self.issue("approval-shared")
        first = self.tap("click-1")
        first["data"] = "approve:approval-shared"
        second = self.tap("click-2")
        second["data"] = "approve:approval-shared"
        await self.g._process_callback(self.rt, first)
        await self.g._process_callback(self.rt, second)
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(len(self.g.store.pending_callbacks()), 0)
        self.assertIsNone(self.row("click-2"))

    async def test_conflicting_verdict_for_same_approval_is_ignored(self):
        self.issue("approval-shared")
        approve = self.tap("click-approve")
        approve["data"] = "approve:approval-shared"
        deny = self.tap("click-deny")
        deny["data"] = "deny:approval-shared"
        await self.g._process_callback(self.rt, approve)
        await self.g._process_callback(self.rt, deny)
        self.assertEqual(len(self.submits), 1)
        self.assertIn("verdict: approve", self.submits[0][1])
        self.assertIsNone(self.row("click-deny"))

    def test_concurrent_callback_records_share_approval_idempotency(self):
        other = ledger.TaskStore(self.cfg.turn_db)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)

        def record(store, callback_id):
            barrier.wait()
            return store.note_callback("bot", callback_id, "approval-shared", "approve",
                                       chat_id=7, thread_id=9, msg_id=44, actor="1")

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda item: record(*item), [
                (self.g.store, "click-1"), (other, "click-2"),
            ]))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(len(self.g.store.pending_callbacks()), 1)

    async def test_wake_failure_before_turn_creation_consumes_budget(self):
        self.seed()
        self.sock.probe_ready.side_effect = TimeoutError("offline fake")
        for i in range(ledger.CALLBACK_MAX_ATTEMPTS):
            await self.sweep()
            if i + 1 < ledger.CALLBACK_MAX_ATTEMPTS:
                self.now = self.row()["next_check"]
        self.assertEqual(self.submits, [])
        self.assertEqual(self.row()["submitted"], 3)
        self.assertEqual(self.sock.probe_ready.await_count, ledger.CALLBACK_MAX_ATTEMPTS)
        self.tg.send_message.assert_awaited_once()

    async def test_expired_worker_cannot_insert_turn_after_retry_is_claimed(self):
        self.seed()
        old = self.g.store.advance_callback("bot", "tap")
        # A different DB connection acting as a recovering gateway instance.
        other = ledger.TaskStore(self.cfg.turn_db)
        self.addCleanup(other.close)
        self.now += ledger.CALLBACK_CLAIM_LEASE
        self.assertIsNone(other.advance_callback("bot", "tap"))
        self.now = self.row()["next_check"]
        new = other.advance_callback("bot", "tap")
        self.assertNotEqual(old["claim"], new["claim"])
        with self.assertRaises(ledger.StaleCallbackClaim):
            self.g.store.create_turn(account="bot", chat_id=7, session_id=None, session_key="7",
                                     thread_id=9, user_tg_msg_id=old["dedup_id"],
                                     callback_claim=("tap", old["claim"]))
        self.g.store.advance_callback("bot", "tap", finished_claim=old["claim"])
        self.assertEqual(self.row()["claim"], new["claim"])

    async def test_duplicate_note_delivered_rolls_back_before_claim_write(self):
        self.seed()
        claim = self.g.store.advance_callback("bot", "tap")
        self.assertTrue(self.g.store.note_delivered("bot", "m-dup", "turn-dup"))
        self.assertFalse(self.g.store.note_delivered("bot", "m-dup", "turn-dup"))
        # Would raise "cannot start a transaction within a transaction" if the
        # duplicate insert left an implicit transaction open.
        turn = self.g.store.create_turn(
            account="bot", chat_id=7, session_id=None, session_key="7",
            thread_id=9, user_tg_msg_id=claim["dedup_id"],
            callback_claim=("tap", claim["claim"]),
        )
        self.assertEqual(self.g.store.get(turn)["user_tg_msg_id"], claim["dedup_id"])
        self.g.store.advance_callback("bot", "tap", finished_claim=claim["claim"])
        self.assertEqual(self.row()["claim"], None)

    async def test_write_execute_and_commit_failures_rollback_before_claim_write(self):
        self.seed("execute")
        execute_claim = self.g.store.advance_callback("bot", "execute")
        execute_existing = self.g.store.create_turn(
            account="bot", chat_id=7, session_id=None, session_key="7",
            thread_id=9, user_tg_msg_id=100,
        )
        self.g.store._db.execute(
            "CREATE TRIGGER fail_turn_update BEFORE UPDATE ON turns "
            "BEGIN SELECT RAISE(ABORT, 'injected execute failure'); END"
        )
        self.g.store._db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.g.store.update(execute_existing, status="running")
        self.assertFalse(self.g.store._db.in_transaction)
        self.g.store._db.execute("DROP TRIGGER fail_turn_update")
        self.g.store._db.commit()
        execute_turn = self.g.store.create_turn(
            account="bot", chat_id=7, session_id=None, session_key="7",
            thread_id=9, user_tg_msg_id=execute_claim["dedup_id"],
            callback_claim=("execute", execute_claim["claim"]),
        )
        self.assertEqual(self.g.store.get(execute_turn)["user_tg_msg_id"], execute_claim["dedup_id"])

        self.seed("commit")
        commit_claim = self.g.store.advance_callback("bot", "commit")
        def deny_commit(action, arg1, arg2, dbname, source):
            if action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        self.g.store._db.set_authorizer(deny_commit)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                self.g.store.note_delivered("bot", "commit-fail", "turn-commit")
        finally:
            self.g.store._db.set_authorizer(None)
        commit_turn = self.g.store.create_turn(
            account="bot", chat_id=7, session_id=None, session_key="7",
            thread_id=9, user_tg_msg_id=commit_claim["dedup_id"],
            callback_claim=("commit", commit_claim["claim"]),
        )
        self.assertEqual(self.g.store.get(commit_turn)["user_tg_msg_id"], commit_claim["dedup_id"])

    async def test_overlapping_sweeps_and_foreground_tap_have_one_dispatch(self):
        self.issue("approval-tap")
        self.seed()
        gate = asyncio.Event()
        entered = asyncio.Event()

        async def delayed_probe():
            entered.set()
            await gate.wait()
            return True, "fake"

        self.sock.probe_ready.side_effect = delayed_probe
        await self.g._sweep_pending_callbacks()
        await asyncio.wait_for(entered.wait(), 2)
        self.now += ledger.CALLBACK_CLAIM_LEASE + 1
        await asyncio.gather(self.g._sweep_pending_callbacks(), self.g._process_callback(self.rt, self.tap()))
        self.assertEqual(self.row()["attempt"], 0)
        gate.set()
        await asyncio.gather(*list(self.g._handler_tasks))
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(self.row()["submitted"], 1)

    async def test_sweep_state_matrix_and_legacy_dedup(self):
        for i, (state, status) in enumerate([("acked", "failed"), ("pending", "finished"),
                                             ("acked", "running")]):
            self.seed_turn(str(i), state, status, legacy=(i == 0), card=60+i)
        self.seed_turn("flying", "pending", "submitting", card=63)
        self.seed_turn("failed", "pending", "failed", card=64)
        self.seed_turn("ambiguous", "unknown", "failed", card=65)
        self.seed("fresh", card=66)
        await self.sweep()
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(self.row("fresh")["submitted"], 1)
        self.assertEqual([self.row(str(i))["submitted"] for i in range(3)], [1, 1, 1])
        self.assertEqual(self.row("flying")["submitted"], 0)
        self.assertGreater(self.row("flying")["next_check"], self.now)
        self.assertEqual([self.row(k)["submitted"] for k in ("failed", "ambiguous")], [2, 2])
        self.assertEqual(self.tg.send_message.await_count, 2)

    async def test_fairness_past_full_page_of_stalled_and_disabled_rows(self):
        # Account filtering plus due-time rotation, not a perpetual oldest-100 page.
        for i in range(101):
            self.seed("gone-" + str(i), account="disabled")
        for i in range(100):
            self.seed_turn(str(i), "pending", "submitting", card=100+i)
        self.now += 1
        self.seed("fresh", card=321)
        await self.sweep()
        self.assertFalse(self.submits)
        await self.sweep()
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(self.row("fresh")["submitted"], 1)

    async def test_resume_starts_tracked_live_driver_before_slow_telegram_notice(self):
        # A blocked Telegram send must not create a gap for an acknowledged turn.
        live = self.g.store.create_turn(account="bot", session_id=None, session_key="7",
                                        chat_id=7, thread_id=None, user_tg_msg_id=700)
        self.g.store.update(live, submit_state="acked", status="running")
        self.seed_turn("hazard", "unknown", "unknown", card=701)
        self.rt.hub = object()
        attached, sending, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def drive(driver, rt):
            self.assertIn(asyncio.current_task(), self.g._handler_tasks)
            attached.set()
            await release.wait()

        async def slow_send(*args, **kwargs):
            sending.set()
            await release.wait()
            return {"message_id": 42}

        self.tg.send_message.side_effect = slow_send
        with patch.object(self.g, "_drive_resumed", side_effect=drive):
            start = asyncio.create_task(self.g._resume_open_turns())
            try:
                await asyncio.wait_for(asyncio.gather(attached.wait(), sending.wait()), 2)
                self.assertFalse(start.done())
                self.assertEqual(self.g.store.get(live)["status"], "resumed")
            finally:
                release.set()
                await start
                if self.g._handler_tasks:
                    await asyncio.gather(*list(self.g._handler_tasks))
        self.tg.send_message.assert_awaited_once()

    async def test_expired_claim_with_unacknowledged_turn_only_warns(self):
        self.seed()
        claim = self.g.store.advance_callback("bot", "tap")
        self.g.store.create_turn(account="bot", chat_id=7, session_id=None, session_key="7",
                                 thread_id=9, user_tg_msg_id=claim["dedup_id"],
                                 callback_claim=("tap", claim["claim"]))
        self.now += ledger.CALLBACK_CLAIM_LEASE
        await self.sweep()
        self.assertFalse(self.submits)
        self.assertEqual(self.row()["submitted"], 2)
        self.assertEqual(self.g.store.count_open("bot"), 0)
        self.tg.send_message.assert_awaited_once()

    async def test_claim_renewal_runs_while_redelivery_blocks_past_lease(self):
        self.seed()
        claim = self.g.store.advance_callback("bot", "tap")
        self.g._callback_claims["bot", "tap"] = claim["claim"]
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_redelivery():
            entered.set()
            await release.wait()

        with patch.object(gw, "CALLBACK_CLAIM_RENEW_SEC", 0.01):
            blocker = asyncio.create_task(slow_redelivery())
            renewal = asyncio.create_task(self.g._callback_claim_renewal_loop())
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.now += ledger.CALLBACK_CLAIM_LEASE + 1
                await asyncio.sleep(0.05)  # renewal tick while redelivery is blocked
                other = ledger.TaskStore(self.cfg.turn_db)
                try:
                    self.assertIsNone(other.advance_callback("bot", "tap"))
                finally:
                    other.close()
                self.assertEqual(self.row()["claim"], claim["claim"])
            finally:
                release.set()
                self.g.stop_event.set()
                await asyncio.gather(blocker, renewal)

    async def test_startup_snapshot_cannot_overwrite_new_ack(self):
        turn = self.seed_turn("pending", "pending", "submitting")
        snapshot = self.g.store.get(turn)
        self.g.store.update(turn, submit_state="acked", status="finished")
        with patch.object(self.g.store, "open_turns", return_value=[snapshot]):
            await self.g._resume_open_turns()
        self.assertEqual(self.g.store.get(turn)["status"], "finished")
        self.assertEqual(self.row("pending")["submitted"], 1)
        self.tg.send_message.assert_not_awaited()

    async def test_post_ack_meta_write_failure_closes_driver_and_never_replays(self):
        self.seed()
        update = self.g.store.update
        def fail_meta(turn, **fields):
            if "meta" in fields:
                raise sqlite3.OperationalError("test post-ACK write failure")
            return update(turn, **fields)
        with patch.object(self.g.store, "update", side_effect=fail_meta), \
             patch.object(gw.TurnDriver, "close_tracking", new_callable=AsyncMock) as closed:
            await self.sweep()
            closed.assert_awaited_once()
        self.assertEqual(self.row()["submitted"], 1)
        await self.sweep()
        self.assertEqual(len(self.submits), 1)

    async def test_old_terminal_unknowns_migrate_without_replay_or_bulk_warnings(self):
        old = str(Path(self.tmp) / "old.db")
        with closing(sqlite3.connect(old)) as db, db:
            db.execute("CREATE TABLE callbacks (account TEXT, callback_query_id TEXT, approval_id TEXT,"
                       " verdict TEXT, ts REAL, submitted INTEGER, chat_id INTEGER,"
                       " PRIMARY KEY(account,callback_query_id))")
            db.execute("INSERT INTO callbacks VALUES ('bot','old','a','deny',1,2,7)")
        migrated = ledger.TaskStore(old)
        self.addCleanup(migrated.close)
        self.assertEqual(migrated.pending_callbacks(), [])
        self.assertEqual(migrated.pending_callback_notices(), [])
        self.assertFalse(migrated.note_callback("bot", "old", "a", "deny"))


    def test_concurrent_same_callback_id_consumption_has_single_winner(self):
        self.issue("approval-same-cq")
        other = ledger.TaskStore(self.cfg.turn_db)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)

        def consume(store):
            barrier.wait()
            return store.consume_approval_callback(
                account="bot", callback_query_id="same-cq", approval_id="approval-same-cq",
                verdict="approve", chat_id=7, thread_id=9, msg_id=44, actor="1",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(consume, [self.g.store, other]))
        self.assertEqual(sorted(r.first_claim for r in results), [False, True])
        self.assertEqual(len(self.g.store.pending_callbacks()), 1)

    def test_concurrent_distinct_callback_ids_consumption_has_single_winner(self):
        self.issue("approval-distinct-cq")
        other = ledger.TaskStore(self.cfg.turn_db)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)

        def consume(store, cq_id):
            barrier.wait()
            return store.consume_approval_callback(
                account="bot", callback_query_id=cq_id, approval_id="approval-distinct-cq",
                verdict="approve", chat_id=7, thread_id=9, msg_id=44, actor="1",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda item: consume(*item), [
                (self.g.store, "cq-a"), (other, "cq-b"),
            ]))
        self.assertEqual(sorted(r.first_claim for r in results), [False, True])
        self.assertEqual(len(self.g.store.pending_callbacks()), 1)


if __name__ == "__main__":
    unittest.main()
