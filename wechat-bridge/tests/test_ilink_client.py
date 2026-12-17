from __future__ import annotations

import _bootstrap  # noqa: F401

import asyncio
import json
import tempfile
import unittest
from urllib.parse import urlsplit

import httpx

from wechat_bridge.ilink_client import (
    DEFAULT_LONG_POLL_TIMEOUT_MS,
    ILinkClient,
    ILinkClientConfig,
    QRLoginSession,
)
from wechat_bridge.models import Credentials, ILinkError, QRStatusValue, SendStatus
from wechat_bridge.security import CredentialStore
from wechat_bridge.sync_store import SyncStore


BASE = "https://ilinkai.weixin.qq.com"
PUBLIC_DNS = [(2, 1, 6, "", ("93.184.216.34", 443))]


def public_resolver(host: str, port: int):
    return PUBLIC_DNS


def config() -> ILinkClientConfig:
    return ILinkClientConfig(resolver=public_resolver)


def credentials() -> Credentials:
    return Credentials("bot-secret", "bot-1", "user-1", BASE, "2026-12-16T00:00:00+00:00")


def response(value, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=value)


def make_store(temp: str) -> CredentialStore:
    store = CredentialStore(temp)
    store.save(credentials())
    return store


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_state_machine_pin_redirect_and_confirmed_persistence(self):
        calls = []
        replies = [
            response({"qrcode": "qr-secret", "qrcode_img_content": "https://ilinkai.weixin.qq.com/qr?x=1"}),
            response({"status": "wait"}),
            response({"status": "need_verifycode"}),
            response({"status": "scaned"}),
            response({"status": "scaned_but_redirect", "redirect_host": "ilinkai.weixin.qq.com"}),
            response(
                {
                    "status": "confirmed",
                    "bot_token": "new-secret",
                    "ilink_bot_id": "bot-2",
                    "ilink_user_id": "user-2",
                    "baseurl": BASE,
                }
            ),
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return replies.pop(0)

        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(temp)
            transport = httpx.MockTransport(handler)
            async with ILinkClient(config(), transport=transport, credential_store=store) as client:
                login = QRLoginSession(client)
                qr = await login.start(["old-secret"])
                self.assertEqual(qr.qrcode, "qr-secret")
                start_body = json.loads(calls[0].content)
                self.assertEqual(start_body, {"local_token_list": ["old-secret"]})
                self.assertIn("bot_type=3", str(calls[0].url))
                self.assertEqual((await login.poll()).status, QRStatusValue.WAIT)
                self.assertEqual((await login.poll()).status, QRStatusValue.NEED_VERIFYCODE)
                self.assertEqual((await login.poll("738291")).status, QRStatusValue.SCANED)
                self.assertIsNone(login.pending_verify_code)
                self.assertIn("verify_code=738291", str(calls[3].url))
                redirected = await login.poll()
                self.assertEqual(redirected.status, QRStatusValue.SCANED_BUT_REDIRECT)
                self.assertEqual(redirected.redirect_baseurl, BASE)
                confirmed = await login.poll()
                self.assertEqual(confirmed.status, QRStatusValue.CONFIRMED)
                self.assertEqual(confirmed.credentials.bot_id, "bot-2")
                saved = store.load()
                self.assertEqual(saved.token, "new-secret")
                self.assertEqual(saved.user_id, "user-2")
                self.assertTrue(saved.saved_at)

    async def test_login_rejects_malicious_redirect(self):
        replies = iter(
            [
                {"qrcode": "qr", "qrcode_img_content": "https://ilinkai.weixin.qq.com/qr"},
                {"status": "scaned_but_redirect", "redirect_host": "127.0.0.1:443"},
            ]
        )
        transport = httpx.MockTransport(lambda request: response(next(replies)))
        async with ILinkClient(config(), transport=transport) as client:
            login = QRLoginSession(client)
            await login.start([])
            with self.assertRaises(Exception) as raised:
                await login.poll()
            self.assertEqual(getattr(raised.exception, "kind", None), "security")

    async def test_confirmed_requires_bot_id_token_and_user(self):
        replies = iter(
            [
                {"qrcode": "qr", "qrcode_img_content": "https://ilinkai.weixin.qq.com/qr"},
                {"status": "confirmed", "bot_token": "token", "ilink_user_id": "user"},
            ]
        )
        transport = httpx.MockTransport(lambda request: response(next(replies)))
        async with ILinkClient(config(), transport=transport) as client:
            login = QRLoginSession(client)
            await login.start([])
            with self.assertRaises(Exception) as raised:
                await login.poll()
            self.assertEqual(getattr(raised.exception, "kind", None), "protocol")

    async def test_login_rejects_unsafe_qr_image_url(self):
        transport = httpx.MockTransport(
            lambda request: response(
                {"qrcode": "qr", "qrcode_img_content": "file:///etc/passwd"}
            )
        )
        async with ILinkClient(config(), transport=transport) as client:
            login = QRLoginSession(client)
            with self.assertRaises(Exception) as raised:
                await login.start([])
            self.assertEqual(raised.exception.kind, "security")

    async def test_confirmed_numeric_ids_are_normalized_to_strings(self):
        replies = iter(
            [
                {"qrcode": "qr", "qrcode_img_content": "https://ilinkai.weixin.qq.com/qr"},
                {
                    "status": "confirmed",
                    "bot_token": "token",
                    "ilink_bot_id": 123,
                    "ilink_user_id": 456,
                },
            ]
        )
        transport = httpx.MockTransport(lambda request: response(next(replies)))
        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(temp)
            async with ILinkClient(config(), transport=transport, credential_store=store) as client:
                login = QRLoginSession(client)
                await login.start([])
                result = await login.poll()
            self.assertEqual(result.credentials.bot_id, "123")
            self.assertEqual(store.load().user_id, "456")

    async def test_terminal_login_statuses(self):
        for terminal in ("expired", "verify_code_blocked", "binded_redirect"):
            replies = iter(
                [
                    {"qrcode": "qr", "qrcode_img_content": "https://ilinkai.weixin.qq.com/qr"},
                    {"status": terminal},
                ]
            )
            transport = httpx.MockTransport(lambda request: response(next(replies)))
            async with ILinkClient(config(), transport=transport) as client:
                login = QRLoginSession(client)
                await login.start([])
                result = await login.poll()
                self.assertEqual(result.status.value, terminal)
                if terminal == "binded_redirect":
                    self.assertTrue(result.already_bound)
                with self.assertRaises(Exception):
                    await login.poll()

    async def test_pin_validation(self):
        async with ILinkClient(config(), transport=httpx.MockTransport(lambda r: response({}))) as client:
            login = QRLoginSession(client)
            for pin in ("", "abc", "1" * 13, "12 3"):
                with self.subTest(pin=pin), self.assertRaises(ValueError):
                    login._validate_pin(pin)
            self.assertEqual(login._validate_pin("012345"), "012345")


class ClientProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_dns_pinning_uses_validated_address_and_sni(self):
        client = ILinkClient(config())
        try:
            url, headers, extensions = client._pinned_target(
                BASE + "/ilink/bot/getupdates", {"Accept": "application/json"}
            )
            self.assertEqual(url, "https://93.184.216.34/ilink/bot/getupdates")
            self.assertEqual(headers["Host"], "ilinkai.weixin.qq.com")
            self.assertEqual(extensions["sni_hostname"], "ilinkai.weixin.qq.com")
        finally:
            await client.aclose()

    async def test_dns_pinning_rejects_rebinding_private_answer(self):
        def private(host, port):
            return [(2, 1, 6, "", ("10.0.0.8", port))]

        client = ILinkClient(ILinkClientConfig(resolver=private))
        try:
            with self.assertRaises(ILinkError) as raised:
                client._pinned_target(BASE + "/x", {})
            self.assertEqual(raised.exception.kind, "security")
        finally:
            await client.aclose()

    async def test_public_headers_lossless_id_and_caller_owned_cursor(self):
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return response(
                {
                    "ret": 0,
                    "get_updates_buf": "next-cursor",
                    "longpolling_timeout_ms": 12000,
                    "msgs": [
                        {
                            "message_id": 18446744073709551615,
                            "from_user_id": 42,
                            "context_token": "context-secret",
                            "item_list": [{"type": 1, "msg_id": 9, "text_item": {"text": "hello"}}],
                        }
                    ],
                }
            )

        with tempfile.TemporaryDirectory() as temp:
            store = make_store(temp)
            sync = SyncStore(temp)
            sync.save("old-cursor")
            transport = httpx.MockTransport(handler)
            async with ILinkClient(config(), transport=transport, credential_store=store) as client:
                result = await client.get_updates("old-cursor")
            request = requests[0]
            self.assertEqual(request.headers["AuthorizationType"], "ilink_bot_token")
            self.assertEqual(request.headers["iLink-App-Id"], "bot")
            self.assertEqual(request.headers["iLink-App-ClientVersion"], "132106")
            self.assertTrue(request.headers["X-WECHAT-UIN"])
            self.assertEqual(request.headers["Authorization"], "Bearer bot-secret")
            body = json.loads(request.content)
            self.assertEqual(body["get_updates_buf"], "old-cursor")
            self.assertEqual(body["base_info"]["channel_version"], "2.4.10")
            self.assertEqual(result.msgs[0].message_id, "18446744073709551615")
            self.assertEqual(result.msgs[0].from_user_id, "42")
            self.assertEqual(result.msgs[0].item_list[0].msg_id, "9")
            self.assertEqual(result.msgs[0].text, "hello")
            self.assertEqual(result.longpolling_timeout_ms, 12000)
            self.assertEqual(result.get_updates_buf, "next-cursor")
            self.assertEqual(sync.load(), "old-cursor", "client must not advance cursor")

    async def test_long_poll_timeout_is_capped_at_35_seconds(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(1)
            return response({"ret": 0, "longpolling_timeout_ms": 999999})

        with tempfile.TemporaryDirectory() as temp:
            async with ILinkClient(
                config(), transport=httpx.MockTransport(handler), credential_store=make_store(temp)
            ) as client:
                result = await client.get_updates()
                self.assertEqual(result.longpolling_timeout_ms, DEFAULT_LONG_POLL_TIMEOUT_MS)
                self.assertEqual(client._next_long_poll_timeout_ms, 35_000)

    async def test_long_poll_cancellation(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            started.set()
            await release.wait()
            return response({"ret": 0})

        with tempfile.TemporaryDirectory() as temp:
            async with ILinkClient(
                config(), transport=httpx.MockTransport(handler), credential_store=make_store(temp)
            ) as client:
                abort = asyncio.Event()
                task = asyncio.create_task(client.get_updates(abort_signal=abort))
                await asyncio.wait_for(started.wait(), 1)
                abort.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)

    async def test_get_updates_minus_14_is_session_expired(self):
        transport = httpx.MockTransport(lambda r: response({"ret": -14, "errcode": -14}))
        with tempfile.TemporaryDirectory() as temp:
            async with ILinkClient(config(), transport=transport, credential_store=make_store(temp)) as client:
                with self.assertRaises(Exception) as raised:
                    await client.get_updates(retries=0)
                self.assertEqual(raised.exception.kind, "session_expired")

    async def test_get_updates_retries_transient_errors(self):
        calls = []

        def handler(request):
            calls.append(1)
            if len(calls) == 1:
                return response({}, status=503)
            return response({"ret": 0, "get_updates_buf": "ok"})

        with tempfile.TemporaryDirectory() as temp:
            async with ILinkClient(config(), transport=httpx.MockTransport(handler), credential_store=make_store(temp)) as client:
                result = await client.get_updates(retries=1, backoff_seconds=0)
            self.assertEqual(len(calls), 2)
            self.assertEqual(result.get_updates_buf, "ok")

    async def test_http_redirects_are_not_followed(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(302, headers={"Location": "https://evil.test/"})

        with tempfile.TemporaryDirectory() as temp:
            async with ILinkClient(config(), transport=httpx.MockTransport(handler), credential_store=make_store(temp)) as client:
                with self.assertRaises(Exception) as raised:
                    await client.get_updates(retries=0)
                self.assertEqual(raised.exception.kind, "http")
                self.assertEqual(len(calls), 1)

    async def test_response_size_limit(self):
        transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 100))
        cfg = ILinkClientConfig(resolver=public_resolver, max_response_bytes=10)
        with tempfile.TemporaryDirectory() as temp:
            async with ILinkClient(cfg, transport=transport, credential_store=make_store(temp)) as client:
                with self.assertRaises(Exception) as raised:
                    await client.get_updates(retries=0)
                self.assertEqual(raised.exception.kind, "response_too_large")


class SendTests(unittest.IsolatedAsyncioTestCase):
    async def _send(self, reply, *, handler=None):
        transport = httpx.MockTransport(handler or (lambda request: reply))
        with tempfile.TemporaryDirectory() as temp:
            async with ILinkClient(config(), transport=transport, credential_store=make_store(temp)) as client:
                return await client.send_text(
                    "user-2",
                    "hello",
                    context_token="context-secret",
                    client_id="client-1",
                    run_id="run-1",
                )

    async def test_text_payload_and_success(self):
        requests = []

        def handler(request):
            requests.append(request)
            return response({"ret": 0, "message_id": 18446744073709551615})

        result = await self._send(None, handler=handler)
        self.assertEqual(result.status, SendStatus.DELIVERED)
        self.assertEqual(result.message_id, "18446744073709551615")
        body = json.loads(requests[0].content)
        msg = body["msg"]
        self.assertEqual(msg["message_type"], 2)
        self.assertEqual(msg["message_state"], 2)
        self.assertEqual(msg["item_list"], [{"type": 1, "text_item": {"text": "hello"}}])
        self.assertEqual(msg["context_token"], "context-secret")
        self.assertEqual(msg["client_id"], "client-1")
        self.assertEqual(msg["run_id"], "run-1")
        self.assertNotIn("context-secret", repr(result))

    async def test_minus_two_returns_pending_refresh(self):
        result = await self._send(response({"ret": -2, "errcode": -2}))
        self.assertEqual(result.status, SendStatus.PENDING_REFRESH)

    async def test_minus_14_returns_session_expired(self):
        result = await self._send(response({"ret": 0, "errcode": -14}))
        self.assertEqual(result.status, SendStatus.SESSION_EXPIRED)

    async def test_explicit_rejection(self):
        result = await self._send(response({"ret": 7, "errmsg": "do not log me"}))
        self.assertEqual(result.status, SendStatus.REJECTED)

    async def test_unknown_result_is_uncertain(self):
        result = await self._send(response({"message_id": "maybe"}))
        self.assertEqual(result.status, SendStatus.UNCERTAIN)

    async def test_empty_proto3_json_ok_is_delivered(self):
        result = await self._send(response({}))
        self.assertEqual(result.status, SendStatus.DELIVERED)
        self.assertEqual(result.ret, 0)
        self.assertEqual(result.errcode, 0)
        self.assertIsNone(result.message_id)

    async def test_proto3_message_id_without_ret_is_delivered(self):
        for payload, expected_id in (
            ({"message_id": 18446744073709551615}, "18446744073709551615"),
            ({"message_id": "7412345678901234567"}, "7412345678901234567"),
            ({"message_id": "7412345678901234567", "errmsg": ""}, "7412345678901234567"),
        ):
            with self.subTest(payload=payload):
                result = await self._send(response(payload))
                self.assertEqual(result.status, SendStatus.DELIVERED)
                self.assertEqual(result.message_id, expected_id)
                self.assertEqual(result.ret, 0)
                self.assertEqual(result.errcode, 0)

    async def test_proto3_omitted_status_fails_closed_on_invalid_or_unexpected_payloads(self):
        cases = (
            {"message_id": 0},
            {"message_id": "0"},
            {"message_id": ""},
            {"message_id": True},
            {"message_id": "7412345678901234567", "errmsg": "secret-error-body"},
            {"message_id": "7412345678901234567", "unexpected": "secret-val"},
            {"errmsg": "denied"},
            {"errmsg": ""},
            {"unexpected": "field"},
        )
        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertLogs("wechat_bridge.ilink_client", level="WARNING") as logs:
                    result = await self._send(response(payload))
                self.assertEqual(result.status, SendStatus.UNCERTAIN)
                self.assertEqual(result.reason, "server omitted delivery status")
                joined = "\n".join(logs.output)
                self.assertNotIn("secret-error-body", joined)
                self.assertNotIn("secret-val", joined)

    async def test_malformed_response_is_uncertain(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, content=b"not-json")
        )
        with tempfile.TemporaryDirectory() as temp:
            async with ILinkClient(config(), transport=transport, credential_store=make_store(temp)) as client:
                result = await client.send_text("user", "text", context_token="ctx")
        self.assertEqual(result.status, SendStatus.UNCERTAIN)

    async def test_transport_failure_is_uncertain(self):
        def handler(request):
            raise httpx.ConnectError("secret in exception", request=request)

        result = await self._send(None, handler=handler)
        self.assertEqual(result.status, SendStatus.UNCERTAIN)
        self.assertNotIn("secret", result.reason)

    async def test_typing_is_best_effort(self):
        calls = []

        def handler(request):
            calls.append(urlsplit(str(request.url)).path)
            if request.url.path.endswith("sendtyping"):
                return response({}, status=503)
            return response({"ret": 0, "message_id": "1"})

        with tempfile.TemporaryDirectory() as temp:
            async with ILinkClient(config(), transport=httpx.MockTransport(handler), credential_store=make_store(temp)) as client:
                result = await client.send_text(
                    "user", "text", context_token="ctx", typing_ticket="ticket-secret"
                )
        self.assertEqual(result.status, SendStatus.DELIVERED)
        self.assertEqual(calls.count("/ilink/bot/sendtyping"), 2)
        self.assertNotIn("ticket-secret", repr(result))

    async def test_missing_context_token_rejected_locally(self):
        with tempfile.TemporaryDirectory() as temp:
            async with ILinkClient(config(), transport=httpx.MockTransport(lambda r: response({})), credential_store=make_store(temp)) as client:
                with self.assertRaises(ValueError):
                    await client.send_text("user", "text", context_token="")
