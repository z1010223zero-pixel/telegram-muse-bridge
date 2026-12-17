"""Unit tests for Batch 1 WeChat iLink protocol & UX upgrades."""

from __future__ import annotations

import _bootstrap  # noqa: F401

import asyncio
import base64
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from muse_delivery import TaskStore
from wechat_bridge.burst import BurstMerger
from wechat_bridge.context_store import ContextTokenStore
from wechat_bridge.ilink_client import ILinkClient, ILinkClientConfig
from wechat_bridge.login import LoginError, run_login
from wechat_bridge.media import MediaError, WeChatMediaManager, _encrypt_aes_ecb
from wechat_bridge.models import (
    Credentials,
    ILinkMessage,
    MessageItem,
    QRCode,
    QRStatus,
    QRStatusValue,
    SendResult,
    SendStatus,
)
from wechat_bridge.notifier import OutboundDeliveryManager, WeChatNotifier
from wechat_bridge.quote_cache import QuoteCache
from wechat_bridge.security import CredentialStore
from wechat_bridge.service import SessionAlertTracker, WeChatService
from wechat_bridge.service_config import WeChatAccountConfig, WeChatGatewayConfig

BASE = "https://ilinkai.weixin.qq.com"
CDN_HOST = "novac2c.cdn.weixin.qq.com"
KEY = bytes.fromhex("00112233445566778899aabbccddeeff")


def _public_resolver(host: str, port: int):
    return [(2, 1, 6, "", ("93.184.216.34", port))]


def _write_wechat_config(root: str) -> Path:
    cfg = {
        "turn_db": str(Path(root) / "turns.db"),
        "state_file": str(Path(root) / "state.json"),
        "credential_dir": str(Path(root) / "creds"),
        "inbox_dir": str(Path(root) / "inbox"),
        "accounts": [
            {
                "name": "alice",
                "muse_account": "muse-alice",
                "socket_path": str(Path(root) / "alice.sock"),
                "systemd_unit": "muse-alice.service",
            }
        ],
    }
    p = Path(root) / "config.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return p


class LoginUpgradeTests(unittest.IsolatedAsyncioTestCase):
    async def test_show_qr_url_and_private_qr_file_and_auto_refresh(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg_path = _write_wechat_config(temp)
            qr_file = Path(temp) / "qr.url"

            class FakeClient:
                def __init__(self, **kwargs):
                    self.credential_store = kwargs["credential_store"]
                    self.closed = False

                async def aclose(self):
                    self.closed = True

            class RefreshSession:
                def __init__(self, client, *, session_key):
                    self.starts = 0
                    self.statuses = [QRStatusValue.EXPIRED, QRStatusValue.CONFIRMED]

                async def start(self, local_token_list=None):
                    self.starts += 1
                    return QRCode(
                        f"qr-{self.starts}",
                        f"{BASE}/qr?qrcode=id{self.starts}&bot_type=3",
                    )

                async def poll(self, verify_code=None, *, abort_signal=None):
                    st = self.statuses.pop(0)
                    creds = (
                        Credentials("tok-1", "bot-1", "user-1", BASE)
                        if st == QRStatusValue.CONFIRMED
                        else None
                    )
                    return QRStatus(st, credentials=creds)

            session_holder = []

            def make_session(client, session_key):
                s = RefreshSession(client, session_key=session_key)
                session_holder.append(s)
                return s

            lines: list[str] = []
            saved = await run_login(
                cfg_path,
                "alice",
                client_factory=lambda **kw: FakeClient(**kw),
                session_factory=make_session,
                output=lines.append,
                poll_interval_seconds=0,
                show_qr_url=True,
                qr_output_path=qr_file,
                max_qr_refreshes=2,
            )
            self.assertEqual(saved.token, "tok-1")
            self.assertEqual(session_holder[0].starts, 2)
            out = "\n".join(lines)
            self.assertIn("?qrcode=id1&bot_type=3", out)
            self.assertIn("?qrcode=id2&bot_type=3", out)
            self.assertIn("自动刷新", out)
            self.assertEqual(
                qr_file.read_text(encoding="utf-8").strip(),
                f"{BASE}/qr?qrcode=id2&bot_type=3",
            )
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(qr_file.stat().st_mode), 0o600)

    async def test_qr_file_refuses_symlink_and_writes_data_image_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg_path = _write_wechat_config(temp)
            target = Path(temp) / "real.png"
            target.write_bytes(b"orig")
            link = Path(temp) / "link.png"
            link.symlink_to(target)

            class FakeClient:
                def __init__(self, **kwargs):
                    self.credential_store = kwargs["credential_store"]

                async def aclose(self):
                    pass

            png_bytes = b"\x89PNG\r\n\x1a\nFAKE"
            data_url = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")

            class ImgSession:
                def __init__(self, client, *, session_key):
                    pass

                async def start(self, local_token_list=None):
                    return QRCode("qr-img", data_url)

                async def poll(self, verify_code=None, *, abort_signal=None):
                    return QRStatus(
                        QRStatusValue.CONFIRMED,
                        credentials=Credentials("tok", "bot", "usr", BASE),
                    )

            with self.assertRaises(LoginError) as raised:
                await run_login(
                    cfg_path,
                    "alice",
                    client_factory=lambda **kw: FakeClient(**kw),
                    session_factory=ImgSession,
                    output=lambda _: None,
                    qr_output_path=link,
                )
            self.assertEqual(raised.exception.kind, "security")

            img_out = Path(temp) / "saved.png"
            await run_login(
                cfg_path,
                "alice",
                client_factory=lambda **kw: FakeClient(**kw),
                session_factory=ImgSession,
                output=lambda _: None,
                qr_output_path=img_out,
            )
            self.assertEqual(img_out.read_bytes(), png_bytes)


class QuoteCacheAndModelsTests(unittest.TestCase):
    def test_models_parse_voice_text_and_ref_msg(self):
        msg = ILinkMessage.from_dict(
            {
                "message_id": "m-100",
                "from_user_id": "owner-1",
                "message_type": 1,
                "item_list": [
                    {
                        "type": 3,
                        "voice_item": {"text": "帮我查一下今天的日程", "playtime": 3200},
                        "ref_msg": {
                            "message_item": {"msg_id": "m-050"},
                            "svr_id": "svr-50",
                            "title": "旧日程摘要",
                        },
                    }
                ],
            }
        )
        self.assertEqual(msg.voice_text, "帮我查一下今天的日程")
        self.assertEqual(msg.item_list[0].voice_duration_ms, 3200)
        self.assertEqual(
            msg.ref_msgs,
            ({"msg_id": "m-050", "svr_id": "svr-50", "title": "旧日程摘要"},),
        )

    def test_quote_cache_records_resolves_learns_svr_and_prunes(self):
        with tempfile.TemporaryDirectory() as temp:
            qc = QuoteCache(temp, ttl_sec=120, max_entries=2)
            qc.record("alice", "m-1", text="第一条消息", sender="bot", now=1000)
            res = qc.resolve("alice", {"msg_id": "m-1", "svr_id": "svr-1"}, now=1010)
            self.assertEqual(res["text"], "第一条消息")
            self.assertEqual(res["from"], "bot")
            # Now resolve using only svr_id (learned from previous call)
            res2 = qc.resolve("alice", {"svr_id": "svr-1"}, now=1020)
            self.assertEqual(res2["text"], "第一条消息")
            # Fragment fallback when unknown id
            frag = qc.resolve("alice", {"msg_id": "missing", "title": "引用片段"}, now=1020)
            self.assertEqual(frag["kind"], "fragment")
            self.assertEqual(frag["text"], "引用片段")
            # Max entries cap prunes oldest
            qc.record("alice", "m-2", text="第二条", now=1030)
            qc.record("alice", "m-3", text="第三条", now=1040)
            self.assertIsNone(qc.resolve("alice", {"msg_id": "m-1"}, now=1050))
            self.assertEqual(qc.resolve("alice", {"msg_id": "m-3"}, now=1050)["text"], "第三条")


class BurstIdleResetTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_reset_extends_and_caps_window(self):
        merger = BurstMerger(window_sec=0.05, idle_reset=True, max_wait_sec=0.12)
        t1 = asyncio.create_task(merger.add("u1", "a"))
        await asyncio.sleep(0.03)
        r2 = await merger.add("u1", "b")
        self.assertEqual(r2, [])
        await asyncio.sleep(0.03)
        r3 = await merger.add("u1", "c")
        self.assertEqual(r3, [])
        result = await t1
        self.assertEqual(result, ["a", "b", "c"])
        await merger.close()


class MediaResumeAndOutboundTests(unittest.IsolatedAsyncioTestCase):
    async def test_resumable_range_download_across_206_and_transient_503(self):
        plaintext = b"hello resumable wechat cdn download payload!" * 4
        ciphertext = _encrypt_aes_ecb(plaintext, KEY)
        half = len(ciphertext) // 2
        requests_seen: list[dict[str, str]] = []
        attempt = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempt
            attempt += 1
            requests_seen.append(dict(request.headers))
            if attempt == 1:
                return httpx.Response(
                    206,
                    content=ciphertext[:half],
                    headers={
                        "Content-Range": f"bytes 0-{half - 1}/{len(ciphertext)}",
                        "Content-Length": str(half),
                    },
                )
            if attempt == 2:
                return httpx.Response(503, content=b"temp error")
            self.assertEqual(request.headers.get("range"), f"bytes={half}-")
            return httpx.Response(
                206,
                content=ciphertext[half:],
                headers={
                    "Content-Range": f"bytes {half}-{len(ciphertext) - 1}/{len(ciphertext)}",
                    "Content-Length": str(len(ciphertext) - half),
                },
            )

        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(temp)
            store.save(Credentials("bot-secret", "bot-1", "user-1", BASE))
            transport = httpx.MockTransport(handler)
            cfg = ILinkClientConfig(resolver=_public_resolver)
            async with ILinkClient(cfg, transport=transport, credential_store=store) as client:
                mgr = WeChatMediaManager(
                    client,
                    resolver=_public_resolver,
                    download_retries=3,
                    download_backoff_sec=0.0,
                )
                item = MessageItem.from_dict(
                    {
                        "type": 2,
                        "image_item": {
                            "media": {
                                "encrypt_query_param": "p1",
                                "aes_key": base64.b64encode(KEY).decode("ascii"),
                            }
                        },
                    }
                )
                saved = await mgr.download_item(item, Path(temp) / "dl")
                self.assertEqual(saved.read_bytes(), plaintext)
                self.assertEqual(attempt, 3)

    async def test_malformed_206_content_range_resets_instead_of_appending(self):
        plaintext = b"strict 206 content-range header check payload!!" * 3
        ciphertext = _encrypt_aes_ecb(plaintext, KEY)
        half = len(ciphertext) // 2
        attempt = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                return httpx.Response(
                    206,
                    content=ciphertext[:half],
                    headers={
                        "Content-Range": f"bytes 0-{half - 1}/{len(ciphertext)}",
                        "Content-Length": str(half),
                    },
                )
            if attempt == 2:
                # Malformed Content-Range on resumed 206 MUST fail closed & reset buf
                return httpx.Response(
                    206,
                    content=b"CORRUPT" * 4,
                    headers={"Content-Range": "bytes garbage-range"},
                )
            # After reset, client must NOT send Range (starts fresh from byte 0)
            self.assertIsNone(request.headers.get("range"))
            return httpx.Response(
                200,
                content=ciphertext,
                headers={"Content-Length": str(len(ciphertext))},
            )

        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(temp)
            store.save(Credentials("bot-secret", "bot-1", "user-1", BASE))
            transport = httpx.MockTransport(handler)
            cfg = ILinkClientConfig(resolver=_public_resolver)
            async with ILinkClient(cfg, transport=transport, credential_store=store) as client:
                mgr = WeChatMediaManager(
                    client,
                    resolver=_public_resolver,
                    download_retries=3,
                    download_backoff_sec=0.0,
                )
                item = MessageItem.from_dict(
                    {
                        "type": 2,
                        "image_item": {
                            "media": {
                                "encrypt_query_param": "p2",
                                "aes_key": base64.b64encode(KEY).decode("ascii"),
                            }
                        },
                    }
                )
                saved = await mgr.download_item(item, Path(temp) / "dl")
                self.assertEqual(saved.read_bytes(), plaintext)
                self.assertEqual(attempt, 3)

    async def test_send_image_and_video_via_notifier_outbox(self):
        sent_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/getuploadurl"):
                body = json.loads(request.content.decode("utf-8"))
                sent_bodies.append(("uploadurl", body))
                return httpx.Response(200, json={"ret": 0, "upload_param": "up-1"})
            if request.url.path.endswith("/upload"):
                return httpx.Response(200, headers={"x-encrypted-param": "dl-1"})
            if request.url.path.endswith("/sendmessage"):
                body = json.loads(request.content.decode("utf-8"))
                sent_bodies.append(("sendmessage", body))
                return httpx.Response(200, json={"ret": 0, "message_id": f"m-{len(sent_bodies)}"})
            raise AssertionError(f"unexpected path {request.url.path}")

        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(Path(temp) / "creds")
            store.save(Credentials("bot-secret", "bot-1", "owner-1", BASE))
            img = Path(temp) / "shot.jpg"
            img.write_bytes(b"\xff\xd8\xff\xe0FAKEJPG")
            vid = Path(temp) / "clip.mp4"
            vid.write_bytes(b"\x00\x00\x00\x18ftypmp42")

            task_store = TaskStore(Path(temp) / "turns.sqlite3")
            ctx_store = ContextTokenStore(Path(temp) / "ctx")
            ctx_store.set("alice", "owner-1", "ctx-token-1")
            delivered_quotes: list[tuple] = []

            transport = httpx.MockTransport(handler)
            cfg = ILinkClientConfig(resolver=_public_resolver)
            async with ILinkClient(cfg, transport=transport, credential_store=store) as client:
                mgr = WeChatMediaManager(
                    client,
                    resolver=_public_resolver,
                    allowed_upload_roots=(temp,),
                )
                outbox = OutboundDeliveryManager(
                    store=task_store,
                    clients={"muse-alice": client},
                    context_tokens=ctx_store,
                    context_accounts={"muse-alice": "alice"},
                    media_managers={"muse-alice": mgr},
                    on_delivered=lambda *args: delivered_quotes.append(args),
                )
                notifier = WeChatNotifier(
                    outbox, account="muse-alice", destination="owner-1", turn_id="t1"
                )
                ok_img = await notifier.publish_image(str(img), "截图来啦", message_id="img-1")
                ok_vid = await notifier.publish_video(str(vid), "视频来啦", message_id="vid-1")
                self.assertTrue(ok_img)
                self.assertTrue(ok_vid)

            task_store.close()
            upload_types = [b["media_type"] for kind, b in sent_bodies if kind == "uploadurl"]
            self.assertEqual(upload_types, [1, 2])  # 1=image, 2=video
            send_items = [b["msg"]["item_list"][-1] for kind, b in sent_bodies if kind == "sendmessage"]
            self.assertEqual(send_items[0]["type"], 2)
            self.assertIn("image_item", send_items[0])
            self.assertEqual(send_items[1]["type"], 5)
            self.assertIn("video_item", send_items[1])
            self.assertEqual(len(delivered_quotes), 2)


class SessionAlertAndServiceIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def test_session_alert_tracker_grace_repeat_and_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            tracker = SessionAlertTracker(
                temp, "alice", stale_grace_sec=300, expiry_repeat_sec=3600, poll_fail_alert_sec=600
            )
            self.assertEqual(tracker.note_session_expired(now=1000), "stale")
            self.assertEqual(tracker.note_session_expired(now=1200), "stale")
            self.assertEqual(tracker.note_session_expired(now=1300), "expired")
            self.assertEqual(tracker.note_session_expired(now=2000), "expired_suppressed")
            self.assertEqual(tracker.note_session_expired(now=5000), "expired_repeat")
            self.assertEqual(tracker.note_poll_ok(now=5100), "recovered")
            self.assertIsNone(tracker.note_poll_ok(now=5200))

            # Poll failure streak
            self.assertIsNone(tracker.note_poll_error(now=6000))
            self.assertIsNone(tracker.note_poll_error(now=6500))
            self.assertEqual(tracker.note_poll_error(now=6600), "poll_failing")
            self.assertEqual(tracker.note_poll_ok(now=6700), "recovered")

    async def test_get_updates_timeout_sets_timed_out_and_send_429_is_not_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(temp)
            store.save(Credentials("bot-secret", "bot-1", "user-1", BASE))

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("/getupdates"):
                    raise httpx.ReadTimeout("simulated silent timeout")
                if request.url.path.endswith("/sendmessage"):
                    return httpx.Response(429, json={"ret": -1, "errmsg": "rate limited"})
                return httpx.Response(200, json={"ret": 0})

            transport = httpx.MockTransport(handler)
            cfg = ILinkClientConfig(resolver=_public_resolver)
            async with ILinkClient(cfg, transport=transport, credential_store=store) as client:
                poll_res = await client.get_updates("cur1", retries=0)
                self.assertTrue(poll_res.timed_out)
                self.assertEqual(poll_res.get_updates_buf, "cur1")

                send_res = await client.send_text("u1", "hi", context_token="ctx-1")
                self.assertEqual(send_res.status, SendStatus.UNCERTAIN)

    async def test_outbox_minus_14_marks_pending_refresh_and_fair_per_account_sweep(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tstore = TaskStore(root / "turns.sqlite3")
            ctx = ContextTokenStore(root / "ctx.json")
            ctx.set("acct-a", "u-a", "tok-a")
            ctx.set("acct-b", "u-b", "tok-b")

            class _FakeClient:
                def __init__(self, status: SendStatus) -> None:
                    self.status = status
                    self.calls: list[str] = []

                async def send_text(self, to_user_id: str, text: str, **kw) -> SendResult:
                    self.calls.append(text)
                    return SendResult(self.status, "cid-1", message_id="mid-1")

            client_a = _FakeClient(SendStatus.SESSION_EXPIRED)
            client_b = _FakeClient(SendStatus.DELIVERED)
            outbox = OutboundDeliveryManager(
                store=tstore,
                clients={"acct-a": client_a, "acct-b": client_b},
                context_tokens=ctx,
                context_accounts={"acct-a": "acct-a", "acct-b": "acct-b"},
            )
            try:
                # Account A hits -14: MUST stay pending_refresh (NOT terminal rejected!)
                ok_a = await outbox.publish(
                    account="acct-a",
                    destination="u-a",
                    text="preserve me across -14",
                    turn_id=None,
                    muse_msg_id=None,
                    idempotency_key="k-a-0",
                )
                self.assertFalse(ok_a)
                rows_a = tstore.pending_outbound_deliveries(
                    limit=10, channel="wechat", account="acct-a", statuses=("pending_refresh",)
                )
                self.assertEqual(len(rows_a), 1)
                self.assertIn("-14", rows_a[0]["last_error"])

                # Flood Account A with 110 pending_refresh rows, add 1 pending row on Account B
                for i in range(1, 111):
                    tstore.record_outbound_delivery(
                        channel="wechat",
                        account="acct-a",
                        destination="u-a",
                        idempotency_key=f"k-a-{i}:0:h{i}",
                        chunk_index=0,
                        payload_text=f"flood {i}",
                        status="pending_refresh",
                    )
                tstore.record_outbound_delivery(
                    channel="wechat",
                    account="acct-b",
                    destination="u-b",
                    idempotency_key="k-b-1:0:hb1",
                    chunk_index=0,
                    payload_text="deliver acct-b fairly",
                    status="pending",
                )
                # Run one outbox sweep pass; Account B MUST be delivered despite Account A flood
                # AND Account A MUST be skipped by -14 retry cooldown (still only 1 initial call).
                runner = asyncio.create_task(outbox.run())
                await asyncio.sleep(0.15)
                outbox.close()
                await runner
                self.assertEqual(client_b.calls, ["deliver acct-b fairly"])
                self.assertEqual(len(client_a.calls), 1)

                # Once session recovers, clearing cooldown lets Account A flush immediately
                outbox.notify_session_recovered("acct-a")
                self.assertNotIn("acct-a", outbox._session_backoff_until)
            finally:
                tstore.close()

    async def test_wechat_image_passes_multimodal_vision_payload_and_real_extension(self):
        from wechat_bridge.media import sniff_image_mime
        from wechat_bridge.service import _extract_image_payload

        fake_jpeg = b"\xff\xd8\xff\xe0" + b"JPEGDATA" * 8
        fake_png = b"\x89PNG\r\n\x1a\n" + b"PNGDATA" * 8
        self.assertEqual(sniff_image_mime(fake_jpeg), ("image/jpeg", ".jpg"))
        self.assertEqual(sniff_image_mime(fake_png), ("image/png", ".png"))
        self.assertIsNone(sniff_image_mime(b"plain text file"))

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            img_path = root / "shot.jpg"
            img_path.write_bytes(fake_jpeg)
            payload = _extract_image_payload([str(img_path)])
            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["mime_type"], "image/jpeg")
            self.assertEqual(payload["filename"], "shot.jpg")
            self.assertEqual(base64.b64decode(payload["data_base64"]), fake_jpeg)

            # Verify WeChatService._process_batch forwards image= to driver.submit()
            cred_dir = root / "creds"
            CredentialStore(cred_dir / "alice").save(
                Credentials("bot-secret", "bot-1", "owner-1", BASE)
            )
            cfg = WeChatGatewayConfig(
                turn_db=str(root / "turns.sqlite3"),
                state_file=str(root / "state.json"),
                credential_dir=str(cred_dir),
                inbox_dir=str(root / "inbox"),
                accounts=(
                    WeChatAccountConfig(
                        name="alice",
                        muse_account="muse-alice",
                        socket_path=str(root / "muse.sock"),
                        systemd_unit="muse.service",
                    ),
                ),
            )
            submitted: list[tuple[str, dict | None]] = []

            class _VisionDriver:
                def __init__(self, **kw) -> None:
                    pass

                async def submit(self, text: str, *, image: dict | None = None):
                    submitted.append((text, image))
                    return True, ""

                async def run(self) -> str:
                    return "finished"

                async def close_tracking(self) -> None:
                    pass

            transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"ret": 0}))
            service = WeChatService(cfg, transports={"alice": transport})
            service.initialize()
            try:
                runtime = service.runtimes["muse-alice"]
                runtime.rt.ensure_awake = AsyncMock(return_value=(True, False))
                with patch("wechat_bridge.service.TurnDriver", _VisionDriver):
                    await service._process_batch(
                        runtime,
                        [
                            {
                                "event_id": "ev-img-only",
                                "message_id": "m-img-1",
                                "from_user_id": "owner-1",
                                "text": "",
                                "voice_text": "",
                                "has_media": True,
                                "media_paths": [str(img_path)],
                                "quoted_contexts": [],
                                "too_long": False,
                                "command": False,
                            }
                        ],
                    )
                    # Quoted image follow-up also passes vision image!
                    await service._process_batch(
                        runtime,
                        [
                            {
                                "event_id": "ev-quote-img",
                                "message_id": "m-img-2",
                                "from_user_id": "owner-1",
                                "text": "这是哪个厂商？",
                                "voice_text": "",
                                "has_media": False,
                                "media_paths": [],
                                "quoted_contexts": [{"text": "", "media_path": str(img_path)}],
                                "too_long": False,
                                "command": False,
                            }
                        ],
                    )
                self.assertEqual(len(submitted), 2)
                self.assertIn("请直接结合图片内容回复", submitted[0][0])
                self.assertIsNotNone(submitted[0][1])
                self.assertEqual(submitted[0][1]["mime_type"], "image/jpeg")
                self.assertIn("这是哪个厂商", submitted[1][0])
                self.assertIsNotNone(submitted[1][1])
                self.assertEqual(submitted[1][1]["mime_type"], "image/jpeg")
            finally:
                await service.shutdown()

    async def test_wechat_native_approval_commands_approve_deny_and_payment_block(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cred_dir = root / "creds"
            CredentialStore(cred_dir / "alice").save(
                Credentials("bot-secret", "bot-1", "owner-1", BASE)
            )
            cfg = WeChatGatewayConfig(
                turn_db=str(root / "turns.sqlite3"),
                state_file=str(root / "state.json"),
                credential_dir=str(cred_dir),
                inbox_dir=str(root / "inbox"),
                notify_native_approvals=True,
                enable_native_approvals=True,
                accounts=(
                    WeChatAccountConfig(
                        name="alice",
                        muse_account="muse-alice",
                        socket_path=str(root / "muse.sock"),
                        systemd_unit="muse.service",
                        web_wake_profile="muse-wake-demo",
                        web_wake_vm_sha256="a" * 64,
                    ),
                ),
            )
            transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"ret": 0}))
            service = WeChatService(cfg, transports={"alice": transport})
            service.initialize()
            try:
                runtime = service.runtimes["muse-alice"]
                fake_pending = [
                    {
                        "approval_id": "connector-attempt-c591af8791d8742b",
                        "status": "pending",
                        "kind": "egress",
                        "reason": "Upload approval-test.txt and create public link",
                        "request_hash": "reqhash-1",
                        "is_sensitive_payment": False,
                    },
                    {
                        "approval_id": "connector-attempt-deadbeef12345678",
                        "status": "pending",
                        "kind": "purchase_preapproval",
                        "reason": "Stripe checkout $99",
                        "request_hash": "reqhash-2",
                        "is_sensitive_payment": True,
                    },
                ]
                submit_calls: list[tuple] = []

                async def _fake_list(*args, **kwargs):
                    return {"ok": True, "pending": fake_pending}

                async def _fake_submit(account, profile, sha, aid, decision, **kwargs):
                    submit_calls.append((account, aid, decision, kwargs.get("expected_request_hash")))
                    rstat = "approved" if decision == "allow_once" else "denied"
                    return {"ok": True, "outcome": "accepted", "remote_status": rstat}

                with (
                    patch("wechat_bridge.service.list_native_approvals", new=_fake_list),
                    patch("wechat_bridge.service.submit_native_approval", new=_fake_submit),
                ):
                    listed = await service._handle_command(
                        runtime, {"from_user_id": "owner-1", "text": "/approvals", "event_id": "e1"}
                    )
                    self.assertIn("/approve c591af87", listed)
                    self.assertIn("/deny deadbeef", listed)

                    # Ambiguous bare /approve with 2 pending items must fail closed
                    ambig = await service._handle_command(
                        runtime, {"from_user_id": "owner-1", "text": "/approve", "event_id": "e2"}
                    )
                    self.assertIn("请指定短码", ambig)

                    # Payment approval /approve MUST be blocked
                    pay_block = await service._handle_command(
                        runtime, {"from_user_id": "owner-1", "text": "/approve deadbeef", "event_id": "e3"}
                    )
                    self.assertIn("禁止远程一键允许", pay_block)
                    self.assertEqual(len(submit_calls), 0)

                    # Normal approval /approve c591af87 succeeds with expected_request_hash
                    ok_msg = await service._handle_command(
                        runtime, {"from_user_id": "owner-1", "text": "/approve c591af87", "event_id": "e4"}
                    )
                    self.assertIn("已确认允许", ok_msg)
                    self.assertEqual(
                        submit_calls[-1],
                        ("muse-alice", "connector-attempt-c591af8791d8742b", "allow_once", "reqhash-1"),
                    )

                    # Now only 1 pending (the payment one) remains -> bare /deny works!
                    deny_msg = await service._handle_command(
                        runtime, {"from_user_id": "owner-1", "text": "/deny", "event_id": "e5"}
                    )
                    self.assertIn("已确认拒绝", deny_msg)
                    self.assertEqual(
                        submit_calls[-1],
                        ("muse-alice", "connector-attempt-deadbeef12345678", "deny_once", "reqhash-2"),
                    )
            finally:
                await service.shutdown()

    async def test_wechat_screen_command_fail_closed_and_image_delivery(self):
        from muse_artifacts import ArtifactRecord

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cred_dir = root / "creds"
            CredentialStore(cred_dir / "alice").save(
                Credentials("bot-secret", "bot-1", "owner-1", BASE)
            )
            # 1) Default fail-closed when enable_browser_screenshots=False
            cfg_off = WeChatGatewayConfig(
                turn_db=str(root / "turns_off.sqlite3"),
                state_file=str(root / "state_off.json"),
                credential_dir=str(cred_dir),
                inbox_dir=str(root / "inbox_off"),
                accounts=(
                    WeChatAccountConfig(
                        name="alice",
                        muse_account="muse-alice",
                        socket_path=str(root / "muse.sock"),
                        systemd_unit="muse.service",
                        web_wake_profile="muse-wake-demo",
                        web_wake_vm_sha256="a" * 64,
                    ),
                ),
            )
            svc_off = WeChatService(
                cfg_off,
                transports={"alice": httpx.MockTransport(lambda req: httpx.Response(200, json={"ret": 0}))},
            )
            svc_off.initialize()
            try:
                rt_off = svc_off.runtimes["muse-alice"]
                msg_off = await svc_off._handle_command(
                    rt_off, {"from_user_id": "owner-1", "text": "/screen", "event_id": "s0"}
                )
                self.assertIn("enable_browser_screenshots=false", msg_off)
            finally:
                await svc_off.shutdown()

            # 2) Enabled: captures session-scoped screenshot and publishes image via outbox
            cfg_on = WeChatGatewayConfig(
                turn_db=str(root / "turns_on.sqlite3"),
                state_file=str(root / "state_on.json"),
                credential_dir=str(cred_dir),
                inbox_dir=str(root / "inbox_on"),
                enable_browser_screenshots=True,
                accounts=(
                    WeChatAccountConfig(
                        name="alice",
                        muse_account="muse-alice",
                        socket_path=str(root / "muse.sock"),
                        systemd_unit="muse.service",
                        web_wake_profile="muse-wake-demo",
                        web_wake_vm_sha256="a" * 64,
                    ),
                ),
            )
            svc_on = WeChatService(
                cfg_on,
                transports={"alice": httpx.MockTransport(lambda req: httpx.Response(200, json={"ret": 0}))},
            )
            svc_on.initialize()
            try:
                rt_on = svc_on.runtimes["muse-alice"]
                fake_img = svc_on.artifact_store.root / "shot.png"
                fake_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
                fake_rec = ArtifactRecord(
                    account="muse-alice",
                    channel="wechat",
                    turn_id="screen-1",
                    session_id=svc_on.sessions.resolve("alice", "owner-1"),
                    native_artifact_id="act-1",
                    kind="browser_screenshot",
                    private_path=fake_img,
                    sha256="b" * 64,
                    mime="image/png",
                    byte_size=40,
                    width=1280,
                    height=800,
                    created_at=1.0,
                    expires_at=9999999999.0,
                )
                capture_calls: list[dict] = []

                async def _fake_capture(account, profile, sha, **kwargs):
                    capture_calls.append({"account": account, "session_id": kwargs.get("session_id"), "task_id": kwargs.get("task_id")})
                    return fake_rec, {"page_title": "Deals - Clocks", "domain": "elpisz.com"}

                svc_on.outbox.publish_image = AsyncMock(return_value=True)
                with patch("wechat_bridge.service.capture_browser_screenshot", new=_fake_capture):
                    resp = await svc_on._handle_command(
                        rt_on, {"from_user_id": "owner-1", "text": "/screen task-9", "event_id": "s1"}
                    )
                self.assertIn("1280×800", resp)
                self.assertIn("Deals - Clocks", resp)
                self.assertIn("elpisz.com", resp)
                self.assertEqual(capture_calls[0]["task_id"], "task-9")
                self.assertEqual(
                    capture_calls[0]["session_id"],
                    svc_on.sessions.resolve("alice", "owner-1"),
                )
                svc_on.outbox.publish_image.assert_awaited_once()
            finally:
                await svc_on.shutdown()

    async def test_service_voice_transcription_quote_context_and_typing_lifecycle(self):
        with tempfile.TemporaryDirectory() as temp:
            cred_dir = Path(temp) / "creds"
            CredentialStore(cred_dir / "alice").save(
                Credentials("bot-secret", "bot-1", "owner-1", BASE)
            )
            cfg = WeChatGatewayConfig(
                turn_db=str(Path(temp) / "turns.sqlite3"),
                state_file=str(Path(temp) / "state.json"),
                credential_dir=str(cred_dir),
                inbox_dir=str(Path(temp) / "inbox"),
                burst_window_sec=0,
                enable_typing_indicator=True,
                accounts=(
                    WeChatAccountConfig(
                        name="alice",
                        muse_account="muse-alice",
                        socket_path=str(Path(temp) / "alice.sock"),
                        systemd_unit="muse-alice.service",
                        notify_on_wake=False,
                    ),
                ),
            )
            service = WeChatService(cfg)
            service.initialize()
            runtime = service.runtimes["muse-alice"]
            try:
                # Seed quote cache with prior bot reply scoped to owner-1
                service.quote_cache.record(
                    "alice", "bot-msg-1", user_id="owner-1", text="明天上午 10 点开会", sender="bot"
                )
                # Another user must NOT see owner-1's quoted message
                self.assertIsNone(
                    service.quote_cache.resolve("alice", {"msg_id": "bot-msg-1"}, user_id="other-user")
                )
                service.context_tokens.set("alice", "owner-1", "ctx-1")

                # Inbound voice message quoting bot-msg-1
                msg = ILinkMessage.from_dict(
                    {
                        "message_id": "u-voice-1",
                        "from_user_id": "owner-1",
                        "message_type": 1,
                        "context_token": "ctx-1",
                        "item_list": [
                            {
                                "type": 3,
                                "voice_item": {"text": "改成下午三点", "playtime": 2100},
                                "ref_msg": {"message_item": {"msg_id": "bot-msg-1"}},
                            }
                        ],
                    }
                )
                payload = service._journal_message(runtime, msg, "cur-1")
                self.assertIsNotNone(payload)
                self.assertEqual(payload["voice_text"], "改成下午三点")
                self.assertEqual(len(payload["quoted_contexts"]), 1)

                submitted_texts: list[str] = []

                class FakeDriver:
                    def __init__(self, **kwargs):
                        pass

                    async def submit(self, text: str):
                        submitted_texts.append(text)
                        return True, "ok"

                    async def run(self):
                        return None

                runtime.rt.ensure_awake = AsyncMock()
                runtime.client.get_typing_ticket = AsyncMock(return_value="ticket-xyz")
                runtime.client.start_typing = AsyncMock(return_value=True)
                runtime.client.stop_typing = AsyncMock(return_value=True)

                with patch("wechat_bridge.service.TurnDriver", FakeDriver):
                    await service._process_batch(runtime, [payload])

                self.assertEqual(len(submitted_texts), 1)
                self.assertIn("[引用消息: 明天上午 10 点开会]", submitted_texts[0])
                self.assertIn("[语音转写] 改成下午三点", submitted_texts[0])
                runtime.client.get_typing_ticket.assert_awaited_once()
                runtime.client.start_typing.assert_awaited()
                runtime.client.stop_typing.assert_awaited_once()
            finally:
                await service.shutdown()


if __name__ == "__main__":
    unittest.main()
