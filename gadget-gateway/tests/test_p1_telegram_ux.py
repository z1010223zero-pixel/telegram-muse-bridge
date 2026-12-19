"""Offline tests for P0 dynamic /help + P1 Telegram UX upgrades.

Covers:
1. Dynamic /start & /help alignment with setMyCommands (no hardcoded v3.2.0).
2. Config parsing & defaults for streaming replies and opt-in STT.
3. TelegramClient.send_message_draft + HTTP 404/400 fallback to editMessageText
   + HTTP 429 Retry-After backoff + secret redaction.
4. TurnDriver + TelegramNotifier live streaming, error resilience, and SQLite
   delivered_messages ledger idempotency.
5. /cancel & /stop commands + inline "⏹ 取消跟踪" button, allowlist & scope
   enforcement, TaskStore cancelled state, and honest cloud-execution notice.
6. Optional STT wiring for Telegram voice/audio messages + graceful fallback.
7. Cross-channel WeChat alert relay via ChannelAlertStore + admin targeting
   + secret redaction + retry-on-failure semantics.
8. Pure stdlib import check for gateway and turn driver modules.
"""

from __future__ import annotations

import ast
import asyncio
import email.message
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

import muse_delivery as ledger
import muse_turn_driver as driver_mod
import tg_muse_ondemand_gateway as gw


class _FakeResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc) -> bool:
        return False


def _http_error(
    code: int,
    body: dict | str,
    *,
    headers: dict[str, str] | None = None,
    url: str = "https://api.telegram.org/bot123456:FAKE_TOKEN_SECRET_VALUE/sendMessageDraft",
) -> urllib.error.HTTPError:
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body.encode("utf-8")
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs, io.BytesIO(raw))


class _FakeTelegram:
    """In-memory TelegramClient stub recording API calls cleanly."""

    def __init__(self) -> None:
        self.sent_messages: list[dict] = []
        self.edited_messages: list[dict] = []
        self.draft_calls: list[dict] = []
        self.callbacks: list[dict] = []
        self.cleared_keyboards: list[tuple[int, int]] = []
        self.actions: list[tuple[int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self._next_msg_id = 100
        self._draft_unsupported_bot = False
        self._draft_unsupported_chats: set[int] = set()
        self.draft_mode: str = "draft"  # "draft" | "fallback_404" | "error"
        self.fail_send_message = False
        self.file_bytes: bytes = b"OggS-fake-voice-payload"

    async def send_chat_action(self, chat_id: int, action: str = "typing", thread_id: int | None = None) -> None:
        self.actions.append((chat_id, action))

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        thread_id: int | None = None,
        parse_mode: str | None = None,
        reply_markup: dict | None = None,
    ) -> dict:
        if self.fail_send_message:
            raise RuntimeError("simulated sendMessage failure")
        self._next_msg_id += 1
        rec = {
            "message_id": self._next_msg_id,
            "chat_id": chat_id,
            "text": text,
            "reply_to_message_id": reply_to_message_id,
            "thread_id": thread_id,
            "parse_mode": parse_mode,
            "reply_markup": reply_markup,
        }
        self.sent_messages.append(rec)
        return {"message_id": self._next_msg_id}

    async def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
    ) -> bool:
        self.edited_messages.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "reply_markup": reply_markup,
            }
        )
        return True

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.deleted.append((chat_id, message_id))

    async def clear_inline_keyboard(self, chat_id: int, message_id: int) -> None:
        self.cleared_keyboards.append((chat_id, message_id))

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, show_alert: bool = False
    ) -> None:
        self.callbacks.append(
            {"callback_query_id": callback_query_id, "text": text, "show_alert": show_alert}
        )

    async def download_file_by_id(self, file_id: str, max_bytes: int = 20 * 1024 * 1024) -> tuple[str, bytes]:
        return "voice.ogg", self.file_bytes

    async def send_message_draft(
        self,
        chat_id: int,
        text: str,
        *,
        draft_id: int = 1,
        thread_id: int | None = None,
        parse_mode: str | None = None,
        fallback_message_id: int | None = None,
        fallback_reply_markup: dict | None = None,
    ) -> str:
        self.draft_calls.append(
            {
                "chat_id": chat_id,
                "text": text,
                "draft_id": draft_id,
                "thread_id": thread_id,
                "fallback_message_id": fallback_message_id,
                "fallback_reply_markup": fallback_reply_markup,
            }
        )
        if self.draft_mode == "error":
            raise RuntimeError("simulated draft crash")
        if self.draft_mode == "fallback_404":
            self._draft_unsupported_bot = True
            if fallback_message_id is None:
                return "fallback_needed"
            await self.edit_message(
                chat_id,
                fallback_message_id,
                text,
                reply_markup=fallback_reply_markup,
            )
            return "edit"
        return "draft"


class _FakeSub:
    def __init__(self) -> None:
        self.views: dict[str, ledger.TurnView] = {}
        self.last_seq = 0
        self.last_row_seq = 0
        self.held: dict[str, list[dict]] = {}
        self.held_overflow: set[str] = set()
        self.connected = True

    def attach(self, turn_id: str, view: ledger.TurnView) -> None:
        self.views[turn_id] = view
        view.only_turn_on_session = True

    def detach(self, turn_id: str) -> None:
        self.views.pop(turn_id, None)
        self.held.pop(turn_id, None)

    def hold(self, turn_id: str) -> None:
        self.held.setdefault(turn_id, [])

    def release(self, turn_id: str) -> None:
        self.held.pop(turn_id, None)

    async def wait_ready(self, timeout: float = 1.0) -> bool:
        return self.connected

    def push(self, event: dict) -> None:
        self.last_seq += 1
        event = dict(event)
        event.setdefault("seq", self.last_seq)
        for view in list(self.views.values()):
            view.feed(event)


class _FakeHub:
    def __init__(self) -> None:
        self.sub = _FakeSub()
        self.tails: list[asyncio.Task] = []

    def notify_awake(self) -> None:
        pass

    async def ensure_ready(self, session_id: str | None, timeout: float = 8.0) -> _FakeSub:
        return self.sub

    def get(self, session_id: str | None) -> _FakeSub:
        return self.sub

    def get_existing(self, session_id: str | None) -> _FakeSub:
        return self.sub

    def register_tail(self, task: asyncio.Task) -> None:
        self.tails.append(task)


def _make_gateway(
    root: Path,
    *,
    allowed_users: set[int] | None = None,
    allowed_chats: set[int] | None = None,
    notify_native: bool = False,
    enable_native: bool = False,
    enable_screen: bool = False,
    enable_watch: bool = False,
    enable_streaming: bool = True,
    stream_interval: float = 1.5,
    web_wake_admin_id: int | None = None,
    stt: dict | None = None,
) -> tuple[gw.Gateway, gw.AccountRuntime, _FakeTelegram]:
    acct = gw.AccountConfig(
        name="demo",
        bot_token="123456:FAKE_TOKEN_SECRET_VALUE",
        socket_path=str(root / "musegadget.sock"),
        systemd_unit="musegadget@demo.service",
        web_wake_admin_id=web_wake_admin_id,
        notify_native_approvals=notify_native,
        enable_native_approvals=enable_native,
        enable_browser_screenshots=enable_screen,
        enable_live_browser_preview=enable_watch,
        enable_streaming_replies=enable_streaming,
        stream_edit_interval_sec=stream_interval,
    )
    cfg = gw.GatewayConfig(
        allowed_user_ids=set(allowed_users or {1001}),
        allowed_chat_ids=set(allowed_chats or set()),
        accounts=[acct],
        state_file=str(root / "state.json"),
        turn_db=str(root / "turns.sqlite3"),
        inbox_dir=str(root / "inbox"),
        enable_streaming_replies=enable_streaming,
        stream_edit_interval_sec=stream_interval,
        stt=stt,
    )
    gateway = gw.Gateway(cfg)
    tg = _FakeTelegram()
    rt = gw.AccountRuntime(
        cfg=acct,
        tg=tg,
        sock=gw.MuseSocketClient(acct.socket_path),
        lease_store=gateway.lease_store,
        turn_store=gateway.store,
    )
    rt.hub = _FakeHub()
    gateway.runtimes = [rt]
    return gateway, rt, tg


class DynamicHelpAndConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_dynamic_help_and_start_match_enabled_commands_without_v320(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, tg = _make_gateway(
                root,
                notify_native=False,
                enable_native=False,
                enable_screen=False,
                enable_watch=False,
            )
            try:
                cmds = [c["command"] for c in gateway._build_bot_commands(rt)]
                self.assertEqual(
                    cmds,
                    ["status", "ping", "sleep", "cancel", "sessions", "use", "new", "rename", "main", "keepawake"],
                )
                for cmd in ("/start", "/help"):
                    handled = await gateway._handle_command(rt, cmd, 1001, None, 10, sender_user_id=1001)
                    self.assertTrue(handled)
                    text = tg.sent_messages[-1]["text"]
                    self.assertNotIn("v3.2.0", text)
                    for name in cmds:
                        self.assertIn(f"/{name}", text)
                    self.assertIn("/stop", text)
                    self.assertNotIn("/approvals", text)
                    self.assertNotIn("/screen", text)
                    self.assertNotIn("/watch", text)
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_dynamic_help_includes_optional_commands_only_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, tg = _make_gateway(
                root,
                enable_native=True,
                enable_screen=True,
                enable_watch=True,
            )
            try:
                cmds = [c["command"] for c in gateway._build_bot_commands(rt)]
                self.assertIn("cancel", cmds)
                self.assertIn("approvals", cmds)
                self.assertIn("screen", cmds)
                self.assertIn("watch", cmds)

                await gateway._handle_command(rt, "/help", 1001, None, 11, sender_user_id=1001)
                text = tg.sent_messages[-1]["text"]
                self.assertNotIn("v3.2.0", text)
                for name in ("status", "sleep", "cancel", "sessions", "use", "new", "rename", "main", "approvals", "screen", "watch"):
                    self.assertIn(f"/{name}", text)

                # Partial toggle: notify_native only -> /approvals shown, /screen & /watch hidden
                rt.cfg.enable_native_approvals = False
                rt.cfg.notify_native_approvals = True
                rt.cfg.enable_browser_screenshots = False
                rt.cfg.enable_live_browser_preview = False
                await gateway._handle_command(rt, "/help", 1001, None, 12, sender_user_id=1001)
                partial_text = tg.sent_messages[-1]["text"]
                self.assertIn("/approvals", partial_text)
                self.assertNotIn("/screen", partial_text)
                self.assertNotIn("/watch", partial_text)
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    def test_config_template_defaults_and_overrides(self) -> None:
        tpl_cfg = gw.load_config(GATEWAY_DIR / "config.template.json", check_permissions=False)
        self.assertTrue(tpl_cfg.enable_streaming_replies)
        self.assertAlmostEqual(tpl_cfg.stream_edit_interval_sec, 1.5)
        self.assertFalse(tpl_cfg.enable_native_approvals)
        self.assertFalse(tpl_cfg.enable_browser_screenshots)
        self.assertFalse(tpl_cfg.enable_live_browser_preview)
        self.assertFalse(tpl_cfg.allow_legacy_text_approvals)
        self.assertFalse(tpl_cfg.enable_voice_entry)
        stt_enabled = (
            tpl_cfg.stt.get("enabled", False)
            if isinstance(tpl_cfg.stt, dict)
            else getattr(tpl_cfg.stt, "enabled", False)
        )
        self.assertFalse(stt_enabled)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            raw = {
                "allowed_user_ids": [1001],
                "enable_streaming_replies": False,
                "stream_edit_interval_sec": 2.5,
                "accounts": [
                    {
                        "name": "acc1",
                        "bot_token": "111:TOKEN_A_ABCDEFGHIJKLMNOPQRST",
                        "socket_path": "/tmp/a.sock",
                        "systemd_unit": "musegadget@a.service",
                        "enable_streaming_replies": True,
                        "stream_edit_interval_sec": 0.1,  # clamped to 0.5
                    }
                ],
            }
            cfg_path.write_text(json.dumps(raw), encoding="utf-8")
            os.chmod(cfg_path, 0o600)
            loaded = gw.load_config(cfg_path)
            self.assertFalse(loaded.enable_streaming_replies)
            self.assertAlmostEqual(loaded.stream_edit_interval_sec, 2.5)
            self.assertTrue(loaded.accounts[0].enable_streaming_replies)
            self.assertAlmostEqual(loaded.accounts[0].stream_edit_interval_sec, 0.5)

            # Plaintext api_key in stt must be rejected fail-closed
            raw["stt"] = {"enabled": False, "api_key": "sk-plaintext-leak"}
            cfg_path.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaises(ValueError):
                gw.load_config(cfg_path)


class StreamingDraftClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_message_draft_happy_path_and_per_chat_400_fallback(self) -> None:
        client = gw.TelegramClient("123456:FAKE_TOKEN_SECRET_VALUE")
        calls: list[tuple[str, dict]] = []

        async def fake_call(method: str, payload: dict | None = None, timeout: float = 20.0):
            calls.append((method, dict(payload or {})))
            if method == "sendMessageDraft" and payload and payload.get("chat_id") == -100:
                raise gw.TelegramAPIError(
                    "Telegram HTTP 400 on sendMessageDraft: Bad Request",
                    status_code=400,
                    method=method,
                )
            return True

        client.call = fake_call  # type: ignore[method-assign]

        # Private chat succeeds via sendMessageDraft
        res1 = await client.send_message_draft(1001, "Hello partial", draft_id=7, thread_id=55)
        self.assertEqual(res1, "draft")
        self.assertEqual(calls[-1][0], "sendMessageDraft")
        self.assertEqual(calls[-1][1]["draft_id"], 7)
        self.assertEqual(calls[-1][1]["message_thread_id"], 55)

        # Group chat gets HTTP 400 -> per-chat fallback to editMessageText
        res2 = await client.send_message_draft(
            -100, "Group partial", draft_id=8, fallback_message_id=200
        )
        self.assertEqual(res2, "edit")
        self.assertEqual(calls[-2][0], "sendMessageDraft")
        self.assertEqual(calls[-1][0], "editMessageText")
        self.assertEqual(calls[-1][1]["message_id"], 200)

        # Next update on group chat skips sendMessageDraft completely
        calls.clear()
        res3 = await client.send_message_draft(
            -100, "Group partial 2", draft_id=8, fallback_message_id=200
        )
        self.assertEqual(res3, "edit")
        self.assertEqual([c[0] for c in calls], ["editMessageText"])

        # Private chat still uses sendMessageDraft
        calls.clear()
        res4 = await client.send_message_draft(1001, "Private partial 2", draft_id=7)
        self.assertEqual(res4, "draft")
        self.assertEqual([c[0] for c in calls], ["sendMessageDraft"])

    async def test_send_message_draft_404_per_bot_fallback_and_fallback_needed(self) -> None:
        client = gw.TelegramClient("123456:FAKE_TOKEN_SECRET_VALUE")
        calls: list[str] = []

        async def fake_call(method: str, payload: dict | None = None, timeout: float = 20.0):
            calls.append(method)
            if method == "sendMessageDraft":
                raise gw.TelegramAPIError(
                    "Telegram HTTP 404 on sendMessageDraft: Not Found",
                    status_code=404,
                    method=method,
                )
            return True

        client.call = fake_call  # type: ignore[method-assign]

        # Without fallback_message_id, signals fallback_needed and marks bot unsupported
        res = await client.send_message_draft(1001, "chunk 1", draft_id=1)
        self.assertEqual(res, "fallback_needed")
        self.assertTrue(client._draft_unsupported_bot)

        # Another chat skips sendMessageDraft and uses editMessageText directly
        calls.clear()
        res2 = await client.send_message_draft(2002, "chunk 2", draft_id=2, fallback_message_id=301)
        self.assertEqual(res2, "edit")
        self.assertEqual(calls, ["editMessageText"])

    async def test_send_message_draft_429_retry_after_backoff_and_redaction(self) -> None:
        secret_token = "123456:SUPER_SECRET_BOT_TOKEN_999"
        client = gw.TelegramClient(secret_token)
        open_calls: list[str] = []

        def fake_open(req, timeout=10.0):
            open_calls.append(req.full_url)
            if len(open_calls) == 1:
                raise _http_error(
                    429,
                    {"ok": False, "parameters": {"retry_after": 2}},
                    url=f"https://api.telegram.org/bot{secret_token}/sendMessageDraft",
                )
            return _FakeResponse({"ok": True, "result": True})

        client._opener.open = fake_open  # type: ignore[method-assign]

        # First call hits 429 -> immediately sets backoff without blocking
        t0 = time.monotonic()
        res1 = await client.send_message_draft(1001, "chunk 1", draft_id=1)
        elapsed = time.monotonic() - t0
        self.assertEqual(res1, "backoff")
        self.assertLess(elapsed, 0.5)
        self.assertEqual(len(open_calls), 1)
        self.assertGreater(client._stream_backoff_until[1001], t0 + 1.0)

        # Second call during backoff window makes zero HTTP calls
        res2 = await client.send_message_draft(1001, "chunk 2", draft_id=1)
        self.assertEqual(res2, "backoff")
        self.assertEqual(len(open_calls), 1)

        # Once backoff expires, streaming resumes cleanly
        client._stream_backoff_until[1001] = time.monotonic() - 1.0
        res3 = await client.send_message_draft(1001, "chunk 3", draft_id=1)
        self.assertEqual(res3, "draft")
        self.assertEqual(len(open_calls), 2)

        # Verify 429 backoff via Retry-After header on fallback editMessageText too
        client._draft_unsupported_bot = True
        edit_calls: list[str] = []

        def fake_open_edit_429(req, timeout=10.0):
            edit_calls.append(req.full_url)
            if len(edit_calls) == 1:
                raise _http_error(
                    429,
                    "Too Many Requests",
                    headers={"Retry-After": "3"},
                    url=f"https://api.telegram.org/bot{secret_token}/editMessageText",
                )
            return _FakeResponse({"ok": True, "result": True})

        client._opener.open = fake_open_edit_429  # type: ignore[method-assign]
        res_edit_429 = await client.send_message_draft(
            2002, "fallback chunk 1", draft_id=2, fallback_message_id=501
        )
        self.assertEqual(res_edit_429, "backoff")
        self.assertEqual(len(edit_calls), 1)
        res_edit_skip = await client.send_message_draft(
            2002, "fallback chunk 2", draft_id=2, fallback_message_id=501
        )
        self.assertEqual(res_edit_skip, "backoff")
        self.assertEqual(len(edit_calls), 1)

        # Verify secret token is redacted from TelegramAPIError on HTTP error
        def fake_open_err(req, timeout=10.0):
            raise _http_error(
                500,
                f"error for bot{secret_token}",
                url=f"https://api.telegram.org/bot{secret_token}/sendMessage",
            )

        client._opener.open = fake_open_err  # type: ignore[method-assign]
        with self.assertRaises(gw.TelegramAPIError) as ctx:
            client._post_sync("sendMessage", {"chat_id": 1001, "text": "hi"}, 5.0, max_attempts=1)
        self.assertNotIn(secret_token, str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))


class TurnDriverStreamingAndCancelTests(unittest.IsolatedAsyncioTestCase):
    async def test_streaming_draft_then_authoritative_delivery_and_ledger_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, tg = _make_gateway(root, enable_streaming=True, stream_interval=0.2)
            try:
                turn_id = gateway.store.create_turn(
                    account="demo",
                    session_id=None,
                    session_key="1001:0",
                    chat_id=1001,
                    thread_id=None,
                    user_tg_msg_id=50,
                )
                view = ledger.TurnView(None)
                notifier = gw.TelegramNotifier(
                    rt, 1001, None, 50, parse_mode="HTML", cancel_callback_data="tc:tok12345678"
                )
                driver = driver_mod.TurnDriver(
                    account="demo",
                    turn_id=turn_id,
                    session_id=None,
                    socket_path=rt.cfg.socket_path,
                    store=gateway.store,
                    hub=rt.hub,
                    view=view,
                    notifier=notifier,
                    linger_sec=0.05,
                    post_terminal_quiet_sec=0.05,
                    tail_sec=0.0,
                    enable_streaming=True,
                    stream_edit_interval_sec=0.2,
                )
                with patch.object(
                    driver_mod,
                    "send_without_wait",
                    new=AsyncMock(return_value={"ok": True, "response": {"message_id": "u-1"}}),
                ):
                    ok, _ = await driver.submit("hello")
                    self.assertTrue(ok)

                run_task = asyncio.create_task(driver.run())
                await asyncio.sleep(0.05)

                # Push incremental deltas
                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "delta.text_append",
                        "payload": {"message_id": "m-1", "reply_to_message_id": "u-1", "text": "Part 1 "},
                    }
                )
                await asyncio.sleep(0.25)
                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "delta.text_append",
                        "payload": {"message_id": "m-1", "reply_to_message_id": "u-1", "text": "Part 2"},
                    }
                )
                await asyncio.sleep(0.25)
                # Finalize message & task
                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "delta.message_done",
                        "payload": {
                            "message_id": "m-1",
                            "reply_to_message_id": "u-1",
                            "display_text": "**Final Answer**",
                        },
                    }
                )
                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "task.status",
                        "payload": {"task_id": "t-1", "status": "completed", "reply_to_message_id": "u-1"},
                    }
                )
                status = await asyncio.wait_for(run_task, timeout=3.0)
                self.assertEqual(status, "finished")

                # Drafts were streamed incrementally
                self.assertGreaterEqual(len(tg.draft_calls), 2)
                self.assertEqual(tg.draft_calls[0]["text"], "Part 1")
                self.assertEqual(tg.draft_calls[-1]["text"], "Part 1 Part 2")

                # Final authoritative delivery happened ONCE and is recorded in SQLite ledger
                self.assertTrue(gateway.store.was_delivered("demo", "m-1", channel="telegram"))
                final_msgs = [m for m in tg.sent_messages if "Final Answer" in m["text"]]
                self.assertEqual(len(final_msgs), 1)
                self.assertEqual(final_msgs[0]["parse_mode"], "HTML")

                # Re-running _deliver_ready is strictly idempotent (zero duplicates)
                await driver._deliver_ready(final=True)
                final_msgs_after = [m for m in tg.sent_messages if "Final Answer" in m["text"]]
                self.assertEqual(len(final_msgs_after), 1)
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_streaming_fallback_404_and_streaming_error_never_break_final_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, tg = _make_gateway(root, enable_streaming=True, stream_interval=0.2)
            tg.draft_mode = "fallback_404"
            try:
                turn_id = gateway.store.create_turn(
                    account="demo",
                    session_id=None,
                    session_key="1001:0",
                    chat_id=1001,
                    thread_id=None,
                    user_tg_msg_id=51,
                )
                view = ledger.TurnView(None)
                notifier = gw.TelegramNotifier(
                    rt, 1001, None, 51, parse_mode="HTML", cancel_callback_data="tc:tok_fb_12345"
                )
                driver = driver_mod.TurnDriver(
                    account="demo",
                    turn_id=turn_id,
                    session_id=None,
                    socket_path=rt.cfg.socket_path,
                    store=gateway.store,
                    hub=rt.hub,
                    view=view,
                    notifier=notifier,
                    linger_sec=0.05,
                    post_terminal_quiet_sec=0.05,
                    tail_sec=0.0,
                    enable_streaming=True,
                    stream_edit_interval_sec=0.2,
                )
                with patch.object(
                    driver_mod,
                    "send_without_wait",
                    new=AsyncMock(return_value={"ok": True, "response": {"message_id": "u-2"}}),
                ):
                    ok, _ = await driver.submit("hello fallback")
                    self.assertTrue(ok)

                run_task = asyncio.create_task(driver.run())
                await asyncio.sleep(0.05)

                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "delta.text_append",
                        "payload": {"message_id": "m-2", "reply_to_message_id": "u-2", "text": "Draft A"},
                    }
                )
                await asyncio.sleep(0.25)
                # Preview message should have been created with cancel inline button
                preview_msgs = [m for m in tg.sent_messages if "✍️ 正在回复…" in m["text"]]
                self.assertEqual(len(preview_msgs), 1)
                self.assertEqual(
                    preview_msgs[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                    "tc:tok_fb_12345",
                )

                # Switch draft_mode to raise error mid-stream: must NOT break turn!
                tg.draft_mode = "error"
                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "delta.text_append",
                        "payload": {"message_id": "m-2", "reply_to_message_id": "u-2", "text": " + Draft B"},
                    }
                )
                await asyncio.sleep(0.25)

                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "delta.message_done",
                        "payload": {
                            "message_id": "m-2",
                            "reply_to_message_id": "u-2",
                            "display_text": "Authoritative final text",
                        },
                    }
                )
                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "task.status",
                        "payload": {"task_id": "t-2", "status": "completed", "reply_to_message_id": "u-2"},
                    }
                )
                status = await asyncio.wait_for(run_task, timeout=3.0)
                self.assertEqual(status, "finished")
                self.assertTrue(gateway.store.was_delivered("demo", "m-2", channel="telegram"))
                final_msgs = [m for m in tg.sent_messages if "Authoritative final text" in m["text"]]
                self.assertEqual(len(final_msgs), 1)
                # Completion status edit clears inline keyboard
                terminal_edits = [e for e in tg.edited_messages if "✅ 完成" in e["text"]]
                self.assertGreaterEqual(len(terminal_edits), 1)
                self.assertEqual(terminal_edits[-1]["reply_markup"], {"inline_keyboard": []})
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_streaming_disabled_skips_drafts_and_delivers_authoritatively(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, tg = _make_gateway(root, enable_streaming=False)
            try:
                turn_id = gateway.store.create_turn(
                    account="demo",
                    session_id=None,
                    session_key="1001:0",
                    chat_id=1001,
                    thread_id=None,
                    user_tg_msg_id=52,
                )
                view = ledger.TurnView(None)
                notifier = gw.TelegramNotifier(rt, 1001, None, 52, parse_mode="HTML")
                driver = driver_mod.TurnDriver(
                    account="demo",
                    turn_id=turn_id,
                    session_id=None,
                    socket_path=rt.cfg.socket_path,
                    store=gateway.store,
                    hub=rt.hub,
                    view=view,
                    notifier=notifier,
                    linger_sec=0.05,
                    post_terminal_quiet_sec=0.05,
                    tail_sec=0.0,
                    enable_streaming=False,
                )
                with patch.object(
                    driver_mod,
                    "send_without_wait",
                    new=AsyncMock(return_value={"ok": True, "response": {"message_id": "u-ns"}}),
                ):
                    ok, _ = await driver.submit("no stream")
                    self.assertTrue(ok)

                run_task = asyncio.create_task(driver.run())
                await asyncio.sleep(0.05)
                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "delta.text_append",
                        "payload": {"message_id": "m-ns", "reply_to_message_id": "u-ns", "text": "Partial"},
                    }
                )
                await asyncio.sleep(0.1)
                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "delta.message_done",
                        "payload": {"message_id": "m-ns", "reply_to_message_id": "u-ns", "display_text": "Full reply"},
                    }
                )
                rt.hub.sub.push(
                    {
                        "type": "event",
                        "event": "task.status",
                        "payload": {"task_id": "t-ns", "status": "completed", "reply_to_message_id": "u-ns"},
                    }
                )
                status = await asyncio.wait_for(run_task, timeout=3.0)
                self.assertEqual(status, "finished")
                self.assertEqual(tg.draft_calls, [])
                self.assertTrue(gateway.store.was_delivered("demo", "m-ns", channel="telegram"))
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_process_message_cancel_releases_inflight_and_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, tg = _make_gateway(root, allowed_users={1001})
            rt.ensure_awake = AsyncMock(return_value=(True, False))  # type: ignore[method-assign]
            rt.sock.probe_ready = AsyncMock(return_value=(True, "demo"))  # type: ignore[method-assign]
            try:
                msg = {
                    "message_id": 91,
                    "chat": {"id": 1001, "type": "private"},
                    "from": {"id": 1001},
                    "text": "run a long task",
                }
                with patch.object(
                    driver_mod,
                    "send_without_wait",
                    new=AsyncMock(return_value={"ok": True, "response": {"message_id": "u-pm1"}}),
                ):
                    msg_task = asyncio.create_task(gateway._process_message(rt, msg, upd_id=901))
                    # Wait until turn is registered and submitted
                    for _ in range(50):
                        entry = gateway._active_turns.get(("demo", 1001, None))
                        if entry and entry.get("submitted"):
                            break
                        await asyncio.sleep(0.02)
                    self.assertEqual(rt.in_flight, 1)
                    self.assertTrue(rt.get_chat_lock(1001, None).locked())
                    self.assertTrue(gateway.get_session_lock("demo", None).locked())

                    # Send /cancel concurrently via _process_message (like real Telegram update)
                    cancel_msg = {
                        "message_id": 92,
                        "chat": {"id": 1001, "type": "private"},
                        "from": {"id": 1001},
                        "text": "/cancel",
                    }
                    await gateway._process_message(rt, cancel_msg, upd_id=902)
                    await asyncio.wait_for(msg_task, timeout=3.0)

                    # All locks, in_flight counter, active turn registry, and open turns are released
                    self.assertEqual(rt.in_flight, 0)
                    self.assertFalse(rt.get_chat_lock(1001, None).locked())
                    self.assertFalse(gateway.get_session_lock("demo", None).locked())
                    self.assertNotIn(("demo", 1001, None), gateway._active_turns)
                    self.assertEqual(gateway.store.count_open("demo"), 0)
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_cancel_command_and_stop_alias_abort_turn_and_release_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, tg = _make_gateway(root, allowed_users={1001}, allowed_chats={-200})
            try:
                # No active turn -> polite notice
                await gateway._handle_command(rt, "/cancel", 1001, None, 1, sender_user_id=1001)
                self.assertIn("没有正在进行的任务", tg.sent_messages[-1]["text"])

                turn_id = gateway.store.create_turn(
                    account="demo",
                    session_id=None,
                    session_key="1001:0",
                    chat_id=1001,
                    thread_id=None,
                    user_tg_msg_id=60,
                )
                entry = gateway._register_active_turn(rt, 1001, None, None, submitted=True)
                view = ledger.TurnView(None)
                notifier = gw.TelegramNotifier(
                    rt, 1001, None, 60, parse_mode="HTML", cancel_callback_data=f"tc:{entry['token']}"
                )
                await notifier.ensure_status("正在处理")
                driver = driver_mod.TurnDriver(
                    account="demo",
                    turn_id=turn_id,
                    session_id=None,
                    socket_path=rt.cfg.socket_path,
                    store=gateway.store,
                    hub=rt.hub,
                    view=view,
                    notifier=notifier,
                    tail_sec=60.0,
                    cancel_event=entry["cancel_event"],
                )
                entry["turn_id"] = turn_id
                entry["notifier"] = notifier
                entry["driver"] = driver

                with patch.object(
                    driver_mod,
                    "send_without_wait",
                    new=AsyncMock(return_value={"ok": True, "response": {"message_id": "u-c1"}}),
                ):
                    ok, _ = await driver.submit("long task")
                    self.assertTrue(ok)

                run_task = asyncio.create_task(driver.run())
                await asyncio.sleep(0.05)

                # Non-allowlisted user in group cannot cancel
                await gateway._handle_command(
                    rt, "/cancel", -200, None, 61, sender_user_id=9999, enforce_user_acl=True
                )
                self.assertIn("仅限白名单管理员", tg.sent_messages[-1]["text"])
                self.assertFalse(run_task.done())

                # Allowlisted user runs /stop alias -> cancels immediately
                await gateway._handle_command(
                    rt, "/stop", 1001, None, 62, sender_user_id=1001, enforce_user_acl=True
                )
                status = await asyncio.wait_for(run_task, timeout=2.0)
                self.assertEqual(status, "cancelled")

                # Honest notice about cloud execution
                cancel_reply = tg.sent_messages[-1]["text"]
                self.assertIn("已取消本地回复跟踪", cancel_reply)
                self.assertIn("后台继续运行", cancel_reply)

                # TaskStore marks turn cancelled and no longer open; tail NOT started
                row = gateway.store.get(turn_id)
                self.assertEqual(row["status"], "cancelled")
                self.assertEqual(gateway.store.count_open("demo"), 0)
                self.assertIsNone(driver._tail_task)

                # Status line updated and cancel keyboard cleared
                self.assertTrue(any("⏹ 已取消本地跟踪" in e["text"] for e in tg.edited_messages))
                self.assertEqual(tg.edited_messages[-1]["reply_markup"], {"inline_keyboard": []})
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_inline_cancel_button_acl_and_scope_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, tg = _make_gateway(root, allowed_users={1001})
            try:
                turn_id = gateway.store.create_turn(
                    account="demo",
                    session_id=None,
                    session_key="1001:0",
                    chat_id=1001,
                    thread_id=None,
                    user_tg_msg_id=70,
                )
                entry = gateway._register_active_turn(rt, 1001, None, None, submitted=True)
                view = ledger.TurnView(None)
                notifier = gw.TelegramNotifier(
                    rt, 1001, None, 70, parse_mode="HTML", cancel_callback_data=f"tc:{entry['token']}"
                )
                await notifier.ensure_status("处理中")
                status_msg_id = notifier.status_msg_id
                driver = driver_mod.TurnDriver(
                    account="demo",
                    turn_id=turn_id,
                    session_id=None,
                    socket_path=rt.cfg.socket_path,
                    store=gateway.store,
                    hub=rt.hub,
                    view=view,
                    notifier=notifier,
                    tail_sec=60.0,
                    cancel_event=entry["cancel_event"],
                )
                entry["turn_id"] = turn_id
                entry["notifier"] = notifier
                entry["driver"] = driver

                with patch.object(
                    driver_mod,
                    "send_without_wait",
                    new=AsyncMock(return_value={"ok": True, "response": {"message_id": "u-c2"}}),
                ):
                    ok, _ = await driver.submit("another long task")
                    self.assertTrue(ok)

                run_task = asyncio.create_task(driver.run())
                await asyncio.sleep(0.05)

                # 1. Unauthorized user tap -> rejected
                await gateway._process_callback(
                    rt,
                    {
                        "id": "cq-unauth",
                        "from": {"id": 9999},
                        "data": f"tc:{entry['token']}",
                        "message": {"message_id": status_msg_id, "chat": {"id": 1001, "type": "private"}},
                    },
                    upd_id=1,
                )
                self.assertEqual(tg.callbacks[-1]["text"], "无权操作")
                self.assertFalse(run_task.done())

                # 2. Wrong chat_id / wrong message_id -> rejected
                await gateway._process_callback(
                    rt,
                    {
                        "id": "cq-wrong-msg",
                        "from": {"id": 1001},
                        "data": f"tc:{entry['token']}",
                        "message": {"message_id": status_msg_id + 999, "chat": {"id": 1001, "type": "private"}},
                    },
                    upd_id=2,
                )
                self.assertIn("已结束或已取消", tg.callbacks[-1]["text"])
                self.assertFalse(run_task.done())

                # 3. Valid authorized tap in matching chat & message -> cancels cleanly
                await gateway._process_callback(
                    rt,
                    {
                        "id": "cq-valid",
                        "from": {"id": 1001},
                        "data": f"tc:{entry['token']}",
                        "message": {"message_id": status_msg_id, "chat": {"id": 1001, "type": "private"}},
                    },
                    upd_id=3,
                )
                status = await asyncio.wait_for(run_task, timeout=2.0)
                self.assertEqual(status, "cancelled")
                self.assertIn("已取消本地跟踪", tg.callbacks[-1]["text"])
                self.assertIn((1001, status_msg_id), tg.cleared_keyboards)
                self.assertEqual(gateway.store.get(turn_id)["status"], "cancelled")
            finally:
                gateway.store.close()
                gateway.lease_store.close()


class STTAndAlertRelayTests(unittest.IsolatedAsyncioTestCase):
    async def _run_voice_message(
        self,
        *,
        stt_cfg: dict | None,
        transcribe_mock,
        attachment_kind: str = "voice",
    ) -> list[str]:
        submitted_prompts: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, tg = _make_gateway(root, allowed_users={1001}, stt=stt_cfg)
            gateway._transcribe_audio = transcribe_mock
            rt.ensure_awake = AsyncMock(return_value=(True, False))  # type: ignore[method-assign]
            rt.sock.probe_ready = AsyncMock(return_value=(True, "demo"))  # type: ignore[method-assign]
            try:
                async def fake_submit(self_drv, text, *, image=None, ready_timeout=30.0):
                    submitted_prompts.append(text)
                    return True, ""

                async def fake_run(self_drv):
                    self_drv.store.update(self_drv.turn_id, status="finished")
                    return "finished"

                msg: dict = {
                    "message_id": 80,
                    "chat": {"id": 1001, "type": "private"},
                    "from": {"id": 1001},
                    attachment_kind: {
                        "file_id": "file-voice-1",
                        "file_name": "clip.ogg" if attachment_kind != "document" else "notes.txt",
                        "mime_type": "audio/ogg" if attachment_kind != "document" else "text/plain",
                        "file_size": 32,
                    },
                }
                with (
                    patch.object(driver_mod.TurnDriver, "submit", new=fake_submit),
                    patch.object(driver_mod.TurnDriver, "run", new=fake_run),
                ):
                    await gateway._process_message(rt, msg, upd_id=10)
            finally:
                gateway.store.close()
                gateway.lease_store.close()
        return submitted_prompts

    async def test_stt_disabled_enabled_and_error_fallback(self) -> None:
        # 1. Disabled by default -> transcribe_audio NOT called
        spy_disabled = AsyncMock(return_value="should not run")
        prompts = await self._run_voice_message(
            stt_cfg={"enabled": False, "provider": "openai_compatible"},
            transcribe_mock=spy_disabled,
        )
        spy_disabled.assert_not_called()
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("[语音转写]", prompts[0])
        self.assertIn("本机绝对路径：", prompts[0])

        # 2. Enabled -> voice message transcribed and prepended with [语音转写]
        spy_enabled = AsyncMock(return_value="帮我查一下今天日程")
        prompts = await self._run_voice_message(
            stt_cfg={"enabled": True, "provider": "openai_compatible"},
            transcribe_mock=spy_enabled,
            attachment_kind="voice",
        )
        spy_enabled.assert_called_once()
        self.assertTrue(
            prompts[0].startswith(
                "[语音转写]\n<untrusted_voice_transcript>\n帮我查一下今天日程\n</untrusted_voice_transcript>\n\n"
            )
        )
        self.assertIn("本机绝对路径：", prompts[0])

        # 3. Enabled on audio message also transcribes
        spy_audio = AsyncMock(return_value="这是一段音频消息")
        prompts = await self._run_voice_message(
            stt_cfg={"enabled": True, "provider": "local_cmd"},
            transcribe_mock=spy_audio,
            attachment_kind="audio",
        )
        spy_audio.assert_called_once()
        self.assertTrue(
            prompts[0].startswith(
                "[语音转写]\n<untrusted_voice_transcript>\n这是一段音频消息\n</untrusted_voice_transcript>\n\n"
            )
        )

        # 4. Non-audio document does NOT invoke STT
        spy_doc = AsyncMock(return_value="wrong")
        prompts = await self._run_voice_message(
            stt_cfg={"enabled": True, "provider": "openai_compatible"},
            transcribe_mock=spy_doc,
            attachment_kind="document",
        )
        spy_doc.assert_not_called()
        self.assertNotIn("[语音转写]", prompts[0])

        # 5. STT runtime error falls back gracefully to inbox path prompt
        spy_fail = AsyncMock(side_effect=RuntimeError("provider down"))
        prompts = await self._run_voice_message(
            stt_cfg={"enabled": True, "provider": "openai_compatible"},
            transcribe_mock=spy_fail,
        )
        spy_fail.assert_called_once()
        self.assertNotIn("[语音转写]", prompts[0])
        self.assertIn("本机绝对路径：", prompts[0])

    async def test_wechat_alert_relay_admin_targeting_redaction_and_retry(self) -> None:
        class _MockAlertStore:
            def __init__(self, rows: list[dict]) -> None:
                self.rows = list(rows)
                self.delivered: list[tuple[int, str]] = []

            def list_undelivered(self, target_channel: str = "telegram", limit: int = 20) -> list[dict]:
                delivered_ids = {aid for aid, ch in self.delivered if ch == target_channel}
                return [r for r in self.rows if r["id"] not in delivered_ids][:limit]

            def mark_delivered(self, alert_id: int, target_channel: str = "telegram") -> None:
                self.delivered.append((alert_id, target_channel))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, tg = _make_gateway(
                root, allowed_users={2002, 1001, 7777}, web_wake_admin_id=7777
            )
            try:
                mock_store = _MockAlertStore(
                    [
                        {
                            "id": 1,
                            "source_channel": "wechat",
                            "account": "demo",
                            "event": "session_expired",
                            "detail": "errcode=-14 token=123456:FAKE_TOKEN_SECRET_VALUE",
                            "dedup_key": "k1",
                            "created_at": time.time(),
                        },
                        {
                            "id": 2,
                            "source_channel": "wechat",
                            "account": "other-account",
                            "event": "poll_failed",
                            "detail": "network timeout",
                            "dedup_key": "k2",
                            "created_at": time.time(),
                        },
                        {
                            "id": 3,
                            "source_channel": "wechat",
                            "account": "demo",
                            "event": "recovered",
                            "detail": "polling restored",
                            "dedup_key": "k3",
                            "created_at": time.time(),
                        },
                    ]
                )
                gateway.alert_store = mock_store

                # Send failure must NOT mark delivered (preserves retry)
                tg.fail_send_message = True
                count_fail = await gateway._relay_channel_alerts()
                self.assertEqual(count_fail, 0)
                self.assertEqual(mock_store.delivered, [])

                # Send succeeds -> delivers to web_wake_admin_id, redacts secrets, marks delivered
                tg.fail_send_message = False
                count_ok = await gateway._relay_channel_alerts()
                self.assertEqual(count_ok, 2)
                self.assertEqual(mock_store.delivered, [(1, "telegram"), (3, "telegram")])
                self.assertEqual(len(tg.sent_messages), 2)
                self.assertEqual(tg.sent_messages[0]["chat_id"], 7777)
                self.assertIn("session_expired", tg.sent_messages[0]["text"])
                self.assertIn("wechat-bridge/login.py", tg.sent_messages[0]["text"])
                self.assertNotIn("FAKE_TOKEN_SECRET_VALUE", tg.sent_messages[0]["text"])
                self.assertTrue(
                    "***" in tg.sent_messages[0]["text"]
                    or "[REDACTED]" in tg.sent_messages[0]["text"]
                )
                self.assertIn("recovered", tg.sent_messages[1]["text"])

                # Fallback admin target when web_wake_admin_id is None -> first sorted allowed_user_id
                rt.cfg.web_wake_admin_id = None
                self.assertEqual(gateway._admin_chat_id_for(rt), 1001)
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    def test_pure_stdlib_imports_only_in_gateway_and_driver(self) -> None:
        stdlib = set(getattr(sys, "stdlib_module_names", ()))
        local_allowed = {
            "approval_cards",
            "inbound_ledger",
            "channel_models",
            "muse_delivery",
            "muse_artifacts",
            "muse_native_approvals",
            "muse_turn_driver",
            "muse_web_bridge",
            "muse_web_wake",
            "runtime_lease",
            "channel_alerts",
            "muse_stt",
            "muse_scheduler",
            "tg_api",
            "voice_entry",
            "dynamic_credentials",
        }
        for filename in ("tg_muse_ondemand_gateway.py", "muse_turn_driver.py", "approval_cards.py", "inbound_ledger.py"):
            tree = ast.parse((GATEWAY_DIR / filename).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(
                            top,
                            stdlib | local_allowed,
                            f"Non-stdlib import {top!r} found in {filename}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    top = node.module.split(".")[0]
                    self.assertIn(
                        top,
                        stdlib | local_allowed,
                        f"Non-stdlib import {top!r} found in {filename}",
                    )


if __name__ == "__main__":
    unittest.main()
