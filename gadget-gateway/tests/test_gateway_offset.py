#!/usr/bin/env python3
"""Offset-confirmation, inbound-dedup and v3.1.3 P0 regression tests (no sockets).

Contracts under test:
  * reading an update must NOT advance the persisted offset;
  * the offset only moves once every earlier update is durably handled;
  * a failed update blocks the watermark and is retried, never skipped silently;
  * a redelivered update whose turn already exists must not be resubmitted;
  * dedup is keyed by (account, chat_id, message_id) with no time window;
  * processed updates and approval callbacks are deduped durably;
  * reply bodies are persisted per message and redelivered per message.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_GW_DIR = _HERE.parent if (_HERE.parent / 'tg_muse_ondemand_gateway.py').is_file() else _HERE
sys.path.insert(0, str(_GW_DIR))

# Load the gateway under either name so the test works both in the flat review
# package (gw.py) and in the repository layout (tg_muse_ondemand_gateway.py).
gateway_mod = None
for _name in ("tg_muse_ondemand_gateway.py", "gw.py"):
    _path = _GW_DIR / _name
    if _path.is_file():
        _spec = importlib.util.spec_from_file_location("gateway_mod", _path)
        gateway_mod = importlib.util.module_from_spec(_spec)
        sys.modules["gateway_mod"] = gateway_mod
        _spec.loader.exec_module(gateway_mod)
        break
if gateway_mod is None:
    raise RuntimeError("gateway module not found next to this test")

Gateway = gateway_mod.Gateway
GatewayConfig = gateway_mod.GatewayConfig
AccountConfig = gateway_mod.AccountConfig
AccountRuntime = gateway_mod.AccountRuntime
TelegramClient = gateway_mod.TelegramClient
MuseSocketClient = gateway_mod.MuseSocketClient

from muse_delivery import Reply, TaskStore  # noqa: E402


def make_gateway(tmp: str) -> Gateway:
    cfg = GatewayConfig(
        allowed_user_ids={1},
        allowed_chat_ids={1},
        accounts=[],
        state_file=str(Path(tmp) / "state.json"),
        turn_db=str(Path(tmp) / "turns.sqlite3"),
    )
    return Gateway(cfg)


def make_rt(name: str = "demo-account") -> AccountRuntime:
    acc = AccountConfig(
        name=name, bot_token="x", socket_path="/nonexistent",
        systemd_unit="none",
    )
    return AccountRuntime(cfg=acc, tg=TelegramClient("x"), sock=MuseSocketClient("/nonexistent"))


class OffsetConfirmationTest(unittest.TestCase):
    def test_reading_update_does_not_persist_offset(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            g.offsets["demo-account"] = 101
            g._save_state()
            data = json.loads((Path(tmp) / "state.json").read_text())
            self.assertNotIn("demo-account", data["offsets"])

    def test_offset_advances_after_confirmation(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            g.offsets["demo-account"] = 101
            g._inflight_updates["demo-account"] = {100}
            g._confirm_update("demo-account", 100)
            data = json.loads((Path(tmp) / "state.json").read_text())
            self.assertEqual(data["offsets"]["demo-account"], 101)

    def test_out_of_order_completion_waits_for_gap(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            g.offsets["demo-account"] = 102
            g._inflight_updates["demo-account"] = {100, 101}
            g._confirm_update("demo-account", 101)
            self.assertEqual(g._confirmed.get("demo-account", 0), 99)
            g._confirm_update("demo-account", 100)
            self.assertEqual(g._confirmed["demo-account"], 101)

    def test_restart_reloads_confirmation_watermark(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            g.offsets["demo-account"] = 51
            g._inflight_updates["demo-account"] = {50}
            g._confirm_update("demo-account", 50)
            g2 = make_gateway(tmp)
            self.assertEqual(g2.offsets["demo-account"], 51)
            self.assertEqual(g2._confirmed["demo-account"], 50)

    def test_no_watermark_without_any_update(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            g._save_state()
            data = json.loads((Path(tmp) / "state.json").read_text())
            self.assertEqual(data["offsets"], {})

    def test_done_update_is_not_redispatched(self) -> None:
        """P0-1: a completed id above the watermark must be skipped, not re-run."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            g._inflight_updates["demo-account"] = {100, 101}
            g._confirm_update("demo-account", 101)  # 101 done, 100 still in flight
            self.assertIn(101, g._done_updates["demo-account"])
            self.assertEqual(g._confirmed["demo-account"], 99)
            # poll skip condition: done ids are skipped even though > confirmed
            self.assertTrue(101 in g._done_updates["demo-account"])

    def test_failed_update_blocks_watermark_and_retries(self) -> None:
        """P0-2: a failing handler keeps its id as a gap; later confirms cannot pass it."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            rt = make_rt()
            g._inflight_updates["demo-account"] = {100, 101}

            async def boom():
                raise RuntimeError("handler bug")

            asyncio.run(g._guard_update(rt, 100, {"message": {"chat": {"id": 1}}}, boom()))
            # 100 moved to retry, still blocks the watermark
            self.assertIn(100, g._retry_updates["demo-account"])
            self.assertNotIn(100, g._inflight_updates["demo-account"])
            g._confirm_update("demo-account", 101)
            self.assertEqual(g._confirmed.get("demo-account", 0), 99)  # cannot pass 100

    def test_processed_update_dedup_is_durable(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            g._inflight_updates["demo-account"] = {50}
            g._confirm_update("demo-account", 50)
            g2 = make_gateway(tmp)
            self.assertTrue(g2.store.was_processed("demo-account", 50))
            self.assertFalse(g2.store.was_processed("demo-account", 51))


class InboundDedupTest(unittest.TestCase):
    def test_duplicate_message_finds_existing_turn(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            turn_id = g.store.create_turn(
                account="demo-account", session_id=None, session_key="1",
                chat_id=1, thread_id=None, user_tg_msg_id=4242,
            )
            row = g.store.turn_by_user_msg("demo-account", 1, 4242)
            self.assertIsNotNone(row)
            self.assertEqual(row["turn_id"], turn_id)

    def test_duplicate_lookup_is_scoped_by_account_and_chat(self) -> None:
        """P0-3: same message_id in a different chat is NOT a duplicate."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            g.store.create_turn(
                account="demo-account", session_id=None, session_key="1",
                chat_id=1, thread_id=None, user_tg_msg_id=4242,
            )
            self.assertIsNone(g.store.turn_by_user_msg("other", 1, 4242))
            self.assertIsNone(g.store.turn_by_user_msg("demo-account", 2, 4242))
            self.assertIsNone(g.store.turn_by_user_msg("demo-account", 1, 9999))

    def test_duplicate_lookup_has_no_time_window(self) -> None:
        """P0-3: a redelivery after a long outage is still recognised."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            turn_id = g.store.create_turn(
                account="demo-account", session_id=None, session_key="1",
                chat_id=1, thread_id=None, user_tg_msg_id=777,
            )
            g.store.update(turn_id, created_at=time.time() - 7200)
            self.assertIsNotNone(g.store.turn_by_user_msg("demo-account", 1, 777))

    def test_callback_verdict_recorded_once(self) -> None:
        """P0-2 outbox: a verdict needs delivery until it actually reaches Muse;
        only then is a redelivered tap skipped. A crash mid-submit stays pending."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            self.assertTrue(g.store.note_callback("demo-account", "cq-1", "ap-1", "approve"))
            # recorded but not yet submitted -> still needs delivery (re-attempt)
            self.assertTrue(g.store.note_callback("demo-account", "cq-1", "ap-1", "approve"))
            self.assertEqual(len(g.store.pending_callbacks()), 1)
            g.store.mark_callback_submitted("demo-account", "cq-1")
            # now a redelivered tap is skipped, never approves twice
            self.assertFalse(g.store.note_callback("demo-account", "cq-1", "ap-1", "approve"))
            self.assertEqual(g.store.pending_callbacks(), [])


class ReplyPersistenceTest(unittest.TestCase):
    def test_revoked_recipient_gets_neither_legacy_nor_message_replay(self):
        from unittest.mock import AsyncMock, patch
        with tempfile.TemporaryDirectory() as tmp:
            gateway = make_gateway(tmp)
            rt = make_rt()
            gateway.runtimes = [rt]
            try:
                for index in (1, 2):
                    tid = gateway.store.create_turn(account=rt.cfg.name, session_id=None,
                        session_key="1", chat_id=1, thread_id=None, user_tg_msg_id=index)
                    gateway.store.update(tid, status="finished", reply_text="reply")
                    if index == 2:
                        gateway.store.save_reply(rt.cfg.name, tid, Reply("m", "reply", "", True, True))
                rt.cfg.allowed_users = set()
                rt.cfg.allowed_chats = {-456}
                with patch.object(gateway_mod.TelegramNotifier, "publish", new=AsyncMock()) as publish:
                    asyncio.run(gateway._redeliver_pending())
                    publish.assert_not_awaited()
                    # Withheld rows are closed durably and must NOT leak if the user is later re-added
                    rt.cfg.allowed_users = {1}
                    asyncio.run(gateway._redeliver_pending())
                    publish.assert_not_awaited()
                    withheld = [
                        r[0]
                        for r in gateway.store._db.execute(
                            "SELECT kind FROM turn_events WHERE kind='redelivery_withheld_acl'"
                        ).fetchall()
                    ]
                    self.assertEqual(len(withheld), 2)
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    def test_reply_persisted_and_redelivered_per_message(self) -> None:
        """P0-6: bodies are stored per message; a partially delivered turn still
        redelivers the message that never landed."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = TaskStore(str(Path(tmp) / "t.sqlite3"))
            turn_id = store.create_turn(
                account="t", session_id=None, session_key="1",
                chat_id=1, thread_id=None, user_tg_msg_id=1,
            )
            store.save_reply("t", turn_id, Reply("m-1", "第一条", "", True, True))
            store.save_reply("t", turn_id, Reply("m-2", "第二条", "", True, True))
            store.update(turn_id, status="finished")
            store.note_delivered("t", "m-1", turn_id)  # first landed
            rows = store.undelivered_replies()
            self.assertEqual([r["muse_msg_id"] for r in rows], ["m-2"])
            store.note_delivered("t", "m-2", turn_id)
            self.assertEqual(store.undelivered_replies(), [])
            store.close()

    def test_partial_reply_not_marked_delivered(self) -> None:
        """P0-6: a partial is recoverable by the sweep (unsent suffix) but is never
        recorded as delivered until done; once its suffix is sent it leaves the sweep."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = TaskStore(str(Path(tmp) / "t.sqlite3"))
            turn_id = store.create_turn(
                account="t", session_id=None, session_key="1",
                chat_id=1, thread_id=None, user_tg_msg_id=1,
            )
            store.save_reply("t", turn_id, Reply("m-1", "半截正文", "", False, True))
            store.update(turn_id, status="finished")
            # not done, nothing sent yet -> sweep still offers it (no silent loss)
            rows = store.undelivered_replies()
            self.assertEqual([r["muse_msg_id"] for r in rows], ["m-1"])
            self.assertFalse(store.was_delivered("t", "m-1"))
            # leading text sent -> only the unsent suffix remains; full prefix clears it
            store.note_partial_sent("t", "m-1", "半截")
            self.assertEqual(store.undelivered_replies()[0]["sent_prefix"], "半截")
            store.note_partial_sent("t", "m-1", "半截正文")
            self.assertEqual(store.undelivered_replies(), [])
            self.assertFalse(store.was_delivered("t", "m-1"))
            store.close()

    def test_partial_prefix_coordinate_matches_raw_text(self) -> None:
        """P0-3: sent_prefix is stored in raw-text coordinates; a body that no
        longer starts with the sent prefix resets it instead of mis-slicing."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = TaskStore(str(Path(tmp) / "t.sqlite3"))
            turn_id = store.create_turn(
                account="t", session_id=None, session_key="1",
                chat_id=1, thread_id=None, user_tg_msg_id=1,
            )
            store.save_reply("t", turn_id, Reply("m-1", "  abc", "", False, True))
            store.update(turn_id, status="finished")
            store.note_partial_sent("t", "m-1", "abc")  # stripped text actually sent
            row = store.undelivered_replies()[0]
            full = row["text"]
            prefix = row["sent_prefix"]
            # raw body "  abc" does not start with "abc" -> prefix reset, full republish
            self.assertEqual(prefix, "")
            self.assertEqual(full[len(prefix):].strip(), "abc")
            # a matching prefix slices correctly
            store.save_reply("t", turn_id, Reply("m-1", "abcdef", "", False, True))
            store.note_partial_sent("t", "m-1", "abc")
            row = store.undelivered_replies()[0]
            self.assertEqual(row["text"][len(row["sent_prefix"]):], "def")
            store.close()

    def test_partial_leading_whitespace_raw_prefix(self) -> None:
        """P0-6: a body with leading whitespace stores the RAW sent prefix, so the
        suffix slices correctly and a second sweep closes it (no infinite republish)."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = TaskStore(str(Path(tmp) / "t.sqlite3"))
            turn_id = store.create_turn(
                account="t", session_id=None, session_key="1",
                chat_id=1, thread_id=None, user_tg_msg_id=1,
            )
            store.save_reply("t", turn_id, Reply("m-1", "  abc def", "", False, True))
            store.update(turn_id, status="finished")
            # raw prefix (with leading spaces) recorded exactly as stored in text
            store.note_partial_sent("t", "m-1", "  abc")
            row = store.undelivered_replies()[0]
            self.assertEqual(row["sent_prefix"], "  abc")
            self.assertEqual(row["text"][len(row["sent_prefix"]):].strip(), "def")
            # full raw prefix sent -> leaves the sweep, still not "delivered" (not done)
            store.note_partial_sent("t", "m-1", "  abc def")
            self.assertEqual(store.undelivered_replies(), [])
            self.assertFalse(store.was_delivered("t", "m-1"))
            store.close()

    def test_dedup_outbox_state_matrix(self) -> None:
        """P0-1: dedup closes the outbox only when the verdict reached Muse."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            rt = make_rt()
            delivered = [
                {"submit_state": "acked", "status": "submitted"},
                {"submit_state": "acked", "status": "running"},
                {"submit_state": None, "status": "finished"},
                {"submit_state": None, "status": "empty"},
                {"submit_state": None, "status": "resumed"},
            ]
            kept = [
                {"submit_state": "submitting", "status": "submitting"},
                {"submit_state": None, "status": "pending"},
                {"submit_state": "rejected", "status": "failed"},
                {"submit_state": "unknown", "status": "unknown"},
            ]
            for ex in delivered:
                called = []
                ex = dict(ex, turn_id="t-" + str(ex))
                g._close_outbox_if_delivered(rt, ex, lambda tid: called.append(tid))
                self.assertEqual(len(called), 1, f"delivered not closed: {ex}")
            for ex in kept:
                called = []
                ex = dict(ex, turn_id="t-" + str(ex))
                g._close_outbox_if_delivered(rt, ex, lambda tid: called.append(tid))
                self.assertEqual(called, [], f"undelivered wrongly closed: {ex}")

    def test_approval_dedup_id_stable_negative(self) -> None:
        f = gateway_mod.approval_dedup_id
        a0, a0b, a1 = f("cq-1", 0), f("cq-1", 0), f("cq-1", 1)
        self.assertEqual(a0, a0b)
        self.assertNotEqual(a0, a1)
        self.assertLess(a0, 0)
        self.assertLess(a1, 0)
        self.assertNotEqual(f("cq-1", 0), f("cq-2", 0))

    def test_callback_unknown_terminal_is_irreversible(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = TaskStore(str(Path(tmp) / "t.sqlite3"))
            self.assertTrue(store.note_callback("t", "cq-1", "ap-1", "approve",
                                                chat_id=1, msg_id=5, actor="u"))
            store.mark_callback_unknown("t", "cq-1")
            store.mark_callback_submitted("t", "cq-1")  # stale ack cannot reopen/erase warning
            self.assertEqual(len(store.pending_callback_notices()), 1)
            self.assertEqual(store.pending_callbacks(), [])
            self.assertFalse(store.note_callback("t", "cq-1", "ap-1", "approve",
                                                 chat_id=1, msg_id=5, actor="u"))
            store.close()

    def test_confirm_after_exception_does_not_pin_watermark(self) -> None:
        """P0-1: an update already confirmed must never re-enter retry and pin the
        watermark forever (Telegram will not redeliver it)."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            rt = make_rt("demo-account")
            g._inflight_updates.setdefault("demo-account", set()).add(5)
            g._confirm_update("demo-account", 5)  # offset advances past 5
            self.assertEqual(g._confirmed.get("demo-account"), 5)

            async def boom():
                raise RuntimeError("post-confirm turn failure")

            asyncio.run(g._guard_update(rt, 5, {"message": {}}, boom()))
            self.assertNotIn(5, g._retry_updates.get("demo-account", {}))
            # a later confirm still advances; the stale id cannot pin it
            g._inflight_updates.setdefault("demo-account", set()).add(6)
            g._confirm_update("demo-account", 6)
            self.assertEqual(g._confirmed.get("demo-account"), 6)

    def test_failure_count_is_per_account(self) -> None:
        """P1-2: the same upd_id on two accounts must not share a failure count."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            g = make_gateway(tmp)
            rt_a = make_rt("a")
            rt_b = make_rt("b")

            async def boom():
                raise RuntimeError("x")

            asyncio.run(g._guard_update(rt_a, 9, {"message": {}}, boom()))
            asyncio.run(g._guard_update(rt_b, 9, {"message": {}}, boom()))
            self.assertEqual(g._update_failures.get(("a", 9)), 1)
            self.assertEqual(g._update_failures.get(("b", 9)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
