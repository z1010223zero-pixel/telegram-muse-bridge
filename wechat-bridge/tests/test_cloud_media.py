"""Offline tests for WeChat cloud media attachment forwarding."""

from __future__ import annotations

import _bootstrap  # noqa: F401

import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from muse_delivery import MediaAttachment
from wechat_bridge.models import Credentials
from wechat_bridge.notifier import WeChatNotifier
from wechat_bridge.security import CredentialStore, SecurityError
from wechat_bridge.service import WeChatService
from wechat_bridge.service_config import (
    WeChatAccountConfig,
    WeChatGatewayConfig,
    load_wechat_config,
)


class WeChatCloudMediaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="wechat-cloud-media-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        dns = patch(
            "wechat_bridge.security.resolve_public_addresses",
            return_value=["93.184.216.34"],
        )
        dns.start()
        self.addCleanup(dns.stop)

    def _make_service(self, *, enable_forwarding: bool = False) -> WeChatService:
        cred_dir = self.root / "creds"
        CredentialStore(cred_dir / "wx1").save(
            Credentials(
                token="tok-secret-1",
                bot_id="bot-1",
                user_id="owner-1",
                baseurl="https://ilinkai.weixin.qq.com",
            )
        )
        cfg = WeChatGatewayConfig(
            turn_db=str(self.root / "turns.sqlite3"),
            state_file=str(self.root / "state.json"),
            credential_dir=str(cred_dir),
            inbox_dir=str(self.root / "inbox"),
            enable_cloud_media_forwarding=False,
            accounts=(
                WeChatAccountConfig(
                    name="wx1",
                    muse_account="duoji",
                    socket_path=str(self.root / "muse.sock"),
                    systemd_unit="musegadget@duoji.service",
                    web_wake_profile="muse-wake-duoji",
                    web_wake_vm_sha256="a" * 64,
                    enable_cloud_media_forwarding=enable_forwarding,
                ),
            ),
        )
        transport = httpx.MockTransport(lambda _req: httpx.Response(200, json={"ret": 0}))
        svc = WeChatService(cfg, transports={"wx1": transport})
        svc.initialize()
        self.addCleanup(self._cleanup_service, svc)
        return svc

    def _cleanup_service(self, svc: WeChatService) -> None:
        if svc.store is not None:
            svc.store.close()
        if svc.lease_store is not None:
            svc.lease_store.close()
        if svc.alert_store is not None:
            svc.alert_store.close()

    def test_load_wechat_config_parses_cloud_media_flag(self) -> None:
        cfg_file = self.root / "config.json"
        base = {
            "turn_db": str(self.root / "turns.sqlite3"),
            "state_file": str(self.root / "state.json"),
            "credential_dir": str(self.root / "creds"),
            "inbox_dir": str(self.root / "inbox"),
            "accounts": [
                {
                    "name": "wx1",
                    "muse_account": "duoji",
                    "socket_path": str(self.root / "muse.sock"),
                    "systemd_unit": "musegadget@duoji.service",
                }
            ],
        }
        cfg_file.write_text(json.dumps(base), encoding="utf-8")
        loaded = load_wechat_config(cfg_file)
        self.assertFalse(loaded.enable_cloud_media_forwarding)
        self.assertIsNone(loaded.accounts[0].enable_cloud_media_forwarding)

        base["accounts"][0]["enable_cloud_media_forwarding"] = True
        cfg_file.write_text(json.dumps(base), encoding="utf-8")
        loaded2 = load_wechat_config(cfg_file)
        self.assertTrue(loaded2.accounts[0].enable_cloud_media_forwarding)

        base["accounts"][0]["enable_cloud_media_forwarding"] = "yes"
        cfg_file.write_text(json.dumps(base), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_wechat_config(cfg_file)

    def test_load_wechat_config_validates_webhook_offline_without_dns(self) -> None:
        cfg_file = self.root / "config-webhook.json"
        cfg_data = {
            "turn_db": str(self.root / "turns.sqlite3"),
            "state_file": str(self.root / "state.json"),
            "credential_dir": str(self.root / "creds"),
            "inbox_dir": str(self.root / "inbox"),
            "alert_webhook_url": "https://alerts.example.invalid/hook",
            "accounts": [
                {
                    "name": "wx1",
                    "muse_account": "duoji",
                    "socket_path": str(self.root / "muse.sock"),
                    "systemd_unit": "musegadget@duoji.service",
                }
            ],
        }
        cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")
        with patch("socket.getaddrinfo", side_effect=OSError("DNS offline")):
            loaded = load_wechat_config(cfg_file)
        self.assertEqual(loaded.alert_webhook_url, "https://alerts.example.invalid/hook")

        # Literal private IP and non-HTTPS still rejected statically
        for bad in (
            "http://alerts.example.com/hook",
            "https://127.0.0.1/hook",
            "https://localhost/hook",
            "https://10.0.0.5/hook",
            "https://alerts.example.com:8443/hook",
        ):
            cfg_data["alert_webhook_url"] = bad
            cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")
            with self.assertRaises(ValueError, msg=bad):
                load_wechat_config(cfg_file)

    async def test_deliver_cloud_media_disabled_and_enabled(self) -> None:
        video_att = MediaAttachment(
            media_id="media:m1:0",
            kind="video",
            sandbox_path="sandbox://workspace/ep01.mp4",
            filename="ep01.mp4",
            mime="video/mp4",
            byte_len=2048,
            label="第1集",
        )
        image_att = MediaAttachment(
            media_id="media:m2:0",
            kind="image",
            sandbox_path="sandbox://workspace/cover-a.jpg",
            filename="cover-a.jpg",
            mime="image/jpeg",
            byte_len=1024,
            label="封面A",
        )
        file_att = MediaAttachment(
            media_id="media:m3:0",
            kind="file",
            sandbox_path="sandbox://workspace/publish-pack.md",
            filename="publish-pack.md",
            mime="text/markdown",
            byte_len=256,
            label="发布包",
        )

        # 1. Disabled -> fallback notice, no worker fetch
        svc_off = self._make_service(enable_forwarding=False)
        rt_off = svc_off.runtimes["duoji"]
        assert svc_off.outbox is not None
        notifier_off = WeChatNotifier(
            svc_off.outbox, account="duoji", destination="owner-1", turn_id="t-off"
        )
        notifier_off.publish = AsyncMock(return_value=True)  # type: ignore[method-assign]
        svc_off._fetch_workspace_file = AsyncMock()
        ok = await svc_off._deliver_cloud_media(rt_off, notifier_off, video_att)
        self.assertTrue(ok)
        svc_off._fetch_workspace_file.assert_not_called()
        notifier_off.publish.assert_awaited_once()
        self.assertIn("ep01.mp4", notifier_off.publish.await_args.args[0])

        # 2. Enabled -> stages 0600 files under artifact_store.root and dispatches video/image/file
        svc_on = self._make_service(enable_forwarding=True)
        rt_on = svc_on.runtimes["duoji"]
        assert svc_on.outbox is not None
        notifier_on = WeChatNotifier(
            svc_on.outbox, account="duoji", destination="owner-1", turn_id="t-on"
        )
        notifier_on.publish = AsyncMock(return_value=True)  # type: ignore[method-assign]
        notifier_on.publish_video = AsyncMock(return_value=True)  # type: ignore[method-assign]
        notifier_on.publish_image = AsyncMock(return_value=True)  # type: ignore[method-assign]
        notifier_on.publish_file = AsyncMock(return_value=True)  # type: ignore[method-assign]

        async def _fake_fetch(_acct, _prof, _sha, spath, **_kw):
            if spath.endswith(".mp4"):
                return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00", {"ok": True, "filename": "ep01.mp4"}
            if spath.endswith(".jpg"):
                return b"\xff\xd8\xffJPG", {"ok": True, "filename": "cover-a.jpg"}
            return b"# pack\n", {"ok": True, "filename": "publish-pack.md"}

        svc_on._fetch_workspace_file = _fake_fetch

        self.assertTrue(await svc_on._deliver_cloud_media(rt_on, notifier_on, video_att))
        self.assertTrue(await svc_on._deliver_cloud_media(rt_on, notifier_on, image_att))
        self.assertTrue(await svc_on._deliver_cloud_media(rt_on, notifier_on, file_att))

        notifier_on.publish_video.assert_awaited_once()
        notifier_on.publish_image.assert_awaited_once()
        notifier_on.publish_file.assert_awaited_once()

        # Note: after confirmed publish_video succeeds, staged file is immediately cleaned up
        staged_video = Path(notifier_on.publish_video.await_args.args[0])
        self.assertIn(svc_on.artifact_store.root.resolve(), staged_video.resolve().parents)
        self.assertFalse(staged_video.exists())

        # 3. Fetch error -> graceful fallback notice
        svc_on._fetch_workspace_file = AsyncMock(return_value=(None, {"ok": False, "code": "vm_sleeping"}))
        self.assertTrue(await svc_on._deliver_cloud_media(rt_on, notifier_on, video_att))
        notifier_on.publish.assert_awaited_once()
        self.assertIn("休眠", notifier_on.publish.await_args.args[0])

    async def test_fallback_pending_refresh_returns_true_and_cleanup_protects_pending_file(self) -> None:
        svc = self._make_service(enable_forwarding=True)
        rt = svc.runtimes["duoji"]
        assert svc.outbox is not None and svc.store is not None
        # Real WeChatNotifier with NO context token -> outbox queues as pending_refresh & returns False
        notifier = WeChatNotifier(
            svc.outbox, account="duoji", destination="owner-1", turn_id="t-pending"
        )
        video_att = MediaAttachment(
            media_id="media:m9:video:1234567890ab",
            kind="video",
            sandbox_path="sandbox://workspace/ep01.mp4",
            filename="ep01.mp4",
            mime="video/mp4",
            byte_len=1024,
        )
        # 1. Fetch fails -> _fallback() queues pending_refresh and MUST return True (no Chromium loop!)
        svc._fetch_workspace_file = AsyncMock(return_value=(None, {"ok": False, "code": "vm_sleeping"}))
        handled = await svc._deliver_cloud_media(rt, notifier, video_att)
        self.assertTrue(handled)

        # 2. Staged file referenced by pending_refresh outbox row is preserved by cleanup_expired
        staged = svc._stage_cloud_media_file("duoji", "keep.mp4", b"DATA")
        self.assertEqual(stat.S_IMODE(os.stat(staged).st_mode), 0o600)
        os.utime(staged, (1.0, 1.0))  # artificially expired
        removed = svc.artifact_store.cleanup_expired(protected_paths={staged})
        self.assertEqual(removed, 0)
        self.assertTrue(staged.exists())
        removed2 = svc.artifact_store.cleanup_expired()
        self.assertEqual(removed2, 1)
        self.assertFalse(staged.exists())

    async def test_magic_byte_routing_fallback_and_symlink_acct_dir_rejection(self) -> None:
        svc = self._make_service(enable_forwarding=True)
        rt = svc.runtimes["duoji"]
        assert svc.outbox is not None
        notifier = WeChatNotifier(
            svc.outbox, account="duoji", destination="owner-1", turn_id="t-magic"
        )
        notifier.publish = AsyncMock(return_value=True)  # type: ignore[method-assign]
        notifier.publish_video = AsyncMock(return_value=True)  # type: ignore[method-assign]
        notifier.publish_image = AsyncMock(return_value=True)  # type: ignore[method-assign]
        notifier.publish_file = AsyncMock(return_value=True)  # type: ignore[method-assign]

        # 1. Disguised SVG claiming image/jpeg -> must fall back to publish_file
        svg_att = MediaAttachment(
            media_id="media:m10:0",
            kind="image",
            sandbox_path="sandbox://workspace/fake.jpg",
            filename="fake.jpg",
            mime="image/jpeg",
            byte_len=32,
        )
        svc._fetch_workspace_file = AsyncMock(return_value=(b"<svg><script/></svg>", {"ok": True, "filename": "fake.jpg"}))
        self.assertTrue(await svc._deliver_cloud_media(rt, notifier, svg_att))
        notifier.publish_image.assert_not_awaited()
        self.assertEqual(notifier.publish_file.await_count, 1)

        # 2. WebP image -> falls back to publish_file
        webp_att = MediaAttachment(
            media_id="media:m11:0",
            kind="image",
            sandbox_path="sandbox://workspace/pic.webp",
            filename="pic.webp",
            mime="image/webp",
            byte_len=32,
        )
        svc._fetch_workspace_file = AsyncMock(return_value=(b"RIFF\x10\x00\x00\x00WEBPdata", {"ok": True, "filename": "pic.webp"}))
        self.assertTrue(await svc._deliver_cloud_media(rt, notifier, webp_att))
        notifier.publish_image.assert_not_awaited()
        self.assertEqual(notifier.publish_file.await_count, 2)

        # 3. Non-MP4 bytes claiming video/mp4 -> falls back to publish_file
        bad_vid_att = MediaAttachment(
            media_id="media:m12:0",
            kind="video",
            sandbox_path="sandbox://workspace/clip.mp4",
            filename="clip.mp4",
            mime="video/mp4",
            byte_len=32,
        )
        svc._fetch_workspace_file = AsyncMock(return_value=(b"NOT_AN_MP4_CONTAINER", {"ok": True, "filename": "clip.mp4"}))
        self.assertTrue(await svc._deliver_cloud_media(rt, notifier, bad_vid_att))
        notifier.publish_video.assert_not_awaited()
        self.assertEqual(notifier.publish_file.await_count, 3)

        # 4. Real PNG image -> routes to publish_image
        png_att = MediaAttachment(
            media_id="media:m13:0",
            kind="image",
            sandbox_path="sandbox://workspace/ok.png",
            filename="ok.png",
            mime="image/png",
            byte_len=32,
        )
        svc._fetch_workspace_file = AsyncMock(return_value=(b"\x89PNG\r\n\x1a\nPNGDATA", {"ok": True, "filename": "ok.png"}))
        self.assertTrue(await svc._deliver_cloud_media(rt, notifier, png_att))
        notifier.publish_image.assert_awaited_once()

        # 5. Symlinked cloud-<hash> account dir is rejected BEFORE ensure_private_directory chmods target
        outside = self.root / "outside-dir"
        outside.mkdir(mode=0o755)
        os.chmod(outside, 0o755)
        safe_acct = hashlib.sha256(b"sym-acct").hexdigest()[:16]
        link_path = svc.artifact_store.root / f"cloud-{safe_acct}"
        os.symlink(outside, link_path)
        with self.assertRaises(SecurityError):
            svc._stage_cloud_media_file("sym-acct", "a.bin", b"hello")
        # Target directory mode must remain untouched (0o755, NOT 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(outside).st_mode), 0o755)

    def test_load_wechat_config_validates_max_cloud_media_per_turn(self) -> None:
        cfg_file = self.root / "batch-cap.json"
        base = {
            "turn_db": str(self.root / "turns.sqlite3"),
            "state_file": str(self.root / "state.json"),
            "credential_dir": str(self.root / "creds"),
            "inbox_dir": str(self.root / "inbox"),
            "accounts": [
                {
                    "name": "wx1",
                    "muse_account": "duoji",
                    "socket_path": str(self.root / "muse.sock"),
                    "systemd_unit": "musegadget@duoji.service",
                }
            ],
        }
        cfg_file.write_text(json.dumps(base), encoding="utf-8")
        os.chmod(cfg_file, 0o600)
        self.assertEqual(load_wechat_config(cfg_file).max_cloud_media_per_turn, 6)

        for bad in (0, 25, True):
            cfg_file.write_text(json.dumps({**base, "max_cloud_media_per_turn": bad}), encoding="utf-8")
            os.chmod(cfg_file, 0o600)
            with self.assertRaises(ValueError):
                load_wechat_config(cfg_file)

    async def test_deliver_cloud_media_batch_cap_overflow_and_pending_refresh(self) -> None:
        svc = self._make_service(enable_forwarding=True)
        rt = svc.runtimes["duoji"]
        assert svc.outbox is not None
        notifier = WeChatNotifier(
            svc.outbox, account="duoji", destination="owner-1", turn_id="t-batch"
        )
        notifier.publish = AsyncMock(return_value=True)  # type: ignore[method-assign]
        notifier.publish_video = AsyncMock(return_value=True)  # type: ignore[method-assign]
        items = [
            (
                f"media:mb{i}",
                MediaAttachment(
                    media_id=f"media:mb{i}",
                    kind="video",
                    sandbox_path=f"sandbox://workspace/shot_{i + 1:02d}.mp4",
                    filename=f"shot_{i + 1:02d}.mp4",
                    mime="video/mp4",
                    byte_len=1024,
                ),
            )
            for i in range(8)
        ]
        batch_calls: list[list[str]] = []

        async def _fake_batch(account, user, sha, paths, *, on_file, **kwargs):
            batch_calls.append(list(paths))
            for i, p in enumerate(paths):
                await on_file(i, b"\x00\x00\x00\x18ftypmp42DATA", {"ok": True, "filename": Path(p).name})
            return {"ok": True, "delivered": len(paths), "failed": 0}

        svc._fetch_workspace_files = _fake_batch
        delivered: list[str] = []
        await svc._deliver_cloud_media_batch(
            rt, notifier, items, on_delivered=lambda mid, _att: delivered.append(mid)
        )
        self.assertEqual(len(batch_calls), 1)
        self.assertEqual(len(batch_calls[0]), 6)
        self.assertEqual(notifier.publish_video.await_count, 6)
        notifier.publish.assert_awaited_once()
        self.assertIn("另有 2 个云端媒体文件", notifier.publish.await_args.args[0])
        self.assertEqual(len(delivered), 8)

        # pending_refresh on batch session error must still hand off cleanly (no loop!)
        notifier_pending = WeChatNotifier(
            svc.outbox, account="duoji", destination="owner-1", turn_id="t-batch-pending"
        )

        async def _fake_batch_sleep(account, user, sha, paths, *, on_file, **kwargs):
            for i in range(len(paths)):
                await on_file(i, None, {"ok": False, "session_error": True, "code": "vm_sleeping"})
            return {"ok": False, "session_error": True, "code": "vm_sleeping", "delivered": 0, "failed": len(paths)}

        svc._fetch_workspace_files = _fake_batch_sleep
        delivered_pending: list[str] = []
        await svc._deliver_cloud_media_batch(
            rt, notifier_pending, items[:6], on_delivered=lambda mid, _att: delivered_pending.append(mid)
        )
        self.assertEqual(len(delivered_pending), 6)


if __name__ == "__main__":
    unittest.main()
