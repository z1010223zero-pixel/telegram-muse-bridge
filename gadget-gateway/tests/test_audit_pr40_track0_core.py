"""Track 0 (PR #40) Milestone M2 regression tests for Telegram gateway & native approval hardening."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_GW_DIR = Path(__file__).resolve().parent.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from muse_delivery import (  # noqa: E402
    STATE_APPROVAL_CONFIRMED,
    STATE_APPROVAL_DENIED,
    STATE_APPROVAL_EXPIRED,
    STATE_APPROVAL_UNKNOWN,
    STATE_WAITING_APPROVAL,
    SubscriptionHub,
    TaskStore,
)
from muse_native_approvals import parse_native_callback_data  # noqa: E402
from runtime_lease import LeaseTimeoutError  # noqa: E402
from tg_muse_ondemand_gateway import (  # noqa: E402
    AccountConfig,
    AccountRuntime,
    Gateway,
    GatewayConfig,
    TelegramClient,
)


class _FakeTG:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.answers: list[dict] = []
        self.cleared: list[tuple[int, int]] = []
        self.edits: list[dict] = []
        self.edit_return: bool = True
        self._next_msg_id = 100

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to_message_id: int | None = None,
        thread_id: int | None = None,
        reply_markup: dict | None = None,
    ) -> dict:
        self._next_msg_id += 1
        rec = {
            "message_id": self._next_msg_id,
            "chat_id": chat_id,
            "text": text,
            "reply_to_message_id": reply_to_message_id,
            "thread_id": thread_id,
            "reply_markup": reply_markup,
        }
        self.messages.append(rec)
        return {"message_id": self._next_msg_id}

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, show_alert: bool = False
    ) -> None:
        self.answers.append(
            {"callback_query_id": callback_query_id, "text": text, "show_alert": show_alert}
        )

    async def clear_inline_keyboard(self, chat_id: int, message_id: int) -> None:
        self.cleared.append((chat_id, message_id))

    async def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
    ) -> bool:
        self.edits.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "reply_markup": reply_markup,
            }
        )
        return self.edit_return


def _build_gateway(
    tmp: str,
    *,
    enable_native: bool | None = True,
    notify_native: bool | None = False,
    global_enable_native: bool = False,
    global_notify_native: bool = False,
) -> tuple[Gateway, AccountRuntime, _FakeTG]:
    root = Path(tmp)
    acc = AccountConfig(
        name="demo",
        bot_token="123456:FAKE_TOKEN_FOR_TEST_ONLY",
        socket_path=str(root / "demo.sock"),
        systemd_unit="musegadget@demo.service",
        allowed_users=frozenset({777}),
        enable_native_approvals=enable_native,
        notify_native_approvals=notify_native,
        web_wake_profile="muse-wake-demo",
        web_wake_vm_sha256="a" * 64,
    )
    cfg = GatewayConfig(
        accounts=[acc],
        state_file=str(root / "state.json"),
        turn_db=str(root / "turns.sqlite3"),
        inbox_dir=str(root / "inbox"),
        allowed_user_ids=frozenset({777}),
        allowed_chat_ids=frozenset(),
        enable_native_approvals=global_enable_native,
        notify_native_approvals=global_notify_native,
    )
    gw = Gateway(cfg)
    tg = _FakeTG()
    rt = AccountRuntime(cfg=acc, tg=tg, sock=SimpleNamespace())
    gw.runtimes = [rt]
    return gw, rt, tg


class Item1TokenOverwriteRaceTests(unittest.IsolatedAsyncioTestCase):
    def test_upsert_rotate_token_and_expected_hash_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "turns.sqlite3")
            try:
                now = time.time()
                row1, created1, tok1 = store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-1",
                    request_hash="rh-1",
                    sanitized_summary="summary 1",
                    channel="telegram",
                    rotate_token=False,
                    now=now,
                )
                self.assertTrue(created1)
                self.assertIsNotNone(tok1)
                hash1 = str(row1["callback_token_hash"])

                # Passive upsert (rotate_token=False) MUST preserve callback_token_hash
                row2, created2, tok2 = store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-1",
                    request_hash="rh-1",
                    sanitized_summary="summary from wechat",
                    channel="wechat",
                    rotate_token=False,
                    now=now + 1.0,
                )
                self.assertFalse(created2)
                self.assertIsNone(tok2)
                self.assertEqual(row2["callback_token_hash"], hash1)
                self.assertEqual(row2["dispatch_state"], "card_pending")

                # Explicit rotate_token=True on unbound WAITING_APPROVAL rotates hash
                row3, created3, tok3 = store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-1",
                    request_hash="rh-1",
                    sanitized_summary="summary rotated",
                    channel="telegram",
                    rotate_token=True,
                    now=now + 2.0,
                )
                self.assertTrue(created3)
                self.assertIsNotNone(tok3)
                hash3 = str(row3["callback_token_hash"])
                self.assertNotEqual(hash3, hash1)

                # Binding with stale hash MUST be rejected and leave card_message_id NULL
                self.assertFalse(
                    store.bind_native_approval_card(
                        "demo",
                        "ap-1",
                        chat_id=777,
                        thread_id=None,
                        message_id=500,
                        expected_callback_token_hash=hash1,
                    )
                )
                rec_after_stale = store.get_native_approval("demo", "ap-1")
                assert rec_after_stale is not None
                self.assertIsNone(rec_after_stale["card_message_id"])

                # Binding with matching hash succeeds
                self.assertTrue(
                    store.bind_native_approval_card(
                        "demo",
                        "ap-1",
                        chat_id=777,
                        thread_id=None,
                        message_id=501,
                        expected_callback_token_hash=hash3,
                    )
                )

                # Once bound, even rotate_token=True MUST NOT rotate
                row4, created4, tok4 = store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-1",
                    request_hash="rh-1",
                    sanitized_summary="summary after bind",
                    channel="telegram",
                    rotate_token=True,
                    now=now + 3.0,
                )
                self.assertFalse(created4)
                self.assertIsNone(tok4)
                self.assertEqual(row4["callback_token_hash"], hash3)
                self.assertEqual(row4["card_message_id"], 501)
            finally:
                store.close()

    async def test_midflight_passive_upsert_does_not_invalidate_telegram_card_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, fake_tg = _build_gateway(tmp, enable_native=True)
            try:
                orig_send = fake_tg.send_message

                async def send_with_concurrent_wechat_upsert(*args, **kwargs):
                    # Simulate WeChat/snapshot upserting with rotate_token=False mid-flight
                    gw.store.upsert_native_approval(
                        account="demo",
                        native_approval_id="ap-race-ok",
                        request_hash="rh-race-ok",
                        sanitized_summary="wechat passive sync",
                        channel="wechat",
                        rotate_token=False,
                    )
                    return await orig_send(*args, **kwargs)

                fake_tg.send_message = send_with_concurrent_wechat_upsert  # type: ignore[method-assign]
                await gw._send_native_approval_card_or_notice(
                    rt,
                    {"approval_id": "ap-race-ok", "request_hash": "rh-race-ok", "kind": "egress"},
                    chat_id=777,
                    thread_id=None,
                    reply_to=None,
                )
                self.assertEqual(len(fake_tg.messages), 1)
                self.assertEqual(fake_tg.cleared, [])
                card = fake_tg.messages[0]
                cb_data = card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                parsed = parse_native_callback_data(cb_data)
                assert parsed is not None
                token, decision = parsed

                # Tapping Telegram's card button MUST claim cleanly
                claimed, st = gw.store.claim_native_approval_decision(
                    account="demo",
                    callback_token=token,
                    chat_id=777,
                    thread_id=None,
                    message_id=card["message_id"],
                    decision=decision,
                    actor_id=777,
                )
                self.assertEqual(st, "claimed")
                self.assertIsNotNone(claimed)
            finally:
                gw.lease_store.close()
                gw.store.close()

    async def test_competing_dispatcher_rotation_clears_orphaned_card_keyboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, fake_tg = _build_gateway(tmp, enable_native=True)
            try:
                # 1. Direct _send_native_approval_card_or_notice competing race
                orig_send = fake_tg.send_message

                async def send_with_competing_rotation(*args, **kwargs):
                    gw.store.upsert_native_approval(
                        account="demo",
                        native_approval_id="ap-compete-1",
                        request_hash="rh-c1",
                        sanitized_summary="competing rotate",
                        channel="telegram",
                        rotate_token=True,
                    )
                    return await orig_send(*args, **kwargs)

                fake_tg.send_message = send_with_competing_rotation  # type: ignore[method-assign]
                await gw._send_native_approval_card_or_notice(
                    rt,
                    {"approval_id": "ap-compete-1", "request_hash": "rh-c1", "kind": "egress"},
                    chat_id=777,
                    thread_id=None,
                    reply_to=None,
                )
                self.assertEqual(len(fake_tg.messages), 1)
                orphan_msg_id = fake_tg.messages[0]["message_id"]
                self.assertEqual(fake_tg.cleared, [(777, orphan_msg_id)])
                rec = gw.store.get_native_approval("demo", "ap-compete-1")
                assert rec is not None
                self.assertIsNone(rec["card_message_id"])

                # 2. Cross-channel _dispatch_cross_channel_native_approvals competing race
                gw.store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-compete-2",
                    request_hash="rh-c2",
                    sanitized_summary="wechat approval",
                    channel="wechat",
                    rotate_token=False,
                )

                async def send_with_competing_bind(*args, **kwargs):
                    gw.store.upsert_native_approval(
                        account="demo",
                        native_approval_id="ap-compete-2",
                        request_hash="rh-c2",
                        sanitized_summary="other tg rotated",
                        channel="telegram",
                        rotate_token=True,
                    )
                    return await orig_send(*args, **kwargs)

                fake_tg.send_message = send_with_competing_bind  # type: ignore[method-assign]
                dispatched = await gw._dispatch_cross_channel_native_approvals()
                self.assertEqual(dispatched, 0)
                orphan2 = fake_tg.messages[-1]["message_id"]
                self.assertIn((777, orphan2), fake_tg.cleared)
            finally:
                gw.lease_store.close()
                gw.store.close()


class Item2EditMessageReturnBoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_client_edit_message_bool_semantics(self) -> None:
        tg = TelegramClient("123456:FAKE_TOKEN_FOR_TEST_ONLY")

        tg.call = AsyncMock(return_value={"message_id": 1})  # type: ignore[method-assign]
        self.assertTrue(await tg.edit_message(10, 1, "ok", reply_markup={"inline_keyboard": []}))

        for permanent_err in (
            "Telegram API error: Bad Request: message is not modified",
            "Telegram API error: Bad Request: message to edit not found",
            "Telegram API error: Bad Request: message can't be edited",
        ):
            tg.call = AsyncMock(side_effect=RuntimeError(permanent_err))  # type: ignore[method-assign]
            self.assertTrue(await tg.edit_message(10, 1, "ok"), msg=permanent_err)

        for transient_exc in (
            RuntimeError("Telegram HTTP 500 on editMessageText"),
            RuntimeError("Telegram HTTP 502 on editMessageText"),
            TimeoutError("read timed out"),
            OSError("network unreachable"),
        ):
            tg.call = AsyncMock(side_effect=transient_exc)  # type: ignore[method-assign]
            self.assertFalse(await tg.edit_message(10, 1, "ok"), msg=repr(transient_exc))

    async def test_sync_resolved_cards_retries_on_false_and_skips_clear_keyboard_on_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, fake_tg = _build_gateway(tmp, enable_native=True)
            try:
                now = time.time()
                gw.store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-sync-1",
                    request_hash="rh-s1",
                    sanitized_summary="Allow upload",
                    channel="wechat",
                    now=now,
                )
                self.assertEqual(await gw._dispatch_cross_channel_native_approvals(), 1)
                gw.store.sync_native_approval_snapshot("demo", pending_ids=[], now=now)

                # Simulate transient failure
                fake_tg.edit_return = False
                self.assertEqual(await gw._sync_resolved_native_approval_cards(), 0)
                row = gw.store.get_native_approval("demo", "ap-sync-1")
                assert row is not None
                self.assertNotEqual(row["dispatch_state"], "card_closed")

                # Next tick succeeds
                fake_tg.edit_return = True
                self.assertEqual(await gw._sync_resolved_native_approval_cards(), 1)
                row2 = gw.store.get_native_approval("demo", "ap-sync-1")
                assert row2 is not None
                self.assertEqual(row2["dispatch_state"], "card_closed")
                self.assertEqual(fake_tg.cleared, [])
                self.assertEqual(fake_tg.edits[-1]["reply_markup"], {"inline_keyboard": []})
            finally:
                gw.lease_store.close()
                gw.store.close()


class Item3PreSubmitRollbackAndDurabilityTests(unittest.IsolatedAsyncioTestCase):
    def test_rollback_reverts_submitting_and_refuses_terminal_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "turns.sqlite3")
            try:
                now = time.time()
                # Bound card case -> restores card_sent
                _, _, tok = store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-rb-1",
                    request_hash="rh-rb-1",
                    sanitized_summary="summary",
                    now=now,
                )
                assert tok is not None
                store.bind_native_approval_card(
                    "demo", "ap-rb-1", chat_id=777, thread_id=None, message_id=42
                )
                _, st = store.claim_native_approval_decision(
                    account="demo",
                    callback_token=tok,
                    chat_id=777,
                    thread_id=None,
                    message_id=42,
                    decision="allow_once",
                    actor_id=777,
                    now=now,
                )
                self.assertEqual(st, "claimed")
                reverted = store.rollback_native_approval_submission(
                    "demo", "ap-rb-1", error="PermissionError: setuid denied", now=now + 1
                )
                assert reverted is not None
                self.assertEqual(reverted["state"], STATE_WAITING_APPROVAL)
                self.assertEqual(reverted["dispatch_state"], "card_sent")
                self.assertIsNone(reverted["decision"])
                self.assertIsNone(reverted["decided_by"])
                self.assertIsNone(reverted["decided_at"])

                # Unbound card case -> restores card_pending
                store.upsert_native_approval(
                    account="demo",
                    native_approval_id="ap-rb-2",
                    request_hash="rh-rb-2",
                    sanitized_summary="wechat",
                    channel="wechat",
                    now=now,
                )
                _, st2 = store.claim_native_approval_decision_by_id(
                    account="demo",
                    native_approval_id="ap-rb-2",
                    decision="allow_once",
                    actor_id="wechat:u1",
                    now=now,
                )
                self.assertEqual(st2, "claimed")
                reverted2 = store.rollback_native_approval_submission(
                    "demo", "ap-rb-2", error="FileNotFoundError", now=now + 1
                )
                assert reverted2 is not None
                self.assertEqual(reverted2["state"], STATE_WAITING_APPROVAL)
                self.assertEqual(reverted2["dispatch_state"], "card_pending")

                # Terminal states MUST NOT revert
                for idx, (decision, outcome, remote_status, expected_state) in enumerate(
                    [
                        ("allow_once", "accepted", "approved", STATE_APPROVAL_CONFIRMED),
                        ("deny_once", "accepted", "denied", STATE_APPROVAL_DENIED),
                        ("allow_once", "expired", "expired", STATE_APPROVAL_EXPIRED),
                        ("allow_once", "unknown", "", STATE_APPROVAL_UNKNOWN),
                    ],
                    start=1,
                ):
                    aid = f"ap-term-{idx}"
                    store.upsert_native_approval(
                        account="demo",
                        native_approval_id=aid,
                        request_hash=f"rh-{idx}",
                        sanitized_summary="s",
                        now=now,
                    )
                    store.claim_native_approval_decision_by_id(
                        account="demo",
                        native_approval_id=aid,
                        decision=decision,
                        actor_id="tg:1",
                        now=now,
                    )
                    store.finalize_native_approval_decision(
                        "demo", aid, outcome=outcome, remote_status=remote_status, now=now + 1
                    )
                    after = store.rollback_native_approval_submission("demo", aid, error="nope")
                    assert after is not None
                    self.assertEqual(after["state"], expected_state)
            finally:
                store.close()

    async def test_callback_lease_timeout_keeps_waiting_and_buttons(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, fake_tg = _build_gateway(tmp, enable_native=True)
            try:
                await gw._send_native_approval_card_or_notice(
                    rt,
                    {"approval_id": "ap-lease-busy", "request_hash": "rh-lb", "kind": "egress"},
                    chat_id=777,
                    thread_id=None,
                    reply_to=None,
                )
                card = fake_tg.messages[0]
                cb_data = card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

                submit_mock = AsyncMock()
                gw._submit_native_approval = submit_mock

                @asynccontextmanager
                async def _raise_lease_timeout(*_a, **_kw):
                    raise LeaseTimeoutError("busy")
                    yield  # pragma: no cover

                gw.lease_store.hold_lease = _raise_lease_timeout  # type: ignore[method-assign]
                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-busy",
                        "data": cb_data,
                        "from": {"id": 777},
                        "message": {"message_id": card["message_id"], "chat": {"id": 777}},
                    },
                    upd_id=10,
                )
                self.assertEqual(submit_mock.await_count, 0)
                self.assertEqual(fake_tg.cleared, [])
                self.assertTrue(fake_tg.answers[-1]["show_alert"])
                self.assertIn("稍后再点击重试", fake_tg.answers[-1]["text"])
                row = gw.store.get_native_approval("demo", "ap-lease-busy")
                assert row is not None
                self.assertEqual(row["state"], STATE_WAITING_APPROVAL)
            finally:
                gw.lease_store.close()
                gw.store.close()

    async def test_callback_local_permission_and_filenotfound_rollback_and_allow_retry(self) -> None:
        for exc_cls in (PermissionError, FileNotFoundError):
            with self.subTest(exc=exc_cls.__name__), tempfile.TemporaryDirectory() as tmp:
                gw, rt, fake_tg = _build_gateway(tmp, enable_native=True)
                try:
                    await gw._send_native_approval_card_or_notice(
                        rt,
                        {"approval_id": "ap-local-err", "request_hash": "rh-le", "kind": "egress"},
                        chat_id=777,
                        thread_id=None,
                        reply_to=None,
                    )
                    card = fake_tg.messages[0]
                    cb_data = card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

                    gw._submit_native_approval = AsyncMock(side_effect=exc_cls("local worker error"))
                    cq = {
                        "id": "cq-local-1",
                        "data": cb_data,
                        "from": {"id": 777},
                        "message": {"message_id": card["message_id"], "chat": {"id": 777}},
                    }
                    await gw._process_callback(rt, cq, upd_id=11)

                    row = gw.store.get_native_approval("demo", "ap-local-err")
                    assert row is not None
                    self.assertEqual(row["state"], STATE_WAITING_APPROVAL)
                    self.assertEqual(row["dispatch_state"], "card_sent")
                    self.assertEqual(fake_tg.cleared, [])
                    self.assertIn(exc_cls.__name__, fake_tg.messages[-1]["text"])

                    # Retry tap after fixing local error MUST succeed cleanly
                    gw._submit_native_approval = AsyncMock(
                        return_value={"ok": True, "outcome": "accepted", "remote_status": "approved"}
                    )
                    await gw._process_callback(rt, dict(cq, id="cq-local-2"), upd_id=12)
                    row2 = gw.store.get_native_approval("demo", "ap-local-err")
                    assert row2 is not None
                    self.assertEqual(row2["state"], STATE_APPROVAL_CONFIRMED)
                    self.assertIn((777, card["message_id"]), fake_tg.cleared)
                finally:
                    gw.lease_store.close()
                    gw.store.close()

    async def test_callback_ambiguous_timeout_still_fails_closed_to_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, fake_tg = _build_gateway(tmp, enable_native=True)
            try:
                await gw._send_native_approval_card_or_notice(
                    rt,
                    {"approval_id": "ap-net-to", "request_hash": "rh-to", "kind": "egress"},
                    chat_id=777,
                    thread_id=None,
                    reply_to=None,
                )
                card = fake_tg.messages[0]
                cb_data = card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

                gw._submit_native_approval = AsyncMock(side_effect=TimeoutError("remote hang"))
                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-to",
                        "data": cb_data,
                        "from": {"id": 777},
                        "message": {"message_id": card["message_id"], "chat": {"id": 777}},
                    },
                    upd_id=13,
                )
                row = gw.store.get_native_approval("demo", "ap-net-to")
                assert row is not None
                self.assertEqual(row["state"], STATE_APPROVAL_UNKNOWN)
                self.assertIn((777, card["message_id"]), fake_tg.cleared)
            finally:
                gw.lease_store.close()
                gw.store.close()

    async def test_callback_durability_order_finalizes_before_clearing_keyboard_and_sending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, fake_tg = _build_gateway(tmp, enable_native=True)
            try:
                await gw._send_native_approval_card_or_notice(
                    rt,
                    {"approval_id": "ap-order", "request_hash": "rh-ord", "kind": "egress"},
                    chat_id=777,
                    thread_id=None,
                    reply_to=None,
                )
                card = fake_tg.messages[0]
                cb_data = card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

                events: list[str] = []
                orig_finalize = gw.store.finalize_native_approval_decision

                def tracked_finalize(*args, **kwargs):
                    events.append("finalize")
                    return orig_finalize(*args, **kwargs)

                async def tracked_clear(chat_id: int, msg_id: int) -> None:
                    events.append("clear_keyboard")
                    # DB MUST already be finalized before UI cleanup starts
                    row_now = gw.store.get_native_approval("demo", "ap-order")
                    assert row_now is not None
                    self.assertEqual(row_now["state"], STATE_APPROVAL_CONFIRMED)
                    fake_tg.cleared.append((chat_id, msg_id))

                orig_send = fake_tg.send_message

                async def tracked_send(*args, **kwargs):
                    events.append("send_message")
                    return await orig_send(*args, **kwargs)

                gw.store.finalize_native_approval_decision = tracked_finalize  # type: ignore[method-assign]
                fake_tg.clear_inline_keyboard = tracked_clear  # type: ignore[method-assign]
                fake_tg.send_message = tracked_send  # type: ignore[method-assign]
                gw._submit_native_approval = AsyncMock(
                    return_value={"ok": True, "outcome": "accepted", "remote_status": "approved"}
                )

                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-ord",
                        "data": cb_data,
                        "from": {"id": 777},
                        "message": {"message_id": card["message_id"], "chat": {"id": 777}},
                    },
                    upd_id=14,
                )
                self.assertEqual(events, ["finalize", "clear_keyboard", "send_message"])
            finally:
                gw.lease_store.close()
                gw.store.close()

    async def test_approvals_command_handles_lease_timeout_and_local_spawn_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, fake_tg = _build_gateway(tmp, enable_native=True)
            try:
                @asynccontextmanager
                async def _raise_lease_timeout(*_a, **_kw):
                    raise LeaseTimeoutError("busy")
                    yield  # pragma: no cover

                orig_hold = gw.lease_store.hold_lease
                gw.lease_store.hold_lease = _raise_lease_timeout  # type: ignore[method-assign]
                handled = await gw._handle_command(rt, "/approvals", chat_id=777, thread_id=None, msg_id=1)
                self.assertTrue(handled)
                self.assertIn("请稍后再试", fake_tg.messages[-1]["text"])

                gw.lease_store.hold_lease = orig_hold  # type: ignore[method-assign]
                for exc_cls in (PermissionError, FileNotFoundError):
                    gw._list_native_approvals = AsyncMock(side_effect=exc_cls("cannot exec"))
                    handled = await gw._handle_command(rt, "/approvals", chat_id=777, thread_id=None, msg_id=2)
                    self.assertTrue(handled)
                    self.assertIn(exc_cls.__name__, fake_tg.messages[-1]["text"])
            finally:
                gw.lease_store.close()
                gw.store.close()


class Item6SubscriptionHubPersistFlagTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_run_wires_persist_idle_approvals_per_account(self) -> None:
        cases = [
            # (global_en, global_no, acct_en, acct_no, expected)
            (False, False, None, None, False),
            (True, False, None, None, True),
            (False, True, None, None, True),
            (True, True, False, False, False),
            (False, False, True, None, True),
            (False, False, None, True, True),
        ]
        for g_en, g_no, a_en, a_no, expected in cases:
            with self.subTest(case=(g_en, g_no, a_en, a_no)), tempfile.TemporaryDirectory() as tmp:
                gw, _, _ = _build_gateway(
                    tmp,
                    enable_native=a_en,
                    notify_native=a_no,
                    global_enable_native=g_en,
                    global_notify_native=g_no,
                )
                gw.runtimes = []
                gw.stop_event.set()
                captured_hubs: list[SubscriptionHub] = []
                orig_hub = SubscriptionHub

                def spy_hub(*args, **kwargs):
                    hub = orig_hub(*args, **kwargs)
                    captured_hubs.append(hub)
                    return hub

                async def _noop(*_a, **_kw):
                    return None

                try:
                    with (
                        patch("tg_muse_ondemand_gateway.SubscriptionHub", side_effect=spy_hub),
                        patch.object(AccountRuntime, "is_service_active", new=AsyncMock(return_value=False)),
                        patch.object(gw, "_resume_open_turns", new=_noop),
                        patch.object(gw, "_poll_account", new=_noop),
                        patch.object(gw, "_idle_watchdog", new=_noop),
                        patch.object(gw, "_callback_claim_renewal_loop", new=_noop),
                        patch.object(gw, "_redelivery_loop", new=_noop),
                        patch.object(gw, "_native_approval_card_loop", new=_noop),
                    ):
                        await gw.run()
                    self.assertEqual(len(captured_hubs), 1)
                    self.assertEqual(captured_hubs[0].persist_idle_approvals, expected)
                finally:
                    gw.lease_store.close()
                    gw.store.close()


if __name__ == "__main__":
    unittest.main()
