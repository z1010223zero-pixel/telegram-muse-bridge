"""Regression tests for Audit Batch 2 (P1 stability, sessions, approvals, artifacts, renderer)."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

_GW_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _GW_DIR.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from muse_artifacts import _safe_segment
from muse_delivery import (
    STATE_APPROVAL_CONFIRMED,
    STATE_APPROVAL_DENIED,
    STATE_APPROVAL_SUBMITTING,
    STATE_APPROVAL_UNKNOWN,
    TaskStore,
)
from muse_web_control import _SAFE_ID_RE, extract_preview_candidates
from tg_muse_ondemand_gateway import AccountConfig, AccountRuntime, MuseSocketClient, redact_secrets


def _load_telegram_bot():
    p = _REPO_ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py"
    spec = importlib.util.spec_from_file_location("telegram_bot_mod", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class AuditP1Tests(unittest.TestCase):
    def test_telegram_side_session_max_epoch_prevents_uuid_collision(self):
        cfg = AccountConfig(
            name="a", bot_token="1:t", socket_path="/tmp/a.sock", systemd_unit="a.service"
        )
        rt = AccountRuntime(cfg=cfg, tg=None, sock=MuseSocketClient("/tmp/a.sock"))
        s1 = rt.start_new_session(100, None)
        s2 = rt.start_new_session(100, None)
        self.assertNotEqual(s1, s2)
        # Switch back to #1 -> #2 must STILL exist in list_sessions and remain selectable!
        self.assertEqual(rt.select_session(100, None, 1), s1)
        items, mode, current = rt.list_sessions(100, None)
        self.assertEqual(len(items), 2)
        self.assertEqual(current, 1)
        self.assertEqual(rt.select_session(100, None, 2), s2)
        # Next /new MUST produce #3 (never collide with #2!)
        s3 = rt.start_new_session(100, None)
        self.assertNotIn(s3, (s1, s2))
        items2, _, _ = rt.list_sessions(100, None)
        self.assertEqual(len(items2), 3)

    def test_token_redaction_handles_trailing_hyphen_tokens(self):
        tok = "123456789:ABCDEFGH_1234567890-"
        redacted = redact_secrets(f"error calling with {tok} failed")
        self.assertNotIn(tok, redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_safe_segment_disambiguates_cjk_prefix_collisions(self):
        a = _safe_segment("多吉1", field_name="account")
        b = _safe_segment("测试1", field_name="account")
        self.assertNotEqual(a, b)

    def test_web_control_rejects_leading_hyphen_and_dotdot_paths(self):
        self.assertIsNone(_SAFE_ID_RE.fullmatch("-evil-flag"))
        self.assertIsNotNone(_SAFE_ID_RE.fullmatch("browser-task:abc_1"))
        cands = extract_preview_candidates(
            {
                "tasks": [
                    {
                        "task_id": "t1",
                        "preview_url": "/api/browser-activity/actions/a..b/snapshot",
                    }
                ]
            }
        )
        self.assertEqual(cands, [])

    def test_native_approval_finalize_rejected_does_not_lie_and_stuck_submitting_recovers(self):
        with tempfile.TemporaryDirectory() as temp:
            store = TaskStore(Path(temp) / "turns.sqlite3")
            try:
                _, _, tok = store.upsert_native_approval(
                    account="duoji",
                    native_approval_id="ap-1",
                    request_hash="h1",
                    sanitized_summary="summary",
                    is_sensitive_payment=False,
                    now=1000.0,
                )
                # Before card is bound (card_chat_id=NULL), claim MUST fail closed!
                _, reason_unbound = store.claim_native_approval_decision(
                    account="duoji",
                    callback_token=tok,
                    decision="allow_once",
                    actor_id=100,
                    chat_id=100,
                    thread_id=None,
                    message_id=50,
                    now=1005.0,
                )
                self.assertEqual(reason_unbound, "chat_mismatch")

                store.bind_native_approval_card(
                    account="duoji",
                    native_approval_id="ap-1",
                    chat_id=100,
                    thread_id=None,
                    message_id=50,
                )
                _, reason = store.claim_native_approval_decision(
                    account="duoji",
                    callback_token=tok,
                    decision="allow_once",
                    actor_id=100,
                    chat_id=100,
                    thread_id=None,
                    message_id=50,
                    now=1010.0,
                )
                self.assertEqual(reason, "claimed")

                # Generic 403/409 rejected MUST become UNKNOWN, NOT DENIED!
                fin = store.finalize_native_approval_decision(
                    "duoji", "ap-1", outcome="rejected", remote_status="", error="http_409", now=1012.0
                )
                self.assertEqual(fin["state"], STATE_APPROVAL_UNKNOWN)

                # If server explicitly says already approved on rejected, mark CONFIRMED!
                _, _, tok2 = store.upsert_native_approval(
                    account="duoji",
                    native_approval_id="ap-2",
                    request_hash="h2",
                    sanitized_summary="summary2",
                    is_sensitive_payment=False,
                    now=1000.0,
                )
                store.bind_native_approval_card(
                    account="duoji", native_approval_id="ap-2", chat_id=100, thread_id=None, message_id=51
                )
                store.claim_native_approval_decision(
                    account="duoji",
                    callback_token=tok2,
                    decision="allow_once",
                    actor_id=100,
                    chat_id=100,
                    thread_id=None,
                    message_id=51,
                    now=1010.0,
                )
                fin2 = store.finalize_native_approval_decision(
                    "duoji", "ap-2", outcome="rejected", remote_status="approved", now=1012.0
                )
                self.assertEqual(fin2["state"], STATE_APPROVAL_CONFIRMED)

                # Stuck APPROVAL_SUBMITTING after crash recovers so /sleep is not deadlocked forever
                _, _, tok3 = store.upsert_native_approval(
                    account="duoji",
                    native_approval_id="ap-3",
                    request_hash="h3",
                    sanitized_summary="summary3",
                    is_sensitive_payment=False,
                    now=1000.0,
                )
                store.bind_native_approval_card(
                    account="duoji", native_approval_id="ap-3", chat_id=100, thread_id=None, message_id=52
                )
                store.claim_native_approval_decision(
                    account="duoji",
                    callback_token=tok3,
                    decision="deny_once",
                    actor_id=100,
                    chat_id=100,
                    thread_id=None,
                    message_id=52,
                    now=1010.0,
                )
                recovered = store.recover_stuck_native_approvals("duoji", stale_sec=60.0, now=1200.0)
                self.assertEqual(recovered, 1)
                self.assertEqual(store.list_pending_native_approvals("duoji"), [])
            finally:
                store.close()

    def test_telegram_bot_markdown_nested_placeholder_and_strict_split_limit(self):
        tb = _load_telegram_bot()
        html = tb.markdown_to_telegram_html("[`code`](https://example.com)")
        self.assertNotIn("\x00PH", html)
        self.assertIn("<code>code</code>", html)
        self.assertIn('href="https://example.com"', html)

        # Strict length cap even with long code fence language tag near limit
        text = "a" * 980 + "\n```" + "python" * 10 + "\n" + "x = 1\n" * 50 + "```"
        chunks = tb.split_text(text, limit=1000)
        self.assertTrue(len(chunks) >= 2)
        for ch in chunks:
            self.assertLessEqual(len(ch), 1000)


if __name__ == "__main__":
    unittest.main()
