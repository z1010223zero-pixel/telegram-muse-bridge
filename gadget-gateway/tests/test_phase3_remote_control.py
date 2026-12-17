"""Offline tests for Phase 3 native approval cards, atomic CAS, and /screen delivery."""

from __future__ import annotations

import asyncio
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from muse_artifacts import ArtifactStore
from muse_delivery import TaskStore
from muse_native_approvals import (
    STATE_APPROVAL_CONFIRMED,
    STATE_APPROVAL_DENIED,
    STATE_APPROVAL_EXPIRED,
    STATE_APPROVAL_SUBMITTING,
    STATE_APPROVAL_UNKNOWN,
    STATE_WAITING_APPROVAL,
    format_native_approval_card,
    parse_native_callback_data,
)
from muse_web_bridge import _discover_extra_pythonpath, _resolve_worker_python
from muse_web_control import (
    classify_decide_response,
    extract_preview_candidates,
    select_preview_candidates,
)
from runtime_lease import LEASE_APPROVAL_PENDING, LEASE_BROWSER_SESSION
from tg_muse_ondemand_gateway import AccountConfig, AccountRuntime, Gateway, GatewayConfig


def _make_png(width: int = 128, height: int = 96) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + b"IHDR"
        + ihdr
        + b"\x00\x00\x00\x00"
        + b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


class NativeApprovalStateMachineTest(unittest.TestCase):
    def test_upsert_card_binding_atomic_cas_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "turns.sqlite3"
            store = TaskStore(str(db_path))
            store2 = TaskStore(str(db_path))
            try:
                now = 1_700_000_000.0
                row, created, raw_token = store.upsert_native_approval(
                    account="duoji",
                    native_approval_id="apr_real_01",
                    request_hash="hash_01",
                    sanitized_summary="Allow api.example.com",
                    expires_at=now + 300.0,
                    now=now,
                )
                self.assertTrue(created)
                self.assertIsNotNone(raw_token)
                assert raw_token is not None
                # Native ID never appears in callback token; raw token not stored in DB
                self.assertNotIn("apr_real_01", raw_token)
                self.assertNotEqual(row["callback_token_hash"], raw_token)

                self.assertTrue(
                    store.bind_native_approval_card(
                        "duoji", "apr_real_01", chat_id=100, thread_id=5, message_id=55
                    )
                )

                # Once card is bound, duplicate upsert is idempotent and does not rotate token
                _, created2, tok2 = store.upsert_native_approval(
                    account="duoji",
                    native_approval_id="apr_real_01",
                    request_hash="hash_01",
                    sanitized_summary="Allow api.example.com",
                    now=now + 1.0,
                )
                self.assertFalse(created2)
                self.assertIsNone(tok2)

                # Cross-account / wrong chat / wrong thread / wrong message / invalid decision rejected
                _, st = store.claim_native_approval_decision(
                    account="baba", callback_token=raw_token, chat_id=100, thread_id=5,
                    message_id=55, decision="allow_once", actor_id=7, now=now + 5,
                )
                self.assertEqual(st, "not_found")
                _, st = store.claim_native_approval_decision(
                    account="duoji", callback_token=raw_token, chat_id=999, thread_id=5,
                    message_id=55, decision="allow_once", actor_id=7, now=now + 5,
                )
                self.assertEqual(st, "chat_mismatch")
                _, st = store.claim_native_approval_decision(
                    account="duoji", callback_token=raw_token, chat_id=100, thread_id=9,
                    message_id=55, decision="allow_once", actor_id=7, now=now + 5,
                )
                self.assertEqual(st, "thread_mismatch")
                _, st = store.claim_native_approval_decision(
                    account="duoji", callback_token=raw_token, chat_id=100, thread_id=5,
                    message_id=99, decision="allow_once", actor_id=7, now=now + 5,
                )
                self.assertEqual(st, "message_mismatch")
                _, st = store.claim_native_approval_decision(
                    account="duoji", callback_token=raw_token, chat_id=100, thread_id=5,
                    message_id=55, decision="allow_always", actor_id=7, now=now + 5,
                )
                self.assertEqual(st, "invalid_decision")

                # First valid claim transitions WAITING -> SUBMITTING
                claimed, st = store.claim_native_approval_decision(
                    account="duoji", callback_token=raw_token, chat_id=100, thread_id=5,
                    message_id=55, decision="allow_once", actor_id=7, now=now + 10,
                )
                self.assertEqual(st, "claimed")
                assert claimed is not None
                self.assertEqual(claimed["state"], STATE_APPROVAL_SUBMITTING)

                # Second claim via second SQLite connection is blocked
                _, st2 = store2.claim_native_approval_decision(
                    account="duoji", callback_token=raw_token, chat_id=100, thread_id=5,
                    message_id=55, decision="deny_once", actor_id=7, now=now + 11,
                )
                self.assertEqual(st2, "already_approval_submitting")

                # Finalize accepted -> CONFIRMED
                fin = store.finalize_native_approval_decision(
                    "duoji", "apr_real_01", outcome="accepted", remote_status="approved", now=now + 12
                )
                assert fin is not None
                self.assertEqual(fin["state"], STATE_APPROVAL_CONFIRMED)

                # Expired request rejected and marked EXPIRED
                _, _, tok_exp = store.upsert_native_approval(
                    account="duoji",
                    native_approval_id="apr_exp",
                    request_hash="hash_exp",
                    sanitized_summary="Expired item",
                    expires_at=now + 10.0,
                    now=now,
                )
                assert tok_exp is not None
                store.bind_native_approval_card(
                    account="duoji", native_approval_id="apr_exp", chat_id=100, thread_id=None, message_id=901
                )
                _, st_exp = store.claim_native_approval_decision(
                    account="duoji", callback_token=tok_exp, chat_id=100, thread_id=None,
                    message_id=901, decision="allow_once", actor_id=7, now=now + 20.0,
                )
                self.assertEqual(st_exp, "expired")
                self.assertEqual(store.get_native_approval("duoji", "apr_exp")["state"], STATE_APPROVAL_EXPIRED)
            finally:
                store2.close()
                store.close()

    def test_payment_approval_blocks_inline_allow_but_permits_deny(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(str(Path(tmp) / "turns.sqlite3"))
            try:
                _, _, tok = store.upsert_native_approval(
                    account="duoji",
                    native_approval_id="apr_pay",
                    request_hash="hash_pay",
                    sanitized_summary="Payment redacted",
                    is_sensitive_payment=True,
                )
                assert tok is not None
                text, markup = format_native_approval_card(
                    {"kind": "purchase_preapproval", "is_sensitive_payment": True},
                    account="duoji",
                    callback_token=tok,
                )
                self.assertIn("脱敏", text)
                buttons = markup["inline_keyboard"][0]
                self.assertEqual(len(buttons), 1)
                self.assertTrue(buttons[0]["callback_data"].endswith(":d"))

                store.bind_native_approval_card(
                    account="duoji", native_approval_id="apr_pay", chat_id=1, thread_id=None, message_id=902
                )
                # Even a forged :a tap is rejected at the DB gate
                _, st = store.claim_native_approval_decision(
                    account="duoji", callback_token=tok, chat_id=1, thread_id=None,
                    message_id=902, decision="allow_once", actor_id=7,
                )
                self.assertEqual(st, "payment_allow_blocked")

                # Deny is still permitted
                claimed, st2 = store.claim_native_approval_decision(
                    account="duoji", callback_token=tok, chat_id=1, thread_id=None,
                    message_id=902, decision="deny_once", actor_id=7,
                )
                self.assertEqual(st2, "claimed")
                assert claimed is not None
                fin = store.finalize_native_approval_decision(
                    "duoji", "apr_pay", outcome="accepted", remote_status="denied"
                )
                assert fin is not None
                self.assertEqual(fin["state"], STATE_APPROVAL_DENIED)
            finally:
                store.close()

    def test_sync_external_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(str(Path(tmp) / "turns.sqlite3"))
            try:
                store.upsert_native_approval(
                    account="duoji", native_approval_id="a1", request_hash="h1", sanitized_summary="s1"
                )
                store.upsert_native_approval(
                    account="duoji", native_approval_id="a2", request_hash="h2", sanitized_summary="s2"
                )
                resolved = store.sync_native_approval_snapshot(
                    "duoji", pending_ids=["a1"], recent_statuses={"a2": "approved"}
                )
                self.assertEqual(resolved, ["a2"])
                self.assertEqual(store.get_native_approval("duoji", "a1")["state"], STATE_WAITING_APPROVAL)
                self.assertEqual(store.get_native_approval("duoji", "a2")["state"], STATE_APPROVAL_CONFIRMED)
            finally:
                store.close()


class PreviewCandidateAllowlistTest(unittest.TestCase):
    def test_extracts_only_official_allowlisted_paths(self) -> None:
        ctx = {
            "tasks": [
                {
                    "browser_task_id": "browser-task:abc",
                    "current_site": {"domain": "example.com", "page_title": "Example Domain"},
                    "latest_screenshot": {
                        "action_id": "act_real",
                        "url": "sandbox://workspace/.hatch-browser/shot_123.jpg",
                        "sha256": "a" * 64,
                    },
                },
                {"task_id": "t1", "preview_url": "/api/computer/previews/t1/abcdef0123456789?sig=ignored"},
                {"task_id": "t2", "latest_action_id": "act_42"},
                {"task_id": "evil0", "latest_screenshot": {"url": "sandbox://workspace/.hatch-browser/../secret.jpg"}},
                {"task_id": "evil0b", "latest_screenshot": {"url": "sandbox://etc/passwd"}},
                {"task_id": "evil1", "preview_url": "/etc/passwd"},
                {"task_id": "evil2", "preview_url": "file:///var/lib/tg-muse-gateway/turns.sqlite3"},
                {"task_id": "evil3", "preview_url": "/api/browser-activity/actions/../../secret/snapshot"},
            ]
        }
        cands = extract_preview_candidates(ctx)
        paths = [c["path"] for c in cands]
        self.assertEqual(
            paths,
            [
                "/fs/raw/workspace/.hatch-browser/shot_123.jpg",
                "/api/computer/previews/t1/abcdef0123456789",
                "/api/browser-activity/actions/act_42/snapshot",
            ],
        )

    def test_strict_task_and_session_selection_never_falls_back(self) -> None:
        cands = [
            {"task_id": "task-A", "task_session_id": "sess-1", "path": "/fs/raw/workspace/.hatch-browser/a.jpg"},
            {"task_id": "task-B", "task_session_id": "sess-2", "path": "/fs/raw/workspace/.hatch-browser/b.jpg"},
        ]
        # Explicit unknown task_id MUST fail with task_not_found (never fall back!)
        matched, err, avail = select_preview_candidates(cands, task_id="task-Z")
        self.assertEqual(matched, [])
        self.assertEqual(err, "task_not_found")
        self.assertEqual(avail, ["task-A", "task-B"])

        # Multiple tasks without task_id or matching session -> ambiguous_browser_tasks
        matched2, err2, avail2 = select_preview_candidates(cands)
        self.assertEqual(matched2, [])
        self.assertEqual(err2, "ambiguous_browser_tasks")
        self.assertEqual(avail2, ["task-A", "task-B"])

        # Session ID uniquely disambiguates task-B
        matched3, err3, _ = select_preview_candidates(cands, session_id="sess-2")
        self.assertIsNone(err3)
        self.assertEqual([c["task_id"] for c in matched3], ["task-B"])

    def test_strict_decide_response_and_finalize_confirmation(self) -> None:
        # Missing approval object on HTTP 200 -> unknown
        r1 = classify_decide_response(approval_id="a1", decision="allow_once", http_status=200, body={"ok": True})
        self.assertEqual(r1["outcome"], "unknown")
        # Pending/empty status on HTTP 200 -> unknown
        r2 = classify_decide_response(
            approval_id="a1", decision="allow_once", http_status=200,
            body={"result": {"approval": {"approval_id": "a1", "status": "pending"}}},
        )
        self.assertEqual(r2["outcome"], "unknown")
        # Mismatched approval_id -> unknown
        r3 = classify_decide_response(
            approval_id="a1", decision="allow_once", http_status=200,
            body={"result": {"approval": {"approval_id": "a2", "status": "approved"}}},
        )
        self.assertEqual(r3["outcome"], "unknown")
        # Contradictory direction (allow_once -> denied) -> unknown
        r4 = classify_decide_response(
            approval_id="a1", decision="allow_once", http_status=200,
            body={"result": {"approval": {"approval_id": "a1", "status": "denied"}}},
        )
        self.assertEqual(r4["outcome"], "unknown")
        # Explicit matching confirmation -> accepted
        r5 = classify_decide_response(
            approval_id="a1", decision="allow_once", http_status=200,
            body={"result": {"approval": {"approval_id": "a1", "status": "approved"}}},
        )
        self.assertTrue(r5["ok"])
        self.assertEqual(r5["outcome"], "accepted")

        # Ledger finalize also refuses empty remote_status even if outcome=='accepted'
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(str(Path(tmp) / "turns.sqlite3"))
            try:
                _, _, tok = store.upsert_native_approval(
                    account="duoji", native_approval_id="a_empty", request_hash="h_e", sanitized_summary="s"
                )
                assert tok is not None
                store.claim_native_approval_decision(
                    account="duoji", callback_token=tok, chat_id=1, thread_id=None,
                    message_id=None, decision="allow_once", actor_id=7,
                )
                fin = store.finalize_native_approval_decision(
                    "duoji", "a_empty", outcome="accepted", remote_status=""
                )
                assert fin is not None
                self.assertEqual(fin["state"], STATE_APPROVAL_UNKNOWN)
            finally:
                store.close()

    def test_web_bridge_never_depends_on_wechat_venv(self) -> None:
        py_path = _discover_extra_pythonpath()
        self.assertNotIn("wechat-muse-bridge", py_path)
        self.assertEqual(_resolve_worker_python("/custom/venv/bin/python"), "/custom/venv/bin/python")


class GatewayPhase3IntegrationTest(unittest.IsolatedAsyncioTestCase):
    def _build_gateway(
        self,
        tmp: str,
        *,
        enable_native: bool = True,
        enable_screen: bool = True,
    ) -> tuple[Gateway, AccountRuntime, object]:
        cfg = GatewayConfig(
            allowed_user_ids={777},
            allowed_chat_ids=set(),
            state_file=str(Path(tmp) / "state.json"),
            turn_db=str(Path(tmp) / "turns.sqlite3"),
            inbox_dir=str(Path(tmp) / "inbox"),
            enable_native_approvals=enable_native,
            enable_browser_screenshots=enable_screen,
            accounts=[
                AccountConfig(
                    name="duoji",
                    bot_token="123456:FAKE_TOKEN_FOR_TEST_ONLY_ABCDEF",
                    socket_path=str(Path(tmp) / "muse.sock"),
                    systemd_unit="musegadget@duoji.service",
                    web_wake_profile="muse-wake-duoji",
                    web_wake_vm_sha256="a" * 64,
                )
            ],
        )
        gw = Gateway(cfg)

        class FakeTG:
            def __init__(self) -> None:
                self.messages: list[dict] = []
                self.photos: list[dict] = []
                self.answers: list[dict] = []
                self.cleared: list[tuple[int, int]] = []
                self._next_id = 500

            async def send_message(self, chat_id, text, reply_to_message_id=None, thread_id=None, parse_mode=None, reply_markup=None):
                self._next_id += 1
                rec = {
                    "message_id": self._next_id,
                    "chat_id": chat_id,
                    "text": text,
                    "thread_id": thread_id,
                    "reply_to": reply_to_message_id,
                    "reply_markup": reply_markup,
                }
                self.messages.append(rec)
                return {"message_id": self._next_id}

            async def send_photo(self, chat_id, photo_bytes, **kwargs):
                self._next_id += 1
                self.photos.append({"chat_id": chat_id, "size": len(photo_bytes), **kwargs})
                return {"message_id": self._next_id}

            async def answer_callback_query(self, cq_id, text=None, show_alert=False):
                self.answers.append({"cq_id": cq_id, "text": text, "show_alert": show_alert})

            async def clear_inline_keyboard(self, chat_id, message_id):
                self.cleared.append((chat_id, message_id))

            async def set_my_commands(self, commands):
                self.commands = list(commands)
                return True

        fake_tg = FakeTG()
        rt = AccountRuntime(cfg=cfg.accounts[0], tg=fake_tg, sock=AsyncMock())
        return gw, rt, fake_tg

    async def test_native_approval_card_callback_and_unknown_outcome(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, fake_tg = self._build_gateway(tmp, enable_native=True)
            try:
                calls: list[tuple] = []

                async def fake_submit(account, user, sha, aid, decision, *, expected_request_hash=None, **_kw):
                    # Verify LEASE_APPROVAL_PENDING is held during remote submission!
                    sleep_lease, reason = gw.lease_store.try_acquire_sleep_gate(
                        account, channel="wechat", ttl_sec=30.0
                    )
                    self.assertIsNone(sleep_lease)
                    self.assertIn(LEASE_APPROVAL_PENDING, reason or "")
                    calls.append((account, aid, decision, expected_request_hash))
                    return {"ok": True, "outcome": "accepted", "remote_status": "approved"}

                gw._submit_native_approval = fake_submit

                # Issue interactive card
                await gw._send_native_approval_card_or_notice(
                    rt,
                    {
                        "approval_id": "apr_live_7",
                        "request_hash": "rh_7",
                        "kind": "egress",
                        "display_name": "Fetch weather",
                        "host": "api.weather.example",
                    },
                    chat_id=1001,
                    thread_id=12,
                    reply_to=99,
                    turn_id="turn-7",
                )
                self.assertEqual(len(fake_tg.messages), 1)
                card = fake_tg.messages[0]
                cb_allow = card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                parsed = parse_native_callback_data(cb_allow)
                self.assertIsNotNone(parsed)

                # /sleep is blocked while approval is pending!
                await gw._handle_command(rt, "/sleep", chat_id=1001, thread_id=12, msg_id=100)
                self.assertIn("待处理原生审批", fake_tg.messages[-1]["text"])

                # Tap Allow once -> accepted & confirmed
                cq = {
                    "id": "cq-1",
                    "data": cb_allow,
                    "from": {"id": 777},
                    "message": {
                        "message_id": card["message_id"],
                        "chat": {"id": 1001},
                        "message_thread_id": 12,
                    },
                }
                await gw._process_callback(rt, cq, upd_id=1)
                self.assertEqual(calls, [("duoji", "apr_live_7", "allow_once", "rh_7")])
                self.assertIn((1001, card["message_id"]), fake_tg.cleared)
                self.assertEqual(
                    gw.store.get_native_approval("duoji", "apr_live_7")["state"],
                    STATE_APPROVAL_CONFIRMED,
                )
                self.assertIn("已确认允许", fake_tg.messages[-1]["text"])

                # Second tap with new callback_query_id MUST NOT re-submit
                cq2 = dict(cq, id="cq-2")
                await gw._process_callback(rt, cq2, upd_id=2)
                self.assertEqual(len(calls), 1)
                self.assertTrue(fake_tg.answers[-1]["show_alert"])

                # Ambiguous transport error transitions to APPROVAL_UNKNOWN without retry
                async def fake_timeout(*_a, **_kw):
                    raise TimeoutError("network dropped")

                gw._submit_native_approval = fake_timeout
                await gw._send_native_approval_card_or_notice(
                    rt,
                    {"approval_id": "apr_unk", "request_hash": "rh_unk", "kind": "egress"},
                    chat_id=1001, thread_id=None, reply_to=None,
                )
                card_u = fake_tg.messages[-1]
                cb_u = card_u["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                await gw._process_callback(
                    rt,
                    {
                        "id": "cq-u",
                        "data": cb_u,
                        "from": {"id": 777},
                        "message": {"message_id": card_u["message_id"], "chat": {"id": 1001}},
                    },
                    upd_id=3,
                )
                self.assertEqual(
                    gw.store.get_native_approval("duoji", "apr_unk")["state"],
                    STATE_APPROVAL_UNKNOWN,
                )
                self.assertIn("未自动重试", fake_tg.messages[-1]["text"])
            finally:
                gw.lease_store.close()
                gw.store.close()

    async def test_screen_command_gating_sleeping_and_artifact_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Default-off gate
            gw_off, rt_off, tg_off = self._build_gateway(tmp, enable_screen=False)
            try:
                await gw_off._handle_command(rt_off, "/screen", chat_id=10, thread_id=None, msg_id=1)
                self.assertIn("enable_browser_screenshots=false", tg_off.messages[-1]["text"])
            finally:
                gw_off.lease_store.close()
                gw_off.store.close()

        with tempfile.TemporaryDirectory() as tmp:
            # 2. Enabled: sleeping VM is NOT woken; active screenshot delivered via ArtifactStore
            gw, rt, fake_tg = self._build_gateway(tmp, enable_screen=True)
            try:
                async def fake_sleeping(*_a, **_kw):
                    return None, {"ok": False, "code": "vm_sleeping"}

                gw._capture_browser_screenshot = fake_sleeping
                await gw._handle_command(rt, "/screen", chat_id=20, thread_id=3, msg_id=5)
                self.assertIn("休眠", fake_tg.messages[-1]["text"])
                self.assertEqual(len(fake_tg.photos), 0)

                async def fake_capture(account, user, sha, *, artifact_store, channel, turn_id, session_id=None, task_id=None, **_kw):
                    # Verify LEASE_BROWSER_SESSION blocks sleep while /screen runs!
                    sleep_lease, reason = gw.lease_store.try_acquire_sleep_gate(
                        account, channel="wechat", ttl_sec=30.0
                    )
                    self.assertIsNone(sleep_lease)
                    self.assertIn(LEASE_BROWSER_SESSION, reason or "")
                    rec = artifact_store.ingest_image_bytes(
                        _make_png(640, 480),
                        account=account,
                        channel=channel,
                        turn_id=turn_id,
                        session_id=session_id,
                        native_artifact_id="act_9",
                    )
                    return rec, {"ok": True}

                gw._capture_browser_screenshot = fake_capture
                await gw._handle_command(rt, "/screen", chat_id=20, thread_id=3, msg_id=6)
                self.assertEqual(len(fake_tg.photos), 1)
                self.assertEqual(fake_tg.photos[0]["chat_id"], 20)
                self.assertEqual(fake_tg.photos[0]["thread_id"], 3)
                self.assertIn("640×480", fake_tg.photos[0]["caption"])

                # Lease is cleanly released after /screen completes!
                sleep_after, reason_after = gw.lease_store.try_acquire_sleep_gate(
                    "duoji", channel="wechat", ttl_sec=30.0
                )
                self.assertIsNotNone(sleep_after)
                self.assertIsNone(reason_after)
            finally:
                gw.lease_store.close()
                gw.store.close()

    async def test_failed_card_send_recovers_with_rotated_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw, rt, fake_tg = self._build_gateway(tmp, enable_native=True)
            try:
                orig_send = fake_tg.send_message
                fail_once = {"flag": True}

                async def flaky_send(*args, **kwargs):
                    if fail_once["flag"]:
                        fail_once["flag"] = False
                        raise RuntimeError("transient telegram timeout")
                    return await orig_send(*args, **kwargs)

                fake_tg.send_message = flaky_send
                rec_payload = {
                    "approval_id": "apr_retry_card",
                    "request_hash": "rh_retry",
                    "kind": "egress",
                    "display_name": "Retry card",
                }
                with self.assertRaises(RuntimeError):
                    await gw._send_native_approval_card_or_notice(
                        rt, rec_payload, chat_id=50, thread_id=None, reply_to=None
                    )
                failed_row = gw.store.get_native_approval("duoji", "apr_retry_card")
                assert failed_row is not None
                self.assertEqual(failed_row["dispatch_state"], "card_failed")
                self.assertIsNone(failed_row["card_message_id"])
                old_hash = failed_row["callback_token_hash"]

                # Second attempt MUST recover, rotate token, and bind the sent card!
                await gw._send_native_approval_card_or_notice(
                    rt, rec_payload, chat_id=50, thread_id=None, reply_to=None
                )
                recovered = gw.store.get_native_approval("duoji", "apr_retry_card")
                assert recovered is not None
                self.assertEqual(recovered["dispatch_state"], "card_sent")
                self.assertIsNotNone(recovered["card_message_id"])
                self.assertNotEqual(recovered["callback_token_hash"], old_hash)
            finally:
                gw.lease_store.close()
                gw.store.close()

    async def test_bot_commands_menu_reflects_feature_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw_on, rt_on, tg_on = self._build_gateway(tmp, enable_native=True, enable_screen=True)
            try:
                await gw_on._sync_bot_commands(rt_on)
                names_on = [c["command"] for c in tg_on.commands]
                self.assertIn("status", names_on)
                self.assertIn("approvals", names_on)
                self.assertIn("screen", names_on)
            finally:
                gw_on.lease_store.close()
                gw_on.store.close()

        with tempfile.TemporaryDirectory() as tmp:
            gw_off, rt_off, tg_off = self._build_gateway(tmp, enable_native=False, enable_screen=False)
            try:
                await gw_off._sync_bot_commands(rt_off)
                names_off = [c["command"] for c in tg_off.commands]
                self.assertIn("status", names_off)
                self.assertNotIn("approvals", names_off)
                self.assertNotIn("screen", names_off)
            finally:
                gw_off.lease_store.close()
                gw_off.store.close()


if __name__ == "__main__":
    unittest.main()
