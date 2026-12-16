"""Security hardening tests for wechat-bridge (PR #5 / Agent C)."""

from __future__ import annotations

import _bootstrap  # noqa: F401

import asyncio
import copy
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from muse_delivery import TaskStore
from wechat_bridge.context_store import ContextTokenStore
from wechat_bridge.ilink_client import ILinkClient, ILinkClientConfig
from wechat_bridge.media import MediaError, WeChatMediaManager, _encrypt_aes_ecb
from wechat_bridge.models import Credentials, ILinkError, ILinkMessage, MessageItem, SendResult, SendStatus
from wechat_bridge.notifier import OutboundDeliveryManager, WeChatNotifier
from wechat_bridge.security import CredentialStore, SecurityError, read_private_json
from wechat_bridge.service import WeChatService
from wechat_bridge.service_config import WeChatAccountConfig, WeChatGatewayConfig, load_wechat_config
from wechat_bridge.sessions import WeChatSessionStore
from wechat_bridge.sync_store import SyncStore

BASE = "https://ilinkai.weixin.qq.com"
PUBLIC_DNS = [(2, 1, 6, "", ("93.184.216.34", 443))]
KEY = bytes(range(16))


def _public_resolver(host: str, port: int):
    return PUBLIC_DNS


class FallbackHashTests(unittest.TestCase):
    def _msg(
        self,
        *,
        from_user_id: str = "user-a",
        to_user_id: str = "bot-1",
        text: str = "",
        create_time_ms: int = 1700000000000,
        run_id: str | None = None,
        context_token: str | None = None,
        items: tuple[MessageItem, ...] = (),
    ) -> ILinkMessage:
        if text and not items:
            items = (MessageItem(type=1, text=text),)
        return ILinkMessage(
            message_id=None,
            seq=None,
            client_id=None,
            from_user_id=from_user_id,
            to_user_id=to_user_id,
            create_time_ms=create_time_ms,
            run_id=run_id,
            context_token=context_token,
            item_list=items,
        )

    def test_different_senders_same_ms_do_not_collide(self):
        m1 = self._msg(from_user_id="alice", text="hello")
        m2 = self._msg(from_user_id="bob", text="hello")
        h1 = WeChatService._event_id(m1, account="acct1")
        h2 = WeChatService._event_id(m2, account="acct1")
        self.assertTrue(h1.startswith("hash:"))
        self.assertNotEqual(h1, h2)

    def test_different_accounts_same_sender_same_ms_do_not_collide(self):
        m = self._msg(from_user_id="alice", text="hello")
        h1 = WeChatService._event_id(m, account="acct1")
        h2 = WeChatService._event_id(m, account="acct2")
        self.assertNotEqual(h1, h2)

    def test_different_media_same_sender_same_ms_do_not_collide(self):
        img1 = MessageItem.from_dict(
            {
                "type": 2,
                "image_item": {
                    "aeskey": "00" * 16,
                    "media": {"encrypt_query_param": "param-1", "full_url": "https://cdn/1"},
                },
            }
        )
        img2 = MessageItem.from_dict(
            {
                "type": 2,
                "image_item": {
                    "aeskey": "11" * 16,
                    "media": {"encrypt_query_param": "param-2", "full_url": "https://cdn/2"},
                },
            }
        )
        file1 = MessageItem.from_dict(
            {
                "type": 4,
                "file_item": {
                    "file_name": "a.pdf",
                    "len": "1024",
                    "media": {"encrypt_query_param": "param-f1"},
                },
            }
        )
        file2 = MessageItem.from_dict(
            {
                "type": 4,
                "file_item": {
                    "file_name": "b.pdf",
                    "len": "2048",
                    "media": {"encrypt_query_param": "param-f1"},
                },
            }
        )
        hashes = {
            WeChatService._event_id(self._msg(items=(item,)), account="acct1")
            for item in (img1, img2, file1, file2)
        }
        self.assertEqual(len(hashes), 4)

    def test_fallback_fingerprint_includes_session_id_and_hides_raw_secrets(self):
        m1 = self._msg(from_user_id="alice", context_token="ctx-secret-1", run_id="run-1")
        m2 = self._msg(from_user_id="alice", context_token="ctx-secret-2", run_id="run-1")
        self.assertNotEqual(
            WeChatService._event_id(m1, account="acct1"),
            WeChatService._event_id(m2, account="acct1"),
        )
        fp_text = json.dumps(m1.fallback_fingerprint(account="acct1"))
        self.assertNotIn("ctx-secret-1", fp_text)


class WeChatConfigHardeningTests(unittest.TestCase):
    def setUp(self):
        tpl = Path(__file__).resolve().parents[1] / "config.template.json"
        self.template = json.loads(tpl.read_text(encoding="utf-8"))

    def _load(self, data: dict):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return load_wechat_config(path)

    def test_rejects_path_unsafe_account_and_muse_account_names(self):
        for bad in ("", "   ", ".hidden", "..", "a..b", "a/b", "a\\b", "a\x00b", "a\nb", "a:b", " lead"):
            with self.subTest(bad=bad):
                data = copy.deepcopy(self.template)
                data["accounts"][0]["name"] = bad
                with self.assertRaises(ValueError):
                    self._load(data)

                data2 = copy.deepcopy(self.template)
                data2["accounts"][0]["muse_account"] = bad
                with self.assertRaises(ValueError):
                    self._load(data2)

    def test_rejects_conflicting_socket_and_unit_unless_explicitly_shared(self):
        data = copy.deepcopy(self.template)
        second = copy.deepcopy(data["accounts"][0])
        second["name"] = "wechat2"
        second["muse_account"] = "account2"
        # Same socket_path and systemd_unit -> rejected
        data["accounts"].append(second)
        with self.assertRaises(ValueError):
            self._load(data)

        # Distinct socket_path, same systemd_unit -> rejected
        data2 = copy.deepcopy(data)
        data2["accounts"][1]["socket_path"] = "/run/musegadget-account2/musegadget.sock"
        with self.assertRaises(ValueError):
            self._load(data2)

        # Distinct systemd_unit, same socket_path -> rejected
        data3 = copy.deepcopy(data)
        data3["accounts"][1]["systemd_unit"] = "musegadget@account2.service"
        with self.assertRaises(ValueError):
            self._load(data3)

        # Explicitly shared on BOTH accounts -> allowed
        data4 = copy.deepcopy(data)
        for acc in data4["accounts"]:
            acc["allow_shared_socket"] = True
            acc["allow_shared_unit"] = True
        cfg = self._load(data4)
        self.assertEqual(len(cfg.accounts), 2)

    def test_rejects_duplicate_wechat_credentials_across_accounts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cred_dir = root / "creds"
            CredentialStore(cred_dir / "wechat1").save(
                Credentials("shared-token", "bot-1", "owner-1", BASE)
            )
            CredentialStore(cred_dir / "wechat2").save(
                Credentials("shared-token", "bot-2", "owner-2", BASE)
            )
            cfg = WeChatGatewayConfig(
                turn_db=str(root / "turns.sqlite3"),
                state_file=str(root / "state.json"),
                credential_dir=str(cred_dir),
                inbox_dir=str(root / "inbox"),
                accounts=(
                    WeChatAccountConfig(
                        name="wechat1",
                        muse_account="muse1",
                        socket_path=str(root / "s1.sock"),
                        systemd_unit="musegadget@1.service",
                    ),
                    WeChatAccountConfig(
                        name="wechat2",
                        muse_account="muse2",
                        socket_path=str(root / "s2.sock"),
                        systemd_unit="musegadget@2.service",
                    ),
                ),
            )
            svc = WeChatService(cfg)
            with self.assertRaisesRegex(ValueError, "duplicate WeChat credentials"):
                svc.initialize()


class MediaScopeAndQuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_upload_confinement_and_symlink_rejection(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if request.url.path.endswith("/getuploadurl"):
                return httpx.Response(200, json={"ret": 0, "upload_param": "p"})
            if request.url.path == "/c2c/upload":
                return httpx.Response(200, headers={"x-encrypted-param": "e"})
            return httpx.Response(200, json={"ret": 0})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allowed = root / "allowed"
            allowed.mkdir()
            sibling = root / "allowed-evil"
            sibling.mkdir()
            secret = sibling / "secret.txt"
            secret.write_bytes(b"top-secret")
            ok_file = allowed / "ok.txt"
            ok_file.write_bytes(b"hello")
            link_inside = allowed / "escape.txt"
            link_inside.symlink_to(secret)
            link_dir = allowed / "sublink"
            link_dir.symlink_to(sibling)

            store = CredentialStore(root / "creds")
            store.save(Credentials("tok", "bot", "user", BASE))
            async with ILinkClient(
                ILinkClientConfig(resolver=_public_resolver),
                transport=httpx.MockTransport(handler),
                credential_store=store,
            ) as client:
                # 1. Fail-closed when allowed_upload_roots is empty
                no_roots = WeChatMediaManager(client, resolver=_public_resolver)
                with self.assertRaises(MediaError) as raised:
                    await no_roots.upload_file("u1", ok_file)
                self.assertEqual(raised.exception.kind, "security")

                # 2. Confined manager
                confined = WeChatMediaManager(
                    client, resolver=_public_resolver, allowed_upload_roots=(allowed,)
                )
                # Reject sibling directory with shared prefix
                with self.assertRaises(MediaError) as raised:
                    await confined.upload_file("u1", secret)
                self.assertEqual(raised.exception.kind, "security")
                # Reject traversal
                with self.assertRaises(MediaError) as raised:
                    await confined.upload_file("u1", allowed / ".." / "allowed-evil" / "secret.txt")
                self.assertEqual(raised.exception.kind, "security")
                # Reject leaf symlink inside allowed root
                with self.assertRaises(MediaError) as raised:
                    await confined.upload_file("u1", link_inside)
                self.assertEqual(raised.exception.kind, "security")
                # Reject symlinked parent dir inside allowed root
                with self.assertRaises(MediaError) as raised:
                    await confined.upload_file("u1", link_dir / "secret.txt")
                self.assertEqual(raised.exception.kind, "security")
                self.assertEqual(calls, [])

                # Allow legitimate regular file inside allowed root
                uploaded = await confined.upload_file("u1", ok_file)
                self.assertEqual(uploaded.size, 5)

    async def test_notifier_publish_file_blocks_outside_root_before_db_record(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            allowed = root / "allowed"
            allowed.mkdir()
            outside = root / "host_secret.txt"
            outside.write_text("secret", encoding="utf-8")

            store = TaskStore(root / "turns.sqlite3")
            self.addCleanup(store.close)
            ctx = ContextTokenStore(root / "state")
            ctx.set("acct", "owner", "ctx-tok")
            fake_media = SimpleNamespace(
                send_file=AsyncMock(
                    return_value=SendResult(SendStatus.DELIVERED, "cid", message_id="m1")
                ),
                allowed_upload_roots=(allowed,),
            )
            mgr = OutboundDeliveryManager(
                store=store,
                clients={"muse1": SimpleNamespace()},
                context_tokens=ctx,
                context_accounts={"muse1": "acct"},
                media_managers={"muse1": fake_media},
            )
            notifier = WeChatNotifier(mgr, account="muse1", destination="owner", turn_id="t1")

            with self.assertRaises(MediaError) as raised:
                await notifier.publish_file(str(outside), "exfil", message_id="m-exfil")
            self.assertEqual(raised.exception.kind, "security")
            fake_media.send_file.assert_not_awaited()
            self.assertIsNone(
                store.get_outbound_delivery("wechat", "muse1", "owner", "t1:m-exfil")
            )

    async def test_media_download_permissions_and_account_global_quotas(self):
        ciphertext = _encrypt_aes_ecb(b"0123456789", KEY)  # 10 bytes plaintext

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=ciphertext)

        item = MessageItem.from_dict(
            {
                "type": 2,
                "image_item": {
                    "aeskey": KEY.hex(),
                    "media": {"encrypt_query_param": "p1"},
                },
            }
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inbox_root = root / "inbox"
            acct1_dir = inbox_root / "acct1"
            acct2_dir = inbox_root / "acct2"
            store = CredentialStore(root / "creds")
            store.save(Credentials("tok", "bot", "user", BASE))
            async with ILinkClient(
                ILinkClientConfig(resolver=_public_resolver),
                transport=httpx.MockTransport(handler),
                credential_store=store,
            ) as client:
                mgr = WeChatMediaManager(
                    client,
                    resolver=_public_resolver,
                    account_quota_bytes=15,
                    global_quota_bytes=25,
                    quota_root=inbox_root,
                )
                first = await mgr.download_item(item, acct1_dir)
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(acct1_dir.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o600)

                # Second 10-byte file in acct1 exceeds account quota (10 + 10 > 15)
                with self.assertRaises(MediaError) as raised:
                    await mgr.download_item(item, acct1_dir)
                self.assertEqual(raised.exception.kind, "quota_exceeded")

                # First 10-byte file in acct2 succeeds (global 10 + 10 = 20 <= 25)
                await mgr.download_item(item, acct2_dir)

                # Second file in acct2 would exceed both account (20 > 15) and global (30 > 25);
                # test global quota directly via a 3rd account
                acct3_dir = inbox_root / "acct3"
                with self.assertRaises(MediaError) as raised:
                    await mgr.download_item(item, acct3_dir)
                self.assertEqual(raised.exception.kind, "quota_exceeded")


class AuditHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_with_client_still_blocks_redirects(self):
        seen_paths = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_paths.append(request.url.path)
            if request.url.path.endswith("/getupdates"):
                return httpx.Response(302, headers={"Location": "https://ilinkai.weixin.qq.com/stolen"})
            return httpx.Response(200, json={"ret": 0})

        with tempfile.TemporaryDirectory() as td:
            store = CredentialStore(td)
            store.save(Credentials("secret-tok", "bot", "user", BASE))
            # Even if caller passes a client with follow_redirects=True, ILinkClient must block 3xx
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler), follow_redirects=True
            ) as raw_client:
                client = ILinkClient.with_client(
                    raw_client,
                    ILinkClientConfig(resolver=_public_resolver),
                    credential_store=store,
                )
                with self.assertRaises(ILinkError) as raised:
                    await client.get_updates("", retries=0)
                self.assertEqual(raised.exception.status_code, 302)
                self.assertEqual(seen_paths, ["/ilink/bot/getupdates"])

    def test_private_json_rejects_symlink_and_broad_permissions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real = root / "real.json"
            real.write_text('{"get_updates_buf": "ok"}', encoding="utf-8")
            real.chmod(0o600)
            link = root / "link.json"
            link.symlink_to(real)
            with self.assertRaises(SecurityError):
                read_private_json(link)

            if os.name == "posix":
                real.chmod(0o644)
                with self.assertRaises(SecurityError):
                    read_private_json(real)

    def test_session_store_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real = root / "real.json"
            real.write_text('{"version": 1, "chats": {}}', encoding="utf-8")
            link = root / "state.json"
            link.symlink_to(real)
            with self.assertRaises(ValueError):
                WeChatSessionStore(link)


if __name__ == "__main__":
    unittest.main()
