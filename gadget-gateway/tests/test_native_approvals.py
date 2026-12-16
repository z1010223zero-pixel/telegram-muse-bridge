"""Offline tests for read-only native Muse approval observer and sleep gating."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path

GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from muse_delivery import TaskStore, TurnView
from muse_native_approvals import (
    ApprovalObserver,
    format_approval_notice,
    parse_approvals_snapshot,
    redact_approval_text,
)
from muse_turn_driver import TurnDriver
from runtime_lease import LEASE_APPROVAL_PENDING, RuntimeLeaseStore


class NativeApprovalSanitizationTest(unittest.TestCase):
    def test_snapshot_parses_pending_and_recent_with_allowlist(self) -> None:
        payload = {
            "schema_version": 1,
            "pending_approvals": [
                {
                    "approval_id": "apr_001",
                    "status": "pending",
                    "kind": "egress",
                    "display_name": "Send API request",
                    "host": "api.example.com",
                    "reason": "Calling https://api.example.com/v1?token=SECRET123 with Bearer abcdef123456",
                    "requested_at_ms": 1700000000000,
                    "request_expires_at_ms": 1700000300000,
                    "payload_preview": {"cookie": "SESSION=SUPERSECRET", "headers": {"Authorization": "Bearer X"}},
                    "display": {"raw_secret": "DO_NOT_LOG"},
                }
            ],
            "recent_approvals": [
                {
                    "approval_id": "apr_000",
                    "status": "approved",
                    "kind": "connector",
                    "display_name": "Past item",
                }
            ],
        }
        snap = parse_approvals_snapshot(payload)
        self.assertEqual(snap.schema_version, 1)
        self.assertEqual(len(snap.pending), 1)
        self.assertEqual(len(snap.recent), 1)
        rec = snap.pending[0]
        self.assertEqual(rec.approval_id, "apr_001")
        self.assertTrue(rec.is_pending)
        self.assertFalse(rec.is_sensitive_payment)
        self.assertEqual(rec.host, "api.example.com")
        safe = rec.as_safe_dict()
        serialized = str(safe)
        self.assertNotIn("SECRET123", serialized)
        self.assertNotIn("abcdef123456", serialized)
        self.assertNotIn("SUPERSECRET", serialized)
        self.assertNotIn("DO_NOT_LOG", serialized)
        self.assertIn("https://api.example.com/[REDACTED]", rec.reason)

    def test_payment_approval_metadata_is_fully_suppressed(self) -> None:
        payload = {
            "schema_version": 1,
            "pending_approvals": [
                {
                    "approval_id": "apr_pay_99",
                    "status": "pending",
                    "kind": "purchase_preapproval",
                    "display_name": "Pay $199.00 on Shop with Visa 4111-1111-1111-1111",
                    "reason": "Checkout order #888",
                    "payment_method": "Visa **** 1111",
                    "amount": "$199.00",
                    "checkout": {"url": "https://checkout.stripe.com/c/pay/cs_live_secret"},
                }
            ],
        }
        snap = parse_approvals_snapshot(payload)
        self.assertEqual(len(snap.pending), 1)
        rec = snap.pending[0]
        self.assertTrue(rec.is_sensitive_payment)
        self.assertEqual(rec.display_name, "")
        self.assertEqual(rec.reason, "")
        notice = format_approval_notice(rec, account="多吉咖啡")
        self.assertNotIn("199.00", notice)
        self.assertNotIn("4111", notice)
        self.assertNotIn("cs_live_secret", notice)
        self.assertIn("脱敏", notice)

    def test_redact_approval_text_strips_controls_and_secrets(self) -> None:
        raw = "Hello\x00\x1b[31m token=abc12345 card 4111 2222 3333 4444"
        cleaned = redact_approval_text(raw)
        self.assertNotIn("\x00", cleaned)
        self.assertNotIn("\x1b", cleaned)
        self.assertNotIn("abc12345", cleaned)
        self.assertNotIn("4111 2222 3333 4444", cleaned)

    def test_observer_tracks_pending_transitions_and_deduplicates(self) -> None:
        obs = ApprovalObserver()
        s1 = parse_approvals_snapshot(
            {"schema_version": 1, "pending_approvals": [{"approval_id": "a1", "status": "pending"}]}
        )
        added, resolved = obs.apply_snapshot(s1)
        self.assertEqual([r.approval_id for r in added], ["a1"])
        self.assertEqual(resolved, [])
        self.assertTrue(obs.has_pending)
        self.assertTrue(obs.mark_notified("a1"))
        self.assertFalse(obs.mark_notified("a1"))

        s2 = parse_approvals_snapshot({"schema_version": 1, "pending_approvals": []})
        added2, resolved2 = obs.apply_snapshot(s2)
        self.assertEqual(added2, [])
        self.assertEqual(resolved2, ["a1"])
        self.assertFalse(obs.has_pending)


class TurnViewApprovalGateTest(unittest.TestCase):
    def _acked_view(self) -> TurnView:
        view = TurnView("sess-1")
        view.acknowledge({"result": {"message_id": "u1", "session_id": "sess-1"}})
        return view

    def test_pending_approval_blocks_complete_and_settled(self) -> None:
        view = self._acked_view()
        view.feed(
            {
                "type": "event",
                "event": "message.assistant",
                "seq": 1,
                "payload": {
                    "message_id": "m1",
                    "reply_to_message_id": "u1",
                    "display_text": "Waiting for approval",
                    "display_text_ready": True,
                },
            }
        )
        view.feed(
            {
                "type": "event",
                "event": "task.status",
                "seq": 2,
                "payload": {"task_id": "t1", "status": "completed", "reply_to_message_id": "u1"},
            }
        )
        # Emit pending approval snapshot
        emitted = view.feed(
            {
                "type": "event",
                "event": "approvals.snapshot",
                "seq": 3,
                "payload": {
                    "schema_version": 1,
                    "pending_approvals": [
                        {"approval_id": "apr_hold", "status": "pending", "kind": "egress"}
                    ],
                },
            }
        )
        kinds = [item[0] for item in emitted]
        self.assertIn("approval_snapshot", kinds)
        self.assertIn("approval_pending", kinds)
        self.assertTrue(view.has_pending_approval)

        future = time.monotonic() + 60.0
        self.assertFalse(view.complete(future))
        self.assertFalse(view.settled(future))

        # Resolve approval
        emitted2 = view.feed(
            {
                "type": "event",
                "event": "approvals.snapshot",
                "seq": 4,
                "payload": {"schema_version": 1, "pending_approvals": []},
            }
        )
        self.assertIn("approval_resolved", [item[0] for item in emitted2])
        self.assertFalse(view.has_pending_approval)
        view.busy = False
        self.assertTrue(view.complete(future))
        self.assertTrue(view.settled(future))

    def test_needs_approval_activity_blocks_settle(self) -> None:
        view = self._acked_view()
        view.feed(
            {
                "type": "event",
                "event": "agent.status",
                "seq": 1,
                "payload": {"activity_code": "needs_approval", "reply_to_message_id": "u1"},
            }
        )
        self.assertEqual(view.activity_code, "needs_approval")
        self.assertTrue(view.has_pending_approval)
        self.assertFalse(view.complete(time.monotonic() + 60.0))

        view.feed(
            {
                "type": "event",
                "event": "agent.status",
                "seq": 2,
                "payload": {"activity_code": "idle", "reply_to_message_id": "u1"},
            }
        )
        self.assertFalse(view.has_pending_approval)

    def test_tailing_non_owner_view_ignores_session_approval_snapshot(self) -> None:
        view = self._acked_view()
        view.only_turn_on_session = False
        emitted = view.feed(
            {
                "type": "event",
                "event": "approvals.snapshot",
                "seq": 5,
                "payload": {
                    "schema_version": 1,
                    "pending_approvals": [{"approval_id": "apr_other", "status": "pending"}],
                },
            }
        )
        self.assertEqual(emitted, [])
        self.assertFalse(view.has_pending_approval)


class _DummyNotifier:
    has_status = False

    async def ensure_status(self, text: str) -> None:
        pass

    async def set_status(self, text: str) -> None:
        pass

    async def publish(self, text: str, *, first: bool, message_id: str | None = None) -> bool:
        return True


class _DummyHub:
    def get(self, session_id: str | None):
        return None


class TurnDriverApprovalLeaseTest(unittest.IsolatedAsyncioTestCase):
    async def test_driver_holds_sleep_blocking_lease_and_notifies_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            turn_db = Path(tmp) / "turns.sqlite3"
            lease_db = Path(tmp) / "turns.leases.sqlite3"
            store = TaskStore(str(turn_db))
            leases = RuntimeLeaseStore(str(lease_db), turn_db_path=str(turn_db))
            try:
                view = TurnView("sess-a")
                view.acknowledge({"result": {"message_id": "u1", "session_id": "sess-a"}})
                notified: list[dict] = []

                async def on_approval(rec: dict) -> None:
                    notified.append(rec)

                driver = TurnDriver(
                    account="duoji",
                    turn_id="turn-1234",
                    session_id="sess-a",
                    socket_path="/nonexistent.sock",
                    store=store,
                    hub=_DummyHub(),
                    view=view,
                    notifier=_DummyNotifier(),
                    on_approval=on_approval,
                    lease_store=leases,
                )

                # Feed pending approval
                view.feed(
                    {
                        "type": "event",
                        "event": "approvals.snapshot",
                        "seq": 1,
                        "payload": {
                            "schema_version": 1,
                            "pending_approvals": [
                                {"approval_id": "apr_9", "status": "pending", "kind": "egress"}
                            ],
                        },
                    }
                )
                now = time.monotonic()
                await driver._sync_approval_state(now)
                await driver._sync_approval_state(now + 1.0)

                # Callback fired exactly once (deduplicated)
                self.assertEqual(len(notified), 1)
                self.assertEqual(notified[0]["approval_id"], "apr_9")
                self.assertTrue(driver._approval_lease_held)

                # Sleep lease is blocked by LEASE_APPROVAL_PENDING!
                sleep_lease, reason = leases.try_acquire_sleep_gate(
                    "duoji", channel="telegram", ttl_sec=30.0
                )
                self.assertIsNone(sleep_lease)
                self.assertIsNotNone(reason)
                self.assertIn(LEASE_APPROVAL_PENDING, reason or "")

                # Resolve approval -> lease released -> sleep succeeds!
                view.feed(
                    {
                        "type": "event",
                        "event": "approvals.snapshot",
                        "seq": 2,
                        "payload": {"schema_version": 1, "pending_approvals": []},
                    }
                )
                await driver._sync_approval_state(now + 2.0)
                self.assertFalse(driver._approval_lease_held)

                sleep_lease2, reason2 = leases.try_acquire_sleep_gate(
                    "duoji", channel="telegram", ttl_sec=30.0
                )
                self.assertIsNotNone(sleep_lease2)
                self.assertIsNone(reason2)
            finally:
                leases.close()
                store.close()


if __name__ == "__main__":
    unittest.main()
