"""Regression tests for PR #34: upstream seq reset, empty-reply complete() guard,
approvals.snapshot floor bypass, and idle snapshot persistence."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from muse_delivery import (  # noqa: E402
    ChatSubscription,
    REPLY_QUIET_S,
    TaskStore,
    TurnView,
)


class AuditPR34StreamAndApprovalsTests(unittest.TestCase):
    def test_turn_view_complete_does_not_settle_empty_reply_on_quiet_window(self) -> None:
        view = TurnView(session_id="sess-1", channel="wechat")
        view.acknowledge({"result": {"message_id": "u-1", "session_id": "sess-1"}})
        later = time.monotonic() + REPLY_QUIET_S + 10.0

        # No reply and no task_finished -> MUST NOT declare complete!
        self.assertFalse(view.complete(later))

        # Once a finished reply arrives and quiet window passes -> complete is True
        view.feed(
            {
                "type": "event",
                "event": "message.assistant",
                "seq": 10,
                "payload": {
                    "message_id": "a-1",
                    "reply_to_message_id": "u-1",
                    "display_text": "hello",
                    "display_text_ready": True,
                },
            }
        )
        self.assertTrue(view.complete(time.monotonic() + REPLY_QUIET_S + 1.0))

    def test_approvals_snapshot_bypasses_seq_floor(self) -> None:
        view = TurnView(session_id="sess-1", channel="wechat")
        view.seq_floor = 2588
        view.floor_until = time.monotonic() + 30.0
        view.seq_start = 2588
        view.seq_start_until = time.monotonic() + 600.0
        view.acknowledge({"result": {"message_id": "u-1", "session_id": "sess-1"}})

        emitted = view.feed(
            {
                "type": "event",
                "event": "approvals.snapshot",
                "seq": 2017,  # lower than seq_floor!
                "payload": {
                    "schema_version": 1,
                    "pending_approvals": [
                        {
                            "approval_id": "connector-attempt-12345678",
                            "status": "pending",
                            "kind": "egress",
                            "reason": "Upload public file",
                        }
                    ],
                },
            }
        )
        kinds = [item[0] for item in emitted]
        self.assertIn("approval_snapshot", kinds)
        self.assertIn("approval_pending", kinds)
        self.assertTrue(view.has_pending_approval)

    def test_chat_subscription_resets_last_seq_on_upstream_reconnect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(os.path.join(td, "turns.sqlite3"))
            try:
                sub = ChatSubscription(
                    account="demo",
                    socket_path=os.path.join(td, "muse.sock"),
                    session_id="sess-1",
                    store=store,
                )
                sub.last_seq = 2588
                view = TurnView(session_id="sess-1", channel="wechat")
                view.seq_floor = 2588
                view.seq_start = 2588
                sub.attach("t-1", view)

                # Simulate upstream WebSocket reconnect: seq jumps backwards 2588 -> 2014
                sub._update_seq_watermarks(
                    {"type": "event", "event": "model_lock.updated", "seq": 2014, "payload": {}}
                )
                self.assertEqual(sub.last_seq, 2014)
                self.assertEqual(view.seq_floor, 0)
                self.assertEqual(view.seq_start, 0)

                # Subsequent normal monotonic increment works as expected
                sub._update_seq_watermarks(
                    {"type": "event", "event": "agent.status", "seq": 2015, "payload": {}}
                )
                self.assertEqual(sub.last_seq, 2015)
            finally:
                store.close()

    def test_chat_subscription_persists_idle_approvals_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(os.path.join(td, "turns.sqlite3"))
            try:
                sub = ChatSubscription(
                    account="demo",
                    socket_path=os.path.join(td, "muse.sock"),
                    session_id=None,
                    store=store,
                )
                sub._persist_idle_approval_snapshot(
                    {
                        "type": "event",
                        "event": "approvals.snapshot",
                        "seq": 2017,
                        "payload": {
                            "schema_version": 1,
                            "pending_approvals": [
                                {
                                    "approval_id": "connector-attempt-c591af87",
                                    "status": "pending",
                                    "kind": "egress",
                                    "reason": "Upload approval-test.txt",
                                }
                            ],
                        },
                    }
                )
                undispatched = store.list_undispatched_native_approvals(
                    "demo", exclude_channel="telegram"
                )
                self.assertEqual(len(undispatched), 1)
                self.assertEqual(
                    undispatched[0]["native_approval_id"], "connector-attempt-c591af87"
                )
                self.assertEqual(undispatched[0]["channel"], "muse_snapshot")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
