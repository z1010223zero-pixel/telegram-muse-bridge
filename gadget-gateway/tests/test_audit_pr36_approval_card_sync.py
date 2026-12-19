"""Regression tests for PR #36: syncing resolved cross-channel approval cards back to Telegram."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from muse_delivery import TaskStore, TurnView  # noqa: E402
from tg_muse_ondemand_gateway import (  # noqa: E402
    AccountConfig,
    Gateway,
    GatewayConfig,
)


class AuditPR36ApprovalCardSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_card_updates_in_place_after_wechat_approval_and_external_expire(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "turns.sqlite3")
            state_path = os.path.join(td, "state.json")
            acc = AccountConfig(
                name="demo",
                bot_token="123456:TESTTOKEN",
                socket_path=os.path.join(td, "muse.sock"),
                systemd_unit="muse-demo.service",
                allowed_users=frozenset({777}),
                enable_native_approvals=True,
                web_wake_profile="muse-wake-demo",
                web_wake_vm_sha256="a" * 64,
            )
            cfg = GatewayConfig(
                allowed_user_ids=frozenset({777}),
                allowed_chat_ids=frozenset(),
                state_file=state_path,
                turn_db=db_path,
                accounts=[acc],
            )
            gw = Gateway(cfg)
            gw.store = TaskStore(db_path)
            fake_tg = SimpleNamespace(
                send_message=AsyncMock(side_effect=[{"message_id": 201}, {"message_id": 202}]),
                edit_message=AsyncMock(return_value=True),
                clear_inline_keyboard=AsyncMock(),
            )
            gw.runtimes = [SimpleNamespace(cfg=acc, tg=fake_tg)]
            try:
                now = time.time()
                summary = (
                    "⏳ Muse「demo」正在等待原生审批\n"
                    '说明：Allow Muse to perform "Upload a file"\n'
                    "请打开 Muse App 或 https://muse.ai 网页端处理（网关当前为只读提醒，不会自动批准）。"
                )
                gw.store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-wx-1",
                    request_hash="h-wx-1",
                    sanitized_summary=summary,
                    channel="wechat",
                    now=now,
                )
                gw.store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-ext-2",
                    request_hash="h-ext-2",
                    sanitized_summary=summary,
                    channel="muse_snapshot",
                    now=now,
                )

                # Dispatch both cards to Telegram; verify read-only disclaimer is stripped
                sent_count = await gw._dispatch_cross_channel_native_approvals()
                self.assertEqual(sent_count, 2)
                first_card_text = fake_tg.send_message.await_args_list[0].args[1]
                self.assertIn("🔐 Muse「demo」原生审批请求", first_card_text)
                self.assertNotIn("网关当前为只读提醒", first_card_text)

                # Resolve ap-wx-1 via WeChat
                _, st = gw.store.claim_native_approval_decision_by_id(
                    account="demo",
                    native_approval_id="ap-wx-1",
                    decision="allow_once",
                    actor_id="wechat:owner-1",
                    now=now,
                )
                self.assertEqual(st, "claimed")
                gw.store.finalize_native_approval_decision(
                    account="demo",
                    native_approval_id="ap-wx-1",
                    outcome="accepted",
                    remote_status="approved",
                    now=now,
                )

                # Resolve ap-ext-2 externally (e.g. Muse App/Web)
                gw.store.sync_native_approval_snapshot("demo", pending_ids=[], now=now)

                # One failed edit must not starve another card. Reopen the
                # shared ledger to exercise durable state between retries.
                fake_tg.edit_message.side_effect = [ConnectionError(), True, True]
                self.assertEqual(await gw._sync_resolved_native_approval_cards(), 1)
                gw.store.close()
                gw.store = TaskStore(db_path)
                self.assertEqual(await gw._sync_resolved_native_approval_cards(), 1)
                self.assertEqual(fake_tg.edit_message.await_count, 3)
                self.assertEqual(fake_tg.clear_inline_keyboard.await_count, 0)
                for call in fake_tg.edit_message.await_args_list:
                    self.assertEqual(call.kwargs.get("reply_markup"), {"inline_keyboard": []})

                texts_by_msg = {
                    call.args[1]: call.args[2] for call in fake_tg.edit_message.await_args_list
                }
                self.assertIn("已允许（处理渠道：微信）", texts_by_msg[201])
                self.assertIn("已在其他端处理或过期", texts_by_msg[202])

                # Second sync pass is a no-op (dispatch_state == 'card_closed')
                self.assertEqual(await gw._sync_resolved_native_approval_cards(), 0)
            finally:
                gw.store.close()
                gw.lease_store.close()

    async def test_sync_retries_when_edit_message_returns_false_and_closes_on_permanent_error(self) -> None:
        from tg_muse_ondemand_gateway import TelegramClient

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "turns.sqlite3")
            state_path = os.path.join(td, "state.json")
            acc = AccountConfig(
                name="demo",
                bot_token="123456:TESTTOKEN",
                socket_path=os.path.join(td, "muse.sock"),
                systemd_unit="muse-demo.service",
                allowed_users=frozenset({777}),
                enable_native_approvals=True,
                web_wake_profile="muse-wake-demo",
                web_wake_vm_sha256="a" * 64,
            )
            cfg = GatewayConfig(
                allowed_user_ids=frozenset({777}),
                allowed_chat_ids=frozenset(),
                state_file=state_path,
                turn_db=db_path,
                accounts=[acc],
            )
            gw = Gateway(cfg)
            tg = TelegramClient("123456:TESTTOKEN")
            tg.send_message = AsyncMock(return_value={"message_id": 301})  # type: ignore[method-assign]
            tg.clear_inline_keyboard = AsyncMock()  # type: ignore[method-assign]
            tg.call = AsyncMock(  # type: ignore[method-assign]
                side_effect=[
                    RuntimeError("Telegram HTTP 502 on editMessageText"),
                    RuntimeError("Telegram API error: Bad Request: message to edit not found"),
                ]
            )
            gw.runtimes = [SimpleNamespace(cfg=acc, tg=tg)]
            try:
                now = time.time()
                gw.store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-retry-1",
                    request_hash="h-retry-1",
                    sanitized_summary="Allow upload",
                    channel="wechat",
                    now=now,
                )
                self.assertEqual(await gw._dispatch_cross_channel_native_approvals(), 1)
                gw.store.sync_native_approval_snapshot("demo", pending_ids=[], now=now)

                # First tick: transient 502 -> edit_message returns False -> card stays open
                self.assertEqual(await gw._sync_resolved_native_approval_cards(), 0)
                row_mid = gw.store.get_native_approval("demo", "ap-retry-1")
                assert row_mid is not None
                self.assertNotEqual(row_mid["dispatch_state"], "card_closed")

                # Second tick: permanent Telegram error -> edit_message returns True -> card closed
                self.assertEqual(await gw._sync_resolved_native_approval_cards(), 1)
                row_end = gw.store.get_native_approval("demo", "ap-retry-1")
                assert row_end is not None
                self.assertEqual(row_end["dispatch_state"], "card_closed")
                self.assertEqual(tg.clear_inline_keyboard.await_count, 0)
            finally:
                gw.store.close()
                gw.lease_store.close()

    def test_delta_presentation_external_link_rendered_and_browser_task_ignored(self) -> None:
        view = TurnView(session_id="sess-1", channel="wechat")
        view.acknowledge({"result": {"message_id": "u-1", "session_id": "sess-1"}})

        # browser_task presentation tombstone MUST be ignored
        emitted_bt = view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 1912,
                "payload": {
                    "message_id": "browser-task:1",
                    "kind": "browser_task",
                    "display_text": "Analyze VPS image",
                    "data": {"browser_task_id": "browser-task:1"},
                },
            }
        )
        self.assertEqual(emitted_bt, [])

        # external_link presentation card MUST be rendered as a clickable link reply
        emitted_link = view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 1925,
                "payload": {
                    "message_id": "01a282be-e10b-7fc2-bb43-02a7c5b69df0",
                    "kind": "external_link",
                    "display_text": "[approval-test-public-link.txt](https://muse.ai/files/1/2/3/approval-test-public-link.txt)",
                    "data": {
                        "url": "https://muse.ai/files/1/2/3/approval-test-public-link.txt",
                        "fallback_text": "[approval-test-public-link.txt](https://muse.ai/files/1/2/3/approval-test-public-link.txt)\n",
                    },
                },
            }
        )
        self.assertEqual(len(emitted_link), 1)
        self.assertEqual(emitted_link[0][0], "reply")
        reply = emitted_link[0][1]
        self.assertTrue(reply.done)
        self.assertIn("approval-test-public-link.txt", reply.text)
        self.assertIn("https://muse.ai/files/1/2/3/approval-test-public-link.txt", reply.text)


if __name__ == "__main__":
    unittest.main()
