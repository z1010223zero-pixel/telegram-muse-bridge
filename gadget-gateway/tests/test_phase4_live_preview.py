"""Offline unit tests for Phase 4 bounded low-FPS live browser preview (/watch) & gated takeover."""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_GW_DIR = Path(__file__).resolve().parent.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from muse_artifacts import ArtifactStore
from muse_web_control import cmd_capture_browser, extract_preview_candidates
from runtime_lease import LEASE_BROWSER_SESSION
from tg_muse_ondemand_gateway import AccountConfig, AccountRuntime, Gateway, GatewayConfig, MuseSocketClient


def _make_png(width: int = 8, height: int = 8, tag: bytes = b"a") -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + b"IHDR"
        + ihdr
        + b"\x00\x00\x00\x00"
        + struct.pack(">I", len(tag))
        + b"tEXt"
        + tag
        + b"\x00\x00\x00\x00"
    )


class FakeWatchTelegram:
    def __init__(self) -> None:
        self.sent_messages: list[dict] = []
        self.sent_photos: list[dict] = []
        self.edited_media: list[dict] = []
        self.edited_captions: list[dict] = []
        self.answered_callbacks: list[dict] = []
        self.commands_synced: list[list[dict]] = []

    async def set_my_commands(self, commands):
        self.commands_synced.append(commands)
        return True

    async def send_message(self, chat_id, text, **kwargs):
        self.sent_messages.append({"chat_id": chat_id, "text": text, **kwargs})
        return {"message_id": 100 + len(self.sent_messages)}

    async def send_photo(self, chat_id, photo_bytes, **kwargs):
        self.sent_photos.append({"chat_id": chat_id, "size": len(photo_bytes), **kwargs})
        return {"message_id": 500}

    async def edit_message_media(self, chat_id, message_id, photo_bytes, **kwargs):
        self.edited_media.append(
            {"chat_id": chat_id, "message_id": message_id, "size": len(photo_bytes), **kwargs}
        )
        return {"message_id": message_id}

    async def edit_message_caption(self, chat_id, message_id, caption, **kwargs):
        self.edited_captions.append(
            {"chat_id": chat_id, "message_id": message_id, "caption": caption, **kwargs}
        )

    async def answer_callback_query(self, cq_id, text=None, show_alert=False):
        self.answered_callbacks.append({"id": cq_id, "text": text, "show_alert": show_alert})


class Phase4WorkerTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_preview_candidates_preserves_phase4_telemetry(self):
        ctx = {
            "tasks": [
                {
                    "browser_task_id": "browser-task:t-1",
                    "session_id": "default",
                    "status": "Running",
                    "control_owner": "agent",
                    "step_count": 7,
                    "updated_at_ms": 1700000000000,
                    "current_site": {"domain": "example.com", "page_title": "Example"},
                    "latest_screenshot": {
                        "url": "sandbox://workspace/.hatch-browser/shot1.jpg",
                        "sha256": "a" * 64,
                        "action_id": "act-1",
                    },
                }
            ]
        }
        cands = extract_preview_candidates(ctx)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["task_status"], "Running")
        self.assertEqual(cands[0]["control_owner"], "agent")
        self.assertEqual(cands[0]["step_count"], 7)

    async def test_capture_browser_skips_download_on_matching_sha256_and_fetches_lease(self):
        sha = "b" * 64

        class FakeSession:
            def __init__(self):
                self.requests = []

            async def request(self, method, path, timeout=12.0, service="daemon"):
                self.requests.append((method, path, service))
                if path == "/api/computer/context":
                    return {
                        "status": 200,
                        "response": {
                            "tasks": [
                                {
                                    "browser_task_id": "browser-task:t-1",
                                    "session_id": "default",
                                    "status": "Running",
                                    "control_owner": "agent",
                                    "step_count": 3,
                                    "current_site": {"domain": "example.com"},
                                    "latest_screenshot": {
                                        "url": "sandbox://workspace/.hatch-browser/s1.jpg",
                                        "sha256": sha,
                                        "action_id": "a1",
                                    },
                                }
                            ]
                        },
                    }
                if path == "/api/browser-task/browser-task:t-1":
                    return {
                        "status": 200,
                        "response": {
                            "ok": True,
                            "result": {
                                "display": ":98",
                                "width": 1920,
                                "height": 1080,
                                "lease": {"control_owner": "human"},
                            },
                        },
                    }
                raise AssertionError(f"unexpected request: {path}")

        fake_sess = FakeSession()
        with (
            patch(
                "muse_web_control._fetch_web_session",
                new=AsyncMock(
                    return_value={
                        "ok": True,
                        "vm_id": "vm-1",
                        "vm_name": "vm-1",
                        "vm_state": "RUNNING",
                        "token": "tok",
                    }
                ),
            ),
            patch(
                "muse_web_control._open_noise_session",
                new=AsyncMock(return_value=(fake_sess, asyncio.Event(), None)),
            ),
            patch("muse_web_control._close_noise_session", new=AsyncMock()),
            patch("muse_web_control._stream_binary_media", new=AsyncMock()) as mock_stream,
        ):
            res = await cmd_capture_browser(
                "0" * 64,
                if_none_match_sha256=sha,
                include_task_lease=True,
            )

        self.assertTrue(res["ok"])
        self.assertTrue(res["unchanged"])
        self.assertEqual(res["control_owner"], "human")
        self.assertEqual(res["step_count"], 3)
        mock_stream.assert_not_awaited()


class Phase4GatewayWatchTests(unittest.IsolatedAsyncioTestCase):
    def _make_gateway(self, root: Path, *, enable_watch: bool = True):
        acct = AccountConfig(
            name="duoji",
            bot_token="123:test",
            socket_path=str(root / "duoji.sock"),
            systemd_unit="musegadget@demo.service",
            web_wake_profile="muse-wake-demo",
            web_wake_vm_sha256="a" * 64,
            enable_browser_screenshots=True,
            enable_live_browser_preview=enable_watch,
        )
        cfg = GatewayConfig(
            allowed_user_ids={100},
            allowed_chat_ids={100},
            accounts=[acct],
            state_file=str(root / "state.json"),
            turn_db=str(root / "turns.sqlite3"),
            inbox_dir=str(root / "inbox"),
            live_preview_interval_sec=3.0,
            live_preview_max_duration_sec=60,
        )
        gw = Gateway(cfg)
        tg = FakeWatchTelegram()
        rt = AccountRuntime(
            cfg=acct,
            tg=tg,
            sock=MuseSocketClient(acct.socket_path),
            lease_store=gw.lease_store,
            turn_store=gw.store,
        )
        gw.runtimes = [rt]
        return gw, rt, tg

    async def test_watch_default_off_and_takeover_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            gw, rt, tg = self._make_gateway(Path(temp), enable_watch=False)
            try:
                cmds = [c["command"] for c in gw._build_bot_commands(rt)]
                self.assertIn("screen", cmds)
                self.assertNotIn("watch", cmds)

                handled = await gw._handle_command(rt, "/watch", 100, None, 1)
                self.assertTrue(handled)
                self.assertIn("enable_live_browser_preview=false", tg.sent_messages[-1]["text"])

                handled_to = await gw._handle_command(rt, "/takeover", 100, None, 2)
                self.assertTrue(handled_to)
                self.assertIn("门禁关闭", tg.sent_messages[-1]["text"])
            finally:
                gw.store.close()
                gw.lease_store.close()

    async def test_watch_in_place_refresh_unchanged_skip_stop_button_and_lease(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            gw, rt, tg = self._make_gateway(root, enable_watch=True)
            try:
                cmds = [c["command"] for c in gw._build_bot_commands(rt)]
                self.assertIn("watch", cmds)

                png1 = _make_png(16, 12, b"frame1")
                png2 = _make_png(16, 12, b"frame2")
                sha1 = hashlib.sha256(png1).hexdigest()
                sha2 = hashlib.sha256(png2).hexdigest()
                calls = []
                lease_active_during_capture = []

                async def fake_capture(
                    account,
                    user,
                    expected_sha256,
                    *,
                    artifact_store: ArtifactStore,
                    channel: str,
                    turn_id: str,
                    session_id=None,
                    task_id=None,
                    if_none_match_sha256=None,
                    include_task_lease=False,
                    **kwargs,
                ):
                    calls.append((task_id, if_none_match_sha256, include_task_lease))
                    active = gw.lease_store.list_active(account=account)
                    lease_active_during_capture.append(
                        any(l.lease_kind == LEASE_BROWSER_SESSION for l in active)
                    )
                    idx = len(calls)
                    if idx == 1:
                        rec = artifact_store.ingest_image_bytes(
                            png1,
                            account=account,
                            channel=channel,
                            turn_id=turn_id,
                            session_id="default",
                            native_artifact_id="f1",
                            kind="browser_latest_screenshot",
                        )
                        return rec, {
                            "ok": True,
                            "unchanged": False,
                            "task_id": "browser-task:t-1",
                            "domain": "example.com",
                            "task_status": "Running",
                            "control_owner": "agent",
                            "step_count": 1,
                            "sha256": sha1,
                        }
                    if idx == 2:
                        return None, {
                            "ok": True,
                            "unchanged": True,
                            "task_id": "browser-task:t-1",
                            "domain": "example.com",
                            "task_status": "Running",
                            "control_owner": "agent",
                            "step_count": 1,
                            "sha256": sha1,
                        }
                    rec = artifact_store.ingest_image_bytes(
                        png2,
                        account=account,
                        channel=channel,
                        turn_id=turn_id,
                        session_id="default",
                        native_artifact_id="f2",
                        kind="browser_latest_screenshot",
                    )
                    return rec, {
                        "ok": True,
                        "unchanged": False,
                        "task_id": "browser-task:t-1",
                        "domain": "example.com",
                        "task_status": "Running",
                        "control_owner": "agent",
                        "step_count": 2,
                        "sha256": sha2,
                    }

                gw._capture_browser_screenshot = fake_capture
                await gw._handle_command(rt, "/watch 30", 100, None, 10)
                # Wait for frame 1 to be sent
                for _ in range(50):
                    if tg.sent_photos:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(len(tg.sent_photos), 1)
                kb = tg.sent_photos[0]["reply_markup"]["inline_keyboard"][0]
                now_cb = kb[0]["callback_data"]
                stop_cb = kb[1]["callback_data"]
                self.assertTrue(now_cb.startswith("mw:") and now_cb.endswith(":now"))
                self.assertTrue(stop_cb.startswith("mw:") and stop_cb.endswith(":stop"))

                # Tap "Refresh now" -> triggers frame 2 (unchanged -> caption edit only)
                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-1",
                        "data": now_cb,
                        "from": {"id": 100},
                        "message": {"chat": {"id": 100}, "message_id": 500},
                    },
                    upd_id=1,
                )
                for _ in range(50):
                    if len(calls) >= 2 and tg.edited_captions:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(len(tg.edited_media), 0)
                self.assertGreaterEqual(len(tg.edited_captions), 1)

                # Tap "Refresh now" again -> triggers frame 3 (changed -> editMessageMedia in-place)
                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-2",
                        "data": now_cb,
                        "from": {"id": 100},
                        "message": {"chat": {"id": 100}, "message_id": 500},
                    },
                    upd_id=2,
                )
                for _ in range(50):
                    if len(tg.edited_media) >= 1:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(len(tg.edited_media), 1)
                self.assertEqual(tg.edited_media[0]["message_id"], 500)
                # Verify strict task lock & sha256 pass-through on subsequent frames
                self.assertEqual(calls[1][0], "browser-task:t-1")
                self.assertEqual(calls[1][1], sha1)
                self.assertEqual(calls[2][0], "browser-task:t-1")
                self.assertTrue(all(lease_active_during_capture))

                # Tap "Stop" -> cleanly ends watch, strips buttons, releases lease
                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-3",
                        "data": stop_cb,
                        "from": {"id": 100},
                        "message": {"chat": {"id": 100}, "message_id": 500},
                    },
                    upd_id=3,
                )
                for _ in range(50):
                    if not gw._active_watches:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(gw._active_watches, {})
                self.assertEqual(gw.lease_store.list_active(account="duoji"), [])
                self.assertIn("实时预览已结束", tg.edited_captions[-1]["caption"])
                self.assertEqual(
                    tg.edited_captions[-1]["reply_markup"], {"inline_keyboard": []}
                )
            finally:
                gw.store.close()
                gw.lease_store.close()

    async def test_watch_uses_single_streaming_session_across_multiple_frames(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            gw, rt, tg = self._make_gateway(root, enable_watch=True)
            try:
                png1 = _make_png(16, 12, b"stream1")
                png2 = _make_png(16, 12, b"stream2")
                sha1 = hashlib.sha256(png1).hexdigest()
                sha2 = hashlib.sha256(png2).hexdigest()
                open_calls = []
                capture_calls = []
                closed_flag = {"closed": False}

                class FakeStreamSession:
                    @property
                    def closed(self) -> bool:
                        return closed_flag["closed"]

                    async def capture(
                        self,
                        *,
                        artifact_store: ArtifactStore,
                        channel: str,
                        turn_id: str,
                        session_id=None,
                        task_id=None,
                        if_none_match_sha256=None,
                        include_task_lease=True,
                        allow_default_fallback=False,
                        **kwargs,
                    ):
                        capture_calls.append((task_id, if_none_match_sha256, allow_default_fallback))
                        idx = len(capture_calls)
                        if idx == 1:
                            rec = artifact_store.ingest_image_bytes(
                                png1,
                                account="duoji",
                                channel=channel,
                                turn_id=turn_id,
                                session_id="default",
                                native_artifact_id="sf1",
                                kind="browser_latest_screenshot",
                            )
                            return rec, {
                                "ok": True,
                                "unchanged": False,
                                "task_id": "browser-task:t-stream",
                                "domain": "example.com",
                                "task_status": "Running",
                                "control_owner": "agent",
                                "step_count": 1,
                                "sha256": sha1,
                            }
                        rec = artifact_store.ingest_image_bytes(
                            png2,
                            account="duoji",
                            channel=channel,
                            turn_id=turn_id,
                            session_id="default",
                            native_artifact_id="sf2",
                            kind="browser_latest_screenshot",
                        )
                        return rec, {
                            "ok": True,
                            "unchanged": False,
                            "task_id": "browser-task:t-stream",
                            "domain": "example.com",
                            "task_status": "Running",
                            "control_owner": "agent",
                            "step_count": 2,
                            "sha256": sha2,
                        }

                    async def close(self) -> None:
                        closed_flag["closed"] = True

                async def fake_open(account, user, sha, **kwargs):
                    open_calls.append((account, user, sha, kwargs))
                    return FakeStreamSession(), {"type": "ready", "ok": True, "vm_state": "RUNNING"}

                gw._open_browser_watch_session = fake_open
                await gw._handle_command(rt, "/watch 30", 100, None, 20)
                for _ in range(50):
                    if tg.sent_photos:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(len(open_calls), 1)
                self.assertEqual(len(tg.sent_photos), 1)
                kb = tg.sent_photos[0]["reply_markup"]["inline_keyboard"][0]
                now_cb = kb[0]["callback_data"]
                stop_cb = kb[1]["callback_data"]

                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-s1",
                        "data": now_cb,
                        "from": {"id": 100},
                        "message": {"chat": {"id": 100}, "message_id": 500},
                    },
                    upd_id=10,
                )
                for _ in range(50):
                    if len(tg.edited_media) >= 1:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(len(open_calls), 1)
                self.assertEqual(len(capture_calls), 2)
                self.assertEqual(capture_calls[1][0], "browser-task:t-stream")
                self.assertEqual(capture_calls[1][1], sha1)

                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-s2",
                        "data": stop_cb,
                        "from": {"id": 100},
                        "message": {"chat": {"id": 100}, "message_id": 500},
                    },
                    upd_id=11,
                )
                for _ in range(50):
                    if not gw._active_watches:
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(closed_flag["closed"])
                self.assertEqual(gw.lease_store.list_active(account="duoji"), [])
            finally:
                gw.store.close()
                gw.lease_store.close()


if __name__ == "__main__":
    unittest.main()
