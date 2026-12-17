"""Regression tests for PR #27 hotfix gaps (ACL bypass, bridge ID validation,
main-chat screenshot isolation, redaction/payment boundaries, /watch lease timeout
& thread_id check, approval expiry filtering, read-only --check, doctor edge cases).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_GW_DIR = Path(__file__).resolve().parent.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from muse_artifacts import ArtifactStore
from muse_delivery import TaskStore
from muse_doctor import collect_stats, run_health
from muse_native_approvals import (
    _detect_sensitive_payment,
    parse_approval_item,
    redact_approval_text,
)
from muse_web_bridge import capture_browser_screenshot, submit_native_approval
from muse_web_control import select_preview_candidates
from runtime_lease import LEASE_BROWSER_SESSION, LeaseTimeoutError
from tg_muse_ondemand_gateway import AccountConfig, AccountRuntime, Gateway, GatewayConfig


def _write_private_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)
    return path


class _DummyTG:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.answered: list[tuple[str, str]] = []

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to_message_id: int | None = None,
        thread_id: int | None = None,
        reply_markup: dict | None = None,
    ) -> dict:
        self.sent.append(
            {
                "chat_id": chat_id,
                "text": text,
                "reply_to": reply_to_message_id,
                "thread_id": thread_id,
            }
        )
        return {"message_id": len(self.sent)}

    async def answer_callback_query(self, cq_id: str, text: str = "") -> None:
        self.answered.append((cq_id, text))


class _DummySock:
    async def probe_ready(self) -> tuple[bool, str | None]:
        return (True, "demo")


class AuditPR27HotfixTests(unittest.IsolatedAsyncioTestCase):
    async def test_use_zero_switch_new_rename_blocked_and_other_bot_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            acc = AccountConfig(
                name="demo",
                bot_token="123456:FAKE_TOKEN_FOR_TEST_ONLY",
                socket_path=str(root / "demo.sock"),
                systemd_unit="musegadget@demo.service",
                allowed_users={100},
                allowed_chats={-100999},
                enable_browser_screenshots=True,
                enable_live_browser_preview=True,
                web_wake_profile="muse-wake-demo",
                web_wake_vm_sha256="a" * 64,
            )
            cfg = GatewayConfig(
                accounts=[acc],
                state_file=str(root / "state.json"),
                turn_db=str(root / "turns.sqlite3"),
                inbox_dir=str(root / "inbox"),
                allowed_user_ids={100},
                allowed_chat_ids={-100999},
            )
            gw = Gateway(cfg)
            try:
                rt = AccountRuntime(cfg=acc, tg=_DummyTG(), sock=_DummySock(), bot_username="my_muse_bot")
                rt.start_new_session(-100999, None)
                orig_sid = rt.resolve_session_id(-100999, None)
                self.assertIsNotNone(orig_sid)

                for bad_cmd in ("/use 0", "/switch 0", "/new", "/rename 1 hijack"):
                    handled = await gw._handle_command(
                        rt,
                        bad_cmd,
                        -100999,
                        None,
                        10,
                        sender_user_id=999,
                        enforce_user_acl=True,
                    )
                    self.assertTrue(handled)
                # Session must remain unchanged (never switched back to main)
                self.assertEqual(rt.resolve_session_id(-100999, None), orig_sid)
                self.assertEqual(len(rt.tg.sent), 4)
                for msg in rt.tg.sent:
                    self.assertIn("仅限白名单管理员", msg["text"])

                # Commands addressed to another bot in a group must be ignored
                ignored = await gw._handle_command(
                    rt,
                    "/status@someone_elses_bot",
                    -100999,
                    None,
                    11,
                    sender_user_id=100,
                )
                self.assertFalse(ignored)
            finally:
                gw.store.close()
                gw.lease_store.close()

    async def test_web_bridge_rejects_flag_injection_and_traversal_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ArtifactStore(Path(tmp) / "artifacts")
            with mock.patch("muse_web_bridge._run_worker") as run_worker:
                for bad in ("--include-task-lease", "-foo", "..", "a..b", ".hidden"):
                    art, meta = await capture_browser_screenshot(
                        "demo",
                        "muse-wake-demo",
                        "a" * 64,
                        artifact_store=store,
                        channel="telegram",
                        turn_id="t1",
                        task_id=bad,
                    )
                    self.assertIsNone(art)
                    self.assertEqual(meta["code"], "invalid_task_id")

                    res = await submit_native_approval(
                        "demo",
                        "muse-wake-demo",
                        "a" * 64,
                        bad,
                        "allow_once",
                    )
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["code"], "invalid_approval_id")
                run_worker.assert_not_called()

    def test_select_preview_candidates_blocks_main_and_explicit_task_cross_session_leak(self) -> None:
        side_only = [
            {
                "task_id": "task-side-1",
                "task_session_id": "sess-side-uuid-1",
                "path": "/fs/raw/workspace/.hatch-browser/s1.jpg",
            }
        ]
        # Main chat ("default") must NOT fall back to a side-chat task
        m1, err1, _ = select_preview_candidates(side_only, session_id="default")
        self.assertEqual(m1, [])
        self.assertEqual(err1, "session_task_not_found")

        # Explicit task_id from main chat or another side session must also be rejected
        m2, err2, _ = select_preview_candidates(side_only, task_id="task-side-1", session_id="default")
        self.assertEqual(m2, [])
        self.assertEqual(err2, "session_task_not_found")

        m3, err3, _ = select_preview_candidates(side_only, task_id="task-side-1", session_id="sess-side-uuid-2")
        self.assertEqual(m3, [])
        self.assertEqual(err3, "session_task_not_found")

        # Main-chat candidate matches session_id="default"
        main_cand = [
            {
                "task_id": "task-main-1",
                "task_session_id": "default",
                "path": "/fs/raw/workspace/.hatch-browser/m1.jpg",
            }
        ]
        m4, err4, _ = select_preview_candidates(main_cand, session_id="default")
        self.assertIsNone(err4)
        self.assertEqual(len(m4), 1)

    def test_redaction_json_and_cookies_plus_payment_word_boundaries(self) -> None:
        redacted_json = redact_approval_text('{"token": "ghp_supersecret123456", "ok": true}')
        self.assertNotIn("ghp_supersecret123456", redacted_json)

        redacted_cookie = redact_approval_text("Cookie: a=1; session=xyz123secret; theme=dark")
        self.assertNotIn("xyz123secret", redacted_cookie)

        # Benign words containing "order" or bare "file transfer" should not false-positive
        self.assertFalse(
            _detect_sensitive_payment(
                {"reason": "file transfer on keyboard border"},
                "tool",
                raw_kind="tool",
            )
        )
        # Real financial terms still blocked
        self.assertTrue(
            _detect_sensitive_payment(
                {"reason": "Wire transfer for invoice #42"},
                "tool",
                raw_kind="tool",
            )
        )
        self.assertTrue(
            _detect_sensitive_payment(
                {"host": "checkout.stripe.com"},
                "egress",
                raw_kind="egress",
            )
        )

    async def test_watch_lease_timeout_notifies_user_and_callback_checks_thread_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            acc = AccountConfig(
                name="demo",
                bot_token="123456:FAKE_TOKEN_FOR_TEST_ONLY",
                socket_path=str(root / "demo.sock"),
                systemd_unit="musegadget@demo.service",
                allowed_users={100},
                enable_live_browser_preview=True,
                web_wake_profile="muse-wake-demo",
                web_wake_vm_sha256="a" * 64,
            )
            cfg = GatewayConfig(
                accounts=[acc],
                state_file=str(root / "state.json"),
                turn_db=str(root / "turns.sqlite3"),
                inbox_dir=str(root / "inbox"),
                allowed_user_ids={100},
                allowed_chat_ids=set(),
            )
            gw = Gateway(cfg)
            try:
                rt = AccountRuntime(cfg=acc, tg=_DummyTG(), sock=_DummySock())

                class _BusyLeaseCtx:
                    async def __aenter__(self):
                        raise LeaseTimeoutError("browser lease busy")

                    async def __aexit__(self, *args):
                        return False

                with mock.patch.object(gw.lease_store, "hold_lease", return_value=_BusyLeaseCtx()):
                    await gw._run_live_watch(
                        rt,
                        chat_id=100,
                        thread_id=5,
                        reply_to=1,
                        duration_sec=15,
                        task_arg=None,
                        watch_key=("demo", 100, 5),
                        token="tok1234567890abcdef",
                        stop_evt=asyncio.Event(),
                        refresh_evt=asyncio.Event(),
                    )
                self.assertEqual(len(rt.tg.sent), 1)
                self.assertIn("占用浏览器会话", rt.tg.sent[0]["text"])

                # Callback from wrong thread_id must be rejected
                stop_evt = asyncio.Event()
                wkey = ("demo", -1001, 42)
                tok = "AbCdEfGh12345678"
                gw._active_watches[wkey] = {
                    "token": tok,
                    "stop_event": stop_evt,
                    "refresh_event": asyncio.Event(),
                    "message_id": 77,
                }
                gw._watch_tokens[tok] = wkey
                cq = {
                    "id": "cq-wrong-thread",
                    "from": {"id": 100},
                    "data": f"mw:{tok}:stop",
                    "message": {
                        "message_id": 77,
                        "message_thread_id": 99,  # wrong topic!
                        "chat": {"id": -1001},
                    },
                }
                await gw._process_callback(rt, cq, upd_id=1)
                self.assertFalse(stop_evt.is_set())
                self.assertEqual(rt.tg.answered[-1], ("cq-wrong-thread", "该实时预览已结束"))
            finally:
                gw.store.close()
                gw.lease_store.close()

    def test_list_pending_native_approvals_excludes_expired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "turns.sqlite3")
            try:
                now = time.time()
                rec_expired = parse_approval_item(
                    {
                        "approval_id": "ap-exp",
                        "kind": "egress",
                        "status": "pending",
                        "session_id": "default",
                        "expires_at_ms": int((now - 60) * 1000),
                    },
                )
                rec_live = parse_approval_item(
                    {
                        "approval_id": "ap-live",
                        "kind": "egress",
                        "status": "pending",
                        "session_id": "default",
                        "expires_at_ms": int((now + 300) * 1000),
                    },
                )
                assert rec_expired is not None and rec_live is not None
                store.upsert_native_approval(
                    account="demo",
                    native_approval_id=rec_expired.approval_id,
                    request_hash=rec_expired.request_hash,
                    sanitized_summary="expired",
                    session_id="default",
                    expires_at=now - 60,
                    now=now,
                )
                store.upsert_native_approval(
                    account="demo",
                    native_approval_id=rec_live.approval_id,
                    request_hash=rec_live.request_hash,
                    sanitized_summary="live",
                    session_id="default",
                    expires_at=now + 300,
                    now=now,
                )
                pending = store.list_pending_native_approvals("demo", now=now)
                self.assertEqual([r["native_approval_id"] for r in pending], ["ap-live"])
                self.assertEqual(store.recover_stuck_native_approvals(stale_sec=10.0, now=now), 0)
            finally:
                store.close()

    async def test_gateway_check_is_readonly_and_doctor_handles_corrupt_alert_and_null_by_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "turns.sqlite3"
            tg_cfg = _write_private_json(
                root / "tg.json",
                {
                    "turn_db": str(db_path),
                    "state_file": str(root / "state.json"),
                    "allowed_user_ids": [12345],
                    "accounts": [
                        {
                            "name": "bot-a",
                            "bot_token": "999999:FAKE_TOKEN_FOR_TEST_ONLY",
                            "socket_path": str(root / "bot-a.sock"),
                            "systemd_unit": "musegadget@demo.service",
                        }
                    ],
                },
            )
            # --check MUST NOT create turns.sqlite3 when absent
            proc = subprocess.run(
                [sys.executable, str(_GW_DIR / "tg_muse_ondemand_gateway.py"), "--config", str(tg_cfg), "--check"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertFalse(db_path.exists())

            # Doctor handles corrupt alert JSON, poll_err_first_seen, and by_id: null
            wc_cfg = _write_private_json(
                root / "wc.json",
                {
                    "turn_db": str(db_path),
                    "state_file": str(root / "wc_state.json"),
                    "credential_dir": str(root / "creds"),
                    "inbox_dir": str(root / "inbox"),
                    "accounts": [
                        {
                            "name": "wx-a",
                            "muse_account": "bot-a",
                            "socket_path": str(root / "bot-a.sock"),
                            "systemd_unit": "musegadget@demo.service",
                        }
                    ],
                },
            )
            alert_file = root / "alerts" / "wx-a.json"
            alert_file.parent.mkdir(parents=True, exist_ok=True)
            alert_file.write_text("{not valid json", encoding="utf-8")
            items_bad = await run_health(wechat_config=wc_cfg, offline=True)
            bad_alert = next(i for i in items_bad if i.name == "wechat.alert.wx-a")
            self.assertEqual(bad_alert.status, "warn")

            alert_file.write_text(json.dumps({"poll_err_first_seen": 12345}), encoding="utf-8")
            items_err = await run_health(wechat_config=wc_cfg, offline=True)
            err_alert = next(i for i in items_err if i.name == "wechat.alert.wx-a")
            self.assertEqual(err_alert.status, "warn")

            _write_private_json(root / "quotes" / "wx-a" / "u1.json", {"by_id": None})
            snap = collect_stats(wechat_config=wc_cfg)
            self.assertEqual(snap["wechat"]["quote_cache_entries"]["wx-a"], 0)


if __name__ == "__main__":
    unittest.main()
