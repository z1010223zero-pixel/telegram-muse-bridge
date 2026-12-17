"""Unit tests for gadget-gateway/muse_doctor.py ops diagnostics CLI."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

_GW_DIR = Path(__file__).resolve().parent.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from muse_delivery import TaskStore
from muse_doctor import (
    EXIT_CRIT,
    EXIT_OK,
    EXIT_WARN,
    collect_stats,
    main,
    run_health,
    run_preflight,
    run_smoke_test,
)
from runtime_lease import RuntimeLeaseStore, default_lease_db_path
from tg_muse_ondemand_gateway import load_config


def _write_private_json(path: Path, payload: dict, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, mode)
    return path


def _make_tg_config(root: Path, *, enable_screen: bool = False, mode: int = 0o600) -> Path:
    return _write_private_json(
        root / "tg.json",
        {
            "turn_db": str(root / "turns.sqlite3"),
            "state_file": str(root / "state.json"),
            "allowed_user_ids": [12345],
            "accounts": [
                {
                    "name": "bot-a",
                    "bot_token": "999999:SUPER_SECRET_BOT_TOKEN_NEVER_LEAK",
                    "socket_path": str(root / "bot-a.sock"),
                    "systemd_unit": "musegadget-bot-a.service",
                    "enable_browser_screenshots": enable_screen,
                }
            ],
        },
        mode=mode,
    )


def _make_wechat_config(root: Path, *, create_creds: bool = True) -> Path:
    cred_dir = root / "creds"
    if create_creds:
        _write_private_json(
            cred_dir / "wx-a" / "credentials.json",
            {
                "token": "WECHAT_SECRET_TOKEN_NEVER_LEAK",
                "bot_id": "wx-bot-1",
                "user_id": "owner-wx-1",
                "baseurl": "https://ilinkai.weixin.qq.com",
            },
        )
    return _write_private_json(
        root / "wechat.json",
        {
            "turn_db": str(root / "turns.sqlite3"),
            "state_file": str(root / "wechat_state.json"),
            "credential_dir": str(cred_dir),
            "inbox_dir": str(root / "inbox"),
            "accounts": [
                {
                    "name": "wx-a",
                    "muse_account": "bot-a",
                    "socket_path": str(root / "bot-a.sock"),
                    "systemd_unit": "musegadget-bot-a.service",
                }
            ],
        },
    )


class FakeTelegramClient:
    def __init__(self, token: str, *, fail: bool = False) -> None:
        self.token = token
        self.fail = fail

    async def get_me(self) -> dict:
        if self.fail:
            raise RuntimeError(f"boom {self.token}")
        return {"id": 42, "username": "demo_muse_bot"}


class MuseDoctorTests(unittest.IsolatedAsyncioTestCase):
    def test_preflight_checks_permissions_and_web_worker(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg = _make_tg_config(root, enable_screen=False, mode=0o600)
            items = run_preflight(tg_config=tg_cfg)
            self.assertTrue(all(i.status in ("ok", "skip") for i in items))

            # Insecure 0644 config must raise CRIT
            if os.name == "posix":
                os.chmod(tg_cfg, 0o644)
                bad_items = run_preflight(tg_config=tg_cfg)
                self.assertTrue(any(i.status == "crit" and "permissions" in i.name for i in bad_items))
                os.chmod(tg_cfg, 0o600)

            # Enabled /screen with missing worker Python must raise CRIT
            tg_screen = _make_tg_config(root / "s2", enable_screen=True)
            screen_items = run_preflight(
                tg_config=tg_screen, worker_python=str(root / "nonexistent-python")
            )
            self.assertTrue(
                any(i.status == "crit" and i.name == "tg.web_control_venv" for i in screen_items)
            )

    async def test_health_live_and_offline_never_leaks_secrets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg = _make_tg_config(root)
            wc_cfg = _make_wechat_config(root, create_creds=True)
            # Initialize ledger DB
            store = TaskStore(str(root / "turns.sqlite3"))
            store.close()

            items = await run_health(
                tg_config=tg_cfg,
                wechat_config=wc_cfg,
                offline=False,
                tg_probe_factory=lambda tok: FakeTelegramClient(tok, fail=False),
            )
            serialized = json.dumps([i.to_dict() for i in items])
            self.assertNotIn("SUPER_SECRET_BOT_TOKEN_NEVER_LEAK", serialized)
            self.assertNotIn("WECHAT_SECRET_TOKEN_NEVER_LEAK", serialized)
            self.assertTrue(any(i.name == "tg.probe.bot-a" and i.status == "ok" for i in items))
            self.assertTrue(any(i.name == "wechat.session.wx-a" and i.status == "ok" for i in items))

            # Failing Telegram probe must return CRIT without leaking token
            bad_items = await run_health(
                tg_config=tg_cfg,
                offline=False,
                tg_probe_factory=lambda tok: FakeTelegramClient(tok, fail=True),
            )
            bad_json = json.dumps([i.to_dict() for i in bad_items])
            self.assertNotIn("SUPER_SECRET_BOT_TOKEN_NEVER_LEAK", bad_json)
            self.assertTrue(any(i.name == "tg.probe.bot-a" and i.status == "crit" for i in bad_items))

    async def test_health_reports_wechat_expiry_alert_and_missing_credentials(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wc_cfg = _make_wechat_config(root, create_creds=False)
            store = TaskStore(str(root / "turns.sqlite3"))
            store.close()
            _write_private_json(
                root / "alerts" / "wx-a.json",
                {"expired_alerted": True, "stale_first_seen": 1000},
            )
            items = await run_health(wechat_config=wc_cfg, offline=True)
            self.assertTrue(any(i.name == "wechat.session.wx-a" and i.status == "warn" for i in items))
            self.assertTrue(any(i.name == "wechat.alert.wx-a" and i.status == "crit" for i in items))

    def test_stats_and_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg = _make_tg_config(root)
            wc_cfg = _make_wechat_config(root, create_creds=True)
            store = TaskStore(str(root / "turns.sqlite3"))
            store.close()
            _write_private_json(
                root / "quotes" / "wx-a.json",
                {"by_id": {"m1": {"text": "hi", "at": 1}}, "svr_to_id": {}},
            )
            snap = collect_stats(tg_config=tg_cfg, wechat_config=wc_cfg)
            self.assertEqual(snap["wechat"]["quote_cache_entries"]["wx-a"], 1)
            self.assertEqual(snap["telegram"]["accounts"][0]["name"], "bot-a")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["preflight", "--tg-config", str(tg_cfg), "--json"])
            self.assertEqual(rc, EXIT_OK)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["status"], "OK")

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = main(["smoke-test", "--tg-config", str(tg_cfg), "--no-send"])
            self.assertEqual(rc2, EXIT_OK)

            # No configs -> WARN
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = main(["preflight"])
            self.assertEqual(rc3, EXIT_WARN)

    async def test_health_readonly_leases_accurate_open_turns_and_real_wal_check(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg = _make_tg_config(root)
            db_path = root / "turns.sqlite3"
            store = TaskStore(str(db_path))
            t_done = store.create_turn(
                account="bot-a",
                session_id=None,
                session_key="__main__",
                chat_id=1,
                thread_id=None,
                user_tg_msg_id=10,
            )
            store.update(t_done, status="finished")
            t_run = store.create_turn(
                account="bot-a",
                session_id=None,
                session_key="__main__",
                chat_id=1,
                thread_id=None,
                user_tg_msg_id=11,
            )
            store.update(t_run, status="running")
            store.close()

            lease_db = Path(default_lease_db_path(str(db_path)))
            leases = RuntimeLeaseStore(str(lease_db))
            leases.try_acquire("bot-a", "session", holder_id="holder-active", ttl_sec=300.0)
            leases.try_acquire("bot-a", "wake", holder_id="old-owner", now=1.0, ttl_sec=1.0)
            leases.close()

            items = await run_health(tg_config=tg_cfg, offline=True)
            integrity_item = next(i for i in items if i.name == "ledger.integrity")
            lease_item = next(i for i in items if i.name == "ledger.leases")

            self.assertEqual(integrity_item.status, "ok")
            self.assertEqual(integrity_item.meta["journal_mode"], "wal")
            self.assertEqual(integrity_item.meta["open_turns"], 1)
            self.assertEqual(lease_item.status, "ok")
            self.assertEqual(lease_item.meta["active_leases"], 1)

            # Verify expired row still exists (strictly read-only inspection)
            with sqlite3.connect(str(lease_db)) as lconn:
                total_rows = lconn.execute("SELECT COUNT(*) FROM runtime_leases").fetchone()[0]
            self.assertEqual(total_rows, 2)

            # Non-WAL journal mode must report WARN instead of falsely claiming WAL ok
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute("PRAGMA journal_mode = DELETE")
            non_wal_items = await run_health(tg_config=tg_cfg, offline=True)
            non_wal_integrity = next(i for i in non_wal_items if i.name == "ledger.integrity")
            self.assertEqual(non_wal_integrity.status, "warn")
            self.assertEqual(non_wal_integrity.meta["journal_mode"], "delete")

    async def test_health_respects_custom_telegram_api_base(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg = _write_private_json(
                root / "tg-custom.json",
                {
                    "turn_db": str(root / "turns.sqlite3"),
                    "state_file": str(root / "state.json"),
                    "allowed_user_ids": [12345],
                    "telegram_api_base": "https://tg-proxy.example.test",
                    "telegram_api_allowed_hosts": ["tg-proxy.example.test"],
                    "accounts": [
                        {
                            "name": "bot-a",
                            "bot_token": "999999:SUPER_SECRET_BOT_TOKEN_NEVER_LEAK",
                            "socket_path": str(root / "bot-a.sock"),
                            "systemd_unit": "musegadget-bot-a.service",
                        }
                    ],
                },
            )
            store = TaskStore(str(root / "turns.sqlite3"))
            store.close()

            seen_bases: list[str] = []

            async def _fake_get_me(client_self) -> dict:
                seen_bases.append(client_self.api_base)
                return {"id": 99, "username": "proxied_bot"}

            with mock.patch("muse_doctor.TelegramClient.get_me", new=_fake_get_me):
                items = await run_health(tg_config=tg_cfg, offline=False)

            self.assertEqual(seen_bases, ["https://tg-proxy.example.test"])
            probe = next(i for i in items if i.name == "tg.probe.bot-a")
            self.assertEqual(probe.status, "ok")
            self.assertIn("@proxied_bot", probe.detail)

    def test_preflight_checks_global_remote_control_flags_and_per_user_quote_stats(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg = _write_private_json(
                root / "tg-global-flag.json",
                {
                    "turn_db": str(root / "turns.sqlite3"),
                    "state_file": str(root / "state.json"),
                    "allowed_user_ids": [12345],
                    "enable_native_approvals": True,
                    "accounts": [
                        {
                            "name": "bot-a",
                            "bot_token": "999999:SUPER_SECRET_BOT_TOKEN_NEVER_LEAK",
                            "socket_path": str(root / "bot-a.sock"),
                            "systemd_unit": "musegadget-bot-a.service",
                        }
                    ],
                },
            )
            items = run_preflight(
                tg_config=tg_cfg,
                worker_python=str(root / "missing-worker-python"),
            )
            self.assertTrue(
                any(i.status == "crit" and i.name == "tg.web_control_venv" for i in items)
            )

            # Verify per-user quote cache directory layout is counted in collect_stats()
            wc_cfg = _make_wechat_config(root, create_creds=True)
            _write_private_json(
                root / "quotes" / "wx-a" / "user_a.json",
                {"by_id": {"m1": {"text": "a"}, "m2": {"text": "b"}}, "svr_to_id": {}},
            )
            _write_private_json(
                root / "quotes" / "wx-a" / "user_b.json",
                {"by_id": {"m3": {"text": "c"}}, "svr_to_id": {}},
            )
            snap = collect_stats(wechat_config=wc_cfg)
            self.assertEqual(snap["wechat"]["quote_cache_entries"]["wx-a"], 3)

    def test_gateway_cli_check_flag_and_enable_voice_entry_opt_in(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg = _make_tg_config(root)
            cfg_default = load_config(tg_cfg, check_permissions=True)
            self.assertFalse(cfg_default.enable_voice_entry)

            tg_cfg_voice = _write_private_json(
                root / "tg-voice.json",
                {
                    "turn_db": str(root / "turns.sqlite3"),
                    "state_file": str(root / "state.json"),
                    "allowed_user_ids": [12345],
                    "enable_voice_entry": True,
                    "accounts": [
                        {
                            "name": "bot-a",
                            "bot_token": "999999:SUPER_SECRET_BOT_TOKEN_NEVER_LEAK",
                            "socket_path": str(root / "bot-a.sock"),
                            "systemd_unit": "musegadget-bot-a.service",
                        }
                    ],
                },
            )
            cfg_voice = load_config(tg_cfg_voice, check_permissions=True)
            self.assertTrue(cfg_voice.enable_voice_entry)

            proc = subprocess.run(
                [
                    sys.executable,
                    str(_GW_DIR / "tg_muse_ondemand_gateway.py"),
                    "--config",
                    str(tg_cfg),
                    "--check",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("OK bot-a", proc.stdout)


if __name__ == "__main__":
    unittest.main()
