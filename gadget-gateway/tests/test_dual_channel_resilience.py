"""Dual-channel resilience, crash recovery, duplicate suppression & Telegram legacy regression tests.

Covers:
  * Dual-channel (Telegram + WeChat) concurrent operation against a shared SQLite
    ledger: session isolation, cross-channel open-turn accounting, no cross-channel
    reply/delivery corruption.
  * Abrupt process crash recovery (simulated SIGKILL / os._exit mid-turn and
    mid-outbox), followed by restart recovery and idempotent replay.
  * Duplicate message delivery suppression across both Telegram and WeChat.
  * Telegram legacy functionality regressions: offset confirmation watermarks,
    partial/full reply delivery, /sleep command gating, and open-turn accounting
    in _idle_watchdog.
"""

from __future__ import annotations

import asyncio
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
from unittest.mock import AsyncMock

_HERE = Path(__file__).resolve().parent
_GW_DIR = _HERE.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from channel_models import DeliveryStatus, InboundEventStatus  # noqa: E402
import muse_delivery as ledger  # noqa: E402
import tg_muse_ondemand_gateway as gw_mod  # noqa: E402


def _make_gateway(root: Path, *, account_name: str = "shared-muse") -> tuple[gw_mod.Gateway, gw_mod.AccountRuntime]:
    acc = gw_mod.AccountConfig(
        name=account_name,
        bot_token="123:FAKE",
        socket_path=str(root / "muse.sock"),
        systemd_unit="shared-muse.service",
        idle_timeout_sec=10,
        start_cmd=["true"],
        stop_cmd=["true"],
        is_active_cmd=["true"],
    )
    cfg = gw_mod.GatewayConfig(
        allowed_user_ids={1001},
        allowed_chat_ids={1001},
        accounts=[acc],
        state_file=str(root / "state.json"),
        turn_db=str(root / "turns.sqlite3"),
        watchdog_interval_sec=0.05,
    )
    gateway = gw_mod.Gateway(cfg)
    rt = gw_mod.AccountRuntime(
        cfg=acc,
        tg=gw_mod.TelegramClient("123:FAKE"),
        sock=gw_mod.MuseSocketClient(acc.socket_path),
    )
    gateway.runtimes = [rt]
    return gateway, rt


class DualChannelResilienceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="dual-channel-resilience-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    async def test_concurrent_telegram_and_wechat_shared_ledger_isolation(self) -> None:
        db_path = self.root / "turns.sqlite3"
        tg_store = ledger.TaskStore(db_path)
        with tg_store._lock:
            tg_store._db.execute("PRAGMA journal_mode=WAL")
        wx_store = ledger.TaskStore(db_path)
        self.addCleanup(tg_store.close)
        self.addCleanup(wx_store.close)

        account = "shared-muse"

        async def run_telegram_turns() -> list[str]:
            turn_ids = []
            for i in range(15):
                tid = tg_store.create_turn(
                    account=account,
                    session_id=None,
                    session_key="1001",
                    chat_id=1001,
                    thread_id=None,
                    user_tg_msg_id=100 + i,
                )
                tg_store.update(tid, submit_state="acked", status="running")
                # Same muse_msg_id as WeChat to verify complete table isolation
                tg_store.save_reply(
                    account,
                    tid,
                    ledger.Reply(f"shared-muse-msg-{i}", f"TG-answer-{i}", "", True, True),
                    channel="telegram",
                )
                turn_ids.append(tid)
                await asyncio.sleep(0)
            return turn_ids

        async def run_wechat_turns() -> list[str]:
            turn_ids = []
            for i in range(15):
                ev_id = f"wx-event-{i}"
                self.assertTrue(
                    wx_store.record_inbound_event(
                        channel="wechat",
                        account=account,
                        external_event_id=ev_id,
                        external_message_id=f"{100 + i}",
                        cursor=f"cur-{i}",
                        payload={"text": f"wx-q-{i}"},
                    )
                )
                tid = wx_store.create_channel_turn(
                    channel="wechat",
                    account=account,
                    session_id=f"wechat-side-{i}",
                    session_key=f"wechat:{account}:wx-user-1",
                    external_chat_id="1001",
                    external_message_id=f"{100 + i}",
                )
                wx_store.update(tid, submit_state="acked", status="running")
                wx_store.save_reply(
                    account,
                    tid,
                    ledger.Reply(f"shared-muse-msg-{i}", f"WX-answer-{i}", "", True, True),
                    channel="wechat",
                )
                turn_ids.append(tid)
                await asyncio.sleep(0)
            return turn_ids

        tg_ids, wx_ids = await asyncio.gather(run_telegram_turns(), run_wechat_turns())

        # Zero session or turn ID overlap
        self.assertEqual(len(set(tg_ids) & set(wx_ids)), 0)

        # Open turns are channel-scoped when filtered, and aggregated by count_open
        self.assertEqual(len(tg_store.open_turns(account=account, channel="telegram")), 15)
        self.assertEqual(len(wx_store.open_turns(account=account, channel="wechat")), 15)
        self.assertEqual(tg_store.count_open(account), 30)
        self.assertEqual(wx_store.count_open(account), 30)

        # Marking Telegram delivered does NOT affect WeChat delivery state
        for i, (tg_tid, wx_tid) in enumerate(zip(tg_ids, wx_ids)):
            msg_id = f"shared-muse-msg-{i}"
            self.assertTrue(tg_store.note_delivered(account, msg_id, tg_tid, channel="telegram"))
            self.assertFalse(wx_store.was_delivered(account, msg_id, channel="wechat"))
            self.assertEqual(tg_store.load_replies(tg_tid, channel="telegram")[0]["text"], f"TG-answer-{i}")
            self.assertEqual(wx_store.load_replies(wx_tid, channel="wechat")[0]["text"], f"WX-answer-{i}")
            tg_store.update(tg_tid, status="finished")
            wx_store.update(wx_tid, status="finished")

        # After closing Telegram turns, WeChat replies still appear in WeChat's undelivered sweep
        self.assertEqual(tg_store.count_open(account), 0)
        self.assertEqual(tg_store.undelivered_replies(), [])
        wx_pending = wx_store.undelivered_channel_replies("wechat")
        self.assertEqual(len(wx_pending), 15)
        self.assertTrue(all(r["text"].startswith("WX-answer-") for r in wx_pending))

    def test_abrupt_process_crash_mid_turn_and_mid_outbox_recovers_idempotently(self) -> None:
        """Simulate abrupt SIGKILL/os._exit(137) mid-turn and mid-outbox, then recover."""
        db_path = self.root / "crash_recovery.sqlite3"
        crash_script = """
import os, sys
import muse_delivery as ledger
from channel_models import DeliveryStatus

db_path = sys.argv[1]
store = ledger.TaskStore(db_path)
store._db.execute("PRAGMA journal_mode=WAL")

# 1. WeChat inbound event claimed as 'processing' when process dies
store.record_inbound_event(
    channel="wechat", account="shared", external_event_id="wx-ev-crash",
    external_message_id="wx-msg-crash", cursor="cur-99", payload={"text": "hello"},
)
assert store.mark_inbound_processing("wechat", "shared", "wx-ev-crash")

# Also an already-processed event that must NOT be reset
store.record_inbound_event(
    channel="wechat", account="shared", external_event_id="wx-ev-done",
    external_message_id="wx-msg-done", cursor="cur-98", payload={"text": "old"},
)
assert store.mark_inbound_processed("wechat", "shared", "wx-ev-done")

# 2. Active acked Telegram turn with partial reply already sent
tg_tid = store.create_turn(
    account="shared", session_id=None, session_key="1001",
    chat_id=1001, thread_id=None, user_tg_msg_id=777,
)
store.update(tg_tid, submit_state="acked", status="finished")
store.save_reply(
    "shared", tg_tid, ledger.Reply("tg-m-part", "Part 1. Part 2 unsent.", "", True, True)
)
store.note_partial_sent("shared", "tg-m-part", "Part 1. ")

# 3. Active acked WeChat turn with partial reply + pending & delivered outbox chunks
wx_tid = store.create_channel_turn(
    channel="wechat", account="shared", session_id="wx-side-crash",
    session_key="wechat:shared:u1", external_chat_id="u1", external_message_id="wx-msg-active",
)
store.update(wx_tid, submit_state="acked", status="running")
store.save_reply(
    "shared", wx_tid, ledger.Reply("wx-m-part", "WX-chunk-0|WX-chunk-1", "", True, True),
    channel="wechat",
)
store.note_partial_sent("shared", "wx-m-part", "WX-chunk-0|", channel="wechat")

store.record_outbound_delivery(
    channel="wechat", account="shared", destination="u1",
    muse_msg_id="wx-m-part", turn_id=wx_tid, idempotency_key="wx-key-crash",
    chunk_index=0, payload_text="WX-chunk-0|",
)
store.update_outbound_delivery(
    "wechat", "shared", "u1", "wx-key-crash", 0,
    status=DeliveryStatus.DELIVERED, attempts=1, receipt_id="rcpt-0",
)
store.record_outbound_delivery(
    channel="wechat", account="shared", destination="u1",
    muse_msg_id="wx-m-part", turn_id=wx_tid, idempotency_key="wx-key-crash",
    chunk_index=1, payload_text="WX-chunk-1",
)

# Abrupt termination simulating SIGKILL (no close, no Python cleanup)
os._exit(137)
"""
        env = dict(os.environ)
        env["PYTHONPATH"] = str(_GW_DIR)
        proc = subprocess.run(
            [sys.executable, "-c", crash_script, str(db_path)],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 137)

        # Restart recovery with a fresh TaskStore
        recovered = ledger.TaskStore(db_path)
        self.addCleanup(recovered.close)

        health = recovered.database_health(channel="wechat", account="shared")
        self.assertEqual(health["integrity"], ["ok"])

        # Reset processing WeChat inbound events -> only the crashed one returns to pending
        reset_count = recovered.reset_inbound_processing(channel="wechat", account="shared")
        self.assertEqual(reset_count, 1)
        pending_in = recovered.pending_inbound_events(channel="wechat", account="shared")
        self.assertEqual([r["external_event_id"] for r in pending_in], ["wx-ev-crash"])
        self.assertEqual(
            recovered.get_inbound_event("wechat", "shared", "wx-ev-done")["status"],
            "processed",
        )

        # Open WeChat turn recovers via CAS recover_turn_status
        wx_open = recovered.open_turns(account="shared", channel="wechat")
        self.assertEqual(len(wx_open), 1)
        self.assertTrue(recovered.recover_turn_status(wx_open[0], "resumed"))
        # Stale snapshot cannot overwrite newer transition
        self.assertFalse(recovered.recover_turn_status(wx_open[0], "unknown"))
        self.assertEqual(recovered.get(wx_open[0]["turn_id"])["status"], "resumed")

        # Telegram partial reply surfaces ONLY the unsent suffix
        tg_undeliv = recovered.undelivered_replies()
        self.assertEqual(len(tg_undeliv), 1)
        prefix = tg_undeliv[0]["sent_prefix"]
        self.assertEqual(prefix, "Part 1. ")
        self.assertEqual(tg_undeliv[0]["text"][len(prefix):], "Part 2 unsent.")

        # Outbox recovery: chunk 0 remains delivered (idempotent replay never resets it),
        # chunk 1 remains pending for retry
        self.assertFalse(
            recovered.record_outbound_delivery(
                channel="wechat", account="shared", destination="u1",
                idempotency_key="wx-key-crash", chunk_index=0,
                status=DeliveryStatus.PENDING, payload_text="WX-chunk-0|",
            )
        )
        chunk0 = recovered.get_outbound_delivery("wechat", "shared", "u1", "wx-key-crash", 0)
        self.assertEqual(chunk0["status"], "delivered")
        self.assertEqual(chunk0["receipt_id"], "rcpt-0")

        pending_out = recovered.pending_outbound_deliveries(channel="wechat", account="shared")
        self.assertEqual(len(pending_out), 1)
        self.assertEqual(pending_out[0]["chunk_index"], 1)
        self.assertEqual(pending_out[0]["payload_text"], "WX-chunk-1")

    def test_duplicate_message_delivery_suppression_across_both_channels(self) -> None:
        db_path = self.root / "dedup.sqlite3"
        store = ledger.TaskStore(db_path)

        # Telegram: processed update + inbound turn + outbound reply dedup
        store.note_processed("shared", 4001)
        self.assertTrue(store.was_processed("shared", 4001))
        tg_tid = store.create_turn(
            account="shared", session_id=None, session_key="1001",
            chat_id=1001, thread_id=None, user_tg_msg_id=88,
        )
        self.assertEqual(store.turn_by_user_msg("shared", 1001, 88)["turn_id"], tg_tid)
        self.assertIsNone(store.turn_by_user_msg("shared", 2002, 88))
        self.assertTrue(store.note_delivered("shared", "muse-reply-1", tg_tid, channel="telegram"))
        self.assertFalse(store.note_delivered("shared", "muse-reply-1", tg_tid, channel="telegram"))

        # Telegram callback dedup: duplicate tap does not reset submitted verdict
        self.assertTrue(
            store.note_callback("shared", "cq-dup-1", "appr-9", "approve", chat_id=1001, msg_id=88)
        )
        store.mark_callback_submitted("shared", "cq-dup-1")
        self.assertFalse(
            store.note_callback("shared", "cq-dup-1", "appr-9", "approve", chat_id=1001, msg_id=88)
        )

        # WeChat: inbound event + channel turn + channel delivery + outbound outbox dedup
        self.assertTrue(
            store.record_inbound_event(
                channel="wechat", account="shared", external_event_id="wx-ev-dup",
                external_message_id="wx-msg-88", payload={"text": "ping"},
            )
        )
        self.assertFalse(
            store.record_inbound_event(
                channel="wechat", account="shared", external_event_id="wx-ev-dup",
                external_message_id="wx-msg-88", payload={"text": "ping"},
            )
        )
        wx_tid1 = store.create_channel_turn(
            channel="wechat", account="shared", session_id="wx-side",
            session_key="wechat:shared:u1", external_chat_id="u1",
            external_message_id="wx-msg-88",
        )
        wx_tid2 = store.create_channel_turn(
            channel="wechat", account="shared", session_id="wx-side",
            session_key="wechat:shared:u1", external_chat_id="u1",
            external_message_id="wx-msg-88",
        )
        self.assertEqual(wx_tid1, wx_tid2)
        self.assertTrue(store.note_delivered("shared", "muse-reply-1", wx_tid1, channel="wechat"))
        self.assertFalse(store.note_delivered("shared", "muse-reply-1", wx_tid1, channel="wechat"))
        self.assertTrue(
            store.record_outbound_delivery(
                channel="wechat", account="shared", destination="u1",
                idempotency_key="out-dup", chunk_index=0, payload_text="hi",
            )
        )
        self.assertFalse(
            store.record_outbound_delivery(
                channel="wechat", account="shared", destination="u1",
                idempotency_key="out-dup", chunk_index=0, payload_text="hi",
            )
        )
        store.close()

        # Verify dedup survives restart
        reopened = ledger.TaskStore(db_path)
        self.addCleanup(reopened.close)
        self.assertTrue(reopened.was_processed("shared", 4001))
        self.assertTrue(reopened.was_delivered("shared", "muse-reply-1", channel="telegram"))
        self.assertTrue(reopened.was_delivered("shared", "muse-reply-1", channel="wechat"))
        self.assertFalse(
            reopened.record_inbound_event(
                channel="wechat", account="shared", external_event_id="wx-ev-dup",
                external_message_id="wx-msg-88",
            )
        )
        self.assertEqual(
            reopened.create_channel_turn(
                channel="wechat", account="shared", session_id="wx-side",
                session_key="wechat:shared:u1", external_chat_id="u1",
                external_message_id="wx-msg-88",
            ),
            wx_tid1,
        )

    async def test_telegram_legacy_offsets_sleep_and_open_turn_watchdog(self) -> None:
        g, rt = _make_gateway(self.root)
        self.addCleanup(g.store.close)
        sent: list[str] = []

        async def fake_send(chat_id, text, **kwargs):
            sent.append(text)
            return {"ok": True, "result": {"message_id": len(sent)}}

        rt.tg.send_message = fake_send
        rt.sleep_now = AsyncMock(side_effect=[True, False])

        # 1. Offset confirmation watermark regression
        g.offsets[rt.cfg.name] = 202
        g._inflight_updates[rt.cfg.name] = {200, 201}
        g._confirm_update(rt.cfg.name, 201)
        self.assertEqual(g._confirmed.get(rt.cfg.name, 0), 199)
        g._confirm_update(rt.cfg.name, 200)
        self.assertEqual(g._confirmed[rt.cfg.name], 201)
        state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["offsets"][rt.cfg.name], 202)

        # 2. /sleep blocked while in_flight > 0
        rt.in_flight = 1
        handled = await g._handle_command(rt, "/sleep", 1001, None, 10)
        self.assertTrue(handled)
        rt.sleep_now.assert_not_awaited()
        self.assertIn("进行中", sent[-1])

        # 3. /sleep executes when in_flight == 0 (awake -> stopped, then already asleep)
        rt.in_flight = 0
        await g._handle_command(rt, "/sleep", 1001, None, 11)
        self.assertEqual(rt.sleep_now.await_count, 1)
        self.assertIn("立即休眠", sent[-1])

        await g._handle_command(rt, "/sleep", 1001, None, 12)
        self.assertEqual(rt.sleep_now.await_count, 2)
        self.assertIn("本来就处于休眠", sent[-1])

        # 4. Open-turn accounting across channels protects shared Muse from idle sleep
        wx_tid = g.store.create_channel_turn(
            channel="wechat",
            account=rt.cfg.name,
            session_id="wx-active-side",
            session_key=f"wechat:{rt.cfg.name}:u1",
            external_chat_id="u1",
            external_message_id="wx-keepalive-1",
        )
        g.store.update(wx_tid, submit_state="acked", status="running")
        # Unknown turn must NOT keep Muse awake
        unk_tid = g.store.create_turn(
            account=rt.cfg.name, session_id=None, session_key="1001",
            chat_id=1001, thread_id=None, user_tg_msg_id=999,
        )
        g.store.update(unk_tid, submit_state="unknown", status="unknown")
        self.assertEqual(g.store.count_open(rt.cfg.name), 1)

        rt.cfg.idle_timeout_sec = 0.01
        rt.awake = True
        rt.last_active_at = 0.001
        rt.sleep_now = AsyncMock(return_value=True)

        watchdog_task = asyncio.create_task(g._idle_watchdog())
        await asyncio.sleep(0.12)
        # Active WeChat turn kept Muse awake
        rt.sleep_now.assert_not_awaited()

        # Once WeChat turn finishes, idle watchdog puts Muse to sleep
        g.store.update(wx_tid, status="finished")
        rt.last_active_at = 0.001
        self.assertEqual(g.store.count_open(rt.cfg.name), 0)
        deadline = time.monotonic() + 2.0
        while rt.sleep_now.await_count == 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        g.stop_event.set()
        await watchdog_task
        rt.sleep_now.assert_awaited()


if __name__ == "__main__":
    unittest.main()
