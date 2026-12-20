"""Offline pure-stdlib tests for cloud media attachment forwarding.

Covers:
1. Strict workspace sandbox path validation (traversal, hidden dotfiles,
   sensitive secret extensions/filenames, non-workspace schemes).
2. TurnView presentation handling for video/image/file payloads (exact Muse
   wire schema), missing flags, deduplication, cap enforcement, media-only
   turn completion, and sanitized INFO logging for unknown kinds.
3. TurnDriver._deliver_ready_media idempotency via SQLite delivered_messages
   ledger and non-silent fallback notice when direct forwarding is absent.
4. muse_web_bridge.fetch_workspace_file framed JSON + binary stream protocol
   (happy path, SHA-256 mismatch, truncated stream, oversized header, invalid
   path fail-closed before spawn, worker error codes).
5. TelegramClient.send_video multipart upload & parse-mode fallback.
6. Gateway config parsing (default False, per-account override) and
   _deliver_cloud_media dispatch (video -> send_video, <=10MiB image ->
   send_photo, >10MiB image & generic file -> send_document, disabled/missing/
   oversized/fetch-error/upload-error -> non-silent fallback notice).
7. web_control_policy single source of truth for enable_cloud_media_forwarding.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

import muse_delivery as ledger
import muse_turn_driver as driver_mod
import muse_web_bridge as web_bridge
import tg_api
import tg_muse_ondemand_gateway as gw
import web_control_policy as wc_policy


class _FakeStdoutStream:
    """Async byte stream simulating subprocess stdout with configurable chunking."""

    def __init__(self, data: bytes, chunk_size: int = 4096) -> None:
        self._buf = memoryview(data)
        self._pos = 0
        self._chunk_size = chunk_size

    async def read(self, n: int = -1) -> bytes:
        if self._pos >= len(self._buf):
            return b""
        take = self._chunk_size if n < 0 else min(n, self._chunk_size)
        end = min(len(self._buf), self._pos + take)
        out = bytes(self._buf[self._pos:end])
        self._pos = end
        return out


class _FakeSubprocess:
    def __init__(self, stdout_bytes: bytes, returncode: int = 0, chunk_size: int = 4096) -> None:
        self.stdout = _FakeStdoutStream(stdout_bytes, chunk_size=chunk_size)
        self.pid = 99999
        self.returncode: int | None = None
        self._final_rc = returncode

    async def wait(self) -> int:
        self.returncode = self._final_rc
        return self._final_rc

    def terminate(self) -> None:
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9


class _FakeTelegramMedia:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.videos: list[dict] = []
        self.photos: list[dict] = []
        self.documents: list[dict] = []
        self.fail_upload: Exception | None = None
        self._mid = 500

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: dict | None = None,
    ) -> dict:
        self._mid += 1
        self.messages.append(
            {
                "message_id": self._mid,
                "chat_id": chat_id,
                "text": text,
                "reply_to_message_id": reply_to_message_id,
                "thread_id": thread_id,
            }
        )
        return {"message_id": self._mid}

    async def send_video(
        self,
        chat_id: int,
        video_bytes: bytes,
        *,
        filename: str = "video.mp4",
        content_type: str = "video/mp4",
        caption: str | None = None,
        reply_to_message_id: int | None = None,
        thread_id: int | None = None,
        parse_mode: str | None = None,
        supports_streaming: bool = True,
    ) -> dict:
        if self.fail_upload is not None:
            raise self.fail_upload
        self._mid += 1
        self.videos.append(
            {
                "chat_id": chat_id,
                "data": video_bytes,
                "filename": filename,
                "content_type": content_type,
                "caption": caption,
                "reply_to_message_id": reply_to_message_id,
                "thread_id": thread_id,
                "supports_streaming": supports_streaming,
            }
        )
        return {"message_id": self._mid}

    async def send_photo(
        self,
        chat_id: int,
        photo_bytes: bytes,
        *,
        filename: str = "image.jpg",
        content_type: str = "image/jpeg",
        caption: str | None = None,
        reply_to_message_id: int | None = None,
        thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: dict | None = None,
    ) -> dict:
        if self.fail_upload is not None:
            raise self.fail_upload
        self._mid += 1
        self.photos.append(
            {
                "chat_id": chat_id,
                "data": photo_bytes,
                "filename": filename,
                "content_type": content_type,
                "caption": caption,
            }
        )
        return {"message_id": self._mid}

    async def send_document(
        self,
        chat_id: int,
        file_bytes: bytes,
        *,
        filename: str = "file.bin",
        content_type: str = "application/octet-stream",
        caption: str | None = None,
        reply_to_message_id: int | None = None,
        thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: dict | None = None,
        timeout: float = 60.0,
    ) -> dict:
        if self.fail_upload is not None:
            raise self.fail_upload
        self._mid += 1
        self.documents.append(
            {
                "chat_id": chat_id,
                "data": file_bytes,
                "filename": filename,
                "content_type": content_type,
                "caption": caption,
                "timeout": timeout,
            }
        )
        return {"message_id": self._mid}


class WorkspacePathValidationTests(unittest.TestCase):
    def test_accepts_valid_workspace_paths(self) -> None:
        norm, http_path, filename = ledger.validate_workspace_sandbox_path(
            "sandbox://workspace/output/ep01-duoji.mp4"
        )
        self.assertEqual(norm, "sandbox://workspace/output/ep01-duoji.mp4")
        self.assertEqual(http_path, "/fs/raw/workspace/output/ep01-duoji.mp4")
        self.assertEqual(filename, "ep01-duoji.mp4")

        norm2, http_path2, fn2 = ledger.validate_workspace_sandbox_path(
            "sandbox://workspace/发布包/封面 A.jpg"
        )
        self.assertEqual(norm2, "sandbox://workspace/发布包/封面 A.jpg")
        self.assertIn("/fs/raw/workspace/", http_path2)
        self.assertNotIn(" ", http_path2)
        self.assertEqual(fn2, "封面 A.jpg")

    def test_rejects_traversal_hidden_and_secret_paths(self) -> None:
        bad_paths = [
            "",
            "file:///etc/passwd",
            "sandbox://etc/passwd",
            "sandbox://workspace/",
            "sandbox://workspace/../etc/passwd",
            "sandbox://workspace/foo/../../secret.txt",
            "sandbox://workspace/./a.txt",
            "sandbox://workspace/a\\b.txt",
            "sandbox://workspace/.env",
            "sandbox://workspace/.ssh/id_rsa",
            "sandbox://workspace/dir/.hidden/a.mp4",
            "sandbox://workspace/certs/server.pem",
            "sandbox://workspace/private.key",
            "sandbox://workspace/credentials.json",
            "sandbox://workspace/bad\x00name.mp4",
            "sandbox://workspace/" + ("a" * 600) + ".mp4",
        ]
        for bad in bad_paths:
            with self.subTest(path=bad):
                with self.assertRaises(ValueError):
                    ledger.validate_workspace_sandbox_path(bad)


class TurnViewAndDriverMediaTests(unittest.IsolatedAsyncioTestCase):
    def test_turn_view_parses_video_image_file_and_logs_unknown(self) -> None:
        view = ledger.TurnView(session_id="s1", channel="telegram")
        view.acknowledge({"message_id": "u-1"})
        # Video presentation (exact Muse wire schema)
        view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 10,
                "payload": {
                    "message_id": "m-vid",
                    "kind": "video",
                    "data": {
                        "videos": [
                            {
                                "path": "sandbox://workspace/ep01-duoji.mp4",
                                "mime": "video/mp4",
                                "byte_len": 12_808_722,
                                "duration_ms": 32_000,
                                "label": "第1集成片",
                                "missing": False,
                            }
                        ]
                    },
                },
            }
        )
        # Image presentation (valid + unsafe path rejected)
        view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 11,
                "payload": {
                    "message_id": "m-img",
                    "kind": "image",
                    "data": {
                        "images": [
                            {
                                "path": "sandbox://workspace/cover-a.jpg",
                                "mime": "image/jpeg",
                                "byte_len": 224_334,
                                "label": "封面A",
                            },
                            {
                                "path": "sandbox://workspace/.ssh/id_rsa",  # must be rejected
                                "mime": "image/jpeg",
                                "byte_len": 123,
                            },
                        ]
                    },
                },
            }
        )
        # File presentation (single object; missing=True is skipped cleanly)
        view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 12,
                "payload": {
                    "message_id": "m-file",
                    "kind": "file",
                    "data": {
                        "file": {
                            "path": "sandbox://workspace/publish-pack.md",
                            "mime": "text/markdown",
                            "byte_len": 2_761,
                            "label": "发布包",
                            "missing": False,
                        }
                    },
                },
            }
        )
        view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 13,
                "payload": {
                    "message_id": "m-missing",
                    "kind": "file",
                    "data": {
                        "file": {
                            "path": "sandbox://workspace/gone.md",
                            "missing": True,
                        }
                    },
                },
            }
        )
        self.assertEqual(len(view.media_attachments), 3)
        self.assertTrue(view.complete(now=view.last_activity + ledger.REPLY_QUIET_S + 1.0))
        view.task_finished = True
        self.assertTrue(view.settled(now=view.last_activity + ledger.EMPTY_REPLY_GRACE_S + 1.0))

        atts = list(view.media_attachments.values())
        self.assertEqual([a.kind for a in atts], ["video", "image", "file"])
        self.assertEqual(atts[0].filename, "ep01-duoji.mp4")
        self.assertEqual(atts[0].duration_ms, 32_000)
        self.assertEqual(atts[1].filename, "cover-a.jpg")
        self.assertEqual(atts[2].filename, "publish-pack.md")

        # Unknown presentation kind emits sanitized INFO log (no secret values)
        with self.assertLogs("tg_muse_gateway.delivery", level="INFO") as cm:
            view.feed(
                {
                    "type": "event",
                    "event": "delta.presentation",
                    "seq": 14,
                    "payload": {
                        "message_id": "m-unk",
                        "kind": "audio_card",
                        "secret_field": "TOP_SECRET_VALUE_999",
                    },
                }
            )
        joined = "\n".join(cm.output)
        self.assertIn("audio_card", joined)
        self.assertIn("secret_field", joined)
        self.assertNotIn("TOP_SECRET_VALUE_999", joined)

    def test_turn_view_extracts_inline_markdown_sandbox_media_safely(self) -> None:
        view = ledger.TurnView(session_id="s1", channel="telegram")
        view.acknowledge({"message_id": "u-1"})

        # Shot 01 also arrives via structured delta.presentation -> must dedupe & keep richer metadata
        view.feed(
            {
                "type": "event",
                "event": "delta.presentation",
                "seq": 5,
                "payload": {
                    "message_id": "p-1",
                    "reply_to_message_id": "u-1",
                    "kind": "video",
                    "data": {
                        "videos": [
                            {
                                "path": "sandbox://workspace/dazhao-ep01-v2/shot_01.mp4",
                                "mime": "video/mp4",
                                "byte_len": 4_200_000,
                                "duration_ms": 5000,
                                "label": "Shot 01",
                            }
                        ]
                    },
                },
            }
        )

        # Partial delta.text_append (done=False) must NOT prematurely extract links
        partial_events = view.feed(
            {
                "type": "event",
                "event": "delta.text_append",
                "seq": 6,
                "payload": {
                    "message_id": "m-md",
                    "reply_to_message_id": "u-1",
                    "role": "assistant",
                    "text": "![Shot 02](sandbox://workspace/dazhao-ep01-v2/shot_02.mp4)",
                },
            }
        )
        self.assertFalse(any(k == "media" for k, _ in partial_events))

        lines = ["全 18 镜原片："]
        for idx in range(1, 19):
            lines.append(f"![Shot {idx:02d}](sandbox://workspace/dazhao-ep01-v2/shot_{idx:02d}.mp4)")
        lines.extend(
            [
                # Optional Markdown title syntax & balanced parens in filename
                '![封面](sandbox://workspace/dazhao-ep01-v2/cover.png "Cover Title")',
                "![截图](sandbox://workspace/dazhao-ep01-v2/screenshot (1).png)",
                # Inline unclosed triple backtick must NOT swallow later visual embeds
                "Tip: use ```python in markdown. Preview: ![Chart](sandbox://workspace/dazhao-ep01-v2/chart.jpg)",
                # Must be ignored: non-visual arbitrary files (.pdf/.txt/.sqlite), inline code, fenced code, non-embed link, unsafe paths
                "![脚本](sandbox://workspace/dazhao-ep01-v2/script.pdf)",
                "![私密笔记](sandbox://workspace/private_notes.txt)",
                "![数据库](sandbox://workspace/app.sqlite)",
                "示例：`![InlineCode](sandbox://workspace/dazhao-ep01-v2/inline.mp4)`",
                "```markdown\n![FencedCode](sandbox://workspace/dazhao-ep01-v2/fenced.mp4)\n```",
                "[PlainLink](sandbox://workspace/dazhao-ep01-v2/plain.mp4)",
                "![Secret](sandbox://workspace/.ssh/id_rsa)",
                "![Traversal](sandbox://workspace/../etc/passwd)",
            ]
        )
        done_events = view.feed(
            {
                "type": "event",
                "event": "delta.message_done",
                "seq": 7,
                "payload": {
                    "message_id": "m-md",
                    "reply_to_message_id": "u-1",
                    "role": "assistant",
                    "display_text": "\n".join(lines),
                },
            }
        )
        # 17 new shots (shot_02..18) + cover.png + screenshot (1).png + chart.jpg = 20 new media events; total 21 attachments
        media_events = [v for k, v in done_events if k == "media"]
        self.assertEqual(len(media_events), 20)
        all_atts = list(view.media_attachments.values())
        self.assertEqual(len(all_atts), 21)

        by_name = {a.filename: a for a in all_atts}
        # Shot 01 preserved richer delta.presentation metadata and was NOT duplicated
        self.assertEqual(by_name["shot_01.mp4"].byte_len, 4_200_000)
        self.assertEqual(by_name["shot_01.mp4"].duration_ms, 5000)
        self.assertEqual(by_name["shot_18.mp4"].kind, "video")
        self.assertEqual(by_name["shot_18.mp4"].mime, "video/mp4")
        self.assertEqual(by_name["shot_18.mp4"].label, "Shot 18")
        self.assertEqual(by_name["cover.png"].kind, "image")
        self.assertEqual(by_name["cover.png"].mime, "image/png")
        self.assertEqual(by_name["screenshot (1).png"].kind, "image")
        self.assertEqual(by_name["chart.jpg"].kind, "image")
        for forbidden in (
            "script.pdf", "private_notes.txt", "app.sqlite",
            "inline.mp4", "fenced.mp4", "plain.mp4", "id_rsa", "passwd",
        ):
            self.assertNotIn(forbidden, by_name)

        # Group chats (allow_inline_markdown_media=False) must NOT extract inline Markdown embeds
        group_view = ledger.TurnView(
            session_id="g1", channel="telegram", allow_inline_markdown_media=False
        )
        group_view.acknowledge({"message_id": "u-g1"})
        g_events = group_view.feed(
            {
                "type": "event",
                "event": "delta.message_done",
                "seq": 1,
                "payload": {
                    "message_id": "m-g1",
                    "reply_to_message_id": "u-g1",
                    "role": "assistant",
                    "display_text": "![Shot](sandbox://workspace/dazhao-ep01-v2/shot_01.mp4)",
                },
            }
        )
        self.assertFalse(any(k == "media" for k, _ in g_events))
        self.assertEqual(len(group_view.media_attachments), 0)

        # Duplicate message_done is idempotent (no duplicate media)
        dup_events = view.feed(
            {
                "type": "event",
                "event": "delta.message_done",
                "seq": 8,
                "payload": {
                    "message_id": "m-md",
                    "reply_to_message_id": "u-1",
                    "role": "assistant",
                    "display_text": "\n".join(lines),
                },
            }
        )
        self.assertFalse(any(k == "media" for k, _ in dup_events))
        self.assertEqual(len(view.media_attachments), 21)

    async def test_turn_driver_delivers_media_idempotently_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "turns.sqlite3"
            store = ledger.TaskStore(db_path)
            turn_id = store.create_turn(
                account="duoji",
                chat_id=1001,
                thread_id=None,
                user_tg_msg_id=10,
                session_id="s1",
                session_key="duoji:1001",
            )
            view = ledger.TurnView(session_id="s1", channel="telegram")
            view.acknowledge({"message_id": "u-1"})
            view.feed(
                {
                    "type": "event",
                    "event": "delta.presentation",
                    "seq": 10,
                    "payload": {
                        "message_id": "m-vid",
                        "kind": "video",
                        "data": {
                            "videos": [
                                {
                                    "path": "sandbox://workspace/ep01.mp4",
                                    "mime": "video/mp4",
                                    "byte_len": 1024,
                                }
                            ]
                        },
                    },
                }
            )

            delivered_media: list[ledger.MediaAttachment] = []

            class _NotifierWithMedia:
                has_status = False

                async def ensure_status(self, _text: str) -> None:
                    pass

                async def set_status(self, _text: str) -> None:
                    pass

                async def publish(self, _text: str, *, first: bool, message_id: str | None = None) -> bool:
                    return True

                async def publish_cloud_media(self, att: ledger.MediaAttachment) -> bool:
                    delivered_media.append(att)
                    return True

            driver = driver_mod.TurnDriver(
                account="duoji",
                turn_id=turn_id,
                session_id="s1",
                socket_path="/tmp/unused.sock",
                store=store,
                hub=SimpleNamespace(),
                view=view,
                notifier=_NotifierWithMedia(),
            )
            await driver._deliver_ready(final=True)
            await driver._deliver_ready(final=True)
            self.assertEqual(len(delivered_media), 1)
            self.assertTrue(
                store.was_delivered("duoji", delivered_media[0].media_id)
            )

            # Without publish_cloud_media -> publishes fallback notice text
            turn_id_2 = store.create_turn(
                account="duoji",
                chat_id=1001,
                thread_id=None,
                user_tg_msg_id=11,
                session_id="s1",
                session_key="duoji:1001",
            )
            view2 = ledger.TurnView(session_id="s1", channel="telegram")
            view2.acknowledge({"message_id": "u-2"})
            view2.feed(
                {
                    "type": "event",
                    "event": "delta.presentation",
                    "seq": 20,
                    "payload": {
                        "message_id": "m-vid-2",
                        "kind": "video",
                        "data": {
                            "videos": [
                                {
                                    "path": "sandbox://workspace/ep01.mp4",
                                    "mime": "video/mp4",
                                    "byte_len": 1024,
                                }
                            ]
                        },
                    },
                }
            )
            published_texts: list[str] = []

            class _PlainNotifier:
                has_status = False

                async def ensure_status(self, _text: str) -> None:
                    pass

                async def set_status(self, _text: str) -> None:
                    pass

                async def publish(self, text: str, *, first: bool, message_id: str | None = None) -> bool:
                    published_texts.append(text)
                    return True

            driver2 = driver_mod.TurnDriver(
                account="duoji",
                turn_id=turn_id_2,
                session_id="s1",
                socket_path="/tmp/unused.sock",
                store=store,
                hub=SimpleNamespace(),
                view=view2,
                notifier=_PlainNotifier(),
            )
            await driver2._deliver_ready(final=True)
            self.assertEqual(len(published_texts), 1)
            self.assertIn("ep01.mp4", published_texts[0])
            self.assertIn("Muse", published_texts[0])
            store.close()


class FetchWorkspaceFileBridgeTests(unittest.IsolatedAsyncioTestCase):
    SHA = "a" * 64

    async def test_rejects_invalid_workspace_path_before_spawn(self) -> None:
        with patch.object(asyncio, "create_subprocess_exec", new_callable=AsyncMock) as spawn:
            data, meta = await web_bridge.fetch_workspace_file(
                "duoji",
                "muse-wake-duoji",
                self.SHA,
                "sandbox://workspace/../.ssh/id_rsa",
            )
            self.assertIsNone(data)
            self.assertEqual(meta.get("code"), "invalid_workspace_path")
            spawn.assert_not_called()

    async def test_framed_binary_happy_path_and_integrity_checks(self) -> None:
        payload = b"\x00\x00\x00\x20ftypmp42" + (b"video-data-" * 300)
        digest = hashlib.sha256(payload).hexdigest()
        header = (
            json.dumps(
                {
                    "ok": True,
                    "path": "sandbox://workspace/ep01.mp4",
                    "filename": "ep01.mp4",
                    "byte_len": len(payload),
                    "sha256": digest,
                }
            ).encode("utf-8")
            + b"\n"
        )
        fake_proc = _FakeSubprocess(header + payload, returncode=0, chunk_size=257)
        with (
            patch.object(web_bridge, "_validate_worker_identity", return_value=(1000, 1000, "/tmp")),
            patch.object(web_bridge, "_resolve_worker_python", return_value=sys.executable),
            patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=fake_proc)),
        ):
            data, meta = await web_bridge.fetch_workspace_file(
                "duoji",
                "muse-wake-duoji",
                self.SHA,
                "sandbox://workspace/ep01.mp4",
            )
            self.assertEqual(data, payload)
            self.assertTrue(meta.get("ok"))
            self.assertEqual(meta.get("filename"), "ep01.mp4")

        # SHA-256 mismatch -> fail-closed
        bad_header = (
            json.dumps(
                {
                    "ok": True,
                    "path": "sandbox://workspace/ep01.mp4",
                    "filename": "ep01.mp4",
                    "byte_len": len(payload),
                    "sha256": "0" * 64,
                }
            ).encode("utf-8")
            + b"\n"
        )
        with (
            patch.object(web_bridge, "_validate_worker_identity", return_value=(1000, 1000, "/tmp")),
            patch.object(web_bridge, "_resolve_worker_python", return_value=sys.executable),
            patch.object(
                asyncio,
                "create_subprocess_exec",
                AsyncMock(return_value=_FakeSubprocess(bad_header + payload)),
            ),
        ):
            data, meta = await web_bridge.fetch_workspace_file(
                "duoji", "muse-wake-duoji", self.SHA, "sandbox://workspace/ep01.mp4"
            )
            self.assertIsNone(data)
            self.assertEqual(meta.get("code"), "sha256_mismatch")

        # Truncated binary stream -> fail-closed
        with (
            patch.object(web_bridge, "_validate_worker_identity", return_value=(1000, 1000, "/tmp")),
            patch.object(web_bridge, "_resolve_worker_python", return_value=sys.executable),
            patch.object(
                asyncio,
                "create_subprocess_exec",
                AsyncMock(return_value=_FakeSubprocess(header + payload[:-10])),
            ),
        ):
            data, meta = await web_bridge.fetch_workspace_file(
                "duoji", "muse-wake-duoji", self.SHA, "sandbox://workspace/ep01.mp4"
            )
            self.assertIsNone(data)
            self.assertEqual(meta.get("code"), "truncated_stream")

        # Worker error JSON line (vm_sleeping)
        err_line = json.dumps({"ok": False, "code": "vm_sleeping"}).encode("utf-8") + b"\n"
        with (
            patch.object(web_bridge, "_validate_worker_identity", return_value=(1000, 1000, "/tmp")),
            patch.object(web_bridge, "_resolve_worker_python", return_value=sys.executable),
            patch.object(
                asyncio,
                "create_subprocess_exec",
                AsyncMock(return_value=_FakeSubprocess(err_line, returncode=1)),
            ),
        ):
            data, meta = await web_bridge.fetch_workspace_file(
                "duoji", "muse-wake-duoji", self.SHA, "sandbox://workspace/ep01.mp4"
            )
            self.assertIsNone(data)
            self.assertEqual(meta.get("code"), "vm_sleeping")


class TelegramSendVideoAndGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_video_multipart(self) -> None:
        client = tg_api.TelegramClient("123456:FAKE_TOKEN_FOR_TEST")
        captured: list[tuple[str, dict, dict]] = []

        async def _fake_multipart(method: str, fields: dict, files: dict, timeout: float = 120.0) -> dict:
            captured.append((method, dict(fields), dict(files)))
            return {"message_id": 777}

        client.call_multipart = _fake_multipart  # type: ignore[method-assign]
        res = await client.send_video(
            42,
            b"mp4bytes",
            filename="ep01.mp4",
            content_type="video/mp4",
            caption="第1集",
            reply_to_message_id=9,
            thread_id=3,
        )
        self.assertEqual(res["message_id"], 777)
        self.assertEqual(len(captured), 1)
        method, fields, files = captured[0]
        self.assertEqual(method, "sendVideo")
        self.assertEqual(fields["chat_id"], 42)
        self.assertEqual(fields["supports_streaming"], "true")
        self.assertEqual(fields["caption"], "第1集")
        self.assertEqual(fields["reply_to_message_id"], 9)
        self.assertEqual(fields["message_thread_id"], 3)
        self.assertEqual(files["video"], ("ep01.mp4", b"mp4bytes", "video/mp4"))

    def _make_gateway(
        self,
        tmp: Path,
        *,
        enable_forwarding: bool = False,
        profile: str | None = "muse-wake-duoji",
        sha: str = "a" * 64,
        max_bytes: int = 20 * 1024 * 1024,
    ) -> tuple[gw.Gateway, gw.AccountRuntime, _FakeTelegramMedia]:
        cfg_path = tmp / "config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "allowed_user_ids": [1001],
                    "state_file": str(tmp / "state.json"),
                    "inbox_dir": str(tmp / "inbox"),
                    "turn_db": str(tmp / "turns.sqlite3"),
                    "max_cloud_media_bytes": max_bytes,
                    "defaults": {
                        "enable_cloud_media_forwarding": False,
                    },
                    "accounts": [
                        {
                            "name": "duoji",
                            "bot_token": "123456:FAKE_TOKEN_FOR_TEST",
                            "socket_path": str(tmp / "muse.sock"),
                            "systemd_unit": "musegadget@duoji.service",
                            "web_wake_profile": profile,
                            "web_wake_vm_sha256": sha if profile else "",
                            "enable_cloud_media_forwarding": enable_forwarding,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        cfg_path.chmod(0o600)
        cfg = gw.load_config(cfg_path)
        gateway = gw.Gateway(cfg)
        fake_tg = _FakeTelegramMedia()
        rt = gw.AccountRuntime(
            cfg=cfg.accounts[0],
            tg=fake_tg,  # type: ignore[arg-type]
            sock=gw.MuseSocketClient(cfg.accounts[0].socket_path),
            lease_store=gateway.lease_store,
            turn_store=gateway.store,
        )
        gateway.runtimes = [rt]
        return gateway, rt, fake_tg

    async def test_gateway_deliver_cloud_media_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            video_att = ledger.MediaAttachment(
                media_id="media:m1:0",
                kind="video",
                sandbox_path="sandbox://workspace/ep01.mp4",
                filename="ep01.mp4",
                mime="video/mp4",
                byte_len=2048,
                duration_ms=32_000,
                label="第1集",
            )
            image_att = ledger.MediaAttachment(
                media_id="media:m2:0",
                kind="image",
                sandbox_path="sandbox://workspace/cover-a.jpg",
                filename="cover-a.jpg",
                mime="image/jpeg",
                byte_len=1024,
                label="封面A",
            )
            doc_att = ledger.MediaAttachment(
                media_id="media:m3:0",
                kind="file",
                sandbox_path="sandbox://workspace/publish-pack.md",
                filename="publish-pack.md",
                mime="text/markdown",
                byte_len=512,
                label="发布包",
            )

            # 1. Disabled by default -> sends fallback notice, never calls worker
            off_dir = tmp_path / "off"
            off_dir.mkdir(parents=True, exist_ok=True)
            gateway_off, rt_off, tg_off = self._make_gateway(off_dir, enable_forwarding=False)
            gateway_off._fetch_workspace_file = AsyncMock()
            self.assertFalse(gateway_off._cloud_media_forwarding_enabled(rt_off))
            await gateway_off._deliver_cloud_media(rt_off, 1001, None, 5, video_att)
            gateway_off._fetch_workspace_file.assert_not_called()
            self.assertEqual(len(tg_off.messages), 1)
            self.assertIn("ep01.mp4", tg_off.messages[0]["text"])
            gateway_off.store.close()

            # 2. Enabled -> video/image/file dispatch + oversized & error fallbacks
            on_dir = tmp_path / "on"
            on_dir.mkdir(parents=True, exist_ok=True)
            gateway_on, rt_on, tg_on = self._make_gateway(
                on_dir, enable_forwarding=True, max_bytes=2 * 1024 * 1024
            )
            self.assertTrue(gateway_on._cloud_media_forwarding_enabled(rt_on))

            async def _fake_fetch(_acct, _prof, _sha, spath, **_kw):
                if spath.endswith(".mp4"):
                    return b"MP4DATA", {"ok": True, "filename": "ep01.mp4"}
                if spath.endswith(".jpg"):
                    return b"\xff\xd8\xffJPG", {"ok": True, "filename": "cover-a.jpg"}
                return b"# Publish Pack\n", {"ok": True, "filename": "publish-pack.md"}

            gateway_on._fetch_workspace_file = _fake_fetch
            await gateway_on._deliver_cloud_media(rt_on, 1001, None, 5, video_att)
            await gateway_on._deliver_cloud_media(rt_on, 1001, None, 5, image_att)
            await gateway_on._deliver_cloud_media(rt_on, 1001, None, 5, doc_att)

            self.assertEqual(len(tg_on.videos), 1)
            self.assertEqual(tg_on.videos[0]["filename"], "ep01.mp4")
            self.assertEqual(len(tg_on.photos), 1)
            self.assertEqual(tg_on.photos[0]["filename"], "cover-a.jpg")
            self.assertEqual(len(tg_on.documents), 1)
            self.assertEqual(tg_on.documents[0]["filename"], "publish-pack.md")

            # Oversized attachment -> fallback notice without fetch
            big_att = ledger.MediaAttachment(
                media_id="media:m4:0",
                kind="video",
                sandbox_path="sandbox://workspace/huge.mp4",
                filename="huge.mp4",
                mime="video/mp4",
                byte_len=40 * 1024 * 1024,
            )
            gateway_on._fetch_workspace_file = AsyncMock()
            await gateway_on._deliver_cloud_media(rt_on, 1001, None, 5, big_att)
            gateway_on._fetch_workspace_file.assert_not_called()
            self.assertEqual(len(tg_on.messages), 1)
            self.assertIn("huge.mp4", tg_on.messages[0]["text"])

            # Upload exception -> non-silent fallback notice
            gateway_on._fetch_workspace_file = _fake_fetch
            tg_on.fail_upload = RuntimeError("telegram 502")
            await gateway_on._deliver_cloud_media(rt_on, 1001, None, 5, doc_att)
            self.assertEqual(len(tg_on.messages), 2)
            self.assertIn("publish-pack.md", tg_on.messages[1]["text"])
            gateway_on.store.close()

    def test_telegram_default_max_cloud_media_bytes_is_49_mib(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "allowed_user_ids": [1001],
                        "state_file": str(tmp_path / "state.json"),
                        "inbox_dir": str(tmp_path / "inbox"),
                        "turn_db": str(tmp_path / "turns.sqlite3"),
                        "accounts": [
                            {
                                "name": "duoji",
                                "bot_token": "123456:FAKE_TOKEN_FOR_TEST",
                                "socket_path": str(tmp_path / "muse.sock"),
                                "systemd_unit": "musegadget@duoji.service",
                                "web_wake_profile": "muse-wake-duoji",
                                "web_wake_vm_sha256": "a" * 64,
                                "enable_cloud_media_forwarding": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg_path.chmod(0o600)
            cfg = gw.load_config(cfg_path)
            self.assertEqual(cfg.max_cloud_media_bytes, 49 * 1024 * 1024)

            # Values above 49 MiB are clamped down to 49 MiB
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            raw["max_cloud_media_bytes"] = 80 * 1024 * 1024
            cfg_path.write_text(json.dumps(raw), encoding="utf-8")
            cfg2 = gw.load_config(cfg_path)
            self.assertEqual(cfg2.max_cloud_media_bytes, 49 * 1024 * 1024)


class WebControlPolicyCloudMediaTests(unittest.TestCase):
    def test_cloud_media_forwarding_triggers_web_control_policy(self) -> None:
        tg_cfg = SimpleNamespace(
            enable_native_approvals=False,
            enable_browser_screenshots=False,
            enable_live_browser_preview=False,
            enable_cloud_media_forwarding=False,
            accounts=(
                SimpleNamespace(name="plain", enable_cloud_media_forwarding=None),
                SimpleNamespace(name="media-on", enable_cloud_media_forwarding=True),
            ),
        )
        tg_wc = wc_policy.tg_web_control_accounts(tg_cfg)
        self.assertEqual([a.name for a in tg_wc], ["media-on"])

        wx_cfg = SimpleNamespace(
            enable_native_approvals=False,
            enable_browser_screenshots=False,
            enable_cloud_media_forwarding=False,
            accounts=(
                SimpleNamespace(
                    name="wx-plain",
                    notify_native_approvals=True,
                    enable_cloud_media_forwarding=None,
                    web_wake_profile=None,
                ),
                SimpleNamespace(
                    name="wx-media",
                    notify_native_approvals=False,
                    enable_cloud_media_forwarding=True,
                    web_wake_profile=None,
                ),
            ),
        )
        wx_wc = wc_policy.wechat_web_control_accounts(wx_cfg)
        self.assertEqual([a.name for a in wx_wc], ["wx-media"])


class _FakeNoiseStream:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
        error_after_chunks: Exception | None = None,
        stall_after_chunks: bool = False,
    ) -> None:
        self.status = status
        self.headers = [SimpleNamespace(key=k, value=v) for k, v in (headers or {}).items()]
        self._chunks = list(chunks or [])
        self._error = error_after_chunks
        self._stall = stall_after_chunks
        self._idx = 0

    async def __aenter__(self) -> "_FakeNoiseStream":
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    def __aiter__(self) -> "_FakeNoiseStream":
        return self

    async def __anext__(self) -> bytes:
        if self._idx < len(self._chunks):
            out = self._chunks[self._idx]
            self._idx += 1
            return out
        if self._stall:
            await asyncio.Event().wait()
        if self._error is not None:
            err = self._error
            self._error = None
            raise err
        raise StopAsyncIteration


class ResumableWorkspaceFileFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_resumes_with_range_206_after_midstream_drop_and_stall(self) -> None:
        import muse_web_control as mwc

        full_payload = b"ABCD" * 2048  # 8192 bytes
        part1 = full_payload[:3000]
        part2 = full_payload[3000:6000]
        part3 = full_payload[6000:]
        recorded_headers: list[dict[str, str]] = []

        # Attempt 0: 200 OK with Accept-Ranges + ETag, sends part1 then drops ConnectionError
        # Attempt 1: 206 Partial Content with Range: bytes=3000-, sends part2 then stalls (TimeoutError)
        # Attempt 2: 206 Partial Content with Range: bytes=6000-, sends part3 and finishes
        attempt_streams = [
            _FakeNoiseStream(
                status=200,
                headers={
                    "Accept-Ranges": "bytes",
                    "ETag": '"etag-v1"',
                    "Content-Length": str(len(full_payload)),
                },
                chunks=[part1[:1500], part1[1500:]],
                error_after_chunks=ConnectionError("session ended"),
            ),
            _FakeNoiseStream(
                status=206,
                headers={
                    "Accept-Ranges": "bytes",
                    "ETag": '"etag-v1"',
                    "Content-Range": f"bytes 3000-{len(full_payload) - 1}/{len(full_payload)}",
                },
                chunks=[part2],
                stall_after_chunks=True,
            ),
            _FakeNoiseStream(
                status=206,
                headers={
                    "Accept-Ranges": "bytes",
                    "ETag": '"etag-v1"',
                    "Content-Range": f"bytes 6000-{len(full_payload) - 1}/{len(full_payload)}",
                },
                chunks=[part3],
            ),
        ]

        class _FakeSession:
            def __init__(self, stream: _FakeNoiseStream) -> None:
                self._stream = stream

            def stream_http(self, method: str, path: str, **kwargs):
                hdrs = {}
                for h in kwargs.get("headers") or ():
                    k = getattr(h, "key", None) or h[0]
                    v = getattr(h, "value", None) or h[1]
                    hdrs[str(k).lower()] = str(v)
                recorded_headers.append(hdrs)
                return self._stream

        open_calls = 0

        async def _fake_open(_vm_id, _vm_name, _tok):
            nonlocal open_calls
            stream = attempt_streams[open_calls]
            open_calls += 1
            return _FakeSession(stream), asyncio.Event(), None

        fetch_sess = AsyncMock(
            return_value={
                "ok": True,
                "vm_id": "vm-1",
                "vm_name": "vm-name",
                "vm_state": "RUNNING",
                "token": "short-tok",
            }
        )
        with (
            patch.object(mwc, "_fetch_web_session", fetch_sess),
            patch.object(mwc, "_open_noise_session", side_effect=_fake_open),
            patch.object(mwc, "_close_noise_session", new=AsyncMock()),
            patch.object(mwc.asyncio, "sleep", new=AsyncMock()),
        ):
            meta, raw = await mwc.cmd_fetch_workspace_file(
                "a" * 64,
                "sandbox://workspace/video-projects/专治黑心老板-第1集.mp4",
                max_bytes=1024 * 1024,
                max_retries=3,
                stall_timeout_sec=0.05,
            )

        self.assertTrue(meta["ok"], meta)
        self.assertEqual(raw, full_payload)
        self.assertEqual(meta["byte_len"], len(full_payload))
        self.assertEqual(meta["sha256"], hashlib.sha256(full_payload).hexdigest())
        self.assertEqual(meta["attempts"], 3)
        # Chromium token fetched only ONCE despite 3 Noise sessions!
        fetch_sess.assert_awaited_once()
        self.assertEqual(recorded_headers[0], {})
        self.assertEqual(recorded_headers[1], {"range": "bytes=3000-", "if-range": '"etag-v1"'})
        self.assertEqual(recorded_headers[2], {"range": "bytes=6000-", "if-range": '"etag-v1"'})

    async def test_truncated_stream_and_file_change_and_oversized_content_length(self) -> None:
        import muse_web_control as mwc

        v1 = b"1111" * 512  # 2048 bytes
        v2 = b"2222" * 600  # 2400 bytes

        # Case 1: Attempt 0 ends cleanly early (truncated); Attempt 1 gets 200 (file changed via If-Range) -> clean v2
        streams_case1 = [
            _FakeNoiseStream(
                status=200,
                headers={"Accept-Ranges": "bytes", "ETag": '"v1"', "Content-Length": str(len(v1))},
                chunks=[v1[:1000]],  # premature EOF!
            ),
            _FakeNoiseStream(
                status=200,
                headers={"Accept-Ranges": "bytes", "ETag": '"v2"', "Content-Length": str(len(v2))},
                chunks=[v2],
            ),
        ]
        idx1 = 0

        async def _open1(_vm_id, _vm_name, _tok):
            nonlocal idx1
            s = streams_case1[idx1]
            idx1 += 1
            return SimpleNamespace(stream_http=lambda *_a, **_kw: s), asyncio.Event(), None

        sess_ok = AsyncMock(
            return_value={"ok": True, "vm_id": "v", "vm_name": "n", "vm_state": "RUNNING", "token": "t"}
        )
        with (
            patch.object(mwc, "_fetch_web_session", sess_ok),
            patch.object(mwc, "_open_noise_session", side_effect=_open1),
            patch.object(mwc, "_close_noise_session", new=AsyncMock()),
            patch.object(mwc.asyncio, "sleep", new=AsyncMock()),
        ):
            meta, raw = await mwc.cmd_fetch_workspace_file(
                "a" * 64, "sandbox://workspace/clip.mp4", max_bytes=1024 * 1024
            )
        self.assertTrue(meta["ok"])
        self.assertEqual(raw, v2)

        # Case 2: Content-Length exceeds max_bytes -> fails fast with file_too_large
        big_stream = _FakeNoiseStream(
            status=200,
            headers={"Content-Length": str(50 * 1024 * 1024)},
            chunks=[b"should-not-matter"],
        )
        with (
            patch.object(mwc, "_fetch_web_session", sess_ok),
            patch.object(
                mwc,
                "_open_noise_session",
                new=AsyncMock(
                    return_value=(SimpleNamespace(stream_http=lambda *_a, **_kw: big_stream), asyncio.Event(), None)
                ),
            ),
            patch.object(mwc, "_close_noise_session", new=AsyncMock()),
        ):
            meta2, raw2 = await mwc.cmd_fetch_workspace_file(
                "a" * 64, "sandbox://workspace/huge.mp4", max_bytes=4096
            )
        self.assertFalse(meta2["ok"])
        self.assertEqual(meta2["code"], "file_too_large")
        self.assertEqual(raw2, b"")

        # Case 3: Exhausted retries return sanitized diagnostics (error_type, bytes_received, attempts)
        async def _open_fail(_vm_id, _vm_name, _tok):
            s = _FakeNoiseStream(
                status=200,
                headers={"Accept-Ranges": "bytes", "Content-Length": "4096"},
                chunks=[b"X" * 512],
                error_after_chunks=ConnectionError("reset"),
            )
            return SimpleNamespace(stream_http=lambda *_a, **_kw: s), asyncio.Event(), None

        with (
            patch.object(mwc, "_fetch_web_session", sess_ok),
            patch.object(mwc, "_open_noise_session", side_effect=_open_fail),
            patch.object(mwc, "_close_noise_session", new=AsyncMock()),
            patch.object(mwc.asyncio, "sleep", new=AsyncMock()),
        ):
            meta3, raw3 = await mwc.cmd_fetch_workspace_file(
                "a" * 64, "sandbox://workspace/drop.mp4", max_bytes=8192, max_retries=1
            )
        self.assertFalse(meta3["ok"])
        self.assertEqual(meta3["code"], "stream_error")
        self.assertEqual(meta3["error_type"], "ConnectionError")
        self.assertEqual(meta3["attempts"], 2)
        self.assertGreaterEqual(meta3["bytes_received"], 512)
        self.assertEqual(raw3, b"")

    async def test_weak_etag_omits_if_range_and_reconnect_retries_ws_close(self) -> None:
        import muse_web_control as mwc

        class _FakeConnectionClosed(Exception):
            pass

        full = b"Z" * 4096
        recorded: list[dict[str, str]] = []
        call_idx = 0

        class _Sess:
            def __init__(self, stream: _FakeNoiseStream) -> None:
                self._s = stream

            def stream_http(self, _m: str, _p: str, **kw):
                hdrs = {}
                for h in kw.get("headers") or ():
                    k = getattr(h, "key", None) or h[0]
                    v = getattr(h, "value", None) or h[1]
                    hdrs[str(k).lower()] = str(v)
                recorded.append(hdrs)
                return self._s

        async def _open(_vm_id, _vm_name, _tok):
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                return (
                    _Sess(
                        _FakeNoiseStream(
                            status=200,
                            headers={
                                "Accept-Ranges": "bytes",
                                "ETag": 'W/"weak-1"',
                                "Content-Length": str(len(full)),
                            },
                            chunks=[full[:1024]],
                            error_after_chunks=ConnectionError("drop"),
                        )
                    ),
                    asyncio.Event(),
                    None,
                )
            if call_idx == 2:
                raise _FakeConnectionClosed("ws closed during reconnect")
            return (
                _Sess(
                    _FakeNoiseStream(
                        status=206,
                        headers={
                            "Accept-Ranges": "bytes",
                            "ETag": 'W/"weak-1"',
                            "Content-Range": f"bytes 1024-{len(full) - 1}/{len(full)}",
                        },
                        chunks=[full[1024:]],
                    )
                ),
                asyncio.Event(),
                None,
            )

        sess_ok = AsyncMock(
            return_value={"ok": True, "vm_id": "v", "vm_name": "n", "vm_state": "RUNNING", "token": "t"}
        )
        with (
            patch.object(mwc, "_fetch_web_session", sess_ok),
            patch.object(mwc, "_open_noise_session", side_effect=_open),
            patch.object(mwc, "_close_noise_session", new=AsyncMock()),
            patch.object(mwc.asyncio, "sleep", new=AsyncMock()),
        ):
            meta, raw = await mwc.cmd_fetch_workspace_file(
                "a" * 64, "sandbox://workspace/weak.mp4", max_bytes=16384, max_retries=3
            )
        self.assertTrue(meta["ok"], meta)
        self.assertEqual(raw, full)
        self.assertEqual(recorded[1], {"range": "bytes=1024-"})  # NO weak If-Range!


class _FakeWebPage:
    def __init__(
        self,
        *,
        goto_results: list[object],
        session_results: list[object] | None = None,
        token_results: list[object] | None = None,
    ) -> None:
        self.url = ""
        self._goto_results = list(goto_results)
        self._session_results = list(session_results or [])
        self._token_results = list(token_results or [])
        self.goto_calls: list[str] = []
        self.session_calls = 0
        self.token_calls = 0

    async def goto(self, url: str, timeout: int = 15000) -> object:
        self.goto_calls.append(url)
        if url == "about:blank":
            self.url = url
            return SimpleNamespace(ok=True, status=200)
        item = self._goto_results.pop(0) if self._goto_results else SimpleNamespace(ok=True, status=200)
        if isinstance(item, Exception):
            raise item
        self.url = url
        return item

    async def evaluate(self, script: str, params=None) -> object:
        if "/api/hatch/token" in script:
            self.token_calls += 1
            item = self._token_results.pop(0)
        else:
            self.session_calls += 1
            item = self._session_results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class WebSessionRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_retry_budget_defaults_to_one_total_retry(self) -> None:
        import muse_web_control as mwc

        self.assertEqual(mwc._DEFAULT_WEB_SESSION_RETRY_DELAYS, (1.5,))
        vm_id = "vm-ethan-123"
        vm_sha = hashlib.sha256(vm_id.encode("utf-8")).hexdigest()

        # Single transient 503 on Step A, Step B, or Step D recovers with default budget=1
        for label, goto_res, sess_res, tok_res in (
            (
                "robots",
                [SimpleNamespace(ok=False, status=503), SimpleNamespace(ok=True, status=200)],
                [{"status": 200, "vm_id": vm_id, "vm_name": "ethan", "vm_state": "RUNNING", "endpoint_url": ""}],
                [{"token_status": 200, "token": "tok-ok"}],
            ),
            (
                "session",
                [SimpleNamespace(ok=True, status=200)],
                [{"status": 502}, {"status": 200, "vm_id": vm_id, "vm_name": "ethan", "vm_state": "RUNNING", "endpoint_url": ""}],
                [{"token_status": 200, "token": "tok-ok"}],
            ),
            (
                "token",
                [SimpleNamespace(ok=True, status=200)],
                [{"status": 200, "vm_id": vm_id, "vm_name": "ethan", "vm_state": "RUNNING", "endpoint_url": ""}],
                [{"token_status": 504, "token": ""}, {"token_status": 200, "token": "tok-ok"}],
            ),
        ):
            with self.subTest(step=label):
                page = _FakeWebPage(goto_results=goto_res, session_results=sess_res, token_results=tok_res)
                with patch.object(mwc.asyncio, "sleep", new=AsyncMock()) as sleep_mock:
                    res = await mwc._fetch_web_session_on_page(page, vm_sha, need_token=True)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["token"], "tok-ok")
                self.assertEqual(sleep_mock.await_count, 1)
                sleep_mock.assert_awaited_once_with(1.5)

        # Once Step A consumes the 1 retry, Step B must NOT retry again!
        page_shared = _FakeWebPage(
            goto_results=[
                SimpleNamespace(ok=False, status=503),
                SimpleNamespace(ok=True, status=200),
            ],
            session_results=[{"status": 502}, {"status": 200, "vm_id": vm_id, "vm_name": "ethan", "vm_state": "RUNNING"}],
            token_results=[],
        )
        with patch.object(mwc.asyncio, "sleep", new=AsyncMock()) as sleep_mock:
            res_shared = await mwc._fetch_web_session_on_page(page_shared, vm_sha, need_token=True)
        self.assertFalse(res_shared["ok"])
        self.assertEqual(res_shared["code"], "http_502")
        self.assertEqual(page_shared.goto_calls, ["https://muse.ai/robots.txt", "https://muse.ai/robots.txt", "about:blank"])
        self.assertEqual(page_shared.session_calls, 1)
        self.assertEqual(sleep_mock.await_count, 1)

    async def test_explicit_retry_budget_honored(self) -> None:
        import muse_web_control as mwc

        vm_id = "vm-ethan-explicit"
        vm_sha = hashlib.sha256(vm_id.encode("utf-8")).hexdigest()
        page = _FakeWebPage(
            goto_results=[
                SimpleNamespace(ok=False, status=503),
                SimpleNamespace(ok=True, status=200),
            ],
            session_results=[
                {"status": 503},
                {"status": 502},
                {"status": 200, "vm_id": vm_id, "vm_name": "ethan", "vm_state": "RUNNING", "endpoint_url": ""},
            ],
            token_results=[
                {"token_status": 503, "token": ""},
                {"token_status": 200, "token": "tok-ok"},
            ],
        )
        with patch.object(mwc.asyncio, "sleep", new=AsyncMock()) as sleep_mock:
            res = await mwc._fetch_web_session_on_page(
                page, vm_sha, need_token=True, retry_delays=(0.01, 0.02, 0.03, 0.04)
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(sleep_mock.await_count, 4)

    async def test_non_retryable_statuses_fail_immediately_with_about_blank(self) -> None:
        import muse_web_control as mwc

        vm_sha = hashlib.sha256(b"vm-x").hexdigest()
        for status, expected_code in ((401, "needs_login"), (403, "access_denied"), (400, "http_400")):
            page = _FakeWebPage(
                goto_results=[SimpleNamespace(ok=True, status=200)],
                session_results=[{"status": status}],
            )
            with patch.object(mwc.asyncio, "sleep", new=AsyncMock()) as sleep_mock:
                res = await mwc._fetch_web_session_on_page(page, vm_sha, need_token=True)
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], expected_code)
            self.assertEqual(page.session_calls, 1)
            self.assertEqual(sleep_mock.await_count, 0)
            self.assertEqual(page.goto_calls[-1], "about:blank")

    async def test_exhausted_503_retries_fail_closed_after_one_retry(self) -> None:
        import muse_web_control as mwc

        vm_id = "vm-ethan-456"
        vm_sha = hashlib.sha256(vm_id.encode("utf-8")).hexdigest()

        page_sess = _FakeWebPage(
            goto_results=[SimpleNamespace(ok=True, status=200)],
            session_results=[{"status": 503}, {"status": 503}],
        )
        with patch.object(mwc.asyncio, "sleep", new=AsyncMock()) as sleep_mock:
            res_sess = await mwc._fetch_web_session_on_page(page_sess, vm_sha, need_token=True)
        self.assertFalse(res_sess["ok"])
        self.assertEqual(res_sess["code"], "http_503")
        self.assertEqual(page_sess.session_calls, 2)
        self.assertEqual(sleep_mock.await_count, 1)
        self.assertEqual(page_sess.goto_calls[-1], "about:blank")

        page_tok = _FakeWebPage(
            goto_results=[SimpleNamespace(ok=True, status=200)],
            session_results=[{"status": 200, "vm_id": vm_id, "vm_name": "ethan", "vm_state": "RUNNING"}],
            token_results=[
                {"token_status": 503, "token": ""},
                {"token_status": 503, "token": ""},
            ],
        )
        with patch.object(mwc.asyncio, "sleep", new=AsyncMock()) as sleep_mock:
            res_tok = await mwc._fetch_web_session_on_page(page_tok, vm_sha, need_token=True)
        self.assertFalse(res_tok["ok"])
        self.assertEqual(res_tok["code"], "token_http_503")
        self.assertEqual(page_tok.token_calls, 2)
        self.assertEqual(sleep_mock.await_count, 1)
        self.assertEqual(page_tok.goto_calls[-1], "about:blank")

        # max_total_retries=0 disables retries completely
        page_zero = _FakeWebPage(
            goto_results=[SimpleNamespace(ok=True, status=200)],
            session_results=[{"status": 503}],
        )
        with patch.object(mwc.asyncio, "sleep", new=AsyncMock()) as sleep_mock:
            res_zero = await mwc._fetch_web_session_on_page(
                page_zero, vm_sha, need_token=True, max_total_retries=0
            )
        self.assertFalse(res_zero["ok"])
        self.assertEqual(res_zero["code"], "http_503")
        self.assertEqual(page_zero.session_calls, 1)
        self.assertEqual(sleep_mock.await_count, 0)


class BatchCloudMediaTests(unittest.IsolatedAsyncioTestCase):
    def test_profile_transport_allows_fetch_workspace_files(self) -> None:
        import profile_transport

        self.assertIn("fetch-workspace-files", profile_transport.ACTIONS)

    def test_gateway_config_validates_max_cloud_media_per_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "gw.json"
            base = {
                "allowed_user_ids": [1],
                "accounts": [
                    {
                        "name": "acc1",
                        "bot_token": "123456:FAKE_TOKEN_FOR_TEST_ONLY",
                        "socket_path": "/tmp/fake.sock",
                        "systemd_unit": "musegadget@acc1.service",
                    }
                ],
            }
            cfg_path.write_text(json.dumps(base), encoding="utf-8")
            cfg = gw.load_config(cfg_path, check_permissions=False)
            self.assertEqual(cfg.max_cloud_media_per_turn, 6)

            for bad in (True, False, 0, -1, 2.5, "6"):
                bad_cfg = {**base, "max_cloud_media_per_turn": bad}
                cfg_path.write_text(json.dumps(bad_cfg), encoding="utf-8")
                with self.assertRaises(ValueError):
                    gw.load_config(cfg_path, check_permissions=False)

            clamped = {**base, "max_cloud_media_per_turn": 99}
            cfg_path.write_text(json.dumps(clamped), encoding="utf-8")
            cfg_clamped = gw.load_config(cfg_path, check_permissions=False)
            self.assertEqual(cfg_clamped.max_cloud_media_per_turn, ledger.MAX_MEDIA_ATTACHMENTS_PER_TURN)

    async def test_cmd_fetch_workspace_files_reuses_single_chrome_and_noise_session(self) -> None:
        import muse_web_control as mwc

        payloads = {
            "/fs/raw/workspace/shots/s1.mp4": b"AAA" * 200,
            "/fs/raw/workspace/shots/s2.mp4": b"BBB" * 300,
            "/fs/raw/workspace/shots/s3.mp4": b"CCC" * 100,
        }

        class _MultiSession:
            def stream_http(self, method: str, path: str, **kwargs):
                data = payloads.get(path)
                if data is None:
                    return _FakeNoiseStream(status=404, headers={}, chunks=[])
                return _FakeNoiseStream(
                    status=200,
                    headers={"Content-Length": str(len(data))},
                    chunks=[data],
                )

        fetch_sess = AsyncMock(
            return_value={
                "ok": True,
                "vm_id": "vm-1",
                "vm_name": "vm-name",
                "vm_state": "RUNNING",
                "token": "short-tok",
            }
        )
        open_noise = AsyncMock(return_value=(_MultiSession(), asyncio.Event(), None))
        close_noise = AsyncMock()
        emitted: list[tuple[dict, bytes]] = []

        with (
            patch.object(mwc, "_fetch_web_session", fetch_sess),
            patch.object(mwc, "_open_noise_session", open_noise),
            patch.object(mwc, "_close_noise_session", close_noise),
        ):
            rc = await mwc.cmd_fetch_workspace_files(
                "a" * 64,
                [
                    "sandbox://workspace/shots/s1.mp4",
                    "sandbox://workspace/shots/missing.mp4",
                    "sandbox://workspace/shots/s2.mp4",
                    "sandbox://workspace/.env",
                    "sandbox://workspace/shots/s3.mp4",
                ],
                emit_file=lambda meta, raw: emitted.append((meta, raw)),
            )

        self.assertEqual(rc, 0)
        fetch_sess.assert_awaited_once()
        open_noise.assert_awaited_once()
        close_noise.assert_awaited_once()
        self.assertEqual(len(emitted), 5)
        self.assertTrue(emitted[0][0]["ok"])
        self.assertEqual(emitted[0][1], payloads["/fs/raw/workspace/shots/s1.mp4"])
        self.assertEqual(emitted[1][0]["code"], "file_not_found")
        self.assertTrue(emitted[2][0]["ok"])
        self.assertEqual(emitted[2][1], payloads["/fs/raw/workspace/shots/s2.mp4"])
        self.assertEqual(emitted[3][0]["code"], "invalid_workspace_path")
        self.assertTrue(emitted[4][0]["ok"])
        self.assertEqual(emitted[4][1], payloads["/fs/raw/workspace/shots/s3.mp4"])

    async def test_cmd_fetch_workspace_files_reconnects_noise_without_relaunching_chrome(self) -> None:
        import muse_web_control as mwc

        p1 = b"111" * 200
        p2 = b"222" * 200
        calls = 0

        class _FlakyBatchSession:
            def stream_http(self, method: str, path: str, **kwargs):
                nonlocal calls
                calls += 1
                if path.endswith("a.mp4"):
                    return _FakeNoiseStream(status=200, headers={"Content-Length": str(len(p1))}, chunks=[p1])
                if calls == 2:
                    return _FakeNoiseStream(
                        status=200,
                        headers={"Accept-Ranges": "bytes", "ETag": '"e1"', "Content-Length": str(len(p2))},
                        chunks=[p2[:100]],
                        error_after_chunks=ConnectionError("drop"),
                    )
                return _FakeNoiseStream(
                    status=206,
                    headers={
                        "Accept-Ranges": "bytes",
                        "ETag": '"e1"',
                        "Content-Range": f"bytes 100-{len(p2) - 1}/{len(p2)}",
                    },
                    chunks=[p2[100:]],
                )

        fetch_sess = AsyncMock(
            return_value={"ok": True, "vm_id": "v", "vm_name": "n", "vm_state": "RUNNING", "token": "t"}
        )
        open_noise = AsyncMock(side_effect=lambda *_: (_FlakyBatchSession(), asyncio.Event(), None))
        close_noise = AsyncMock()
        emitted: list[tuple[dict, bytes]] = []
        with (
            patch.object(mwc, "_fetch_web_session", fetch_sess),
            patch.object(mwc, "_open_noise_session", open_noise),
            patch.object(mwc, "_close_noise_session", close_noise),
            patch.object(mwc.asyncio, "sleep", new=AsyncMock()),
        ):
            rc = await mwc.cmd_fetch_workspace_files(
                "a" * 64,
                ["sandbox://workspace/a.mp4", "sandbox://workspace/b.mp4"],
                emit_file=lambda meta, raw: emitted.append((meta, raw)),
            )
        self.assertEqual(rc, 0)
        fetch_sess.assert_awaited_once()
        self.assertEqual(open_noise.await_count, 2)
        self.assertEqual(emitted[0][1], p1)
        self.assertEqual(emitted[1][1], p2)

    async def test_cmd_fetch_workspace_files_all_invalid_and_needs_login(self) -> None:
        import muse_web_control as mwc

        emitted: list[tuple[dict, bytes]] = []
        fetch_sess = AsyncMock(return_value={"ok": False, "code": "needs_login"})
        with patch.object(mwc, "_fetch_web_session", fetch_sess):
            rc = await mwc.cmd_fetch_workspace_files(
                "a" * 64,
                ["sandbox://workspace/.env", "sandbox://workspace/../secret"],
                emit_file=lambda meta, raw: emitted.append((meta, raw)),
            )
        self.assertEqual(rc, 1)
        fetch_sess.assert_not_awaited()
        self.assertEqual([m["code"] for m, _ in emitted], ["invalid_workspace_path", "invalid_workspace_path"])

        emitted.clear()
        with patch.object(mwc, "_fetch_web_session", fetch_sess):
            rc2 = await mwc.cmd_fetch_workspace_files(
                "a" * 64,
                ["sandbox://workspace/a.mp4", "sandbox://workspace/b.mp4"],
                emit_file=lambda meta, raw: emitted.append((meta, raw)),
            )
        self.assertEqual(rc2, 1)
        fetch_sess.assert_awaited_once()
        self.assertEqual(len(emitted), 1)
        self.assertTrue(emitted[0][0]["session_error"])
        self.assertEqual(emitted[0][0]["code"], "needs_login")

    async def test_bridge_fetch_workspace_files_streaming_and_busy_retry(self) -> None:
        d1 = b"ALPHA" * 30
        d2 = b"BETA" * 40
        rec1 = (
            json.dumps({"ok": True, "index": 0, "filename": "a.mp4", "byte_len": len(d1), "sha256": hashlib.sha256(d1).hexdigest()})
            + "\n"
        ).encode("utf-8") + d1
        rec2 = (json.dumps({"ok": False, "index": 1, "code": "file_not_found"}) + "\n").encode("utf-8")
        rec3 = (
            json.dumps({"ok": True, "index": 2, "filename": "c.mp4", "byte_len": len(d2), "sha256": hashlib.sha256(d2).hexdigest()})
            + "\n"
        ).encode("utf-8") + d2
        stream_bytes = rec1 + rec2 + rec3

        busy_frame = (json.dumps({"ok": False, "session_error": True, "code": "profile_busy"}) + "\n").encode("utf-8")
        procs = [_FakeSubprocess(busy_frame, returncode=1), _FakeSubprocess(stream_bytes, returncode=0, chunk_size=19)]
        got: list[tuple[int, bytes | None, dict]] = []

        async def _on_file(idx: int, raw: bytes | None, meta: dict) -> None:
            got.append((idx, raw, meta))

        with (
            patch.object(web_bridge, "_validate_worker_identity", return_value=(1000, 1000, "/tmp")),
            patch.object(web_bridge, "_discover_extra_pythonpath", return_value=""),
            patch.object(web_bridge.asyncio, "create_subprocess_exec", new=AsyncMock(side_effect=procs)),
            patch.object(web_bridge.asyncio, "sleep", new=AsyncMock()),
        ):
            summary = await web_bridge.fetch_workspace_files(
                "acc1",
                "muse-wake-acc1",
                "a" * 64,
                [
                    "sandbox://workspace/.env",
                    "sandbox://workspace/a.mp4",
                    "sandbox://workspace/missing.mp4",
                    "sandbox://workspace/c.mp4",
                ],
                on_file=_on_file,
                max_bytes=1024 * 1024,
            )

        self.assertTrue(summary["ok"], summary)
        self.assertEqual(summary["delivered"], 2)
        self.assertEqual(summary["failed"], 2)
        by_idx = {idx: (raw, meta) for idx, raw, meta in got}
        self.assertEqual(by_idx[0][1]["code"], "invalid_workspace_path")
        self.assertEqual(by_idx[1][0], d1)
        self.assertEqual(by_idx[2][1]["code"], "file_not_found")
        self.assertEqual(by_idx[3][0], d2)

    async def test_bridge_fetch_workspace_files_session_error_and_cancel(self) -> None:
        err_frame = (json.dumps({"ok": False, "session_error": True, "code": "needs_login"}) + "\n").encode("utf-8")
        got: list[tuple[int, bytes | None, dict]] = []

        async def _on_file(idx: int, raw: bytes | None, meta: dict) -> None:
            got.append((idx, raw, meta))

        with (
            patch.object(web_bridge, "_validate_worker_identity", return_value=(1000, 1000, "/tmp")),
            patch.object(web_bridge, "_discover_extra_pythonpath", return_value=""),
            patch.object(web_bridge.asyncio, "create_subprocess_exec", new=AsyncMock(return_value=_FakeSubprocess(err_frame, returncode=1))),
        ):
            summary = await web_bridge.fetch_workspace_files(
                "acc1",
                "muse-wake-acc1",
                "a" * 64,
                ["sandbox://workspace/a.mp4", "sandbox://workspace/b.mp4"],
                on_file=_on_file,
                max_bytes=1024 * 1024,
            )
        self.assertFalse(summary["ok"])
        self.assertTrue(summary["session_error"])
        self.assertEqual([i for i, _, _ in got], [0, 1])
        self.assertTrue(all(m.get("session_error") and m.get("code") == "needs_login" for _, _, m in got))

        cancelled_got: list[tuple[int, bytes | None, dict]] = []
        with patch.object(web_bridge.asyncio, "create_subprocess_exec", new=AsyncMock()) as spawn_mock:
            res_c = await web_bridge.fetch_workspace_files(
                "acc1",
                "muse-wake-acc1",
                "a" * 64,
                ["sandbox://workspace/a.mp4", "sandbox://workspace/b.mp4"],
                on_file=lambda i, r, m: cancelled_got.append((i, r, m)),
                is_cancelled=lambda: True,
            )
        self.assertTrue(res_c["cancelled"])
        spawn_mock.assert_not_awaited()
        self.assertEqual(cancelled_got, [])

    async def test_turn_driver_and_gateway_batch_cap_and_session_error_coalescing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ledger.TaskStore(Path(tmp) / "turns.sqlite3")
            try:
                turn_id = store.create_turn(
                    account="acc1",
                    session_id="s1",
                    session_key="k1",
                    chat_id=1001,
                    thread_id=None,
                    user_tg_msg_id=1,
                )
                view = ledger.TurnView("s1", channel="telegram")
                for i in range(10):
                    mid = f"media:m1:md:video:hash{i:08d}"
                    view.media_attachments[mid] = ledger.MediaAttachment(
                        media_id=mid,
                        kind="video",
                        sandbox_path=f"sandbox://workspace/shots/shot_{i + 1:02d}.mp4",
                        filename=f"shot_{i + 1:02d}.mp4",
                        mime="video/mp4",
                        byte_len=0,
                        label=f"Shot {i + 1:02d}",
                    )
                tg = _FakeTelegramMedia()
                acc_cfg = gw.AccountConfig(
                    name="acc1",
                    bot_token="123:FAKE",
                    socket_path=str(Path(tmp) / "s.sock"),
                    systemd_unit="musegadget@acc1.service",
                    web_wake_profile="muse-wake-acc1",
                    web_wake_vm_sha256="a" * 64,
                    enable_cloud_media_forwarding=True,
                )
                gw_cfg = gw.GatewayConfig(
                    allowed_user_ids={1001},
                    allowed_chat_ids=set(),
                    accounts=[acc_cfg],
                    turn_db=str(Path(tmp) / "turns.sqlite3"),
                    state_file=str(Path(tmp) / "state.json"),
                    inbox_dir=str(Path(tmp) / "inbox"),
                    enable_cloud_media_forwarding=True,
                    max_cloud_media_per_turn=6,
                )
                gateway = gw.Gateway(gw_cfg)
                rt = SimpleNamespace(cfg=acc_cfg, tg=tg)
                batch_calls: list[list[str]] = []

                async def _fake_batch(account, user, sha, paths, *, on_file, **kwargs):
                    batch_calls.append(list(paths))
                    for i, p in enumerate(paths):
                        data = b"\x00\x00\x00\x18ftypmp42DATA"
                        await on_file(i, data, {"ok": True, "filename": Path(p).name})
                    return {"ok": True, "delivered": len(paths), "failed": 0}

                gateway._fetch_workspace_files = _fake_batch
                notifier = gw.TelegramNotifier(
                    rt,
                    1001,
                    None,
                    1,
                    cloud_media_batch_handler=lambda batch, *, on_delivered, is_cancelled=None: (
                        gateway._deliver_cloud_media_batch(
                            rt, 1001, None, 1, batch, on_delivered=on_delivered, is_cancelled=is_cancelled
                        )
                    ),
                )
                driver = driver_mod.TurnDriver(
                    account="acc1",
                    turn_id=turn_id,
                    session_id="s1",
                    socket_path=acc_cfg.socket_path,
                    store=store,
                    hub=SimpleNamespace(),
                    view=view,
                    notifier=notifier,
                )
                await driver._deliver_ready_media(final=True)
                self.assertEqual(len(batch_calls), 1)
                self.assertEqual(len(batch_calls[0]), 6)
                self.assertEqual(len(tg.videos), 6)
                self.assertEqual(len(tg.messages), 1)
                self.assertIn("另有 4 个云端媒体文件", tg.messages[0]["text"])
                for mid in view.media_attachments:
                    self.assertTrue(store.was_delivered("acc1", mid, channel="telegram"))

                # Session error coalesces into 1 single notice instead of 6
                tg2 = _FakeTelegramMedia()
                rt2 = SimpleNamespace(cfg=acc_cfg, tg=tg2)

                async def _fake_batch_err(account, user, sha, paths, *, on_file, **kwargs):
                    for i in range(len(paths)):
                        await on_file(i, None, {"ok": False, "session_error": True, "code": "needs_login"})
                    return {"ok": False, "session_error": True, "code": "needs_login", "delivered": 0, "failed": len(paths)}

                gateway._fetch_workspace_files = _fake_batch_err
                marked: list[str] = []
                items6 = list(view.media_attachments.items())[:6]
                await gateway._deliver_cloud_media_batch(
                    rt2, 1001, None, 1, items6, on_delivered=lambda mid, _att: marked.append(mid)
                )
                self.assertEqual(len(tg2.messages), 1)
                self.assertIn("needs_login", tg2.messages[0]["text"])
                self.assertEqual(len(marked), 6)
            finally:
                store.close()
                gateway.store.close()
                gateway.lease_store.close()


if __name__ == "__main__":
    unittest.main()
