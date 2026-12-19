"""Regression tests for PR #33:
- Shared SQLite claim_native_approval_decision_by_id() atomic CAS & payment guardrail
- Cross-channel Telegram auto-card dispatch for WeChat-originated native approvals
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

_GW_DIR = Path(__file__).resolve().parent.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from muse_delivery import STATE_APPROVAL_CONFIRMED, TaskStore
from tg_muse_ondemand_gateway import AccountConfig, AccountRuntime, Gateway, GatewayConfig


class _DummyTG:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to_message_id: int | None = None,
        thread_id: int | None = None,
        reply_markup: dict | None = None,
    ) -> dict:
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return {"message_id": 500 + len(self.sent)}


class _DummySock:
    pass


class CrossChannelNativeApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_wechat_originated_approval_auto_dispatches_telegram_card_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            acc = AccountConfig(
                name="demo",
                bot_token="123456:FAKE_TOKEN_FOR_TEST_ONLY",
                socket_path=str(root / "demo.sock"),
                systemd_unit="musegadget@demo.service",
                allowed_users={100},
                enable_native_approvals=True,
                web_wake_profile="muse-wake-demo",
                web_wake_vm_sha256="a" * 64,
            )
            cfg = GatewayConfig(
                accounts=[acc],
                state_file=str(root / "state.json"),
                turn_db=str(root / "turns.sqlite3"),
                inbox_dir=str(root / "inbox"),
                allowed_user_ids={100},
                allowed_chat_ids=set(),
            )
            gw = Gateway(cfg)
            try:
                rt = AccountRuntime(cfg=acc, tg=_DummyTG(), sock=_DummySock())
                gw.runtimes = [rt]

                # WeChat inserts one normal approval and one payment approval
                gw.store.upsert_native_approval(
                    account="demo",
                    native_approval_id="connector-attempt-1111222233334444",
                    request_hash="hash-normal",
                    sanitized_summary="🔐 Muse「demo」原生审批：上传文件并生成公开链接",
                    channel="wechat",
                    is_sensitive_payment=False,
                )
                gw.store.upsert_native_approval(
                    account="demo",
                    native_approval_id="connector-attempt-9999888877776666",
                    request_hash="hash-pay",
                    sanitized_summary="🔐 Muse「demo」支付审批（已脱敏）",
                    channel="wechat",
                    is_sensitive_payment=True,
                )

                for users in (set(), {100, 200}):
                    acc.allowed_users = users
                    acc.allowed_chats = {-123}
                    self.assertEqual(await gw._dispatch_cross_channel_native_approvals(), 0)
                    self.assertEqual(rt.tg.sent, [])
                # Fallback to allowlisted web_wake_admin_id when multiple users & no cross_channel_admin_id
                acc.allowed_users = {50, 100}
                acc.cross_channel_admin_id = None
                acc.web_wake_admin_id = 50
                self.assertEqual(await gw._dispatch_cross_channel_native_approvals(), 2)
                self.assertEqual(rt.tg.sent[0]["chat_id"], 50)
                rt.tg.sent.clear()
                gw.store.upsert_native_approval(
                    account="demo",
                    native_approval_id="connector-attempt-3333444455556666",
                    request_hash="hash-normal-2",
                    sanitized_summary="🔐 Muse「demo」原生审批：二次测试",
                    channel="wechat",
                    is_sensitive_payment=False,
                )
                acc.web_wake_admin_id = None
                acc.cross_channel_admin_id = 999
                self.assertEqual(await gw._dispatch_cross_channel_native_approvals(), 0)
                acc.cross_channel_admin_id = 100
                count1 = await gw._dispatch_cross_channel_native_approvals()
                self.assertEqual(count1, 1)
                self.assertEqual(len(rt.tg.sent), 1)
                self.assertEqual(rt.tg.sent[0]["chat_id"], 100)
                self.assertIn("来源渠道：微信", rt.tg.sent[0]["text"])
                # Normal card has Allow + Deny
                self.assertEqual(len(rt.tg.sent[0]["reply_markup"]["inline_keyboard"][0]), 2)

                # Second sweep must NOT duplicate already-bound cards
                count2 = await gw._dispatch_cross_channel_native_approvals()
                self.assertEqual(count2, 0)
                self.assertEqual(len(rt.tg.sent), 1)
            finally:
                gw.store.close()
                gw.lease_store.close()

    def test_claim_by_id_atomic_cas_blocks_payment_allow_and_double_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "turns.sqlite3")
            try:
                now = time.time()
                store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-pay-1",
                    request_hash="h-pay",
                    sanitized_summary="payment",
                    channel="wechat",
                    is_sensitive_payment=True,
                    now=now,
                )
                _, status_pay = store.claim_native_approval_decision_by_id(
                    account="demo",
                    native_approval_id="ap-pay-1",
                    decision="allow_once",
                    actor_id="wechat:owner-1",
                    now=now,
                )
                self.assertEqual(status_pay, "payment_allow_blocked")

                # Deny is allowed on payment approval
                claimed_deny, status_deny = store.claim_native_approval_decision_by_id(
                    account="demo",
                    native_approval_id="ap-pay-1",
                    decision="deny_once",
                    actor_id="wechat:owner-1",
                    now=now,
                )
                self.assertEqual(status_deny, "claimed")
                self.assertIsNotNone(claimed_deny)

                # Second claim must fail CAS
                _, status_dup = store.claim_native_approval_decision_by_id(
                    account="demo",
                    native_approval_id="ap-pay-1",
                    decision="deny_once",
                    actor_id="wechat:owner-1",
                    now=now,
                )
                self.assertEqual(status_dup, "already_approval_submitting")

                store.finalize_native_approval_decision(
                    account="demo",
                    native_approval_id="ap-pay-1",
                    outcome="accepted",
                    remote_status="denied",
                )
                rec = store.get_native_approval("demo", "ap-pay-1")
                self.assertEqual(rec["state"], "APPROVAL_DENIED")

                # Normal approval confirm
                store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-ok-1",
                    request_hash="h-ok",
                    sanitized_summary="upload public link",
                    channel="wechat",
                    is_sensitive_payment=False,
                    now=now,
                )
                _, st_ok = store.claim_native_approval_decision_by_id(
                    account="demo",
                    native_approval_id="ap-ok-1",
                    decision="allow_once",
                    actor_id="wechat:owner-1",
                    now=now,
                )
                self.assertEqual(st_ok, "claimed")
                store.finalize_native_approval_decision(
                    account="demo",
                    native_approval_id="ap-ok-1",
                    outcome="accepted",
                    remote_status="approved",
                )
                self.assertEqual(
                    store.get_native_approval("demo", "ap-ok-1")["state"],
                    STATE_APPROVAL_CONFIRMED,
                )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
