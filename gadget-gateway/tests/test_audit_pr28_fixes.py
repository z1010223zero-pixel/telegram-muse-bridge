"""Regression tests for PR #28 fixes:
- TurnView >64 KiB reply & >32 message overflow settle cleanly without 6h deadlock
- undelivered_replies() not starved by >200 already-sent done=0 partial rows
- SubscriptionHub shutdown cancels/drains _tail_task without resurrecting subscriptions
- ChatSubscription.notify_awake() interrupts 60s backoff & SubscriptionHub.prune_idle() reaps idle side sessions
- telegram_bot.py preserves literal \x00PH0\x00 and __init__
- record-state.py rejects non-integer --chat-id path traversal
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_GW_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _GW_DIR.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from muse_delivery import (
    MAX_REPLIES_PER_TURN,
    MAX_REPLY_BYTES,
    ChatSubscription,
    Reply,
    SubscriptionHub,
    TaskStore,
    TurnView,
)
from muse_turn_driver import TurnDriver


def _load_telegram_bot():
    path = _REPO_ROOT / "custom-connectors" / "custom.telegram-bot" / "bin" / "telegram_bot.py"
    spec = importlib.util.spec_from_file_location("telegram_bot_pr28", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # Stub dynamic_credentials so module loads offline outside VM
    import types
    fake_dc = types.ModuleType("dynamic_credentials")
    fake_dc.dynamic_credential_entry = lambda *a, **kw: {"surrogate": "stub"}
    fake_dc.read_json_response = lambda *a, **kw: {}
    sys.modules.setdefault("dynamic_credentials", fake_dc)
    spec.loader.exec_module(mod)
    return mod


class _DummyNotifier:
    has_status = False
    status_id = None

    async def publish(self, text: str, *, first: bool = False, message_id: str | None = None) -> bool:
        return True

    async def ensure_status(self, text: str) -> None:
        pass

    async def set_status(self, text: str) -> None:
        pass


class AuditPR28FixesTests(unittest.IsolatedAsyncioTestCase):
    def test_turn_view_caps_64k_reply_and_32_message_overflow_without_raising(self) -> None:
        view = TurnView("sess-1")
        view.only_turn_on_session = True
        view.acknowledge({"message_id": "u1"})
        huge = "A" * (MAX_REPLY_BYTES + 2048)
        emitted = view.feed(
            {
                "type": "event",
                "seq": 1,
                "event": "delta.message_done",
                "payload": {
                    "message_id": "m-huge",
                    "reply_to_message_id": "u1",
                    "display_text": huge,
                },
            }
        )
        self.assertEqual(len(emitted), 1)
        reply = view.replies["m-huge"]
        self.assertTrue(reply.done)
        self.assertLessEqual(len(reply.text.encode("utf-8")), MAX_REPLY_BYTES)
        self.assertIn("[truncated]", reply.text)

        # Fill up to MAX_REPLIES_PER_TURN and feed one extra message — must not raise
        for i in range(MAX_REPLIES_PER_TURN + 3):
            view.feed(
                {
                    "type": "event",
                    "seq": i + 2,
                    "event": "delta.message_done",
                    "payload": {
                        "message_id": f"m-extra-{i}",
                        "reply_to_message_id": "u1",
                        "display_text": f"msg {i}",
                    },
                }
            )
        self.assertEqual(len(view.replies), MAX_REPLIES_PER_TURN)
        self.assertTrue(all(r.done for r in view.replies.values()))

    def test_undelivered_replies_not_starved_by_205_sent_partials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "turns.sqlite3")
            try:
                for i in range(205):
                    tid = store.create_turn(
                        account="demo",
                        session_id=None,
                        session_key="__main__",
                        chat_id=100,
                        thread_id=None,
                        user_tg_msg_id=1000 + i,
                    )
                    store.update(tid, status="abandoned")
                    store.save_reply("demo", tid, Reply(f"m-part-{i}", "partial text", "partial text", done=False))
                    store.note_partial_sent("demo", f"m-part-{i}", "partial text")

                # Add a genuine undelivered completed reply after 205 already-sent partials
                tid_real = store.create_turn(
                    account="demo",
                    session_id=None,
                    session_key="__main__",
                    chat_id=100,
                    thread_id=None,
                    user_tg_msg_id=9999,
                )
                store.update(tid_real, status="finished")
                store.save_reply("demo", tid_real, Reply("m-real", "real final reply", "real final reply", done=True))

                pending = store.undelivered_replies(limit=200)
                self.assertEqual([r["muse_msg_id"] for r in pending], ["m-real"])
            finally:
                store.close()

    async def test_hub_shutdown_drains_tail_without_resurrecting_subscription(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "turns.sqlite3")
            hub = SubscriptionHub(account="demo", socket_path=str(Path(tmp) / "missing.sock"), store=store)
            try:
                tid = store.create_turn(
                    account="demo",
                    session_id="sess-tail",
                    session_key="sess-tail",
                    chat_id=1,
                    thread_id=None,
                    user_tg_msg_id=1,
                )
                view = TurnView("sess-tail")
                driver = TurnDriver(
                    account="demo",
                    turn_id=tid,
                    session_id="sess-tail",
                    socket_path=str(Path(tmp) / "missing.sock"),
                    store=store,
                    hub=hub,
                    view=view,
                    notifier=_DummyNotifier(),
                    tail_sec=60.0,
                )
                # Finalize spawns and registers _tail_task on hub
                await driver._finalize("finished", time.monotonic())
                self.assertIsNotNone(driver._tail_task)
                self.assertEqual(len(hub._tail_tasks), 1)

                await hub.shutdown()
                self.assertTrue(driver._tail_task.done())
                self.assertEqual(hub._subs, {})
                self.assertTrue(hub._closed)
                with self.assertRaises(RuntimeError):
                    hub.get("sess-tail")
            finally:
                store.close()

    async def test_subscription_notify_awake_and_prune_idle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "turns.sqlite3")
            hub = SubscriptionHub(account="demo", socket_path=str(Path(tmp) / "missing.sock"), store=store)
            try:
                sub_main = ChatSubscription(
                    account="demo",
                    socket_path=str(Path(tmp) / "missing.sock"),
                    session_id=None,
                    store=store,
                )
                sub_side = ChatSubscription(
                    account="demo",
                    socket_path=str(Path(tmp) / "missing.sock"),
                    session_id="sess-side-old",
                    store=store,
                )
                sub_main.last_used_at = time.monotonic() - 5000.0
                sub_side.last_used_at = time.monotonic() - 5000.0
                hub._subs["__main__"] = sub_main
                hub._subs["sess-side-old"] = sub_side

                # notify_awake resets backoff and sets wake event
                sub_main._backoff = 60.0
                hub.notify_awake()
                self.assertEqual(sub_main._backoff, 2.0)
                self.assertTrue(sub_main._wake.is_set())

                # prune_idle removes idle side session but preserves __main__
                reaped = await hub.prune_idle(idle_sec=1800.0)
                self.assertEqual(reaped, 1)
                self.assertIn("__main__", hub._subs)
                self.assertNotIn("sess-side-old", hub._subs)
            finally:
                await hub.shutdown()
                store.close()

    def test_markdown_preserves_literal_placeholder_and_dunder_identifiers(self) -> None:
        tb = _load_telegram_bot()
        rendered = tb.markdown_to_telegram_html("def __init__(self): return '`ok` \x00PH0\x00'")
        self.assertIn("__init__", rendered)
        self.assertNotIn("<b>init</b>", rendered)
        self.assertIn("\x00PH0\x00", rendered)

    def test_record_state_rejects_path_traversal_chat_id(self) -> None:
        script = _REPO_ROOT / "telegram-bridge" / "bin" / "record-state.py"
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--check",
                    "--chat-id",
                    "../../etc/passwd",
                    "--message-id",
                    "1",
                    "--state-dir",
                    tmp,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("invalid integer chat_id", proc.stderr)


if __name__ == "__main__":
    unittest.main()
