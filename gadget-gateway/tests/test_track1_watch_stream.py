"""Offline unit and real-subprocess tests for Track 1 (/watch single-session streaming)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import signal
import struct
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_GW_DIR = Path(__file__).resolve().parent.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

import muse_web_bridge
import muse_web_control
from muse_artifacts import ArtifactStore
from muse_web_bridge import BrowserWatchSession, open_browser_watch_session
from muse_web_control import _build_parser, _dispatch, cmd_watch_browser
from runtime_lease import LEASE_BROWSER_SESSION
from tg_muse_ondemand_gateway import (
    AccountConfig,
    AccountRuntime,
    Gateway,
    GatewayConfig,
    MuseSocketClient,
)

_SHA_VALID = "a" * 64


def _make_png(width: int = 32, height: int = 24, payload: bytes = b"frame") -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + b"IHDR"
        + ihdr
        + b"\x00\x00\x00\x00"
        + struct.pack(">I", len(payload))
        + b"tEXt"
        + payload
        + b"\x00\x00\x00\x00"
        + b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


class _FakeWatchTelegram:
    def __init__(self) -> None:
        self.sent_messages: list[dict] = []
        self.sent_photos: list[dict] = []
        self.edited_media: list[dict] = []
        self.edited_captions: list[dict] = []
        self.answered_callbacks: list[dict] = []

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


class ConnectionClosedError(Exception):
    """Simulates websockets.exceptions.ConnectionClosedError without importing websockets."""


class WatchBrowserWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_session_multi_frame_never_emits_token_and_stops_cleanly(self) -> None:
        png1 = _make_png(16, 12, b"frame-one")
        png2 = _make_png(16, 12, b"frame-two")
        sha1 = hashlib.sha256(png1).hexdigest()
        sha2 = hashlib.sha256(png2).hexdigest()
        secret_tok = "SECRET_GATEWAY_TOKEN_DO_NOT_EMIT_999"

        frame_state = {"idx": 0}

        class FakeSession:
            async def request(self, method: str, path: str, **kwargs):
                if path == "/api/computer/context":
                    idx = frame_state["idx"]
                    cur_sha = sha1 if idx < 2 else sha2
                    cur_file = "f1.png" if idx < 2 else "f2.png"
                    frame_state["idx"] += 1
                    return {
                        "status": 200,
                        "response": {
                            "tasks": [
                                {
                                    "browser_task_id": "browser-task:t-1",
                                    "session_id": "default",
                                    "status": "Running",
                                    "control_owner": "agent",
                                    "step_count": idx + 1,
                                    "current_site": {"domain": "example.com"},
                                    "latest_screenshot": {
                                        "url": f"sandbox://workspace/.hatch-browser/{cur_file}",
                                        "sha256": cur_sha,
                                        "action_id": f"act-{idx + 1}",
                                    },
                                }
                            ]
                        },
                    }
                if path == "/api/browser-task/browser-task:t-1":
                    return {
                        "status": 200,
                        "response": {"result": {"lease": {"control_owner": "agent"}}},
                    }
                raise AssertionError(f"unexpected path: {path}")

        async def fake_stream(_sess, path: str, **_kw):
            if path.endswith("f1.png"):
                return 200, png1
            return 200, png2

        cmds = [
            json.dumps({"cmd": "capture", "include_task_lease": True}).encode() + b"\n",
            json.dumps(
                {
                    "cmd": "capture",
                    "task_id": "browser-task:t-1",
                    "if_none_match_sha256": sha1,
                    "include_task_lease": True,
                }
            ).encode()
            + b"\n",
            json.dumps({"cmd": "ping"}).encode() + b"\n",
            json.dumps(
                {
                    "cmd": "capture",
                    "task_id": "browser-task:t-1",
                    "if_none_match_sha256": sha1,
                    "include_task_lease": True,
                }
            ).encode()
            + b"\n",
            json.dumps({"cmd": "stop"}).encode() + b"\n",
        ]
        cmd_iter = iter(cmds)

        async def fake_readline() -> bytes:
            return next(cmd_iter, b"")

        emitted: list[dict] = []
        fetch_mock = AsyncMock(
            return_value={
                "ok": True,
                "vm_id": "vm-1",
                "vm_name": "vm-1",
                "vm_state": "RUNNING",
                "token": secret_tok,
            }
        )
        open_mock = AsyncMock(return_value=(FakeSession(), asyncio.Event(), None))
        close_mock = AsyncMock()

        with (
            patch("muse_web_control._fetch_web_session", new=fetch_mock),
            patch("muse_web_control._open_noise_session", new=open_mock),
            patch("muse_web_control._close_noise_session", new=close_mock),
            patch("muse_web_control._stream_binary_media", new=fake_stream),
        ):
            rc = await cmd_watch_browser(
                _SHA_VALID,
                max_duration_sec=30.0,
                idle_timeout_sec=10.0,
                stdin_readline=fake_readline,
                emit=emitted.append,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(fetch_mock.await_count, 1)
        self.assertEqual(open_mock.await_count, 1)
        self.assertEqual(close_mock.await_count, 1)

        # Ensure token NEVER leaks in any emitted JSON payload
        serialized = json.dumps(emitted)
        self.assertNotIn(secret_tok, serialized)

        self.assertEqual(emitted[0], {"type": "ready", "ok": True, "vm_state": "RUNNING"})
        self.assertEqual(emitted[1]["type"], "frame")
        self.assertTrue(emitted[1]["ok"])
        self.assertFalse(emitted[1]["unchanged"])
        self.assertEqual(emitted[1]["sha256"], sha1)

        self.assertEqual(emitted[2]["type"], "frame")
        self.assertTrue(emitted[2]["ok"])
        self.assertTrue(emitted[2]["unchanged"])
        self.assertNotIn("image_b64", emitted[2])

        self.assertEqual(emitted[3], {"type": "pong", "ok": True})

        self.assertEqual(emitted[4]["type"], "frame")
        self.assertTrue(emitted[4]["ok"])
        self.assertFalse(emitted[4]["unchanged"])
        self.assertEqual(emitted[4]["sha256"], sha2)

        self.assertEqual(emitted[5], {"type": "stopped", "ok": True, "reason": "stop_requested"})

    async def test_exit_reasons_eof_idle_timeout_max_duration_and_cancellation(self) -> None:
        base_sess = {
            "ok": True,
            "vm_id": "vm-1",
            "vm_name": "vm-1",
            "vm_state": "RUNNING",
            "token": "tok",
        }

        # 1. EOF
        emitted_eof: list[dict] = []
        close_eof = AsyncMock()
        with (
            patch("muse_web_control._fetch_web_session", new=AsyncMock(return_value=base_sess)),
            patch("muse_web_control._open_noise_session", new=AsyncMock(return_value=(object(), asyncio.Event(), None))),
            patch("muse_web_control._close_noise_session", new=close_eof),
        ):
            rc = await cmd_watch_browser(
                _SHA_VALID,
                stdin_readline=AsyncMock(return_value=b""),
                emit=emitted_eof.append,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(emitted_eof[-1], {"type": "stopped", "ok": True, "reason": "eof"})
        self.assertEqual(close_eof.await_count, 1)

        # 2. idle_timeout
        async def hang_forever() -> bytes:
            await asyncio.sleep(60.0)
            return b""

        emitted_idle: list[dict] = []
        close_idle = AsyncMock()
        with (
            patch("muse_web_control._fetch_web_session", new=AsyncMock(return_value=base_sess)),
            patch("muse_web_control._open_noise_session", new=AsyncMock(return_value=(object(), asyncio.Event(), None))),
            patch("muse_web_control._close_noise_session", new=close_idle),
        ):
            rc = await cmd_watch_browser(
                _SHA_VALID,
                max_duration_sec=5.0,
                idle_timeout_sec=0.06,
                stdin_readline=hang_forever,
                emit=emitted_idle.append,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(emitted_idle[-1], {"type": "stopped", "ok": True, "reason": "idle_timeout"})
        self.assertEqual(close_idle.await_count, 1)

        # 3. max_duration
        emitted_max: list[dict] = []
        close_max = AsyncMock()
        with (
            patch("muse_web_control._fetch_web_session", new=AsyncMock(return_value=base_sess)),
            patch("muse_web_control._open_noise_session", new=AsyncMock(return_value=(object(), asyncio.Event(), None))),
            patch("muse_web_control._close_noise_session", new=close_max),
        ):
            rc = await cmd_watch_browser(
                _SHA_VALID,
                max_duration_sec=0.06,
                idle_timeout_sec=5.0,
                stdin_readline=hang_forever,
                emit=emitted_max.append,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(emitted_max[-1], {"type": "stopped", "ok": True, "reason": "max_duration"})
        self.assertEqual(close_max.await_count, 1)

        # 4. Cancellation (SIGTERM path) closes noise session cleanly
        ready_evt = asyncio.Event()
        emitted_cancel: list[dict] = []
        close_cancel = AsyncMock()

        def emit_cancel(payload: dict) -> None:
            emitted_cancel.append(payload)
            if payload.get("type") == "ready":
                ready_evt.set()

        with (
            patch("muse_web_control._fetch_web_session", new=AsyncMock(return_value=base_sess)),
            patch("muse_web_control._open_noise_session", new=AsyncMock(return_value=(object(), asyncio.Event(), None))),
            patch("muse_web_control._close_noise_session", new=close_cancel),
        ):
            task = asyncio.create_task(
                cmd_watch_browser(
                    _SHA_VALID,
                    max_duration_sec=10.0,
                    idle_timeout_sec=10.0,
                    stdin_readline=hang_forever,
                    emit=emit_cancel,
                )
            )
            await asyncio.wait_for(ready_evt.wait(), timeout=2.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(close_cancel.await_count, 1)

    async def test_one_shot_reconnect_on_connection_error_connection_closed_and_dead_runner(self) -> None:
        png = _make_png(16, 12, b"reconn")
        sha = hashlib.sha256(png).hexdigest()
        base_sess = {
            "ok": True,
            "vm_id": "vm-1",
            "vm_name": "vm-1",
            "vm_state": "RUNNING",
            "token": "tok",
        }

        # Case A: ConnectionError on frame 2 -> 1-shot reconnect succeeds
        class FlakySession:
            def __init__(self, fail_exc: Exception | None = None) -> None:
                self.fail_exc = fail_exc

            async def request(self, method: str, path: str, **kwargs):
                if self.fail_exc is not None:
                    raise self.fail_exc
                return {
                    "status": 200,
                    "response": {
                        "tasks": [
                            {
                                "browser_task_id": "browser-task:t-1",
                                "session_id": "default",
                                "latest_screenshot": {
                                    "url": "sandbox://workspace/.hatch-browser/shot.png",
                                    "sha256": sha,
                                },
                            }
                        ]
                    },
                }

        for drop_exc in (ConnectionError("reset"), ConnectionClosedError("ws closed")):
            with self.subTest(exc=type(drop_exc).__name__):
                s_good = FlakySession(None)
                s_drop = FlakySession(drop_exc)
                open_seq = iter(
                    [
                        (s_drop, asyncio.Event(), None),
                        (s_good, asyncio.Event(), None),
                    ]
                )
                fetch_mock = AsyncMock(return_value=base_sess)
                open_mock = AsyncMock(side_effect=lambda *a, **kw: next(open_seq))
                close_mock = AsyncMock()
                lines = iter(
                    [
                        b'{"cmd":"capture"}\n',
                        b'{"cmd":"stop"}\n',
                    ]
                )
                emitted: list[dict] = []
                with (
                    patch("muse_web_control._fetch_web_session", new=fetch_mock),
                    patch("muse_web_control._open_noise_session", new=open_mock),
                    patch("muse_web_control._close_noise_session", new=close_mock),
                    patch("muse_web_control._stream_binary_media", new=AsyncMock(return_value=(200, png))),
                ):
                    rc = await cmd_watch_browser(
                        _SHA_VALID,
                        stdin_readline=AsyncMock(side_effect=lambda: next(lines, b"")),
                        emit=emitted.append,
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(fetch_mock.await_count, 1)
                self.assertEqual(open_mock.await_count, 2)
                self.assertEqual(close_mock.await_count, 2)
                self.assertTrue(emitted[1]["ok"])
                self.assertEqual(emitted[1]["sha256"], sha)

        # Case B: Dead runner (runner.done() == True) triggers 1-shot reconnect
        dead_runner = asyncio.create_task(asyncio.sleep(0))
        await dead_runner
        live_runner = asyncio.create_task(asyncio.sleep(30))
        try:
            open_seq_b = iter(
                [
                    (FlakySession(RuntimeError("runner died")), asyncio.Event(), dead_runner),
                    (FlakySession(None), asyncio.Event(), live_runner),
                ]
            )
            open_mock_b = AsyncMock(side_effect=lambda *a, **kw: next(open_seq_b))
            lines_b = iter([b'{"cmd":"capture"}\n', b'{"cmd":"stop"}\n'])
            emitted_b: list[dict] = []
            with (
                patch("muse_web_control._fetch_web_session", new=AsyncMock(return_value=base_sess)),
                patch("muse_web_control._open_noise_session", new=open_mock_b),
                patch("muse_web_control._stream_binary_media", new=AsyncMock(return_value=(200, png))),
            ):
                rc = await cmd_watch_browser(
                    _SHA_VALID,
                    stdin_readline=AsyncMock(side_effect=lambda: next(lines_b, b"")),
                    emit=emitted_b.append,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(open_mock_b.await_count, 2)
            self.assertTrue(emitted_b[1]["ok"])
            self.assertTrue(live_runner.done())
        finally:
            if not live_runner.done():
                live_runner.cancel()
                await asyncio.gather(live_runner, return_exceptions=True)

        # Case B2: Runner dies mid-request (alive before capture, done when request raises)
        mid_runner = asyncio.create_task(asyncio.sleep(30))
        live_runner_b2 = asyncio.create_task(asyncio.sleep(30))

        class DyingMidRequestSession:
            async def request(self, method: str, path: str, **kwargs):
                mid_runner.cancel()
                await asyncio.gather(mid_runner, return_exceptions=True)
                raise RuntimeError("transport runner exited mid-flight")

        try:
            open_seq_b2 = iter(
                [
                    (DyingMidRequestSession(), asyncio.Event(), mid_runner),
                    (FlakySession(None), asyncio.Event(), live_runner_b2),
                ]
            )
            open_mock_b2 = AsyncMock(side_effect=lambda *a, **kw: next(open_seq_b2))
            lines_b2 = iter([b'{"cmd":"capture"}\n', b'{"cmd":"stop"}\n'])
            emitted_b2: list[dict] = []
            with (
                patch("muse_web_control._fetch_web_session", new=AsyncMock(return_value=base_sess)),
                patch("muse_web_control._open_noise_session", new=open_mock_b2),
                patch("muse_web_control._stream_binary_media", new=AsyncMock(return_value=(200, png))),
            ):
                rc = await cmd_watch_browser(
                    _SHA_VALID,
                    stdin_readline=AsyncMock(side_effect=lambda: next(lines_b2, b"")),
                    emit=emitted_b2.append,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(open_mock_b2.await_count, 2)
            self.assertTrue(emitted_b2[1]["ok"])
        finally:
            for r in (mid_runner, live_runner_b2):
                if not r.done():
                    r.cancel()
                    await asyncio.gather(r, return_exceptions=True)

        # Case C: Reconnect fails -> emits fatal=True and exits 1
        open_calls_c = {"n": 0}

        async def open_fail_second(*_a, **_kw):
            open_calls_c["n"] += 1
            if open_calls_c["n"] == 1:
                return FlakySession(ConnectionError("dropped")), asyncio.Event(), None
            raise ConnectionError("still down")

        emitted_c: list[dict] = []
        close_mock_c = AsyncMock()
        with (
            patch("muse_web_control._fetch_web_session", new=AsyncMock(return_value=base_sess)),
            patch("muse_web_control._open_noise_session", new=AsyncMock(side_effect=open_fail_second)),
            patch("muse_web_control._close_noise_session", new=close_mock_c),
        ):
            rc = await cmd_watch_browser(
                _SHA_VALID,
                stdin_readline=AsyncMock(return_value=b'{"cmd":"capture"}\n'),
                emit=emitted_c.append,
            )
        self.assertEqual(rc, 1)
        self.assertEqual(
            emitted_c[-1],
            {"type": "frame", "ok": False, "code": "session_closed", "fatal": True},
        )
        self.assertGreaterEqual(close_mock_c.await_count, 1)

    async def test_group_scope_isolation_and_invalid_request_rejection(self) -> None:
        base_sess = {
            "ok": True,
            "vm_id": "vm-1",
            "vm_name": "vm-1",
            "vm_state": "RUNNING",
            "token": "tok",
        }
        tasks_payload = [
            {
                "browser_task_id": "private-default-task",
                "session_id": "default",
                "display_status": "Running",
                "current_site": {"domain": "bank.private.example"},
                "latest_screenshot": {
                    "url": "sandbox://workspace/.hatch-browser/priv.jpg",
                    "sha256": "a" * 64,
                },
            },
            {
                "browser_task_id": "other-side-task",
                "session_id": "other-side",
                "display_status": "Waiting",
                "current_site": {"domain": "secret.other.example"},
                "latest_screenshot": {
                    "url": "sandbox://workspace/.hatch-browser/other.jpg",
                    "sha256": "b" * 64,
                },
            },
        ]

        class ScopeSession:
            async def request(self, method: str, path: str, **kwargs):
                return {"status": 200, "response": {"result": {"tasks": tasks_payload}}}

        cmds = iter(
            [
                # Group caller with invalid path traversal task_id -> invalid_request (loop survives)
                json.dumps({"cmd": "capture", "task_id": "../secret"}).encode() + b"\n",
                # Flag-like ID -> invalid_request
                json.dumps({"cmd": "capture", "task_id": "--include-task-lease"}).encode() + b"\n",
                # Bad sha256 -> invalid_request
                json.dumps({"cmd": "capture", "if_none_match_sha256": "not-a-sha"}).encode() + b"\n",
                # Group caller requesting non-existent task -> zero domain leakage
                json.dumps(
                    {
                        "cmd": "capture",
                        "task_id": "bad-id",
                        "session_id": "group-side-1",
                        "allow_default_fallback": False,
                    }
                ).encode()
                + b"\n",
                # Group caller requesting default task -> session_task_not_found, zero leakage
                json.dumps(
                    {
                        "cmd": "capture",
                        "task_id": "private-default-task",
                        "session_id": "group-side-1",
                        "allow_default_fallback": False,
                    }
                ).encode()
                + b"\n",
                b'{"cmd":"stop"}\n',
            ]
        )
        emitted: list[dict] = []
        with (
            patch("muse_web_control._fetch_web_session", new=AsyncMock(return_value=base_sess)),
            patch("muse_web_control._open_noise_session", new=AsyncMock(return_value=(ScopeSession(), asyncio.Event(), None))),
            patch("muse_web_control._close_noise_session", new=AsyncMock()),
        ):
            rc = await cmd_watch_browser(
                _SHA_VALID,
                stdin_readline=AsyncMock(side_effect=lambda: next(cmds, b"")),
                emit=emitted.append,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(emitted[1]["code"], "invalid_request")
        self.assertEqual(emitted[2]["code"], "invalid_request")
        self.assertEqual(emitted[3]["code"], "invalid_request")

        self.assertEqual(emitted[4]["code"], "task_not_found")
        self.assertEqual(emitted[4]["available_tasks"], [])
        self.assertEqual(emitted[4]["available_task_details"], [])

        self.assertEqual(emitted[5]["code"], "session_task_not_found")
        self.assertEqual(emitted[5]["available_tasks"], [])
        self.assertEqual(emitted[5]["available_task_details"], [])

        dumped = json.dumps(emitted)
        self.assertNotIn("bank.private.example", dumped)
        self.assertNotIn("secret.other.example", dumped)

    async def test_dispatch_redirects_stdout_to_stderr_keeping_ndjson_clean(self) -> None:
        fake_stdout = io.StringIO()
        fake_stderr = io.StringIO()

        async def noisy_watch(expected_sha256, *, max_duration_sec, idle_timeout_sec, emit):
            print("STRAY LIBRARY PRINT THAT MUST NOT CORRUPT NDJSON")
            emit({"type": "ready", "ok": True, "vm_state": "RUNNING"})
            emit({"type": "stopped", "ok": True, "reason": "stop_requested"})
            return 0

        args = _build_parser().parse_args(
            ["watch-browser", _SHA_VALID, "--max-duration-sec", "60", "--idle-timeout-sec", "20"]
        )
        orig_stdout, orig_stderr = sys.stdout, sys.stderr
        try:
            sys.stdout = fake_stdout
            sys.stderr = fake_stderr
            with patch("muse_web_control.cmd_watch_browser", new=noisy_watch):
                rc = await _dispatch(args)
        finally:
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr

        self.assertEqual(rc, 0)
        self.assertIn("STRAY LIBRARY PRINT", fake_stderr.getvalue())
        lines = [line for line in fake_stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0]), {"type": "ready", "ok": True, "vm_state": "RUNNING"})
        self.assertEqual(lines[1] and json.loads(lines[1]), {"type": "stopped", "ok": True, "reason": "stop_requested"})

    async def test_malformed_and_oversized_commands_exit_after_three_consecutive_errors(self) -> None:
        base_sess = {
            "ok": True,
            "vm_id": "vm-1",
            "vm_name": "vm-1",
            "vm_state": "RUNNING",
            "token": "tok",
        }
        cmds = iter(
            [
                b"not-json\n",
                b'{"cmd":"ping"}\n',  # resets consecutive counter
                b'{"cmd":"unknown_op"}\n',
                b"A" * 70000 + b"\n",  # oversized (> 65536)
                b"[1, 2, 3]\n",  # non-object JSON -> 3rd consecutive error
                b'{"cmd":"ping"}\n',  # must never be reached
            ]
        )
        emitted: list[dict] = []
        close_mock = AsyncMock()
        with (
            patch("muse_web_control._fetch_web_session", new=AsyncMock(return_value=base_sess)),
            patch("muse_web_control._open_noise_session", new=AsyncMock(return_value=(object(), asyncio.Event(), None))),
            patch("muse_web_control._close_noise_session", new=close_mock),
        ):
            rc = await cmd_watch_browser(
                _SHA_VALID,
                stdin_readline=AsyncMock(side_effect=lambda: next(cmds, b"")),
                emit=emitted.append,
            )
        self.assertEqual(rc, 1)
        self.assertEqual(close_mock.await_count, 1)
        codes = [e.get("code") or e.get("type") for e in emitted]
        self.assertEqual(
            codes,
            ["ready", "invalid_command", "pong", "invalid_command", "invalid_command", "invalid_command"],
        )


class BrowserWatchSessionSubprocessTests(unittest.IsolatedAsyncioTestCase):
    def _wrap_subprocess_exec(self, captured_kwargs: list[dict]):
        real_exec = asyncio.create_subprocess_exec

        async def _wrapper(*cmd, **kwargs):
            captured_kwargs.append(dict(kwargs))
            # Preserve strict security assertions while allowing non-root test runner to spawn real child
            safe_kw = dict(kwargs)
            if os.geteuid() != 0:
                safe_kw.pop("user", None)
                safe_kw.pop("group", None)
                safe_kw.pop("extra_groups", None)
            return await real_exec(*cmd, **safe_kw)

        return _wrapper

    async def test_real_subprocess_large_frames_chunked_buffering_env_isolation_and_clean_close(self) -> None:
        # Build >64 KiB PNG (>100 KiB raw -> >135 KiB base64 JSON line)
        large_png = _make_png(1920, 1080, b"Z" * 100_000)
        large_sha = hashlib.sha256(large_png).hexdigest()
        large_b64 = base64.b64encode(large_png).decode("ascii")
        self.assertGreater(len(large_b64), 130_000)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker_script = root / "fake_worker.py"
            env_dump = root / "child_env.json"
            worker_script.write_text(
                textwrap.dedent(
                    f"""
                    import json, os, sys
                    with open({str(env_dump)!r}, "w", encoding="utf-8") as f:
                        json.dump(dict(os.environ), f)
                    large_b64 = {large_b64!r}
                    large_sha = {large_sha!r}
                    # Emit ready + verify newline framing
                    sys.stdout.write(json.dumps({{"type": "ready", "ok": True, "vm_state": "RUNNING"}}) + "\\n")
                    sys.stdout.flush()
                    for raw in sys.stdin:
                        req = json.loads(raw)
                        cmd = req.get("cmd")
                        if cmd == "stop":
                            sys.stdout.write(json.dumps({{"type": "stopped", "ok": True, "reason": "stop_requested"}}) + "\\n")
                            sys.stdout.flush()
                            break
                        if cmd == "capture":
                            if req.get("if_none_match_sha256") == large_sha:
                                resp = {{
                                    "type": "frame",
                                    "ok": True,
                                    "unchanged": True,
                                    "task_id": "browser-task:big",
                                    "task_session_id": "default",
                                    "source_kind": "browser_latest_screenshot",
                                    "artifact_id": "big-1",
                                    "sha256": large_sha,
                                }}
                            else:
                                resp = {{
                                    "type": "frame",
                                    "ok": True,
                                    "unchanged": False,
                                    "task_id": "browser-task:big",
                                    "task_session_id": "default",
                                    "source_kind": "browser_latest_screenshot",
                                    "artifact_id": "big-1",
                                    "sha256": large_sha,
                                    "image_b64": large_b64,
                                }}
                            line = (json.dumps(resp) + "\\n").encode("utf-8")
                            # Deliberately write in awkward chunks across 64 KiB boundary
                            for i in range(0, len(line), 25000):
                                sys.stdout.buffer.write(line[i : i + 25000])
                                sys.stdout.buffer.flush()
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )

            store = ArtifactStore(root / "artifacts")
            captured_kw: list[dict] = []
            sentinel_secret = "TG_BOT_SECRET_SHOULD_NEVER_REACH_CHILD_12345"

            with (
                patch.dict(os.environ, {"TG_BOT_TOKEN": sentinel_secret, "WECHAT_SECRET": sentinel_secret}),
                patch("muse_web_bridge._WEB_CONTROL_SCRIPT", worker_script),
                patch(
                    "muse_web_bridge._validate_worker_identity",
                    return_value=(os.getuid(), os.getgid(), str(root)),
                ),
                patch(
                    "muse_web_bridge.asyncio.create_subprocess_exec",
                    side_effect=self._wrap_subprocess_exec(captured_kw),
                ),
            ):
                sess, init_meta = await open_browser_watch_session(
                    "duoji",
                    "muse-wake-demo",
                    _SHA_VALID,
                    max_duration_sec=60,
                    idle_timeout_sec=30,
                    worker_python=sys.executable,
                )
                self.assertIsNotNone(sess)
                assert sess is not None
                self.assertEqual(init_meta["type"], "ready")
                pid = sess._proc.pid

                # Verify child security isolation kwargs
                self.assertEqual(len(captured_kw), 1)
                self.assertEqual(captured_kw[0]["extra_groups"], [])
                self.assertEqual(captured_kw[0]["umask"], 0o077)
                self.assertTrue(captured_kw[0]["start_new_session"])
                self.assertNotIn("TG_BOT_TOKEN", captured_kw[0]["env"])
                self.assertNotIn("WECHAT_SECRET", captured_kw[0]["env"])

                # Frame 1: >64 KiB PNG ingested & verified
                art1, meta1 = await sess.capture(
                    artifact_store=store,
                    channel="telegram",
                    turn_id="watch-1",
                    session_id="default",
                )
                self.assertIsNotNone(art1)
                assert art1 is not None
                self.assertEqual(art1.sha256, large_sha)
                self.assertEqual(meta1["task_id"], "browser-task:big")
                self.assertNotIn("image_b64", meta1)

                # Frame 2: unchanged skip
                art2, meta2 = await sess.capture(
                    artifact_store=store,
                    channel="telegram",
                    turn_id="watch-2",
                    session_id="default",
                    task_id="browser-task:big",
                    if_none_match_sha256=large_sha,
                )
                self.assertIsNone(art2)
                self.assertTrue(meta2["ok"])
                self.assertTrue(meta2["unchanged"])

                # Invalid task_id rejected client-side without killing session
                art_bad, meta_bad = await sess.capture(
                    artifact_store=store,
                    channel="telegram",
                    turn_id="watch-bad",
                    task_id="../escape",
                )
                self.assertIsNone(art_bad)
                self.assertEqual(meta_bad["code"], "invalid_task_id")
                self.assertFalse(sess.closed)

                # Clean close
                await sess.close()
                await sess.close()  # idempotent
                self.assertTrue(sess.closed)
                self.assertIsNotNone(sess._proc.returncode)

            # Verify child env never saw gateway secrets and child process is fully reaped
            child_env = json.loads(env_dump.read_text(encoding="utf-8"))
            self.assertNotIn("TG_BOT_TOKEN", child_env)
            self.assertNotIn("WECHAT_SECRET", child_env)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    async def test_stdout_overflow_and_cancellation_safe_close_reap_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Oversized stdout line triggers stdout_overflow and closes child
            overflow_script = root / "overflow_worker.py"
            overflow_script.write_text(
                textwrap.dedent(
                    """
                    import json, sys
                    sys.stdout.write(json.dumps({"type": "ready", "ok": True}) + "\\n")
                    sys.stdout.flush()
                    sys.stdin.readline()
                    sys.stdout.write("X" * 4096 + "\\n")
                    sys.stdout.flush()
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            store = ArtifactStore(root / "artifacts")
            captured_kw: list[dict] = []
            with (
                patch("muse_web_bridge.MAX_WORKER_STDOUT_BYTES", 1024),
                patch("muse_web_bridge._WEB_CONTROL_SCRIPT", overflow_script),
                patch(
                    "muse_web_bridge._validate_worker_identity",
                    return_value=(os.getuid(), os.getgid(), str(root)),
                ),
                patch(
                    "muse_web_bridge.asyncio.create_subprocess_exec",
                    side_effect=self._wrap_subprocess_exec(captured_kw),
                ),
            ):
                sess, _ = await open_browser_watch_session(
                    "duoji",
                    "muse-wake-demo",
                    _SHA_VALID,
                    worker_python=sys.executable,
                )
                assert sess is not None
                art, meta = await sess.capture(
                    artifact_store=store, channel="telegram", turn_id="t-ovf"
                )
                self.assertIsNone(art)
                self.assertEqual(meta["code"], "stdout_overflow")
                self.assertTrue(sess.closed)
                self.assertIsNotNone(sess._proc.returncode)

            # 2. Stubborn child ignoring stdin EOF/stop and cancelled mid-close still gets killed & reaped
            stubborn_script = root / "stubborn_worker.py"
            stubborn_script.write_text(
                textwrap.dedent(
                    """
                    import json, signal, sys, time
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                    sys.stdout.write(json.dumps({"type": "ready", "ok": True}) + "\\n")
                    sys.stdout.flush()
                    time.sleep(60)
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            with (
                patch("muse_web_bridge._WEB_CONTROL_SCRIPT", stubborn_script),
                patch(
                    "muse_web_bridge._validate_worker_identity",
                    return_value=(os.getuid(), os.getgid(), str(root)),
                ),
                patch(
                    "muse_web_bridge.asyncio.create_subprocess_exec",
                    side_effect=self._wrap_subprocess_exec(captured_kw),
                ),
            ):
                sess2, _ = await open_browser_watch_session(
                    "duoji",
                    "muse-wake-demo",
                    _SHA_VALID,
                    worker_python=sys.executable,
                )
                assert sess2 is not None
                pid2 = sess2._proc.pid
                close_task = asyncio.create_task(sess2.close())
                await asyncio.sleep(0.1)
                close_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await close_task
                # Process MUST be dead and reaped even though close() was cancelled!
                self.assertIsNotNone(sess2._proc.returncode)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid2, 0)

    async def test_real_muse_web_control_watch_browser_nonblocking_stdin_end_to_end(self) -> None:
        png = _make_png(24, 18, b"e2e-stream")
        sha = hashlib.sha256(png).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner_script = root / "e2e_watch_worker.py"
            runner_script.write_text(
                textwrap.dedent(
                    f"""
                    import asyncio, sys
                    sys.path.insert(0, {str(_GW_DIR)!r})
                    import muse_web_control as mwc

                    png_bytes = {png!r}
                    sha = {sha!r}

                    class _FakeSess:
                        async def request(self, method, path, **kw):
                            print("STRAY_NOISE_FROM_LINK_SESSION")
                            return {{
                                "status": 200,
                                "response": {{
                                    "tasks": [
                                        {{
                                            "browser_task_id": "browser-task:e2e",
                                            "session_id": "default",
                                            "latest_screenshot": {{
                                                "url": "sandbox://workspace/.hatch-browser/e2e.png",
                                                "sha256": sha,
                                            }},
                                        }}
                                    ]
                                }},
                            }}

                    async def _fake_fetch(expected_sha256, *, need_token=True):
                        print("STRAY_NOISE_FROM_PLAYWRIGHT")
                        return {{"ok": True, "vm_id": "vm1", "vm_name": "vm1", "vm_state": "RUNNING", "token": "memtok"}}

                    async def _fake_open(vm_id, vm_name, token):
                        return _FakeSess(), asyncio.Event(), None

                    async def _fake_close(stop, runner):
                        return None

                    async def _fake_stream(session, path, **kw):
                        return 200, png_bytes

                    mwc._fetch_web_session = _fake_fetch
                    mwc._open_noise_session = _fake_open
                    mwc._close_noise_session = _fake_close
                    mwc._stream_binary_media = _fake_stream
                    raise SystemExit(mwc.main(sys.argv[1:]))
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            store = ArtifactStore(root / "artifacts")
            captured_kw: list[dict] = []
            with (
                patch("muse_web_bridge._WEB_CONTROL_SCRIPT", runner_script),
                patch(
                    "muse_web_bridge._validate_worker_identity",
                    return_value=(os.getuid(), os.getgid(), str(root)),
                ),
                patch(
                    "muse_web_bridge.asyncio.create_subprocess_exec",
                    side_effect=self._wrap_subprocess_exec(captured_kw),
                ),
            ):
                sess, init_meta = await open_browser_watch_session(
                    "duoji",
                    "muse-wake-demo",
                    _SHA_VALID,
                    max_duration_sec=30,
                    idle_timeout_sec=15,
                    worker_python=sys.executable,
                )
                self.assertIsNotNone(sess)
                assert sess is not None
                self.assertEqual(init_meta, {"type": "ready", "ok": True, "vm_state": "RUNNING"})
                art, meta = await sess.capture(
                    artifact_store=store,
                    channel="telegram",
                    turn_id="e2e-1",
                    session_id="default",
                )
                self.assertIsNotNone(art)
                assert art is not None
                self.assertEqual(art.sha256, sha)
                self.assertEqual(meta["task_id"], "browser-task:e2e")
                await sess.close()
                self.assertEqual(sess._proc.returncode, 0)

    async def test_coalesced_handshake_and_frame_preserved_in_stdout_buf(self) -> None:
        png = _make_png(16, 12, b"coalesced")
        sha = hashlib.sha256(png).hexdigest()
        b64 = base64.b64encode(png).decode("ascii")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "coalesced_worker.py"
            script.write_text(
                textwrap.dedent(
                    f"""
                    import json, sys
                    ready = json.dumps({{"type": "ready", "ok": True, "vm_state": "RUNNING"}})
                    frame = json.dumps({{
                        "type": "frame",
                        "ok": True,
                        "unchanged": False,
                        "task_id": "browser-task:coal",
                        "task_session_id": "default",
                        "artifact_id": "c1",
                        "sha256": {sha!r},
                        "image_b64": {b64!r},
                    }})
                    # Emit BOTH ready and frame together in a single write() before reading stdin!
                    sys.stdout.buffer.write((ready + "\\n" + frame + "\\n").encode("utf-8"))
                    sys.stdout.buffer.flush()
                    for raw in sys.stdin:
                        req = json.loads(raw)
                        if req.get("cmd") == "stop":
                            break
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            store = ArtifactStore(root / "artifacts")
            captured_kw: list[dict] = []
            with (
                patch("muse_web_bridge._WEB_CONTROL_SCRIPT", script),
                patch(
                    "muse_web_bridge._validate_worker_identity",
                    return_value=(os.getuid(), os.getgid(), str(root)),
                ),
                patch(
                    "muse_web_bridge.asyncio.create_subprocess_exec",
                    side_effect=self._wrap_subprocess_exec(captured_kw),
                ),
            ):
                sess, init_meta = await open_browser_watch_session(
                    "duoji",
                    "muse-wake-demo",
                    _SHA_VALID,
                    worker_python=sys.executable,
                )
                assert sess is not None
                self.assertEqual(init_meta["type"], "ready")
                # The coalesced frame line must still be intact in sess._stdout_buf!
                art, meta = await sess.capture(
                    artifact_store=store,
                    channel="telegram",
                    turn_id="coal-1",
                    session_id="default",
                )
                self.assertIsNotNone(art)
                assert art is not None
                self.assertEqual(art.sha256, sha)
                self.assertEqual(meta["task_id"], "browser-task:coal")
                await sess.close()

    async def test_wait_for_cancellation_mid_capture_closes_session_and_reaps_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slow_script = root / "slow_capture_worker.py"
            slow_script.write_text(
                textwrap.dedent(
                    """
                    import json, sys, time
                    sys.stdout.write(json.dumps({"type": "ready", "ok": True, "vm_state": "RUNNING"}) + "\\n")
                    sys.stdout.flush()
                    for raw in sys.stdin:
                        req = json.loads(raw)
                        if req.get("cmd") == "capture":
                            time.sleep(30)
                        elif req.get("cmd") == "stop":
                            break
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            store = ArtifactStore(root / "artifacts")
            captured_kw: list[dict] = []
            with (
                patch("muse_web_bridge._WEB_CONTROL_SCRIPT", slow_script),
                patch(
                    "muse_web_bridge._validate_worker_identity",
                    return_value=(os.getuid(), os.getgid(), str(root)),
                ),
                patch(
                    "muse_web_bridge.asyncio.create_subprocess_exec",
                    side_effect=self._wrap_subprocess_exec(captured_kw),
                ),
            ):
                sess, _ = await open_browser_watch_session(
                    "duoji",
                    "muse-wake-demo",
                    _SHA_VALID,
                    worker_python=sys.executable,
                )
                assert sess is not None
                pid = sess._proc.pid
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        sess.capture(
                            artifact_store=store,
                            channel="telegram",
                            turn_id="cancel-mid-1",
                            session_id="default",
                            timeout_sec=20.0,
                        ),
                        timeout=0.15,
                    )
                self.assertTrue(sess.closed)
                self.assertIsNotNone(sess._proc.returncode)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

                # Subsequent capture on the closed session fails fast without hanging
                art2, meta2 = await sess.capture(
                    artifact_store=store,
                    channel="telegram",
                    turn_id="cancel-mid-2",
                )
                self.assertIsNone(art2)
                self.assertEqual(meta2["code"], "session_closed")
                self.assertTrue(meta2.get("fatal"))

    async def test_mid_session_malformed_json_closes_session_as_fatal(self) -> None:
        for bad_line, expected_code in (
            ("NOT_VALID_JSON", "malformed_json"),
            ("[1, 2, 3]", "invalid_json_type"),
        ):
            with self.subTest(expected_code=expected_code):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    bad_script = root / "bad_json_worker.py"
                    bad_script.write_text(
                        textwrap.dedent(
                            f"""
                            import json, sys
                            sys.stdout.write(json.dumps({{"type": "ready", "ok": True, "vm_state": "RUNNING"}}) + "\\n")
                            sys.stdout.flush()
                            for raw in sys.stdin:
                                req = json.loads(raw)
                                if req.get("cmd") == "capture":
                                    sys.stdout.write({bad_line!r} + "\\n")
                                    sys.stdout.flush()
                                elif req.get("cmd") == "stop":
                                    break
                            """
                        ).strip()
                        + "\n",
                        encoding="utf-8",
                    )
                    store = ArtifactStore(root / "artifacts")
                    captured_kw: list[dict] = []
                    with (
                        patch("muse_web_bridge._WEB_CONTROL_SCRIPT", bad_script),
                        patch(
                            "muse_web_bridge._validate_worker_identity",
                            return_value=(os.getuid(), os.getgid(), str(root)),
                        ),
                        patch(
                            "muse_web_bridge.asyncio.create_subprocess_exec",
                            side_effect=self._wrap_subprocess_exec(captured_kw),
                        ),
                    ):
                        sess, _ = await open_browser_watch_session(
                            "duoji",
                            "muse-wake-demo",
                            _SHA_VALID,
                            worker_python=sys.executable,
                        )
                        assert sess is not None
                        pid = sess._proc.pid
                        art, meta = await sess.capture(
                            artifact_store=store,
                            channel="telegram",
                            turn_id="bad-json-1",
                        )
                        self.assertIsNone(art)
                        self.assertEqual(meta["code"], expected_code)
                        self.assertTrue(meta.get("fatal"))
                        self.assertTrue(sess.closed)
                        self.assertIsNotNone(sess._proc.returncode)
                        with self.assertRaises(ProcessLookupError):
                            os.kill(pid, 0)

    async def test_watch_browser_sigterm_after_parent_closes_stdout_exits_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner_script = root / "sigterm_closed_stdout_worker.py"
            runner_script.write_text(
                textwrap.dedent(
                    f"""
                    import asyncio, sys
                    sys.path.insert(0, {str(_GW_DIR)!r})
                    import muse_web_control as mwc

                    async def _fake_fetch(expected_sha256, *, need_token=True):
                        return {{"ok": True, "vm_id": "vm1", "vm_name": "vm1", "vm_state": "RUNNING", "token": "memtok"}}

                    async def _fake_open(vm_id, vm_name, token):
                        return object(), asyncio.Event(), None

                    async def _fake_close(stop, runner):
                        return None

                    mwc._fetch_web_session = _fake_fetch
                    mwc._open_noise_session = _fake_open
                    mwc._close_noise_session = _fake_close
                    raise SystemExit(mwc.main(sys.argv[1:]))
                    """
                ).strip()
                + "\n",
                encoding="utf-8",
            )
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-s",
                str(runner_script),
                "watch-browser",
                _SHA_VALID,
                "--max-duration-sec",
                "30",
                "--idle-timeout-sec",
                "15",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                assert proc.stdout is not None and proc.stderr is not None
                ready_line = await asyncio.wait_for(proc.stdout.readline(), timeout=5.0)
                self.assertEqual(
                    json.loads(ready_line.decode("utf-8")),
                    {"type": "ready", "ok": True, "vm_state": "RUNNING"},
                )
                # Close parent's read end of stdout BEFORE sending SIGTERM
                stdout_transport = proc._transport.get_pipe_transport(1)
                if stdout_transport is not None:
                    stdout_transport.close()
                await asyncio.sleep(0.05)
                proc.send_signal(signal.SIGTERM)
                rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
                stderr_text = (await asyncio.wait_for(proc.stderr.read(), timeout=2.0)).decode("utf-8", "replace")
                self.assertEqual(rc, 130)
                self.assertNotIn("Traceback", stderr_text)
                self.assertNotIn("BrokenPipeError", stderr_text)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()


class GatewayWatchStreamingIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def _make_gateway(self, root: Path, *, allowed_chats: set[int] | None = None):
        acct = AccountConfig(
            name="duoji",
            bot_token="123:test",
            socket_path=str(root / "duoji.sock"),
            systemd_unit="musegadget@demo.service",
            web_wake_profile="muse-wake-demo",
            web_wake_vm_sha256=_SHA_VALID,
            enable_browser_screenshots=True,
            enable_live_browser_preview=True,
            use_side_chat=True,
        )
        cfg = GatewayConfig(
            allowed_user_ids={100},
            allowed_chat_ids=allowed_chats if allowed_chats is not None else {100, -100555},
            accounts=[acct],
            state_file=str(root / "state.json"),
            turn_db=str(root / "turns.sqlite3"),
            inbox_dir=str(root / "inbox"),
            live_preview_interval_sec=3.0,
            live_preview_max_duration_sec=60,
        )
        gw = Gateway(cfg)
        tg = _FakeWatchTelegram()
        rt = AccountRuntime(
            cfg=acct,
            tg=tg,
            sock=MuseSocketClient(acct.socket_path),
            lease_store=gw.lease_store,
            turn_store=gw.store,
        )
        gw.runtimes = [rt]
        return gw, rt, tg

    async def test_startup_protocol_mismatch_falls_back_but_non_protocol_errors_do_not(self) -> None:
        png = _make_png(16, 12, b"fallback")
        sha = hashlib.sha256(png).hexdigest()

        # 1. Non-protocol errors MUST NOT trigger one-shot _capture_browser_screenshot fallback
        for err_code in ("vm_sleeping", "timeout", "session_error", "needs_login", "profile_busy"):
            with self.subTest(non_fallback_code=err_code):
                with tempfile.TemporaryDirectory() as tmp:
                    gw, rt, tg = self._make_gateway(Path(tmp))
                    try:
                        one_shot_mock = AsyncMock()
                        gw._capture_browser_screenshot = one_shot_mock
                        gw._open_browser_watch_session = AsyncMock(
                            return_value=(None, {"ok": False, "code": err_code})
                        )
                        await gw._run_live_watch(
                            rt,
                            chat_id=100,
                            thread_id=None,
                            reply_to=1,
                            duration_sec=15,
                            task_arg=None,
                            watch_key=("duoji", 100, None),
                            token="tok12345678",
                            stop_evt=asyncio.Event(),
                            refresh_evt=asyncio.Event(),
                        )
                        one_shot_mock.assert_not_awaited()
                        self.assertEqual(len(tg.sent_messages), 1)
                        if err_code == "vm_sleeping":
                            self.assertIn("休眠", tg.sent_messages[0]["text"])
                        else:
                            self.assertIn(err_code, tg.sent_messages[0]["text"])
                        self.assertEqual(gw.lease_store.list_active(account="duoji"), [])
                    finally:
                        gw.store.close()
                        gw.lease_store.close()

        # 2. Protocol-mismatch errors DO fall back cleanly to one-shot _capture_browser_screenshot
        for proto_code in ("unknown_cmd", "malformed_json", "invalid_json_type", "empty_exit_2"):
            with self.subTest(fallback_code=proto_code):
                with tempfile.TemporaryDirectory() as tmp:
                    gw, rt, tg = self._make_gateway(Path(tmp))
                    try:
                        stop_evt = asyncio.Event()

                        async def fake_oneshot(account, user, sha_arg, *, artifact_store, channel, turn_id, **_kw):
                            rec = artifact_store.ingest_image_bytes(
                                png,
                                account=account,
                                channel=channel,
                                turn_id=turn_id,
                                session_id="default",
                                native_artifact_id="fb1",
                            )
                            stop_evt.set()
                            return rec, {"ok": True, "unchanged": False, "task_id": "t-fb", "sha256": sha}

                        gw._capture_browser_screenshot = fake_oneshot
                        gw._open_browser_watch_session = AsyncMock(
                            return_value=(None, {"ok": False, "code": proto_code})
                        )
                        await gw._run_live_watch(
                            rt,
                            chat_id=100,
                            thread_id=None,
                            reply_to=1,
                            duration_sec=15,
                            task_arg=None,
                            watch_key=("duoji", 100, None),
                            token="tok12345678",
                            stop_evt=stop_evt,
                            refresh_evt=asyncio.Event(),
                        )
                        self.assertEqual(len(tg.sent_photos), 1)
                        self.assertEqual(gw.lease_store.list_active(account="duoji"), [])
                    finally:
                        gw.store.close()
                        gw.lease_store.close()

    async def test_mid_watch_transport_drop_reopens_once_preserving_task_lock_and_lease(self) -> None:
        png1 = _make_png(16, 12, b"drop-f1")
        png2 = _make_png(16, 12, b"drop-f2")
        sha1 = hashlib.sha256(png1).hexdigest()
        sha2 = hashlib.sha256(png2).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, tg = self._make_gateway(Path(tmp))
            try:
                open_count = {"n": 0}
                sess1_closed = {"v": False}
                sess2_closed = {"v": False}
                lease_during_close = []
                sess2_args = []

                class FirstSession:
                    def __init__(self):
                        self._calls = 0

                    @property
                    def closed(self) -> bool:
                        return sess1_closed["v"]

                    async def capture(self, *, artifact_store, channel, turn_id, **_kw):
                        self._calls += 1
                        if self._calls == 1:
                            rec = artifact_store.ingest_image_bytes(
                                png1,
                                account="duoji",
                                channel=channel,
                                turn_id=turn_id,
                                session_id="default",
                                native_artifact_id="d1",
                            )
                            return rec, {
                                "ok": True,
                                "unchanged": False,
                                "task_id": "browser-task:locked-42",
                                "sha256": sha1,
                            }
                        sess1_closed["v"] = True
                        return None, {"ok": False, "code": "session_closed", "fatal": True}

                    async def close(self) -> None:
                        sess1_closed["v"] = True
                        active = gw.lease_store.list_active(account="duoji")
                        lease_during_close.append(any(l.lease_kind == LEASE_BROWSER_SESSION for l in active))

                class SecondSession:
                    @property
                    def closed(self) -> bool:
                        return sess2_closed["v"]

                    async def capture(self, *, artifact_store, channel, turn_id, task_id=None, if_none_match_sha256=None, **_kw):
                        sess2_args.append((task_id, if_none_match_sha256))
                        rec = artifact_store.ingest_image_bytes(
                            png2,
                            account="duoji",
                            channel=channel,
                            turn_id=turn_id,
                            session_id="default",
                            native_artifact_id="d2",
                        )
                        return rec, {
                            "ok": True,
                            "unchanged": False,
                            "task_id": "browser-task:locked-42",
                            "sha256": sha2,
                        }

                    async def close(self) -> None:
                        sess2_closed["v"] = True
                        active = gw.lease_store.list_active(account="duoji")
                        lease_during_close.append(any(l.lease_kind == LEASE_BROWSER_SESSION for l in active))

                async def fake_open(*_a, **_kw):
                    open_count["n"] += 1
                    if open_count["n"] == 1:
                        return FirstSession(), {"type": "ready", "ok": True, "vm_state": "RUNNING"}
                    return SecondSession(), {"type": "ready", "ok": True, "vm_state": "RUNNING"}

                gw._open_browser_watch_session = fake_open
                await gw._handle_command(rt, "/watch 30", 100, None, 1)
                for _ in range(50):
                    if tg.sent_photos:
                        break
                    await asyncio.sleep(0.02)
                kb = tg.sent_photos[0]["reply_markup"]["inline_keyboard"][0]
                now_cb, stop_cb = kb[0]["callback_data"], kb[1]["callback_data"]

                # Trigger frame 2 -> FirstSession drops -> Gateway reopens SecondSession -> edits media!
                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-drop",
                        "data": now_cb,
                        "from": {"id": 100},
                        "message": {"chat": {"id": 100}, "message_id": 500},
                    },
                    upd_id=1,
                )
                for _ in range(50):
                    if len(tg.edited_media) >= 1:
                        break
                    await asyncio.sleep(0.02)

                self.assertEqual(open_count["n"], 2)
                self.assertEqual(len(tg.edited_media), 1)
                self.assertEqual(sess2_args, [("browser-task:locked-42", sha1)])

                # Stop watch
                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-stop",
                        "data": stop_cb,
                        "from": {"id": 100},
                        "message": {"chat": {"id": 100}, "message_id": 500},
                    },
                    upd_id=2,
                )
                for _ in range(50):
                    if not gw._active_watches:
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(sess1_closed["v"])
                self.assertTrue(sess2_closed["v"])
                self.assertTrue(all(lease_during_close))
                self.assertEqual(gw.lease_store.list_active(account="duoji"), [])
            finally:
                gw.store.close()
                gw.lease_store.close()

    async def test_group_watch_enforces_strict_scope_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, tg = self._make_gateway(Path(tmp))
            try:
                seen_allow_default = []

                class ScopeCheckSession:
                    closed = False

                    async def capture(self, *, allow_default_fallback=False, **_kw):
                        seen_allow_default.append(allow_default_fallback)
                        return None, {
                            "ok": False,
                            "code": "session_task_not_found",
                            "available_tasks": [],
                            "available_task_details": [],
                        }

                    async def close(self) -> None:
                        self.closed = True

                gw._open_browser_watch_session = AsyncMock(
                    return_value=(ScopeCheckSession(), {"type": "ready", "ok": True, "vm_state": "RUNNING"})
                )
                # Group chat (-100555) MUST pass allow_default_fallback=False
                await gw._run_live_watch(
                    rt,
                    chat_id=-100555,
                    thread_id=None,
                    reply_to=1,
                    duration_sec=15,
                    task_arg=None,
                    watch_key=("duoji", -100555, None),
                    token="tokgroup1234",
                    stop_evt=asyncio.Event(),
                    refresh_evt=asyncio.Event(),
                )
                self.assertEqual(seen_allow_default, [False])
                self.assertIn("拒绝跨会话回退", tg.sent_messages[-1]["text"])
            finally:
                gw.store.close()
                gw.lease_store.close()

    async def test_watch_deadline_starts_after_frame_one_cold_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, tg = self._make_gateway(Path(tmp))
            try:
                captured_calls = 0
                open_max_durations: list[int] = []
                stop_evt = asyncio.Event()

                class SlowStartupSession:
                    closed = False

                    async def capture(self, *, artifact_store, channel, turn_id, **_kw):
                        nonlocal captured_calls
                        captured_calls += 1
                        png = _make_png(16, 12, f"cold-{captured_calls}".encode())
                        art = artifact_store.ingest_image_bytes(
                            png,
                            account=rt.cfg.name,
                            channel=channel,
                            turn_id=turn_id,
                            session_id="default",
                            native_artifact_id=f"cold-{captured_calls}",
                        )
                        if captured_calls >= 2:
                            stop_evt.set()
                        return art, {
                            "ok": True,
                            "unchanged": False,
                            "task_id": "t-cold",
                            "domain": "example.com",
                            "sha256": art.sha256,
                        }

                    async def close(self) -> None:
                        self.closed = True

                async def fake_open(*_args, **kwargs):
                    open_max_durations.append(int(kwargs.get("max_duration_sec", 0)))
                    # Simulate Chromium cold start (0.25s) exceeding duration_sec (0.15s)
                    await asyncio.sleep(0.25)
                    return SlowStartupSession(), {"type": "ready", "ok": True, "vm_state": "RUNNING"}

                gw._open_browser_watch_session = fake_open
                refresh_evt = asyncio.Event()

                async def trigger_refresh():
                    await asyncio.sleep(0.30)
                    refresh_evt.set()

                refresher = asyncio.create_task(trigger_refresh())
                try:
                    # Cold start (0.25s) > duration_sec (0.15s): without post-Frame-1 deadline
                    # reset, remaining <= 0 immediately after Frame 1 and Frame 2 never runs.
                    await gw._run_live_watch(
                        rt,
                        chat_id=1001,
                        thread_id=None,
                        reply_to=1,
                        duration_sec=0.15,  # type: ignore[arg-type]
                        task_arg=None,
                        watch_key=("duoji", 1001, None),
                        token="tokcold12345",
                        stop_evt=stop_evt,
                        refresh_evt=refresh_evt,
                    )
                finally:
                    refresher.cancel()
                    try:
                        await refresher
                    except asyncio.CancelledError:
                        pass

                self.assertGreaterEqual(captured_calls, 2)
                self.assertEqual(open_max_durations, [45])
                self.assertGreaterEqual(len(tg.sent_photos), 1)
                self.assertGreaterEqual(len(tg.edited_media), 1)
            finally:
                gw.store.close()
                gw.lease_store.close()


if __name__ == "__main__":
    unittest.main()
