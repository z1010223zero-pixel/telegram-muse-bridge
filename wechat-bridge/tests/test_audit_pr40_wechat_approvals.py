"""Unit tests for Track 0 (PR #40) Milestone M3 WeChat approval hardening."""

from __future__ import annotations

import _bootstrap  # noqa: F401

import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from muse_delivery import (
    STATE_APPROVAL_CONFIRMED,
    STATE_APPROVAL_UNKNOWN,
    STATE_WAITING_APPROVAL,
)
from runtime_lease import LeaseTimeoutError
from wechat_bridge.models import Credentials
from wechat_bridge.security import CredentialStore
from wechat_bridge.service import WeChatService
from wechat_bridge.service_config import WeChatAccountConfig, WeChatGatewayConfig

BASE = "https://ilinkai.weixin.qq.com"
FAKE_VM_SHA = "a" * 64


def _make_service(
    root: Path,
    *,
    global_enable_native: bool = False,
    global_notify_native: bool = False,
    global_screenshots: bool = False,
    accounts: tuple[WeChatAccountConfig, ...] | None = None,
) -> WeChatService:
    cred_dir = root / "creds"
    if accounts is None:
        accounts = (
            WeChatAccountConfig(
                name="alice",
                muse_account="muse-alice",
                socket_path=str(root / "muse.sock"),
                systemd_unit="musegadget-alice.service",
                web_wake_profile="muse-wake-alice",
                web_wake_vm_sha256=FAKE_VM_SHA,
            ),
        )
    for idx, acct in enumerate(accounts, start=1):
        CredentialStore(cred_dir / acct.name).save(
            Credentials(f"bot-secret-{idx}", f"bot-{idx}", f"owner-{idx}", BASE)
        )
    cfg = WeChatGatewayConfig(
        turn_db=str(root / "turns.sqlite3"),
        state_file=str(root / "state.json"),
        credential_dir=str(cred_dir),
        inbox_dir=str(root / "inbox"),
        enable_native_approvals=global_enable_native,
        notify_native_approvals=global_notify_native,
        enable_browser_screenshots=global_screenshots,
        accounts=accounts,
    )
    svc = WeChatService(cfg)
    svc.initialize()
    return svc


class WeChatPR40ApprovalsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wechat-pr40-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        dns = patch(
            "wechat_bridge.security.resolve_public_addresses",
            return_value=["93.184.216.34"],
        )
        dns.start()
        self.addCleanup(dns.stop)

    async def test_item1_fetch_and_sync_preserves_telegram_callback_token(self):
        service = _make_service(self.root, global_enable_native=True)
        try:
            assert service.store is not None
            runtime = service.runtimes["muse-alice"]
            aid = "connector-attempt-a1b2c3d4e5f60001"
            rhash = "reqhash-tg-race-1"

            # Telegram creates/rotates token while send_message is in flight (card_message_id is None).
            row_tg, created_tg, raw_token = service.store.upsert_native_approval(
                account="muse-alice",
                native_approval_id=aid,
                request_hash=rhash,
                sanitized_summary="TG summary",
                channel="telegram",
                rotate_token=True,
            )
            self.assertTrue(created_tg)
            self.assertIsNotNone(raw_token)
            tg_token_hash = str(row_tg["callback_token_hash"])

            fake_pending = [
                {
                    "approval_id": aid,
                    "request_hash": rhash,
                    "session_id": "sess-1",
                    "connector": "gmail",
                    "action": "send",
                    "is_sensitive_payment": False,
                }
            ]

            with (
                patch(
                    "wechat_bridge.service.list_native_approvals",
                    new=AsyncMock(return_value={"ok": True, "pending": fake_pending}),
                ),
                patch.object(
                    service.store,
                    "upsert_native_approval",
                    wraps=service.store.upsert_native_approval,
                ) as upsert_spy,
            ):
                rows, err = await service._fetch_and_sync_native_approvals(runtime)
                self.assertEqual(err, "")
                self.assertIsNotNone(rows)
                self.assertEqual(len(rows), 1)
                upsert_spy.assert_called_once()
                self.assertIs(upsert_spy.call_args.kwargs.get("rotate_token"), False)

            # Token hash must be untouched so Telegram's in-flight card bind + tap succeed.
            bound = service.store.bind_native_approval_card(
                "muse-alice",
                aid,
                chat_id=12345,
                thread_id=None,
                message_id=999,
                expected_callback_token_hash=tg_token_hash,
            )
            self.assertTrue(bound)
            claimed, status = service.store.claim_native_approval_decision(
                account="muse-alice",
                callback_token=str(raw_token),
                chat_id=12345,
                thread_id=None,
                message_id=999,
                decision="allow_once",
                actor_id="tg:12345",
            )
            self.assertEqual(status, "claimed")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["native_approval_id"], aid)
        finally:
            await service.shutdown()

    async def test_item1_notify_approval_passes_rotate_token_false_and_preserves_hash(self):
        service = _make_service(self.root, global_enable_native=True, global_notify_native=True)
        try:
            assert service.store is not None
            runtime = service.runtimes["muse-alice"]
            aid = "connector-attempt-f0e1d2c3b4a50002"
            rhash = "reqhash-notify-race-2"

            row_tg, _, raw_token = service.store.upsert_native_approval(
                account="muse-alice",
                native_approval_id=aid,
                request_hash=rhash,
                sanitized_summary="TG pending summary",
                channel="telegram",
                rotate_token=True,
            )
            tg_token_hash = str(row_tg["callback_token_hash"])

            captured_on_approval = []

            class _StubDriver:
                def __init__(self, **kwargs):
                    captured_on_approval.append(kwargs.get("on_approval"))

                async def submit(self, text: str, **kwargs):
                    return True, "accepted"

                async def run(self):
                    cb = captured_on_approval[-1]
                    assert cb is not None
                    await cb(
                        {
                            "approval_id": aid,
                            "request_hash": rhash,
                            "connector": "calendar",
                            "action": "create_event",
                            "is_sensitive_payment": False,
                        }
                    )
                    return "finished"

                async def close_tracking(self):
                    return None

            with (
                patch.object(runtime.rt, "ensure_awake", new=AsyncMock(return_value=None)),
                patch("wechat_bridge.service.TurnDriver", new=_StubDriver),
                patch.object(
                    service.store,
                    "upsert_native_approval",
                    wraps=service.store.upsert_native_approval,
                ) as upsert_spy,
                patch.object(service.outbox, "publish", new=AsyncMock(return_value=True)),
            ):
                await service._process_batch(
                    runtime,
                    [
                        {
                            "event_id": "evt-notify-1",
                            "message_id": "msg-notify-1",
                            "from_user_id": "owner-1",
                            "text": "hello",
                            "voice_text": "",
                            "has_voice": False,
                            "has_media": False,
                            "media_paths": [],
                            "quoted_contexts": [],
                            "too_long": False,
                            "command": False,
                        }
                    ],
                )
                upsert_spy.assert_called_once()
                self.assertIs(upsert_spy.call_args.kwargs.get("rotate_token"), False)

            after = service.store.get_native_approval("muse-alice", aid)
            self.assertIsNotNone(after)
            self.assertEqual(after["callback_token_hash"], tg_token_hash)
            self.assertTrue(
                service.store.bind_native_approval_card(
                    "muse-alice",
                    aid,
                    chat_id=12345,
                    thread_id=None,
                    message_id=1001,
                    expected_callback_token_hash=tg_token_hash,
                )
            )
            claimed, status = service.store.claim_native_approval_decision(
                account="muse-alice",
                callback_token=str(raw_token),
                chat_id=12345,
                thread_id=None,
                message_id=1001,
                decision="allow_once",
                actor_id="tg:12345",
            )
            self.assertEqual(status, "claimed")
            self.assertIsNotNone(claimed)
        finally:
            await service.shutdown()

    async def test_item3_decide_approval_lease_timeout_before_cas_keeps_waiting(self):
        service = _make_service(self.root, global_enable_native=True)
        try:
            assert service.store is not None
            runtime = service.runtimes["muse-alice"]
            aid = "connector-attempt-1122334455667788"
            service.store.upsert_native_approval(
                account="muse-alice",
                native_approval_id=aid,
                request_hash="reqhash-lease-1",
                sanitized_summary="Approval summary",
                channel="wechat",
                rotate_token=False,
            )

            @asynccontextmanager
            async def _timeout_lease(*args, **kwargs):
                raise LeaseTimeoutError("busy lease")
                yield  # pragma: no cover

            with (
                patch.object(runtime.rt.lease_store, "hold_lease", side_effect=_timeout_lease),
                patch.object(
                    service.store,
                    "claim_native_approval_decision_by_id",
                    wraps=service.store.claim_native_approval_decision_by_id,
                ) as claim_spy,
                patch(
                    "wechat_bridge.service.submit_native_approval",
                    new=AsyncMock(),
                ) as submit_mock,
            ):
                reply = await service._cmd_decide_approval(
                    runtime,
                    user_id="owner-1",
                    decision="allow_once",
                    query="11223344",
                )

            self.assertIn("稍后重试", reply)
            claim_spy.assert_not_called()
            submit_mock.assert_not_called()
            row = service.store.get_native_approval("muse-alice", aid)
            self.assertIsNotNone(row)
            self.assertEqual(row["state"], STATE_WAITING_APPROVAL)
            self.assertIsNone(row["decision"])
        finally:
            await service.shutdown()

    async def test_item3_decide_approval_permission_and_file_not_found_rollback(self):
        for exc_cls, aid, short in (
            (PermissionError, "connector-attempt-aaaa1111bbbb2222", "aaaa1111"),
            (FileNotFoundError, "connector-attempt-cccc3333dddd4444", "cccc3333"),
        ):
            with self.subTest(exc_cls=exc_cls.__name__):
                sub_root = self.root / exc_cls.__name__
                sub_root.mkdir()
                service = _make_service(sub_root, global_enable_native=True)
                try:
                    assert service.store is not None
                    runtime = service.runtimes["muse-alice"]
                    service.store.upsert_native_approval(
                        account="muse-alice",
                        native_approval_id=aid,
                        request_hash="reqhash-local-err",
                        sanitized_summary="Approval summary",
                        channel="wechat",
                        rotate_token=False,
                    )
                    # Bind a Telegram card first so we also verify card_sent is restored.
                    service.store.bind_native_approval_card(
                        "muse-alice",
                        aid,
                        chat_id=100,
                        thread_id=None,
                        message_id=200,
                    )

                    with patch(
                        "wechat_bridge.service.submit_native_approval",
                        new=AsyncMock(side_effect=exc_cls("cannot spawn worker")),
                    ):
                        reply = await service._cmd_decide_approval(
                            runtime,
                            user_id="owner-1",
                            decision="allow_once",
                            query=short,
                        )

                    self.assertIn(exc_cls.__name__, reply)
                    self.assertIn("未被提交", reply)
                    row = service.store.get_native_approval("muse-alice", aid)
                    self.assertIsNotNone(row)
                    self.assertEqual(row["state"], STATE_WAITING_APPROVAL)
                    self.assertEqual(row["dispatch_state"], "card_sent")
                    self.assertIsNone(row["decision"])
                    self.assertIsNone(row["decided_by"])

                    # Retry after fixing local config/permissions must succeed cleanly.
                    with patch(
                        "wechat_bridge.service.submit_native_approval",
                        new=AsyncMock(
                            return_value={
                                "ok": True,
                                "outcome": "accepted",
                                "remote_status": "approved",
                            }
                        ),
                    ):
                        retry_reply = await service._cmd_decide_approval(
                            runtime,
                            user_id="owner-1",
                            decision="allow_once",
                            query=short,
                        )
                    self.assertIn("已确认允许", retry_reply)
                    row_after = service.store.get_native_approval("muse-alice", aid)
                    self.assertIsNotNone(row_after)
                    self.assertEqual(row_after["state"], STATE_APPROVAL_CONFIRMED)
                finally:
                    await service.shutdown()

    async def test_item3_decide_approval_ambiguous_timeout_stays_fail_closed_unknown(self):
        service = _make_service(self.root, global_enable_native=True)
        try:
            assert service.store is not None
            runtime = service.runtimes["muse-alice"]
            aid = "connector-attempt-9988776655443322"
            service.store.upsert_native_approval(
                account="muse-alice",
                native_approval_id=aid,
                request_hash="reqhash-timeout",
                sanitized_summary="Approval summary",
                channel="wechat",
                rotate_token=False,
            )

            with patch(
                "wechat_bridge.service.submit_native_approval",
                new=AsyncMock(side_effect=TimeoutError("remote rpc timed out")),
            ):
                reply = await service._cmd_decide_approval(
                    runtime,
                    user_id="owner-1",
                    decision="allow_once",
                    query="99887766",
                )

            self.assertIn("未知", reply)
            self.assertIn("TimeoutError", reply)
            row = service.store.get_native_approval("muse-alice", aid)
            self.assertIsNotNone(row)
            self.assertEqual(row["state"], STATE_APPROVAL_UNKNOWN)
        finally:
            await service.shutdown()

    async def test_item3_decide_approval_payment_block_still_enforced_under_lease(self):
        service = _make_service(self.root, global_enable_native=True)
        try:
            assert service.store is not None
            runtime = service.runtimes["muse-alice"]
            aid = "connector-attempt-deadbeef00001111"
            service.store.upsert_native_approval(
                account="muse-alice",
                native_approval_id=aid,
                request_hash="reqhash-pay",
                sanitized_summary="Payment approval",
                channel="wechat",
                is_sensitive_payment=True,
                rotate_token=False,
            )

            with patch(
                "wechat_bridge.service.submit_native_approval",
                new=AsyncMock(),
            ) as submit_mock:
                reply = await service._cmd_decide_approval(
                    runtime,
                    user_id="owner-1",
                    decision="allow_once",
                    query="deadbeef",
                )

            self.assertIn("禁止远程一键允许", reply)
            submit_mock.assert_not_called()
            row = service.store.get_native_approval("muse-alice", aid)
            self.assertIsNotNone(row)
            self.assertEqual(row["state"], STATE_WAITING_APPROVAL)
        finally:
            await service.shutdown()

    async def test_item3_fetch_and_sync_catches_lease_timeout_and_local_errors(self):
        service = _make_service(self.root, global_enable_native=True)
        try:
            runtime = service.runtimes["muse-alice"]

            @asynccontextmanager
            async def _timeout_lease(*args, **kwargs):
                raise LeaseTimeoutError("lease busy")
                yield  # pragma: no cover

            with patch.object(runtime.rt.lease_store, "hold_lease", side_effect=_timeout_lease):
                rows, err = await service._fetch_and_sync_native_approvals(runtime)
            self.assertIsNone(rows)
            self.assertIn("稍后再试", err)

            for exc_cls in (PermissionError, FileNotFoundError):
                with self.subTest(exc_cls=exc_cls.__name__):
                    with patch(
                        "wechat_bridge.service.list_native_approvals",
                        new=AsyncMock(side_effect=exc_cls("spawn failed")),
                    ):
                        rows, err = await service._fetch_and_sync_native_approvals(runtime)
                    self.assertIsNone(rows)
                    self.assertIn(exc_cls.__name__, err)
                    self.assertIn("Web Control", err)
        finally:
            await service.shutdown()

    async def test_item3_cmd_screen_catches_local_spawn_errors(self):
        service = _make_service(self.root, global_screenshots=True)
        try:
            runtime = service.runtimes["muse-alice"]
            for exc_cls in (PermissionError, FileNotFoundError):
                with self.subTest(exc_cls=exc_cls.__name__):
                    with patch(
                        "wechat_bridge.service.capture_browser_screenshot",
                        new=AsyncMock(side_effect=exc_cls("spawn failed")),
                    ):
                        reply = await service._cmd_screen(
                            runtime,
                            user_id="owner-1",
                            event_id="evt-screen-1",
                        )
                    self.assertIn(exc_cls.__name__, reply)
                    self.assertIn("Web Control", reply)
        finally:
            await service.shutdown()

    async def test_item6_subscription_hub_persist_idle_approvals_flag(self):
        accounts = (
            WeChatAccountConfig(
                name="acct-inherit",
                muse_account="muse-inherit",
                socket_path=str(self.root / "s1.sock"),
                systemd_unit="muse-1.service",
            ),
            WeChatAccountConfig(
                name="acct-enable-override",
                muse_account="muse-enable",
                socket_path=str(self.root / "s2.sock"),
                systemd_unit="muse-2.service",
                enable_native_approvals=True,
            ),
            WeChatAccountConfig(
                name="acct-notify-override",
                muse_account="muse-notify",
                socket_path=str(self.root / "s3.sock"),
                systemd_unit="muse-3.service",
                notify_native_approvals=True,
            ),
            WeChatAccountConfig(
                name="acct-disable-override",
                muse_account="muse-disable",
                socket_path=str(self.root / "s4.sock"),
                systemd_unit="muse-4.service",
                enable_native_approvals=False,
                notify_native_approvals=False,
            ),
        )

        # Case 1: global flags both False -> only explicit True overrides persist idle approvals.
        root_off = self.root / "global_off"
        root_off.mkdir()
        svc_off = _make_service(
            root_off,
            global_enable_native=False,
            global_notify_native=False,
            accounts=accounts,
        )
        try:
            self.assertFalse(svc_off.runtimes["muse-inherit"].hub.persist_idle_approvals)
            self.assertTrue(svc_off.runtimes["muse-enable"].hub.persist_idle_approvals)
            self.assertTrue(svc_off.runtimes["muse-notify"].hub.persist_idle_approvals)
            self.assertFalse(svc_off.runtimes["muse-disable"].hub.persist_idle_approvals)

            # Verify SubscriptionHub propagates the flag into ChatSubscription instances.
            sub_off = svc_off.runtimes["muse-inherit"].hub.get("sess-1")
            sub_on = svc_off.runtimes["muse-enable"].hub.get("sess-1")
            self.assertFalse(sub_off.persist_idle_approvals)
            self.assertTrue(sub_on.persist_idle_approvals)
        finally:
            await svc_off.shutdown()

        # Case 2: global enable_native_approvals=True -> inherit is True, explicit False override is False.
        root_on = self.root / "global_on"
        root_on.mkdir()
        svc_on = _make_service(
            root_on,
            global_enable_native=True,
            global_notify_native=False,
            accounts=accounts,
        )
        try:
            self.assertTrue(svc_on.runtimes["muse-inherit"].hub.persist_idle_approvals)
            self.assertTrue(svc_on.runtimes["muse-enable"].hub.persist_idle_approvals)
            self.assertTrue(svc_on.runtimes["muse-notify"].hub.persist_idle_approvals)
            self.assertFalse(svc_on.runtimes["muse-disable"].hub.persist_idle_approvals)
        finally:
            await svc_on.shutdown()

    def test_item3_systemd_template_documents_web_control_privilege_requirements(self):
        template_path = Path(__file__).resolve().parents[1] / "wechat-muse-bridge.service.template"
        content = template_path.read_text(encoding="utf-8")
        for token in (
            "User=wechat-muse",
            "NoNewPrivileges=true",
            "RestrictSUIDSGID=true",
            "CapabilityBoundingSet=",
            "enable_native_approvals",
            "enable_browser_screenshots",
            "web_wake_profile",
            "runuser",
            "setuid",
            "PermissionError",
            "0600 root:root",
            "UMask=0007",
        ):
            self.assertIn(token, content, f"Missing expected guidance token {token!r}")


if __name__ == "__main__":
    unittest.main()
