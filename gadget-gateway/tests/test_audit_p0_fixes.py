"""Regression tests for Audit Batch 1 (P0 security, WAL/v4 schema, leases, Mode 1 router)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_GW_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _GW_DIR.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

import muse_delivery as ledger
from muse_native_approvals import parse_approval_item, redact_approval_text
from muse_web_control import select_preview_candidates
from runtime_lease import RuntimeLeaseStore
from tg_muse_ondemand_gateway import AccountConfig, AccountRuntime, Gateway, GatewayConfig, MuseSocketClient


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return {"message_id": len(self.sent)}


class AuditP0Tests(unittest.IsolatedAsyncioTestCase):
    def test_payment_guardrail_blocks_raw_kind_and_value_signals(self):
        cases = [
            {"id": "ap-1", "kind": "payment_confirmation", "status": "pending"},
            {"id": "ap-2", "kind": "checkout_approval", "status": "pending"},
            {
                "id": "ap-3",
                "kind": "egress",
                "status": "pending",
                "host": "checkout.stripe.com",
            },
            {
                "id": "ap-4",
                "kind": "tool",
                "status": "pending",
                "display_name": "Pay $999 now",
            },
            {
                "id": "ap-5",
                "kind": "permission",
                "status": "pending",
                "reason": "Bank transfer for invoice #42",
            },
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                rec = parse_approval_item(raw)
                self.assertIsNotNone(rec)
                self.assertTrue(rec.is_sensitive_payment)
                self.assertEqual(rec.display_name, "")
                self.assertEqual(rec.reason, "")

        # Non-payment egress remains non-sensitive
        benign = parse_approval_item(
            {
                "id": "ap-ok",
                "kind": "egress",
                "status": "pending",
                "host": "api.github.com",
                "display_name": "Read pull requests",
            }
        )
        self.assertIsNotNone(benign)
        self.assertFalse(benign.is_sensitive_payment)

        # Quoted secrets & Basic auth headers are redacted
        redacted = redact_approval_text(
            'token="super-secret-value" Authorization: Basic dXNlcjpwYXNz'
        )
        self.assertNotIn("super-secret-value", redacted)
        self.assertNotIn("dXNlcjpwYXNz", redacted)

    async def test_privileged_commands_reject_non_allowlisted_group_members(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            acct = AccountConfig(
                name="duoji",
                bot_token="123:tok",
                socket_path=str(root / "duoji.sock"),
                systemd_unit="musegadget@demo.service",
                enable_native_approvals=True,
                enable_browser_screenshots=True,
                enable_live_browser_preview=True,
            )
            cfg = GatewayConfig(
                allowed_user_ids={100},
                allowed_chat_ids={-100999},  # whitelisted group
                accounts=[acct],
                state_file=str(root / "state.json"),
                turn_db=str(root / "turns.sqlite3"),
                inbox_dir=str(root / "inbox"),
            )
            gw = Gateway(cfg)
            tg = FakeTelegram()
            rt = AccountRuntime(
                cfg=acct,
                tg=tg,
                sock=MuseSocketClient(acct.socket_path),
                lease_store=gw.lease_store,
                turn_store=gw.store,
            )
            try:
                for cmd in ("/screen", "/watch", "/approvals", "/sleep", "/main"):
                    with self.subTest(cmd=cmd):
                        handled = await gw._handle_command(
                            rt,
                            cmd,
                            -100999,
                            None,
                            1,
                            sender_user_id=999,  # group member NOT in allowed_user_ids
                            enforce_user_acl=True,
                        )
                        self.assertTrue(handled)
                        self.assertIn("⛔", tg.sent[-1]["text"])
            finally:
                gw.store.close()
                gw.lease_store.close()

    def test_select_preview_candidates_never_falls_back_across_side_sessions(self):
        cands = [
            {
                "task_id": "task-A",
                "task_session_id": "sess-owner",
                "path": "/fs/raw/workspace/.hatch-browser/a.jpg",
            }
        ]
        matched, err, avail = select_preview_candidates(cands, session_id="sess-other-sidechat")
        self.assertEqual(matched, [])
        self.assertEqual(err, "session_task_not_found")
        # Out-of-scope tasks from other sessions MUST NOT leak in available_tasks.
        self.assertEqual(avail, [])

    def test_task_store_enables_wal_migrates_legacy_v3_and_preserves_group_perms(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db_path = root / "shared" / "turns.sqlite3"
            db_path.parent.mkdir(mode=0o770)
            if os.name == "posix":
                os.chmod(db_path.parent, 0o770)

            # Seed an older v3 database missing payload_kind/media_path/media_name
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """CREATE TABLE outbound_deliveries (
                    channel TEXT NOT NULL, account TEXT NOT NULL, destination TEXT NOT NULL,
                    muse_msg_id TEXT, turn_id TEXT, idempotency_key TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
                    payload_text TEXT NOT NULL DEFAULT '', receipt_id TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    PRIMARY KEY (channel, account, destination, idempotency_key, chunk_index)
                )"""
            )
            conn.execute("PRAGMA user_version = 3")
            conn.commit()
            conn.close()
            if os.name == "posix":
                os.chmod(db_path, 0o664)  # has group rw + world r (world r must be stripped!)

            store = ledger.TaskStore(db_path)
            try:
                mode = store._db.execute("PRAGMA journal_mode").fetchone()[0].lower()
                self.assertEqual(mode, "wal")
                ver = store._db.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(ver, ledger.SCHEMA_VERSION)
                cols = {r[1] for r in store._db.execute("PRAGMA table_info(outbound_deliveries)")}
                self.assertTrue({"payload_kind", "media_path", "media_name"}.issubset(cols))
            finally:
                store.close()

            if os.name == "posix":
                # Group bits preserved (0o660 / 0o770), world bits stripped!
                self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o660)
                self.assertEqual(stat.S_IMODE(db_path.parent.stat().st_mode), 0o770)

            lease_path = root / "shared" / "turns.leases.sqlite3"
            ls = RuntimeLeaseStore(lease_path, turn_db_path=db_path)
            ls.close()
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(lease_path.stat().st_mode), 0o660)
                self.assertEqual(stat.S_IMODE(db_path.parent.stat().st_mode), 0o770)

    def test_runtime_lease_count_open_turns_fails_closed_on_lock_error(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            turn_db = root / "turns.sqlite3"
            turn_db.write_bytes(b"")  # exists so count_open_turns opens it
            ls = RuntimeLeaseStore(root / "leases.sqlite3", turn_db_path=turn_db)
            try:
                # Empty DB has no turns table -> safely 0
                self.assertEqual(ls.count_open_turns("acct"), 0)

                # Simulated lock error -> MUST fail closed (1, not 0!)
                class LockedConn:
                    def execute(self, *args, **kwargs):
                        raise sqlite3.OperationalError("database is locked")

                    def close(self):
                        pass

                with patch("runtime_lease.sqlite3.connect", return_value=LockedConn()):
                    self.assertEqual(ls.count_open_turns("acct"), 1)
            finally:
                ls.close()

    def test_mode1_router_empty_allowed_groups_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = root / "config.json"
            cfg.write_text(
                json.dumps(
                    {
                        "bot_username": "testbot",
                        "security": {
                            "fail_closed_groups": True,
                            "allowed_group_ids": [],
                        },
                    }
                ),
                encoding="utf-8",
            )
            msg = [
                {
                    "chat_id": -100777888,
                    "chat_type": "supergroup",
                    "from_id": 555,
                    "text": "@testbot hello",
                    "message_id": 1,
                }
            ]
            proc = subprocess.run(
                [
                    sys.executable,
                    str(_REPO_ROOT / "telegram-bridge/bin/router.py"),
                    "--bot-id",
                    "testbot",
                    "--base-dir",
                    str(root),
                    "--config",
                    str(cfg),
                    "--allowlist",
                    "[100]",
                    "--now",
                    "1000",
                    "--dry-run",
                ],
                input=json.dumps(msg),
                text=True,
                capture_output=True,
                check=True,
            )
            out = json.loads(proc.stdout)
            self.assertEqual(out["wake"], [])


if __name__ == "__main__":
    unittest.main()
