"""Offline tests for WeChat active alerting (ChannelAlertStore + SSRF-safe webhook)."""

from __future__ import annotations

import _bootstrap  # noqa: F401

import asyncio
import copy
import json
import logging
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
_GW_DIR = str(REPO_ROOT / "gadget-gateway")
if _GW_DIR not in sys.path:
    sys.path.insert(0, _GW_DIR)

import httpx

from channel_alerts import ChannelAlertStore, default_alert_db_path
from wechat_bridge.models import Credentials
from wechat_bridge.security import CredentialStore, SecurityError
from wechat_bridge.service import WeChatService, _run_readonly_check
from wechat_bridge.service_config import (
    WeChatAccountConfig,
    WeChatGatewayConfig,
    load_wechat_config,
    validate_alert_webhook_url,
)

TEMPLATE_PATH = REPO_ROOT / "wechat-bridge" / "config.template.json"


def _public_resolver(host: str, port: int):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _private_resolver(host: str, port: int):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]


def _link_local_resolver(host: str, port: int):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]


def _fake_ip_resolver(host: str, port: int):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.42", port))]


class AlertWebhookConfigValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.template = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))

    def _load(self, data: dict) -> WeChatGatewayConfig:
        with tempfile.TemporaryDirectory(prefix="wechat-alert-cfg-") as folder:
            path = Path(folder) / "config.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return load_wechat_config(path)

    def test_template_defaults_are_fail_closed(self) -> None:
        cfg = load_wechat_config(TEMPLATE_PATH)
        self.assertIsNone(cfg.alert_webhook_url)
        self.assertEqual(cfg.alert_webhook_timeout_sec, 10.0)

    def test_accepts_valid_https_public_webhook_with_path_and_query(self) -> None:
        url = "https://hooks.example.com/services/T1/B2/secret-path?key=abc"
        with patch(
            "wechat_bridge.security.resolve_public_addresses",
            return_value=["93.184.216.34"],
        ):
            data = copy.deepcopy(self.template)
            data["alert_webhook_url"] = url
            data["alert_webhook_timeout_sec"] = 5.5
            cfg = self._load(data)
        self.assertEqual(cfg.alert_webhook_url, url)
        self.assertEqual(cfg.alert_webhook_timeout_sec, 5.5)

    def test_rejects_unsafe_webhook_urls_without_leaking_url(self) -> None:
        bad_urls = (
            "http://hooks.example.com/secret-token-123",
            "https://user:superpass@hooks.example.com/hook",
            "https://hooks.example.com:8443/hook",
            "https://hooks.example.com/hook#fragment",
            "https://127.0.0.1/hook",
            "https://10.0.0.1/hook",
            "https://172.16.0.1/hook",
            "https://192.168.1.1/hook",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/hook",
            "https://127.1/hook",
            "https://2130706433/hook",
            "https://hooks.example.com./hook",
            "https://hooks.example.com/hook\r\nX-Inject: 1",
        )
        for bad in bad_urls:
            with self.subTest(url=bad):
                with self.assertRaises((ValueError, SecurityError)) as ctx:
                    validate_alert_webhook_url(bad, resolver=_public_resolver)
                msg = str(ctx.exception)
                self.assertNotIn("secret-token-123", msg)
                self.assertNotIn("superpass", msg)

    def test_rejects_dns_resolving_to_private_or_link_local_ips(self) -> None:
        for resolver in (_private_resolver, _link_local_resolver):
            with self.assertRaises(SecurityError):
                validate_alert_webhook_url(
                    "https://rebind.example.com/webhook",
                    resolver=resolver,
                )

    def test_fake_ip_dns_opt_in_behavior(self) -> None:
        url = "https://hooks.example.com/alert"
        with self.assertRaises(SecurityError):
            validate_alert_webhook_url(url, resolver=_fake_ip_resolver, allow_fake_ip_dns=False)
        self.assertEqual(
            validate_alert_webhook_url(url, resolver=_fake_ip_resolver, allow_fake_ip_dns=True),
            url,
        )

    def test_rejects_invalid_timeout_values(self) -> None:
        for bad in (0, -1, 61, True, False, "bad", float("nan")):
            with self.subTest(timeout=bad):
                data = copy.deepcopy(self.template)
                data["alert_webhook_timeout_sec"] = bad
                with self.assertRaises(ValueError):
                    self._load(data)


class WeChatServiceAlertsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="wechat-svc-alerts-")
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.services: list[WeChatService] = []

        self._dns_patch = patch(
            "wechat_bridge.security.resolve_public_addresses",
            return_value=["93.184.216.34"],
        )
        self._dns_patch.start()
        self.addCleanup(self._dns_patch.stop)

    async def asyncTearDown(self) -> None:
        for svc in self.services:
            await svc.shutdown()

    def _make_service(
        self,
        *,
        ilink_handler,
        webhook_url: str | None = None,
        webhook_handler=None,
        webhook_resolver=None,
        on_alert=None,
        stale_grace_sec: int = 0,
        poll_fail_alert_sec: int = 30,
    ) -> WeChatService:
        cred_dir = self.root / "creds"
        CredentialStore(cred_dir / "wechat1").save(
            Credentials(
                token="ilink-secret-token-xyz",
                bot_id="bot-1",
                user_id="owner-1",
                baseurl="https://ilinkai.weixin.qq.com",
            )
        )
        cfg = WeChatGatewayConfig(
            turn_db=str(self.root / "turns.sqlite3"),
            state_file=str(self.root / "state" / "sessions.json"),
            credential_dir=str(cred_dir),
            inbox_dir=str(self.root / "inbox"),
            token_stale_grace_sec=stale_grace_sec,
            poll_fail_alert_sec=poll_fail_alert_sec,
            alert_webhook_url=webhook_url,
            alert_webhook_timeout_sec=2.0,
            accounts=(
                WeChatAccountConfig(
                    name="wechat1",
                    muse_account="muse-acct-1",
                    socket_path=str(self.root / "muse.sock"),
                    systemd_unit="musegadget@muse-acct-1.service",
                    allowed_user_ids=frozenset({"owner-1"}),
                ),
            ),
        )
        svc = WeChatService(
            cfg,
            transports={"wechat1": httpx.MockTransport(ilink_handler)},
            on_alert=on_alert,
            webhook_transport=(
                httpx.MockTransport(webhook_handler) if webhook_handler is not None else None
            ),
            webhook_resolver=webhook_resolver,
        )
        svc.initialize()
        self.services.append(svc)
        return svc

    async def test_session_expired_poll_failed_and_recovered_persist_and_webhook(self) -> None:
        webhook_requests: list[tuple[str, dict]] = []
        user_callbacks: list[tuple[str, str, str]] = []
        poll_step = {"count": 0}
        webhook_secret_url = "https://hooks.example.com/services/T1/B2/SUPER_SECRET_WEBHOOK_KEY"

        def ilink_handler(request: httpx.Request) -> httpx.Response:
            poll_step["count"] += 1
            step = poll_step["count"]
            if step == 1:
                # -14 session expired (stale_grace_sec=0 -> immediate "expired" alert)
                return httpx.Response(200, json={"ret": -14, "errcode": -14, "errmsg": "expired"})
            if step == 2:
                # Recovery on HTTP 200
                return httpx.Response(200, json={"ret": 0, "msgs": [], "get_updates_buf": "c1"})
            if step in (3, 4):
                # Continuous poll failures (HTTP 500 -> ILinkError)
                return httpx.Response(500, json={"ret": -1, "errmsg": "server error"})
            # Final recovery -> stop polling once user_cb observes the 4th alert
            return httpx.Response(200, json={"ret": 0, "msgs": [], "get_updates_buf": f"c{step}"})

        def webhook_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            webhook_requests.append((str(request.url), body))
            return httpx.Response(200, json={"ok": True})

        def user_cb(acct: str, ev: str, detail: str) -> None:
            user_callbacks.append((acct, ev, detail))
            if len(user_callbacks) >= 4:
                svc.stop_event.set()

        svc = self._make_service(
            ilink_handler=ilink_handler,
            webhook_url=webhook_secret_url,
            webhook_handler=webhook_handler,
            webhook_resolver=_public_resolver,
            on_alert=user_cb,
            stale_grace_sec=0,
            poll_fail_alert_sec=30,
        )
        runtime = svc.runtimes["muse-acct-1"]

        # Drive poll_fail_alert_sec transition quickly without real sleeps.
        fake_now = {"t": 1000.0}
        orig_note_poll_error = runtime.alert_tracker.note_poll_error

        def fast_note_poll_error(*, now=None):
            res = orig_note_poll_error(now=fake_now["t"])
            fake_now["t"] += 40.0
            return res

        with (
            patch.object(runtime.alert_tracker, "note_poll_error", side_effect=fast_note_poll_error),
            patch("wechat_bridge.service.POLL_ERROR_BACKOFF_SECONDS", 0.001),
            patch.object(runtime.client, "get_updates", wraps=runtime.client.get_updates),
        ):
            # Override retries=0 inside _poll by patching ILinkClient.get_updates defaults via wrapper
            orig_get_updates = runtime.client.get_updates

            async def _no_retry_get_updates(cursor, **kw):
                kw["retries"] = 0
                kw["backoff_seconds"] = 0.0
                return await orig_get_updates(cursor, **kw)

            with patch.object(runtime.client, "get_updates", side_effect=_no_retry_get_updates):
                await asyncio.wait_for(svc._poll(runtime), timeout=5.0)

        await svc.wait_pending_alerts()

        # Verify ChannelAlertStore persisted all 4 transitions in sibling alert DB.
        alert_db_path = Path(default_alert_db_path(svc.cfg.turn_db))
        self.assertTrue(alert_db_path.is_file())
        with ChannelAlertStore(alert_db_path) as reader:
            rows = reader.list_undelivered("telegram", limit=20)
        self.assertEqual(
            [r["event"] for r in rows],
            ["session_expired", "recovered", "poll_failed", "recovered"],
        )
        for row in rows:
            self.assertEqual(row["source_channel"], "wechat")
            self.assertEqual(row["account"], "muse-acct-1")
            self.assertIn("[wechat1]", row["detail"])
            self.assertNotIn("ilink-secret-token-xyz", row["detail"])
            self.assertNotIn("SUPER_SECRET_WEBHOOK_KEY", row["detail"])

        # Verify webhook received secret-free JSON payloads for every transition.
        self.assertEqual(len(webhook_requests), 4)
        self.assertEqual(
            [body["event"] for _, body in webhook_requests],
            ["session_expired", "recovered", "poll_failed", "recovered"],
        )
        for url, body in webhook_requests:
            self.assertEqual(url, webhook_secret_url)
            self.assertEqual(set(body.keys()), {"channel", "account", "event", "detail", "ts"})
            self.assertEqual(body["channel"], "wechat")
            self.assertEqual(body["account"], "muse-acct-1")
            self.assertIsInstance(body["ts"], (int, float))
            raw_json = json.dumps(body)
            self.assertNotIn("ilink-secret-token-xyz", raw_json)
            self.assertNotIn("SUPER_SECRET_WEBHOOK_KEY", raw_json)

        # Verify user on_alert callback also fired.
        self.assertEqual(
            [ev for _, ev, _ in user_callbacks],
            ["expired", "recovered", "poll_failing", "recovered"],
        )

    async def test_webhook_errors_redirects_timeouts_and_dns_rebind_never_crash_or_leak(
        self,
    ) -> None:
        secret_url = "https://hooks.example.com/webhook/SECRET_TOKEN_999"

        cases = [
            ("redirect", lambda req: httpx.Response(302, headers={"Location": "http://127.0.0.1/steal"})),
            ("http_500", lambda req: httpx.Response(500, text="internal secret error body")),
            ("connect_error", lambda req: (_ for _ in ()).throw(httpx.ConnectError(f"failed {secret_url}"))),
            ("timeout", lambda req: (_ for _ in ()).throw(httpx.ReadTimeout(f"timeout {secret_url}"))),
        ]
        for label, handler in cases:
            with self.subTest(case=label):
                svc = self._make_service(
                    ilink_handler=lambda req: httpx.Response(200, json={"ret": 0}),
                    webhook_url=secret_url,
                    webhook_handler=handler,
                    webhook_resolver=_public_resolver,
                )
                with self.assertLogs("wechat_bridge.service", level=logging.WARNING) as cm:
                    await svc._emit_alert("wechat1", "expired", "iLink session expired")
                    await svc.wait_pending_alerts()
                joined_logs = "\n".join(cm.output)
                self.assertNotIn("SECRET_TOKEN_999", joined_logs)
                self.assertNotIn("127.0.0.1/steal", joined_logs)
                self.assertNotIn("internal secret error body", joined_logs)

        # DNS rebinding at send time (previously public, now resolves to 127.0.0.1): must block send!
        sent_after_rebind = []

        def record_webhook(req: httpx.Request) -> httpx.Response:
            sent_after_rebind.append(req)
            return httpx.Response(200)

        svc = self._make_service(
            ilink_handler=lambda req: httpx.Response(200, json={"ret": 0}),
            webhook_url=secret_url,
            webhook_handler=record_webhook,
            webhook_resolver=_private_resolver,
        )
        # Stop the class-level DNS mock so real resolve_public_addresses evaluates _private_resolver.
        self._dns_patch.stop()
        try:
            with self.assertLogs("wechat_bridge.service", level=logging.WARNING) as cm:
                await svc._emit_alert("wechat1", "expired", "iLink session expired")
                await svc.wait_pending_alerts()
            self.assertEqual(sent_after_rebind, [])
            self.assertNotIn("SECRET_TOKEN_999", "\n".join(cm.output))
        finally:
            self._dns_patch.start()

    async def test_prepare_webhook_request_pins_dns_ip_and_sni(self) -> None:
        svc = self._make_service(
            ilink_handler=lambda req: httpx.Response(200, json={"ret": 0}),
            webhook_url="https://hooks.example.com/notify?v=1",
            webhook_handler=None,  # production path: no injected transport -> pins IP
            webhook_resolver=_public_resolver,
        )
        pinned_url, headers, extensions = svc._prepare_webhook_request(
            "https://hooks.example.com/notify?v=1"
        )
        self.assertEqual(pinned_url, "https://93.184.216.34/notify?v=1")
        self.assertEqual(headers["Host"], "hooks.example.com")
        self.assertEqual(extensions, {"sni_hostname": "hooks.example.com"})

    async def test_readonly_check_does_not_create_alert_db(self) -> None:
        cred_dir = self.root / "ro-creds"
        CredentialStore(cred_dir / "wechat1").save(
            Credentials(
                token="ilink-ro-secret",
                bot_id="bot-ro",
                user_id="owner-ro",
                baseurl="https://ilinkai.weixin.qq.com",
            )
        )
        turn_db = self.root / "ro-turns.sqlite3"
        cfg = WeChatGatewayConfig(
            turn_db=str(turn_db),
            state_file=str(self.root / "ro-state" / "sessions.json"),
            credential_dir=str(cred_dir),
            inbox_dir=str(self.root / "ro-inbox"),
            alert_webhook_url="https://hooks.example.com/ro-secret",
            accounts=(
                WeChatAccountConfig(
                    name="wechat1",
                    muse_account="muse-ro",
                    socket_path=str(self.root / "muse-ro.sock"),
                    systemd_unit="musegadget@muse-ro.service",
                ),
            ),
        )
        rc = _run_readonly_check(cfg)
        self.assertEqual(rc, 0)
        self.assertFalse(Path(default_alert_db_path(turn_db)).exists())


if __name__ == "__main__":
    unittest.main()
