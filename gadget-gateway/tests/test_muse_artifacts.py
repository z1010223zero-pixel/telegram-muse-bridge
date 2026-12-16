"""Offline tests for private artifact storage and Telegram multipart media delivery."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from channel_models import DeliveryStatus
from muse_artifacts import (
    ArtifactError,
    ArtifactStore,
    deliver_telegram_artifact,
    inspect_image_bytes,
)
from muse_delivery import TaskStore
from tg_muse_ondemand_gateway import TelegramClient


def _make_png(width: int = 32, height: int = 24) -> bytes:
    """Build a minimal valid PNG header + IHDR + IEND (no PIL required)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + b"IHDR"
        + ihdr
        + b"\x00\x00\x00\x00"
        + b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def _make_jpeg(width: int = 64, height: int = 48) -> bytes:
    """Build a minimal valid JPEG with SOF0 dimensions."""
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    return (
        b"\xff\xd8"
        + b"\xff\xc0"
        + struct.pack(">H", len(sof0_payload) + 2)
        + sof0_payload
        + b"\xff\xd9"
    )


def _make_webp_vp8x(width: int = 120, height: int = 80) -> bytes:
    """Build a minimal valid WebP VP8X header."""
    w_minus = (width - 1).to_bytes(3, "little")
    h_minus = (height - 1).to_bytes(3, "little")
    chunk = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00" + w_minus + h_minus
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


class ImageInspectionTest(unittest.TestCase):
    def test_valid_png_jpeg_webp(self) -> None:
        p = inspect_image_bytes(_make_png(640, 480))
        self.assertEqual((p.mime, p.extension, p.width, p.height), ("image/png", ".png", 640, 480))

        j = inspect_image_bytes(_make_jpeg(320, 200))
        self.assertEqual((j.mime, j.extension, j.width, j.height), ("image/jpeg", ".jpg", 320, 200))

        w = inspect_image_bytes(_make_webp_vp8x(800, 600))
        self.assertEqual((w.mime, w.extension, w.width, w.height), ("image/webp", ".webp", 800, 600))

    def test_rejects_bad_magic_oversized_and_pixel_bomb(self) -> None:
        with self.assertRaises(ArtifactError):
            inspect_image_bytes(b"<html>not an image</html>")
        with self.assertRaises(ArtifactError):
            inspect_image_bytes(_make_png(10, 10), max_bytes=10)
        with self.assertRaises(ArtifactError):
            inspect_image_bytes(_make_png(9000, 100), max_dimension=8192)
        with self.assertRaises(ArtifactError):
            inspect_image_bytes(_make_png(8000, 8000), max_dimension=8192, max_pixels=33_554_432)


class ArtifactStoreSecurityTest(unittest.TestCase):
    def test_private_permissions_sha256_and_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifacts"
            png = _make_png(64, 64)
            store = ArtifactStore(
                root,
                account_quota_bytes=len(png) * 2 + 10,
                global_quota_bytes=len(png) * 3,
                ttl_sec=60,
            )
            rec = store.ingest_image_bytes(
                png,
                account="多吉咖啡",
                channel="telegram",
                turn_id="turn-1",
                session_id="sess-1",
                native_artifact_id="art-1",
            )
            self.assertEqual(rec.sha256, hashlib.sha256(png).hexdigest())
            self.assertEqual(rec.width, 64)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(rec.private_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(rec.private_path.parent.stat().st_mode), 0o700)

            loaded = store.read_verified_bytes(rec.private_path, expected_sha256=rec.sha256)
            self.assertEqual(loaded, png)

            with self.assertRaises(ArtifactError):
                store.read_verified_bytes(rec.private_path, expected_sha256="0" * 64)

            # Second write succeeds, third exceeds account quota
            store.ingest_image_bytes(
                png,
                account="多吉咖啡",
                channel="telegram",
                turn_id="turn-1",
                session_id="sess-1",
                native_artifact_id="art-2",
            )
            with self.assertRaises(ArtifactError):
                store.ingest_image_bytes(
                    png,
                    account="多吉咖啡",
                    channel="telegram",
                    turn_id="turn-1",
                    session_id="sess-1",
                    native_artifact_id="art-3",
                )

    def test_rejects_symlink_and_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifacts"
            outside = Path(tmp) / "secret.txt"
            outside.write_bytes(b"top-secret")
            store = ArtifactStore(root)
            rec = store.ingest_image_bytes(
                _make_png(),
                account="duoji",
                channel="telegram",
                turn_id="t1",
                session_id=None,
                native_artifact_id="a1",
            )
            link = rec.private_path.parent / "evil.png"
            try:
                link.symlink_to(outside)
            except OSError:
                self.skipTest("symlinks unavailable")
            with self.assertRaises(ArtifactError):
                store.read_verified_bytes(link)
            with self.assertRaises(ArtifactError):
                store.read_verified_bytes(outside)
            with self.assertRaises(ArtifactError):
                store.ingest_image_bytes(
                    _make_png(),
                    account="../escape",
                    channel="telegram",
                    turn_id="t1",
                    session_id=None,
                    native_artifact_id="a2",
                )

    def test_cleanup_expired_removes_only_old_regular_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifacts"
            store = ArtifactStore(root, ttl_sec=60)
            rec = store.ingest_image_bytes(
                _make_png(),
                account="duoji",
                channel="telegram",
                turn_id="t1",
                session_id=None,
                native_artifact_id="old",
            )
            old_ts = time.time() - 3600
            os.utime(rec.private_path, (old_ts, old_ts))
            removed = store.cleanup_expired()
            self.assertEqual(removed, 1)
            self.assertFalse(rec.private_path.exists())


class TelegramMultipartAndDeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_send_photo_send_document_reply_markup_and_idempotent_delivery(self) -> None:
        captured: list[dict] = []
        fail_mode = {"mode": None}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                ct = self.headers.get("Content-Type", "")
                captured.append({"path": self.path, "ct": ct, "body": raw_body})
                if fail_mode["mode"] == "429_once":
                    fail_mode["mode"] = None
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"ok": False, "parameters": {"retry_after": 0}}).encode())
                    return
                if fail_mode["mode"] == "400":
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok":false,"description":"Bad Request"}')
                    return
                if fail_mode["mode"] == "302":
                    self.send_response(302)
                    self.send_header("Location", "https://evil.example/steal")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "result": {"message_id": 777}}).encode())

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        token = "12345678:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPP"
        tg = TelegramClient(
            token,
            api_base=f"http://127.0.0.1:{port}",
            allow_insecure_localhost=True,
        )
        try:
            # 1. send_message with reply_markup
            res_msg = await tg.send_message(
                42,
                "Check approval",
                reply_markup={"inline_keyboard": [[{"text": "OK", "callback_data": "x"}]]},
            )
            self.assertEqual(res_msg["message_id"], 777)
            last_json = json.loads(captured[-1]["body"].decode("utf-8"))
            self.assertIn("reply_markup", last_json)

            # 2. send_photo with 429 retry + multipart validation
            png = _make_png(100, 80)
            fail_mode["mode"] = "429_once"
            res_photo = await tg.send_photo(
                42,
                png,
                filename="screen.png",
                caption="Muse screen",
                thread_id=9,
                reply_to_message_id=100,
            )
            self.assertEqual(res_photo["message_id"], 777)
            self.assertIn("multipart/form-data; boundary=", captured[-1]["ct"])
            self.assertIn(b'name="photo"; filename="screen.png"', captured[-1]["body"])
            self.assertIn(png, captured[-1]["body"])
            self.assertIn(b'name="message_thread_id"\r\n\r\n9\r\n', captured[-1]["body"])

            # 3. Redirect rejected & token redacted on error
            fail_mode["mode"] = "302"
            with self.assertRaises(RuntimeError) as ctx:
                await tg.send_document(42, b"abc", filename="a.txt")
            self.assertNotIn(token, str(ctx.exception))
            fail_mode["mode"] = None

            # 4. Durable artifact delivery idempotency & rejection handling
            with tempfile.TemporaryDirectory() as tmp:
                store = TaskStore(str(Path(tmp) / "turns.sqlite3"))
                art_store = ArtifactStore(Path(tmp) / "artifacts")
                try:
                    rec = art_store.ingest_image_bytes(
                        png,
                        account="duoji",
                        channel="telegram",
                        turn_id="turn-9",
                        session_id="sess-9",
                        native_artifact_id="shot-1",
                    )
                    before = len(captured)
                    r1 = await deliver_telegram_artifact(
                        tg, store, art_store, rec, chat_id=42, caption="Shot 1"
                    )
                    self.assertEqual(r1["status"], "delivered")
                    self.assertEqual(len(captured), before + 1)

                    # Repeat call is idempotent -> does NOT re-upload!
                    r2 = await deliver_telegram_artifact(
                        tg, store, art_store, rec, chat_id=42, caption="Shot 1"
                    )
                    self.assertEqual(r2["status"], "already_delivered")
                    self.assertEqual(len(captured), before + 1)

                    # HTTP 400 marks delivery REJECTED
                    rec2 = art_store.ingest_image_bytes(
                        png,
                        account="duoji",
                        channel="telegram",
                        turn_id="turn-9",
                        session_id="sess-9",
                        native_artifact_id="shot-2",
                    )
                    fail_mode["mode"] = "400"
                    with self.assertRaises(RuntimeError):
                        await deliver_telegram_artifact(tg, store, art_store, rec2, chat_id=42)
                    row = store.get_outbound_delivery(
                        "telegram",
                        "duoji",
                        "42",
                        f"tg:artifact:duoji:turn-9:shot-2:{rec2.sha256[:16]}",
                    )
                    self.assertIsNotNone(row)
                    self.assertEqual(row["status"], DeliveryStatus.REJECTED.value)
                finally:
                    store.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
