"""Regression tests for PR #34: upstream seq reset, empty-reply complete() guard,
approvals.snapshot floor bypass, and idle snapshot persistence."""

from __future__ import annotations

import asyncio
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
    SubscriptionHub,
    TaskStore,
    TurnView,
)
from muse_native_approvals import (  # noqa: E402
    STATE_APPROVAL_CONFIRMED,
    STATE_APPROVAL_DENIED,
    STATE_APPROVAL_EXPIRED,
    STATE_APPROVAL_SUBMITTING,
    STATE_APPROVAL_UNKNOWN,
    STATE_WAITING_APPROVAL,
    hash_callback_token,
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
                    persist_idle_approvals=True,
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

    def test_chat_subscription_default_does_not_persist_idle_approvals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(os.path.join(td, "turns.sqlite3"))
            try:
                sub = ChatSubscription(
                    account="demo",
                    socket_path=os.path.join(td, "muse.sock"),
                    session_id=None,
                    store=store,
                )
                self.assertFalse(sub.persist_idle_approvals)
                sub._persist_idle_approval_snapshot(
                    {
                        "type": "event",
                        "event": "approvals.snapshot",
                        "seq": 2017,
                        "payload": {
                            "schema_version": 1,
                            "pending_approvals": [
                                {
                                    "approval_id": "connector-attempt-disabled",
                                    "status": "pending",
                                    "kind": "egress",
                                    "reason": "Upload disabled-test.txt",
                                }
                            ],
                        },
                    }
                )
                self.assertEqual(store.list_pending_native_approvals("demo"), [])
                self.assertIsNone(
                    store.get_native_approval("demo", "connector-attempt-disabled")
                )
            finally:
                store.close()

    def test_subscription_hub_propagates_persist_idle_approvals(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                store = TaskStore(os.path.join(td, "turns.sqlite3"))
                try:
                    hub_default = SubscriptionHub(
                        account="demo-off",
                        socket_path=os.path.join(td, "missing.sock"),
                        store=store,
                    )
                    self.assertFalse(hub_default.persist_idle_approvals)
                    sub_off = hub_default.get(None)
                    self.assertFalse(sub_off.persist_idle_approvals)
                    await hub_default.shutdown()

                    hub_on = SubscriptionHub(
                        account="demo-on",
                        socket_path=os.path.join(td, "missing.sock"),
                        store=store,
                        persist_idle_approvals=True,
                    )
                    self.assertTrue(hub_on.persist_idle_approvals)
                    sub_on = hub_on.get("sess-1")
                    self.assertTrue(sub_on.persist_idle_approvals)
                    await hub_on.shutdown()
                finally:
                    store.close()

        asyncio.run(_run())

    def test_idle_snapshot_uses_rotate_token_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(os.path.join(td, "turns.sqlite3"))
            try:
                row, created, raw_token = store.upsert_native_approval(
                    account="demo",
                    native_approval_id="connector-attempt-race-1",
                    request_hash="hash-1",
                    sanitized_summary="summary",
                    channel="telegram",
                    rotate_token=True,
                )
                self.assertTrue(created)
                self.assertIsNotNone(raw_token)
                orig_hash = row["callback_token_hash"]

                sub = ChatSubscription(
                    account="demo",
                    socket_path=os.path.join(td, "muse.sock"),
                    session_id=None,
                    store=store,
                    persist_idle_approvals=True,
                )
                sub._persist_idle_approval_snapshot(
                    {
                        "type": "event",
                        "event": "approvals.snapshot",
                        "seq": 2020,
                        "payload": {
                            "schema_version": 1,
                            "pending_approvals": [
                                {
                                    "approval_id": "connector-attempt-race-1",
                                    "status": "pending",
                                    "kind": "egress",
                                    "reason": "Upload race.txt",
                                }
                            ],
                        },
                    }
                )
                after = store.get_native_approval("demo", "connector-attempt-race-1")
                self.assertIsNotNone(after)
                self.assertEqual(after["callback_token_hash"], orig_hash)
            finally:
                store.close()

    def test_presentation_does_not_collide_with_text_reply_both_orders(self) -> None:
        # Order 1: text reply first, then delta.presentation sharing the same message_id
        view1 = TurnView(session_id="sess-1", channel="telegram")
        view1.acknowledge({"result": {"message_id": "u-1", "session_id": "sess-1"}})
        view1.feed(
            {
                "type": "event",
                "event": "message.assistant",
                "seq": 10,
                "payload": {
                    "message_id": "m-1",
                    "reply_to_message_id": "u-1",
                    "display_text": "Here is your file:",
                    "display_text_ready": True,
                },
            }
        )
        view1.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 11,
                "payload": {
                    "message_id": "m-1",
                    "reply_to_message_id": "u-1",
                    "kind": "external_link",
                    "display_text": "[report.pdf](https://example.com/report.pdf)",
                    "data": {"url": "https://example.com/report.pdf"},
                },
            }
        )
        self.assertIn("m-1", view1.replies)
        self.assertIn("pres:m-1", view1.replies)
        self.assertEqual(len(view1.replies), 2)
        joined1 = view1.joined_text()
        self.assertIn("Here is your file:", joined1)
        self.assertIn("https://example.com/report.pdf", joined1)

        # Order 2: delta.presentation first, then delta.text_append + delta.message_done
        view2 = TurnView(session_id="sess-1", channel="telegram")
        view2.acknowledge({"result": {"message_id": "u-2", "session_id": "sess-1"}})
        view2.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 20,
                "payload": {
                    "message_id": "m-2",
                    "reply_to_message_id": "u-2",
                    "kind": "external_link",
                    "display_text": "[spec.md](https://example.com/spec.md)",
                    "data": {"url": "https://example.com/spec.md"},
                },
            }
        )
        view2.feed(
            {
                "type": "event",
                "event": "delta.text_append",
                "seq": 21,
                "payload": {
                    "message_id": "m-2",
                    "reply_to_message_id": "u-2",
                    "text": "Streaming text ",
                },
            }
        )
        self.assertEqual(view2.replies["m-2"].text, "Streaming text ")
        self.assertFalse(view2.replies["m-2"].done)
        view2.feed(
            {
                "type": "event",
                "event": "delta.message_done",
                "seq": 22,
                "payload": {
                    "message_id": "m-2",
                    "reply_to_message_id": "u-2",
                    "display_text": "Streaming text complete.",
                },
            }
        )
        self.assertIn("m-2", view2.replies)
        self.assertIn("pres:m-2", view2.replies)
        self.assertEqual(view2.replies["m-2"].text, "Streaming text complete.")
        self.assertTrue(view2.replies["m-2"].done)
        joined2 = view2.joined_text()
        self.assertIn("Streaming text complete.", joined2)
        self.assertIn("https://example.com/spec.md", joined2)

    def test_presentation_idempotency_multi_id_cross_message_and_pres_prefix_safety(self) -> None:
        view = TurnView(session_id="sess-1", channel="wechat")
        view.acknowledge({"result": {"message_id": "u-1", "session_id": "sess-1"}})

        # Repeated identical delta.presentation updates idempotently
        ev_same = {
            "type": "event",
            "event": "delta.presentation",
            "seq": 30,
            "payload": {
                "message_id": "m-1",
                "reply_to_message_id": "u-1",
                "kind": "external_link",
                "data": {"url": "https://example.com/a"},
            },
        }
        view.feed(ev_same)
        view.feed({**ev_same, "seq": 31})
        self.assertEqual(list(view.replies.keys()), ["pres:m-1"])

        # message_id already starting with "pres:" MUST still stay distinct from a text reply
        # in BOTH event orderings (text -> presentation AND presentation -> text).
        view_tp = TurnView(session_id="sess-1", channel="telegram")
        view_tp.acknowledge({"result": {"message_id": "u-tp", "session_id": "sess-1"}})
        view_tp.feed(
            {
                "type": "event",
                "event": "message.assistant",
                "seq": 10,
                "payload": {
                    "message_id": "pres:abc",
                    "reply_to_message_id": "u-tp",
                    "display_text": "Text with pres: prefix",
                    "display_text_ready": True,
                },
            }
        )
        view_tp.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 11,
                "payload": {
                    "message_id": "pres:abc",
                    "reply_to_message_id": "u-tp",
                    "kind": "external_link",
                    "data": {"url": "https://example.com/pres-abc"},
                },
            }
        )
        self.assertIn("pres:abc", view_tp.replies)
        self.assertIn("pres:pres:abc", view_tp.replies)
        self.assertEqual(view_tp.replies["pres:abc"].text, "Text with pres: prefix")
        self.assertIn("https://example.com/pres-abc", view_tp.replies["pres:pres:abc"].text)

        view_pt = TurnView(session_id="sess-1", channel="telegram")
        view_pt.acknowledge({"result": {"message_id": "u-pt", "session_id": "sess-1"}})
        view_pt.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 20,
                "payload": {
                    "message_id": "pres:abc",
                    "reply_to_message_id": "u-pt",
                    "kind": "external_link",
                    "data": {"url": "https://example.com/pres-abc-first"},
                },
            }
        )
        view_pt.feed(
            {
                "type": "event",
                "event": "delta.text_append",
                "seq": 21,
                "payload": {
                    "message_id": "pres:abc",
                    "reply_to_message_id": "u-pt",
                    "text": "Streamed after pres: card",
                },
            }
        )
        view_pt.feed(
            {
                "type": "event",
                "event": "delta.message_done",
                "seq": 22,
                "payload": {
                    "message_id": "pres:abc",
                    "reply_to_message_id": "u-pt",
                    "display_text": "Streamed after pres: card done",
                },
            }
        )
        self.assertIn("pres:abc", view_pt.replies)
        self.assertIn("pres:pres:abc", view_pt.replies)
        self.assertEqual(view_pt.replies["pres:abc"].text, "Streamed after pres: card done")
        self.assertIn("https://example.com/pres-abc-first", view_pt.replies["pres:pres:abc"].text)

        # Integer payload["id"] values (e.g. 1, 2) on the same message_id both survive
        view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 32,
                "payload": {
                    "message_id": "m-int",
                    "id": 1,
                    "reply_to_message_id": "u-1",
                    "kind": "external_link",
                    "data": {"url": "https://example.com/int-1"},
                },
            }
        )
        view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 33,
                "payload": {
                    "message_id": "m-int",
                    "id": 2,
                    "reply_to_message_id": "u-1",
                    "kind": "external_link",
                    "data": {"url": "https://example.com/int-2"},
                },
            }
        )
        self.assertIn("pres:m-int:1", view.replies)
        self.assertIn("pres:m-int:2", view.replies)
        self.assertIn("https://example.com/int-1", view.replies["pres:m-int:1"].text)
        self.assertIn("https://example.com/int-2", view.replies["pres:m-int:2"].text)

        # Two cards with distinct payload.id on the same message_id both survive
        view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 34,
                "payload": {
                    "message_id": "m-multi",
                    "id": "card-1",
                    "reply_to_message_id": "u-1",
                    "kind": "external_link",
                    "data": {"url": "https://example.com/one"},
                },
            }
        )
        view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 35,
                "payload": {
                    "message_id": "m-multi",
                    "id": "card-2",
                    "reply_to_message_id": "u-1",
                    "kind": "external_link",
                    "data": {"url": "https://example.com/two"},
                },
            }
        )
        self.assertIn("pres:m-multi:card-1", view.replies)
        self.assertIn("pres:m-multi:card-2", view.replies)

        # Identical local payload.id across two DIFFERENT message_ids does not collide
        view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 35,
                "payload": {
                    "message_id": "m-other",
                    "id": "card-1",
                    "reply_to_message_id": "u-1",
                    "kind": "external_link",
                    "data": {"url": "https://example.com/other-one"},
                },
            }
        )
        self.assertIn("pres:m-multi:card-1", view.replies)
        self.assertIn("pres:m-other:card-1", view.replies)
        self.assertIn("https://example.com/one", view.replies["pres:m-multi:card-1"].text)
        self.assertIn("https://example.com/other-one", view.replies["pres:m-other:card-1"].text)

        # Non-renderable browser_task is still ignored
        ignored = view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 36,
                "payload": {
                    "message_id": "m-bt",
                    "id": "bt-1",
                    "reply_to_message_id": "u-1",
                    "kind": "browser_task",
                    "display_text": "Running browser",
                },
            }
        )
        self.assertEqual(ignored, [])
        self.assertNotIn("pres:m-bt:bt-1", view.replies)

    def test_upsert_rotate_token_and_bind_hash_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(os.path.join(td, "turns.sqlite3"))
            try:
                # Initial insert creates row and token
                row1, created1, tok1 = store.upsert_native_approval(
                    account="acct",
                    native_approval_id="aid-1",
                    request_hash="req-1",
                    sanitized_summary="summary-1",
                    channel="wechat",
                    rotate_token=False,
                )
                self.assertTrue(created1)
                self.assertIsNotNone(tok1)
                hash1 = row1["callback_token_hash"]
                self.assertEqual(hash1, hash_callback_token(tok1))

                # Mark failed to verify rotate_token=False also preserves dispatch_state
                store.record_native_approval_card_failure("acct", "aid-1", "temp_err")

                # Passive upsert (rotate_token=False) on unbound WAITING_APPROVAL preserves token & dispatch_state
                row2, created2, tok2 = store.upsert_native_approval(
                    account="acct",
                    native_approval_id="aid-1",
                    request_hash="req-1-new",
                    sanitized_summary="summary-new",
                    channel="wechat",
                    rotate_token=False,
                )
                self.assertFalse(created2)
                self.assertIsNone(tok2)
                self.assertEqual(row2["callback_token_hash"], hash1)
                self.assertEqual(row2["dispatch_state"], "card_failed")

                # Telegram dispatcher upsert (rotate_token=True) rotates token on unbound WAITING_APPROVAL
                row3, created3, tok3 = store.upsert_native_approval(
                    account="acct",
                    native_approval_id="aid-1",
                    request_hash="req-1",
                    sanitized_summary="summary-1",
                    channel="telegram",
                    rotate_token=True,
                )
                self.assertTrue(created3)
                self.assertIsNotNone(tok3)
                hash3 = row3["callback_token_hash"]
                self.assertNotEqual(hash3, hash1)
                self.assertEqual(row3["dispatch_state"], "card_pending")

                # Mid-flight passive upsert (rotate_token=False) does NOT clobber Telegram's rotated hash
                row_mid, created_mid, tok_mid = store.upsert_native_approval(
                    account="acct",
                    native_approval_id="aid-1",
                    request_hash="req-1",
                    sanitized_summary="summary-1",
                    channel="muse_snapshot",
                    rotate_token=False,
                )
                self.assertFalse(created_mid)
                self.assertIsNone(tok_mid)
                self.assertEqual(row_mid["callback_token_hash"], hash3)

                # Binding with stale hash MUST fail and leave card_message_id NULL
                self.assertFalse(
                    store.bind_native_approval_card(
                        "acct",
                        "aid-1",
                        chat_id=100,
                        thread_id=None,
                        message_id=500,
                        expected_callback_token_hash=hash1,
                    )
                )
                self.assertIsNone(store.get_native_approval("acct", "aid-1")["card_message_id"])

                # Binding with matching hash succeeds
                self.assertTrue(
                    store.bind_native_approval_card(
                        "acct",
                        "aid-1",
                        chat_id=100,
                        thread_id=None,
                        message_id=501,
                        expected_callback_token_hash=hash3,
                    )
                )

                # Second bind attempt with matching hash fails because card_message_id IS NOT NULL
                self.assertFalse(
                    store.bind_native_approval_card(
                        "acct",
                        "aid-1",
                        chat_id=100,
                        thread_id=None,
                        message_id=502,
                        expected_callback_token_hash=hash3,
                    )
                )
                self.assertEqual(store.get_native_approval("acct", "aid-1")["card_message_id"], 501)

                # Once bound, even rotate_token=True MUST NOT rotate
                row4, created4, tok4 = store.upsert_native_approval(
                    account="acct",
                    native_approval_id="aid-1",
                    request_hash="req-1",
                    sanitized_summary="summary-1",
                    channel="telegram",
                    rotate_token=True,
                )
                self.assertFalse(created4)
                self.assertIsNone(tok4)
                self.assertEqual(row4["callback_token_hash"], hash3)

                # Button tap with Telegram's raw_token claims cleanly
                claimed, status = store.claim_native_approval_decision(
                    account="acct",
                    callback_token=tok3,
                    chat_id=100,
                    thread_id=None,
                    message_id=501,
                    decision="allow_once",
                    actor_id=42,
                )
                self.assertEqual(status, "claimed")
                self.assertIsNotNone(claimed)
                self.assertEqual(claimed["state"], STATE_APPROVAL_SUBMITTING)
            finally:
                store.close()

    def test_rollback_native_approval_submission(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(os.path.join(td, "turns.sqlite3"))
            try:
                # Nonexistent row returns None
                self.assertIsNone(
                    store.rollback_native_approval_submission("acct", "missing-id", error="err")
                )

                # 1. Bound card: APPROVAL_SUBMITTING -> WAITING_APPROVAL with dispatch_state='card_sent'
                row_b, _, tok_b = store.upsert_native_approval(
                    account="acct",
                    native_approval_id="aid-bound",
                    request_hash="h-b",
                    sanitized_summary="bound",
                    rotate_token=True,
                )
                self.assertTrue(
                    store.bind_native_approval_card(
                        "acct",
                        "aid-bound",
                        chat_id=10,
                        thread_id=None,
                        message_id=99,
                        expected_callback_token_hash=row_b["callback_token_hash"],
                    )
                )
                # Rolling back a WAITING_APPROVAL row is a no-op
                noop = store.rollback_native_approval_submission("acct", "aid-bound", error="ignored")
                self.assertEqual(noop["state"], STATE_WAITING_APPROVAL)
                self.assertEqual(noop["last_error"], "")

                _, claim_status = store.claim_native_approval_decision(
                    account="acct",
                    callback_token=tok_b,
                    chat_id=10,
                    thread_id=None,
                    message_id=99,
                    decision="allow_once",
                    actor_id=7,
                )
                self.assertEqual(claim_status, "claimed")

                reverted = store.rollback_native_approval_submission(
                    "acct", "aid-bound", error="PermissionError: setuid denied"
                )
                self.assertIsNotNone(reverted)
                self.assertEqual(reverted["state"], STATE_WAITING_APPROVAL)
                self.assertEqual(reverted["dispatch_state"], "card_sent")
                self.assertIsNone(reverted["decision"])
                self.assertIsNone(reverted["decided_by"])
                self.assertIsNone(reverted["decided_at"])
                self.assertIn("PermissionError", reverted["last_error"])

                # 2. Unbound row (e.g. WeChat): APPROVAL_SUBMITTING -> WAITING_APPROVAL with dispatch_state='card_pending'
                store.upsert_native_approval(
                    account="acct",
                    native_approval_id="aid-unbound",
                    request_hash="h-u",
                    sanitized_summary="unbound",
                    channel="wechat",
                )
                _, claim_u = store.claim_native_approval_decision_by_id(
                    account="acct",
                    native_approval_id="aid-unbound",
                    decision="deny_once",
                    actor_id="wx-user",
                )
                self.assertEqual(claim_u, "claimed")

                reverted_u = store.rollback_native_approval_submission(
                    "acct", "aid-unbound", error="FileNotFoundError: worker missing"
                )
                self.assertEqual(reverted_u["state"], STATE_WAITING_APPROVAL)
                self.assertEqual(reverted_u["dispatch_state"], "card_pending")
                self.assertIsNone(reverted_u["decision"])
                self.assertIsNone(reverted_u["decided_by"])
                self.assertIsNone(reverted_u["decided_at"])

                # 3. Terminal states MUST NEVER be reverted
                terminal_cases = [
                    ("aid-confirmed", "allow_once", "accepted", "approved", STATE_APPROVAL_CONFIRMED),
                    ("aid-denied", "deny_once", "accepted", "denied", STATE_APPROVAL_DENIED),
                    ("aid-expired", "allow_once", "expired", "expired", STATE_APPROVAL_EXPIRED),
                    ("aid-unknown", "allow_once", "unknown", "", STATE_APPROVAL_UNKNOWN),
                ]
                for aid, decision, outcome, remote_status, expected_state in terminal_cases:
                    store.upsert_native_approval(
                        account="acct",
                        native_approval_id=aid,
                        request_hash=f"h-{aid}",
                        sanitized_summary=aid,
                    )
                    _, st = store.claim_native_approval_decision_by_id(
                        account="acct",
                        native_approval_id=aid,
                        decision=decision,
                        actor_id="u",
                    )
                    self.assertEqual(st, "claimed")
                    fin = store.finalize_native_approval_decision(
                        "acct", aid, outcome=outcome, remote_status=remote_status
                    )
                    self.assertEqual(fin["state"], expected_state)
                    after_rb = store.rollback_native_approval_submission(
                        "acct", aid, error="should_not_apply"
                    )
                    self.assertEqual(after_rb["state"], expected_state)
                    self.assertEqual(after_rb["decision"], decision)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
