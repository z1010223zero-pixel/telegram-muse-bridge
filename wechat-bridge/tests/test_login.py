from __future__ import annotations

import _bootstrap  # noqa: F401

import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from wechat_bridge.ilink_client import ILinkClientConfig
from wechat_bridge.login import (
    EXIT_ABORTED,
    EXIT_API,
    EXIT_SECURITY,
    EXIT_TIMEOUT,
    LoginError,
    credential_directory,
    main,
    run_login,
    select_account,
)
from wechat_bridge.models import Credentials, ILinkError, QRCode, QRStatus, QRStatusValue
from wechat_bridge.security import CredentialStore
from wechat_bridge.service_config import (
    WeChatAccountConfig,
    WeChatGatewayConfig,
    load_wechat_config,
)

BASE = "https://ilinkai.weixin.qq.com"
TOKEN = "super-secret-token"
PIN = "739182"
QR_ID = "qr-safe-id"
IMAGE_SECRET = "image-query-secret"


def account(name: str) -> WeChatAccountConfig:
    return WeChatAccountConfig(
        name=name,
        muse_account=f"muse-{name}",
        socket_path=f"/tmp/{name}.sock",
        systemd_unit=f"wechat-{name}.service",
    )


def gateway(root: str) -> WeChatGatewayConfig:
    return WeChatGatewayConfig(
        turn_db=str(Path(root) / "turn.db"),
        state_file=str(Path(root) / "state.json"),
        credential_dir=str(Path(root) / "credentials"),
        inbox_dir=str(Path(root) / "inbox"),
        accounts=(account("alice"), account("bob")),
    )


def write_config(root: str) -> Path:
    value = {
        "turn_db": str(Path(root) / "turn.db"),
        "state_file": str(Path(root) / "state.json"),
        "credential_dir": str(Path(root) / "credentials"),
        "inbox_dir": str(Path(root) / "inbox"),
        "accounts": [
            {
                "name": name,
                "muse_account": f"muse-{name}",
                "socket_path": str(Path(root) / f"{name}.sock"),
                "systemd_unit": f"wechat-{name}.service",
            }
            for name in ("alice", "bob")
        ],
    }
    path = Path(root) / "config.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def credentials(token: str = TOKEN) -> Credentials:
    return Credentials(token, "bot-1", "user-1", BASE, "2026-12-16T00:00:00+00:00")


class FakeClient:
    def __init__(self, **kwargs) -> None:
        self.config = kwargs["config"]
        self.credential_store = kwargs["credential_store"]
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self, client: FakeClient, *, session_key: str, replies=None) -> None:
        self.client = client
        self.session_key = session_key
        self.replies = list(replies if replies is not None else [QRStatusValue.CONFIRMED])
        self.start_args = None
        self.poll_args = []

    async def start(self, local_token_list=None) -> QRCode:
        self.start_args = local_token_list
        return QRCode(QR_ID, f"{BASE}/qr?signature={IMAGE_SECRET}&x=1")

    async def poll(self, verify_code=None, *, abort_signal=None) -> QRStatus:
        self.poll_args.append(verify_code)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status = reply
        return QRStatus(
            status,
            credentials=credentials() if status == QRStatusValue.CONFIRMED else None,
            already_bound=status == QRStatusValue.BINDED_REDIRECT,
        )


class HangingSession(FakeSession):
    async def poll(self, verify_code=None, *, abort_signal=None) -> QRStatus:
        self.poll_args.append(verify_code)
        if abort_signal is not None:
            abort_signal.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_account_selection_is_exact_and_safe(self):
        config = gateway("/tmp/example")
        self.assertEqual(select_account(config, "bob"), config.accounts[1])
        for name in ("missing", "", "../alice", "alice/bob", "..", "alice\\bob"):
            with self.subTest(name=name), self.assertRaises(LoginError):
                select_account(config, name)
        duplicate = replace(config, accounts=(account("alice"), account("alice")))
        with self.assertRaises(LoginError):
            select_account(duplicate, "alice")

    async def test_credential_directories_are_isolated_per_account(self):
        with tempfile.TemporaryDirectory() as temp:
            config_path = write_config(temp)
            clients = []

            def factory(**kwargs):
                client = FakeClient(**kwargs)
                clients.append(client)
                return client

            for name in ("alice", "bob"):
                session = FakeSession(
                    None,
                    session_key=name,
                    replies=[QRStatusValue.CONFIRMED],
                )
                saved = await run_login(
                    config_path,
                    name,
                    client_factory=factory,
                    session_factory=lambda client, session_key: session,
                    output=lambda message: None,
                )
                self.assertEqual(saved.token, TOKEN)
                expected = Path(temp) / "credentials" / name
                self.assertEqual(clients[-1].credential_store.state_dir, expected)
                self.assertTrue((expected / "credentials.json").is_file())
                self.assertEqual(session.session_key, name)
                self.assertTrue(clients[-1].closed)
            self.assertNotEqual(clients[0].credential_store.path, clients[1].credential_store.path)
            self.assertFalse((Path(temp) / "credentials" / "credentials.json").exists())

    async def test_pin_redirect_and_confirmed_persistence_without_secret_leakage(self):
        with tempfile.TemporaryDirectory() as temp:
            config_path = write_config(temp)
            output = []
            pin_prompts = []

            async def pin_callback(prompt):
                pin_prompts.append(prompt)
                return PIN

            session = FakeSession(
                None,
                session_key="alice",
                replies=[
                    QRStatusValue.NEED_VERIFYCODE,
                    QRStatusValue.SCANED_BUT_REDIRECT,
                    QRStatusValue.CONFIRMED,
                ],
            )
            saved = await run_login(
                config_path,
                "alice",
                client_factory=lambda **kwargs: FakeClient(**kwargs),
                session_factory=lambda client, session_key: session,
                pin_callback=pin_callback,
                output=output.append,
                poll_interval_seconds=0,
            )
            text = "\n".join(output)
            self.assertEqual(saved.token, TOKEN)
            self.assertEqual(pin_prompts, ["请输入微信登录 PIN（1-12 位数字，不会回显）："])
            self.assertEqual(session.poll_args, [None, PIN, None])
            self.assertEqual(session.start_args, [])
            self.assertIn(QR_ID, text)
            self.assertIn(BASE + "/qr", text)
            self.assertIn("安全跳转", text)
            self.assertIn("登录成功", text)
            for secret in (TOKEN, PIN, IMAGE_SECRET):
                self.assertNotIn(secret, text)
            store = CredentialStore(credential_directory(load_wechat_config(config_path).credential_dir, account("alice")))
            self.assertEqual(store.load().token, TOKEN)

    async def test_existing_credentials_are_scoped_to_selected_account(self):
        with tempfile.TemporaryDirectory() as temp:
            config_path = write_config(temp)
            config = load_wechat_config(config_path)
            bob_store = CredentialStore(credential_directory(config.credential_dir, account("bob")))
            bob_store.save(credentials("bob-token"))
            session = FakeSession(None, session_key="alice")
            await run_login(
                config_path,
                "alice",
                client_factory=lambda **kwargs: FakeClient(**kwargs),
                session_factory=lambda client, session_key: session,
                output=lambda message: None,
            )
            self.assertEqual(session.start_args, [])
            self.assertEqual(bob_store.load().token, "bob-token")
            alice_store = CredentialStore(credential_directory(config.credential_dir, account("alice")))
            self.assertEqual(alice_store.load().token, TOKEN)

    async def test_expired_and_blocked_are_terminal_failures(self):
        for status, kind in (
            (QRStatusValue.EXPIRED, "expired"),
            (QRStatusValue.VERIFY_CODE_BLOCKED, "verify_code_blocked"),
        ):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temp:
                session = FakeSession(None, session_key="alice", replies=[status])
                with self.assertRaises(LoginError) as raised:
                    await run_login(
                        write_config(temp),
                        "alice",
                        client_factory=lambda **kwargs: FakeClient(**kwargs),
                        session_factory=lambda client, session_key: session,
                        output=lambda message: None,
                    )
                self.assertEqual(raised.exception.kind, kind)
                self.assertNotEqual(raised.exception.exit_code, 0)

    async def test_security_and_api_failures_are_nonzero_and_sanitized(self):
        for error, code in (
            (ILinkError("security", "unsafe secret=" + TOKEN), EXIT_SECURITY),
            (ILinkError("api_error", "failed secret=" + TOKEN), EXIT_API),
        ):
            with self.subTest(kind=error.kind), tempfile.TemporaryDirectory() as temp:
                session = FakeSession(None, session_key="alice", replies=[error])
                with self.assertRaises(LoginError) as raised:
                    await run_login(
                        write_config(temp),
                        "alice",
                        client_factory=lambda **kwargs: FakeClient(**kwargs),
                        session_factory=lambda client, session_key: session,
                        output=lambda message: None,
                    )
                self.assertEqual(raised.exception.exit_code, code)
                self.assertNotIn(TOKEN, raised.exception.message)

    async def test_binded_redirect_reuses_only_valid_local_credentials(self):
        with tempfile.TemporaryDirectory() as temp:
            config_path = write_config(temp)
            config = load_wechat_config(config_path)
            store = CredentialStore(credential_directory(config.credential_dir, account("alice")))
            store.save(credentials())
            output = []
            result = await run_login(
                config_path,
                "alice",
                client_factory=lambda **kwargs: FakeClient(**kwargs),
                session_factory=lambda client, session_key: FakeSession(
                    None, session_key=session_key, replies=[QRStatusValue.BINDED_REDIRECT]
                ),
                output=output.append,
            )
            self.assertEqual(result.token, TOKEN)
            self.assertIn("已有凭据", "\n".join(output))

        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(LoginError) as raised:
                await run_login(
                    write_config(temp),
                    "alice",
                    client_factory=lambda **kwargs: FakeClient(**kwargs),
                    session_factory=lambda client, session_key: FakeSession(
                        None, session_key=session_key, replies=[QRStatusValue.BINDED_REDIRECT]
                    ),
                    output=lambda message: None,
                )
            self.assertEqual(raised.exception.kind, "already_bound")

    async def test_timeout_bounds_polling_and_closes_client(self):
        with tempfile.TemporaryDirectory() as temp:
            client = FakeClient(config=ILinkClientConfig(), credential_store=None)
            with self.assertRaises(LoginError) as raised:
                await run_login(
                    write_config(temp),
                    "alice",
                    timeout_seconds=0.02,
                    client_factory=lambda **kwargs: client,
                    session_factory=lambda client, session_key: HangingSession(
                        client, session_key=session_key
                    ),
                    output=lambda message: None,
                )
            self.assertEqual(raised.exception.exit_code, EXIT_TIMEOUT)
            self.assertTrue(client.closed)

    async def test_abort_interrupts_poll_and_preabort_skips_start(self):
        with tempfile.TemporaryDirectory() as temp:
            abort_signal = asyncio.Event()
            client = FakeClient(config=ILinkClientConfig(), credential_store=None)
            session = HangingSession(client, session_key="alice")
            with self.assertRaises(LoginError) as raised:
                await run_login(
                    write_config(temp),
                    "alice",
                    abort_signal=abort_signal,
                    client_factory=lambda **kwargs: client,
                    session_factory=lambda client, session_key: session,
                    output=lambda message: None,
                )
            self.assertEqual(raised.exception.exit_code, EXIT_ABORTED)
            self.assertTrue(client.closed)

            abort_signal = asyncio.Event()
            abort_signal.set()
            with self.assertRaises(LoginError) as raised:
                await run_login(
                    write_config(temp),
                    "alice",
                    abort_signal=abort_signal,
                    client_factory=lambda **kwargs: self.fail("client must not be created"),
                    output=lambda message: None,
                )
            self.assertEqual(raised.exception.exit_code, EXIT_ABORTED)

    async def test_invalid_pin_is_not_reported_or_persisted(self):
        with tempfile.TemporaryDirectory() as temp:
            output = []

            async def pin_callback(prompt):
                return "not-a-pin-" + TOKEN

            with self.assertRaises(LoginError) as raised:
                await run_login(
                    write_config(temp),
                    "alice",
                    client_factory=lambda **kwargs: FakeClient(**kwargs),
                    session_factory=lambda client, session_key: FakeSession(
                        None, session_key=session_key, replies=[QRStatusValue.NEED_VERIFYCODE]
                    ),
                    pin_callback=pin_callback,
                    output=output.append,
                )
            self.assertEqual(raised.exception.kind, "pin")
            self.assertNotIn(TOKEN, "\n".join(output) + raised.exception.message)
            self.assertFalse((Path(temp) / "credentials" / "alice" / "credentials.json").exists())


class CliTests(unittest.TestCase):
    def test_main_passes_arguments_and_returns_success(self):
        with patch("wechat_bridge.login.run_login", new=AsyncMock(return_value=credentials())) as run:
            self.assertEqual(main(["--config", "config.json", "--account", "alice", "--timeout-seconds", "9"]), 0)
        run.assert_awaited_once_with("config.json", "alice", timeout_seconds=9.0)

    def test_main_returns_login_error_code_without_secret(self):
        error = LoginError("api", "iLink 接口请求失败，请稍后重试。", EXIT_API)
        stderr = io.StringIO()
        with patch("wechat_bridge.login.run_login", new=AsyncMock(side_effect=error)), redirect_stderr(stderr):
            self.assertEqual(main(["--config", "config.json", "--account", "alice"]), EXIT_API)
        self.assertIn("错误", stderr.getvalue())
        self.assertNotIn(TOKEN, stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
