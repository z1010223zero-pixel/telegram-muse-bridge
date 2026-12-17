from __future__ import annotations

import _bootstrap  # noqa: F401

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from muse_delivery import TaskStore
from wechat_bridge.context_store import ContextTokenStore
from wechat_bridge.ilink_client import ILinkClient, ILinkClientConfig
from wechat_bridge.models import Credentials, SendResult, SendStatus
from wechat_bridge.notifier import (
    MAX_TEXT_CHUNK_CHARS,
    OutboundDeliveryManager,
    WeChatNotifier,
    split_wechat_text,
)
from wechat_bridge.security import CredentialStore


class SplitWeChatTextTests(unittest.TestCase):
    def test_empty_and_invalid_inputs(self):
        self.assertEqual(split_wechat_text(""), [])
        self.assertEqual(split_wechat_text(None), [])
        with self.assertRaises(ValueError):
            split_wechat_text("text", limit=0)

    def test_chunks_respect_limit_and_prefer_newline(self):
        text = "a" * MAX_TEXT_CHUNK_CHARS + "b" * 17
        chunks = split_wechat_text(text)
        self.assertEqual([len(chunk) for chunk in chunks], [MAX_TEXT_CHUNK_CHARS, 17])
        self.assertEqual("".join(chunks), text)
        self.assertEqual(split_wechat_text("hello\nworld", limit=6), ["hello", "world"])


class OutboundDeliveryManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wechat-notifier-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = TaskStore(root / "turns.sqlite3")
        self.addCleanup(self.store.close)
        self.context_tokens = ContextTokenStore(root / "state")
        self.credentials = Credentials(
            token="bot-secret",
            bot_id="bot-1",
            user_id="owner-1",
            baseurl="https://ilinkai.weixin.qq.com",
        )
        self.credential_store = CredentialStore(root / "credentials")
        self.credential_store.save(self.credentials)
        self.requests: list[dict] = []
        dns = patch(
            "wechat_bridge.security.resolve_public_addresses",
            return_value=["93.184.216.34"],
        )
        dns.start()
        self.addCleanup(dns.stop)

    def make_manager(self, handler) -> OutboundDeliveryManager:
        client = ILinkClient(
            ILinkClientConfig(),
            transport=httpx.MockTransport(handler),
            credential_store=self.credential_store,
            redacting_secrets=(self.credentials.token,),
        )
        self.addAsyncCleanup(client.aclose)
        return OutboundDeliveryManager(
            store=self.store,
            clients={"muse-shared": client},
            context_tokens=self.context_tokens,
            context_accounts={"muse-shared": "wechat-account"},
        )

    @staticmethod
    def delivered_handler(requests: list[dict]):
        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={"ret": 0, "message_id": f"receipt-{len(requests)}"},
            )

        return handler

    async def test_notifier_chunks_with_stable_keys_and_persists_receipts(self):
        self.context_tokens.set("wechat-account", "owner-1", "context-1")
        manager = self.make_manager(self.delivered_handler(self.requests))
        notifier = WeChatNotifier(
            manager,
            account="muse-shared",
            destination="owner-1",
            turn_id="turn-1",
        )
        text = "a" * MAX_TEXT_CHUNK_CHARS + "b" * 19

        await notifier.publish(text, first=True, message_id="muse-42")
        await notifier.publish(text, first=True, message_id="muse-42")

        self.assertEqual(len(self.requests), 2)
        rows = self.store._db.execute(
            "SELECT * FROM outbound_deliveries WHERE turn_id='turn-1' ORDER BY chunk_index"
        ).fetchall()
        self.assertEqual([row["payload_text"] for row in rows], [text[:3500], text[3500:]])
        self.assertEqual([row["status"] for row in rows], ["delivered", "delivered"])
        self.assertEqual([row["attempts"] for row in rows], [1, 1])
        self.assertEqual([row["receipt_id"] for row in rows], ["receipt-1", "receipt-2"])
        self.assertTrue(
            all(request["msg"]["client_id"].startswith("wm-") for request in self.requests)
        )
        self.assertNotEqual(
            self.requests[0]["msg"]["client_id"], self.requests[1]["msg"]["client_id"]
        )
        self.assertTrue(
            all(request["msg"]["context_token"] == "context-1" for request in self.requests)
        )

        pending = self.store.pending_outbound_deliveries(
            channel="wechat", statuses=("pending", "pending_refresh")
        )
        self.assertEqual(pending, [])

    async def test_late_suffix_uses_a_new_key_and_is_not_lost(self):
        self.context_tokens.set("wechat-account", "owner-1", "context-1")
        manager = self.make_manager(self.delivered_handler(self.requests))
        notifier = WeChatNotifier(
            manager, account="muse-shared", destination="owner-1", turn_id="turn-late",
        )

        self.assertTrue(await notifier.publish("abc", first=True, message_id="muse-late"))
        self.assertTrue(await notifier.publish("def", first=False, message_id="muse-late"))
        self.assertTrue(await notifier.publish("def", first=False, message_id="muse-late"))

        self.assertEqual(
            [request["msg"]["item_list"][0]["text_item"]["text"] for request in self.requests],
            ["abc", "def"],
        )
        self.assertEqual(len(self.store.pending_outbound_deliveries(channel="wechat")), 0)

    async def test_uncertain_chunk_blocks_later_chunks(self):
        self.context_tokens.set("wechat-account", "owner-1", "context-1")

        def uncertain_first(request: httpx.Request) -> httpx.Response:
            self.requests.append(json.loads(request.content))
            if len(self.requests) == 1:
                return httpx.Response(200, json={"message_id": "unconfirmed"})
            return httpx.Response(200, json={"ret": 0})

        manager = self.make_manager(uncertain_first)
        notifier = WeChatNotifier(
            manager, account="muse-shared", destination="owner-1", turn_id="turn-order",
        )
        self.assertFalse(await notifier.publish(
            "a" * MAX_TEXT_CHUNK_CHARS + "b", first=True, message_id="muse-order"
        ))

        self.assertEqual(len(self.requests), 1)
        rows = self.store._db.execute(
            "SELECT status FROM outbound_deliveries WHERE turn_id='turn-order'"
        ).fetchall()
        self.assertEqual([row["status"] for row in rows], ["uncertain"])

    async def test_file_delivery_is_durable_idempotent_and_returns_confirmation(self):
        self.context_tokens.set("wechat-account", "owner-1", "context-1")
        manager = self.make_manager(self.delivered_handler(self.requests))
        media = SimpleNamespace(
            send_file=AsyncMock(return_value=SendResult(
                status=SendStatus.DELIVERED, client_id="file-client", message_id="file-receipt",
            )),
            allowed_upload_roots=(Path(self.tmp.name),),
        )
        manager.media_managers["muse-shared"] = media
        path = Path(self.tmp.name) / "report.txt"
        path.write_text("report", encoding="utf-8")
        notifier = WeChatNotifier(
            manager, account="muse-shared", destination="owner-1", turn_id="turn-file",
        )

        self.assertTrue(await notifier.publish_file(str(path), "caption", message_id="muse-file"))
        self.assertTrue(await notifier.publish_file(str(path), "caption", message_id="muse-file"))

        media.send_file.assert_awaited_once()
        row = self.store.get_outbound_delivery(
            "wechat", "muse-shared", "owner-1", "turn-file:muse-file"
        )
        self.assertEqual(row["payload_kind"], "file")
        self.assertEqual(row["payload_text"], "caption")
        self.assertEqual(Path(row["media_path"]), path)
        self.assertEqual(row["media_name"], "report.txt")
        self.assertEqual(row["status"], "delivered")
        self.assertEqual(row["receipt_id"], "file-receipt")
        self.assertEqual(self.requests, [])

    async def test_unconfirmed_delivery_is_false_and_does_not_mark_reply_delivered(self):
        self.context_tokens.set("wechat-account", "owner-1", "context-1")

        def uncertain_handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(json.loads(request.content))
            return httpx.Response(200, json={"message_id": "unconfirmed"})

        manager = self.make_manager(uncertain_handler)
        notifier = WeChatNotifier(
            manager, account="muse-shared", destination="owner-1", turn_id="turn-uncertain",
        )
        self.assertFalse(await notifier.publish("uncertain", first=True, message_id="muse-44"))
        self.assertFalse(self.store.was_delivered(
            "muse-shared", "muse-44", channel="wechat"
        ))
        row = self.store._db.execute(
            "SELECT * FROM outbound_deliveries WHERE turn_id='turn-uncertain'"
        ).fetchone()
        self.assertEqual(row["status"], "uncertain")
        self.assertIsNone(row["receipt_id"])

    async def test_notifier_status_silent_by_default_and_turn_scoped_when_opted_in(self):
        self.context_tokens.set("wechat-account", "owner-1", "context-1")
        manager = self.make_manager(self.delivered_handler(self.requests))

        # Default (emit_status_messages=False): suppress noisy "is working" & "✅" bubbles
        quiet_notifier = WeChatNotifier(
            manager,
            account="muse-shared",
            destination="owner-1",
            turn_id="turn-quiet",
        )
        await quiet_notifier.ensure_status("is working")
        await quiet_notifier.set_status("✅ 完成 · 0分12秒")
        self.assertEqual(len(self.requests), 0)
        await quiet_notifier.set_status("⚠️ timeout")
        self.assertEqual(len(self.requests), 1)
        self.requests.clear()

        # Opt-in (emit_status_messages=True): emit start & terminal status bubbles
        notifier = WeChatNotifier(
            manager,
            account="muse-shared",
            destination="owner-1",
            turn_id="turn-2",
            emit_status_messages=True,
        )

        await notifier.ensure_status("working")
        await notifier.set_status("✅ done")
        await notifier.set_status("not a terminal status")

        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0]["msg"]["item_list"][0]["text_item"]["text"], "⏳ working")
        self.assertEqual(self.requests[1]["msg"]["item_list"][0]["text_item"]["text"], "✅ done")
        keys = {
            row["idempotency_key"]
            for row in self.store.pending_outbound_deliveries(
                channel="wechat", statuses=("delivered",)
            )
            if str(row["idempotency_key"]).startswith("turn-2:")
        }
        self.assertEqual(len(keys), 2)
        self.assertTrue(all(key.startswith("turn-2:status:") for key in keys))

    async def test_pending_refresh_invalidates_token_and_replays_with_stable_client_id(self):
        responses = iter(
            [
                {"ret": -2},
                {"ret": 0, "message_id": "fresh-receipt"},
            ]
        )

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(json.loads(request.content))
            return httpx.Response(200, json=next(responses))

        self.context_tokens.set("wechat-account", "owner-1", "old-context")
        manager = self.make_manager(handler)
        await manager.publish(
            account="muse-shared",
            destination="owner-1",
            text="retry me",
            turn_id="turn-3",
            muse_msg_id="muse-43",
            idempotency_key="turn-3:muse-43",
        )

        row = self.store._db.execute(
            "SELECT * FROM outbound_deliveries WHERE turn_id='turn-3'"
        ).fetchone()
        self.assertEqual(row["status"], "pending_refresh")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["last_error"], "context token refresh required")
        self.assertTrue(self.context_tokens.get("wechat-account", "owner-1").invalid)
        self.assertIsNone(row["receipt_id"])

        self.context_tokens.set("wechat-account", "owner-1", "fresh-context")
        fresh_manager = self.make_manager(handler)
        await fresh_manager.attempt(row)

        delivered = self.store.get_outbound_delivery(
            "wechat", "muse-shared", "owner-1", row["idempotency_key"]
        )
        self.assertEqual(delivered["status"], "delivered")
        self.assertEqual(delivered["attempts"], 2)
        self.assertEqual(delivered["receipt_id"], "fresh-receipt")
        self.assertEqual(delivered["payload_text"], "retry me")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[0]["msg"]["context_token"], "old-context")
        self.assertEqual(self.requests[1]["msg"]["context_token"], "fresh-context")
        self.assertEqual(
            self.requests[0]["msg"]["client_id"], self.requests[1]["msg"]["client_id"]
        )


if __name__ == "__main__":
    unittest.main()
