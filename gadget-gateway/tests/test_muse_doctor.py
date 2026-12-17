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

    def _make_wechat_preflight_config(
        self,
        root: Path,
        *,
        global_native: bool = False,
        global_screen: bool = False,
        acct_native: bool | None = None,
        acct_screen: bool | None = None,
        web_control_python: str | None = None,
        web_wake_profile: str | None = "muse-wake-demo",
        web_wake_vm_sha256: str = "a" * 64,
        cred_parent_mode: int = 0o700,
        cred_acct_mode: int = 0o700,
        cred_file_mode: int = 0o600,
        create_creds: bool = True,
        turn_db: Path | None = None,
    ) -> tuple[Path, Path]:
        cred_dir = root / "creds"
        if create_creds:
            cred_file = _write_private_json(
                cred_dir / "wx-a" / "credentials.json",
                {
                    "token": "WECHAT_SECRET_TOKEN_NEVER_LEAK",
                    "bot_id": "wx-bot-1",
                    "user_id": "owner-wx-1",
                    "baseurl": "https://ilinkai.weixin.qq.com",
                },
                mode=cred_file_mode,
            )
            if os.name == "posix":
                os.chmod(cred_dir, cred_parent_mode)
                os.chmod(cred_file.parent, cred_acct_mode)
        acct_obj: dict = {
            "name": "wx-a",
            "muse_account": "bot-a",
            "socket_path": str(root / "bot-a.sock"),
            "systemd_unit": "musegadget-bot-a.service",
        }
        if acct_native is not None:
            acct_obj["enable_native_approvals"] = acct_native
        if acct_screen is not None:
            acct_obj["enable_browser_screenshots"] = acct_screen
        if web_wake_profile is not None:
            acct_obj["web_wake_profile"] = web_wake_profile
            acct_obj["web_wake_vm_sha256"] = web_wake_vm_sha256
        payload: dict = {
            "turn_db": str(turn_db or (root / "turns.sqlite3")),
            "state_file": str(root / "wechat_state.json"),
            "credential_dir": str(cred_dir),
            "inbox_dir": str(root / "inbox"),
            "enable_native_approvals": global_native,
            "enable_browser_screenshots": global_screen,
            "accounts": [acct_obj],
        }
        if web_control_python is not None:
            payload["web_control_python"] = web_control_python
        cfg_path = _write_private_json(root / "wechat.json", payload, mode=0o600)
        return cfg_path, cred_dir

    def test_preflight_wechat_disabled_and_per_account_override_skips_web_control(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            # Case 1: both disabled globally and unset on account (no web_wake_profile) -> skip
            wc_off, _ = self._make_wechat_preflight_config(
                root / "c1",
                global_native=False,
                global_screen=False,
                web_wake_profile=None,
            )
            items = run_preflight(wechat_config=wc_off, wechat_service_unit=None)
            by_name = {i.name: i for i in items}
            self.assertEqual(by_name["wechat.turn_db_dir"].status, "ok")
            self.assertEqual(by_name["wechat.credential_dir"].status, "ok")
            self.assertEqual(by_name["wechat.credential_dir.wx-a"].status, "ok")
            self.assertEqual(by_name["wechat.credentials.wx-a"].status, "ok")
            self.assertEqual(by_name["wechat.web_control_venv"].status, "skip")
            self.assertEqual(by_name["wechat.web_control_permissions"].status, "skip")

            # Case 2: global True overridden by explicit per-account False (no web_wake_profile) -> skip
            wc_override, _ = self._make_wechat_preflight_config(
                root / "c2",
                global_native=True,
                global_screen=True,
                acct_native=False,
                acct_screen=False,
                web_wake_profile=None,
            )
            items2 = run_preflight(
                wechat_config=wc_override,
                worker_python=str(root / "missing-py"),
                wechat_service_unit=None,
            )
            by_name2 = {i.name: i for i in items2}
            self.assertEqual(by_name2["wechat.web_control_venv"].status, "skip")
            self.assertEqual(by_name2["wechat.web_control_permissions"].status, "skip")

            # Case 3: read-only notify_native_approvals=True on SDK-only non-root WeChat
            # (no enable_native_approvals / enable_browser_screenshots / web_wake_profile) -> skip!
            wc_notify_only_path, _ = self._make_wechat_preflight_config(
                root / "c3",
                global_native=False,
                global_screen=False,
                web_wake_profile=None,
            )
            wc_notify_data = json.loads(wc_notify_only_path.read_text(encoding="utf-8"))
            wc_notify_data["notify_native_approvals"] = True
            wc_notify_only_path.write_text(json.dumps(wc_notify_data), encoding="utf-8")
            os.chmod(wc_notify_only_path, 0o600)
            sdk_only_unit = root / "sdk_only.service"
            sdk_only_unit.write_text(
                "[Service]\nUser=wechat-muse\nNoNewPrivileges=true\nProtectHome=true\n",
                encoding="utf-8",
            )
            items3 = run_preflight(
                wechat_config=wc_notify_only_path,
                worker_python=str(root / "missing-py"),
                wechat_service_unit=sdk_only_unit,
            )
            by_name3 = {i.name: i for i in items3}
            self.assertEqual(by_name3["wechat.web_control_venv"].status, "skip")
            self.assertEqual(by_name3["wechat.web_control_permissions"].status, "skip")
            self.assertEqual(by_name3["wechat.web_control_worker"].status, "skip")

            # Missing turn_db parent dir -> warn
            wc_missing_db, _ = self._make_wechat_preflight_config(
                root / "c3",
                turn_db=root / "no-such-dir" / "turns.sqlite3",
            )
            items3 = run_preflight(wechat_config=wc_missing_db, wechat_service_unit=None)
            by_name3 = {i.name: i for i in items3}
            self.assertEqual(by_name3["wechat.turn_db_dir"].status, "warn")

    def test_preflight_wechat_and_tg_honor_configured_web_control_python(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fake_script = root / "muse_web_control.py"
            fake_script.write_text("# worker\n", encoding="utf-8")
            if os.name == "posix":
                os.chmod(fake_script, 0o644)

            # Missing configured web_control_python when WeChat native approvals enabled -> crit
            wc_missing, _ = self._make_wechat_preflight_config(
                root / "m1",
                global_native=True,
                web_control_python=str(root / "nonexistent-venv-python"),
            )
            with mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", fake_script):
                items = run_preflight(wechat_config=wc_missing, wechat_service_unit=None)
            by_name = {i.name: i for i in items}
            self.assertEqual(by_name["wechat.web_control_venv"].status, "crit")
            self.assertIn("nonexistent-venv-python", by_name["wechat.web_control_venv"].detail)

            # Valid configured web_control_python (sys.executable) honored when --worker-python is default -> ok
            wc_ok, _ = self._make_wechat_preflight_config(
                root / "m2",
                acct_screen=True,
                web_control_python=sys.executable,
            )
            with mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", fake_script):
                items_ok = run_preflight(wechat_config=wc_ok, wechat_service_unit=None)
            by_name_ok = {i.name: i for i in items_ok}
            self.assertEqual(by_name_ok["wechat.web_control_venv"].status, "ok")
            self.assertIn(sys.executable, by_name_ok["wechat.web_control_venv"].detail)

            # TG config also honors web_control_python when --worker-python is default
            tg_cfg = _write_private_json(
                root / "tg-wp.json",
                {
                    "turn_db": str(root / "turns.sqlite3"),
                    "state_file": str(root / "state.json"),
                    "allowed_user_ids": [12345],
                    "enable_browser_screenshots": True,
                    "web_control_python": sys.executable,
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
            tg_items = run_preflight(tg_config=tg_cfg)
            tg_by_name = {i.name: i for i in tg_items}
            self.assertEqual(tg_by_name["tg.web_control_venv"].status, "ok")
            self.assertIn(sys.executable, tg_by_name["tg.web_control_venv"].detail)

            # Directory path configured as web_control_python MUST be rejected (crit), not ok
            dir_as_py = root / "not-a-python-dir"
            dir_as_py.mkdir()
            wc_dir_py, _ = self._make_wechat_preflight_config(
                root / "m3",
                global_native=True,
                web_control_python=str(dir_as_py),
            )
            with mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", fake_script):
                wc_dir_items = run_preflight(wechat_config=wc_dir_py, wechat_service_unit=None)
            self.assertEqual(
                {i.name: i for i in wc_dir_items}["wechat.web_control_venv"].status,
                "crit",
            )

            tg_dir_cfg = _write_private_json(
                root / "tg-wp-dir.json",
                {
                    "turn_db": str(root / "turns.sqlite3"),
                    "state_file": str(root / "state.json"),
                    "allowed_user_ids": [12345],
                    "enable_browser_screenshots": True,
                    "web_control_python": str(dir_as_py),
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
            tg_dir_items = run_preflight(tg_config=tg_dir_cfg)
            self.assertEqual(
                {i.name: i for i in tg_dir_items}["tg.web_control_venv"].status,
                "crit",
            )

    @unittest.skipIf(os.name != "posix", "POSIX permission mode checks")
    def test_preflight_wechat_credential_dir_and_subdir_permissions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            # Parent 0755 (world-accessible) -> crit
            wc_world, _ = self._make_wechat_preflight_config(
                root / "p_world", cred_parent_mode=0o755, cred_acct_mode=0o700
            )
            by_world = {i.name: i for i in run_preflight(wechat_config=wc_world, wechat_service_unit=None)}
            self.assertEqual(by_world["wechat.credential_dir"].status, "crit")
            self.assertEqual(by_world["wechat.credential_dir.wx-a"].status, "ok")

            # Parent 0750 (group-accessible) -> warn
            wc_group, _ = self._make_wechat_preflight_config(
                root / "p_group", cred_parent_mode=0o750, cred_acct_mode=0o700
            )
            by_group = {i.name: i for i in run_preflight(wechat_config=wc_group, wechat_service_unit=None)}
            self.assertEqual(by_group["wechat.credential_dir"].status, "warn")
            self.assertEqual(by_group["wechat.credential_dir.wx-a"].status, "ok")

            # Parent 0700 -> ok
            wc_ok, _ = self._make_wechat_preflight_config(
                root / "p_ok", cred_parent_mode=0o700, cred_acct_mode=0o700
            )
            by_ok = {i.name: i for i in run_preflight(wechat_config=wc_ok, wechat_service_unit=None)}
            self.assertEqual(by_ok["wechat.credential_dir"].status, "ok")
            self.assertEqual(by_ok["wechat.credential_dir.wx-a"].status, "ok")

            # Per-account subdir 0750 -> crit; 0755 -> crit
            for bad_mode in (0o750, 0o755):
                wc_sub, _ = self._make_wechat_preflight_config(
                    root / f"sub_{oct(bad_mode)}", cred_parent_mode=0o700, cred_acct_mode=bad_mode
                )
                by_sub = {i.name: i for i in run_preflight(wechat_config=wc_sub, wechat_service_unit=None)}
                self.assertEqual(by_sub["wechat.credential_dir"].status, "ok")
                self.assertEqual(by_sub["wechat.credential_dir.wx-a"].status, "crit")

            # Missing credential_dir -> warn
            wc_miss, _ = self._make_wechat_preflight_config(root / "p_miss", create_creds=False)
            by_miss = {i.name: i for i in run_preflight(wechat_config=wc_miss, wechat_service_unit=None)}
            self.assertEqual(by_miss["wechat.credential_dir"].status, "warn")
            self.assertEqual(by_miss["wechat.credentials.wx-a"].status, "warn")

            # Symlink credential_dir -> crit
            sym_root = root / "p_sym"
            sym_root.mkdir()
            real_dir = sym_root / "real_creds"
            real_dir.mkdir(mode=0o700)
            os.chmod(real_dir, 0o700)
            wc_sym, cred_sym = self._make_wechat_preflight_config(sym_root, create_creds=False)
            cred_sym.symlink_to(real_dir)
            by_sym = {i.name: i for i in run_preflight(wechat_config=wc_sym, wechat_service_unit=None)}
            self.assertEqual(by_sym["wechat.credential_dir"].status, "crit")

    @unittest.skipIf(os.name != "posix", "POSIX permission mode checks")
    def test_preflight_wechat_web_control_permissions_and_systemd_unit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            wc_cfg, _ = self._make_wechat_preflight_config(
                root / "wc",
                global_native=True,
                web_control_python=sys.executable,
            )

            # 1. Non-world-readable muse_web_control.py (0600) -> crit
            script_0600 = root / "muse_web_control_0600.py"
            script_0600.write_text("# worker\n", encoding="utf-8")
            os.chmod(script_0600, 0o600)
            with mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0600):
                items_0600 = run_preflight(wechat_config=wc_cfg, wechat_service_unit=None)
            by_0600 = {i.name: i for i in items_0600}
            self.assertEqual(by_0600["wechat.web_control_permissions"].status, "crit")

            # 2. World-readable 0644 script + systemd unit with incompatible directives -> warn
            script_0644 = root / "muse_web_control_0644.py"
            script_0644.write_text("# worker\n", encoding="utf-8")
            os.chmod(script_0644, 0o644)

            for label, unit_body, expected_token in (
                (
                    "non_root_user",
                    "[Service]\nUser=wechat-muse\nExecStart=/usr/bin/python3\n",
                    "User=wechat-muse",
                ),
                (
                    "no_new_privs",
                    "[Service]\nNoNewPrivileges=true\n",
                    "NoNewPrivileges=true",
                ),
                (
                    "restrict_suid",
                    "[Service]\nRestrictSUIDSGID=yes\n",
                    "RestrictSUIDSGID=yes",
                ),
                (
                    "empty_cap_bounding",
                    "[Service]\nCapabilityBoundingSet=\n",
                    "CapabilityBoundingSet=",
                ),
                (
                    "protect_home",
                    "[Service]\nUser=root\nProtectHome=true\n",
                    "ProtectHome=true",
                ),
                (
                    "protect_system_strict_missing_profile_rw",
                    "[Service]\nUser=root\nProtectSystem=strict\nReadWritePaths=/var/lib/tg-muse-gateway /var/lib/wechat-muse-bridge\n",
                    "/var/lib/muse-wake-demo",
                ),
            ):
                with self.subTest(case=label):
                    unit = root / f"{label}.service"
                    unit.write_text(unit_body, encoding="utf-8")
                    with mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0644):
                        items_u = run_preflight(wechat_config=wc_cfg, wechat_service_unit=unit)
                    perm = next(i for i in items_u if i.name == "wechat.web_control_permissions")
                    self.assertEqual(perm.status, "warn")
                    self.assertIn(expected_token, perm.detail)

            # 3. Compatible systemd unit (comments ignored, User=root, ProtectSystem=strict WITH profile rw) -> ok
            good_unit = root / "good.service"
            good_unit.write_text(
                "[Unit]\nDescription=WeChat Bridge\n"
                "[Service]\n"
                "# User=wechat-muse\n"
                "; NoNewPrivileges=true\n"
                "User=root\n"
                "UMask=0007\n"
                "ProtectSystem=strict\n"
                "ReadWritePaths=/var/lib/tg-muse-gateway /var/lib/muse-wake-demo\n",
                encoding="utf-8",
            )
            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0644),
                mock.patch("muse_doctor.os.geteuid", return_value=1000),
            ):
                items_good = run_preflight(wechat_config=wc_cfg, wechat_service_unit=good_unit)
            perm_good = next(i for i in items_good if i.name == "wechat.web_control_permissions")
            self.assertEqual(perm_good.status, "ok")

            # 3b. web_wake_profile-only account (approvals & /screen disabled) is still inspected
            wc_wake_only, _ = self._make_wechat_preflight_config(
                root / "wake_only",
                global_native=False,
                acct_native=False,
                acct_screen=False,
                web_control_python=sys.executable,
                web_wake_profile="muse-wake-alice",
            )
            bad_rw_unit = root / "bad_rw.service"
            bad_rw_unit.write_text(
                "[Service]\nUser=root\nProtectSystem=strict\nReadWritePaths=/var/lib/tg-muse-gateway\n",
                encoding="utf-8",
            )
            with mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0644):
                items_wo = run_preflight(wechat_config=wc_wake_only, wechat_service_unit=bad_rw_unit)
            perm_wo = next(i for i in items_wo if i.name == "wechat.web_control_permissions")
            self.assertEqual(perm_wo.status, "warn")
            self.assertIn("/var/lib/muse-wake-alice", perm_wo.detail)

            # 4. Missing web_wake_profile -> warn even with compatible unit
            wc_noprof, _ = self._make_wechat_preflight_config(
                root / "noprof",
                global_native=True,
                web_control_python=sys.executable,
                web_wake_profile=None,
            )
            with mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0644):
                items_np = run_preflight(wechat_config=wc_noprof, wechat_service_unit=good_unit)
            perm_np = next(i for i in items_np if i.name == "wechat.web_control_permissions")
            self.assertEqual(perm_np.status, "warn")
            self.assertIn("web_wake_profile", perm_np.detail)

            # 5. Fallback when unit file is absent: euid != 0 -> advisory warn; euid == 0 -> ok
            missing_unit = root / "does-not-exist.service"
            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0644),
                mock.patch("muse_doctor.os.geteuid", return_value=1000),
            ):
                items_nonroot = run_preflight(wechat_config=wc_cfg, wechat_service_unit=missing_unit)
            perm_nr = next(i for i in items_nonroot if i.name == "wechat.web_control_permissions")
            self.assertEqual(perm_nr.status, "warn")
            self.assertIn("NoNewPrivileges", perm_nr.detail)

            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0644),
                mock.patch("muse_doctor.os.geteuid", return_value=0),
            ):
                items_root = run_preflight(wechat_config=wc_cfg, wechat_service_unit=missing_unit)
            perm_r = next(i for i in items_root if i.name == "wechat.web_control_permissions")
            self.assertEqual(perm_r.status, "ok")

            # 5b. Symlinked systemd unit MUST emit warn even when running as root (euid == 0)
            symlink_unit = root / "symlink.service"
            symlink_unit.symlink_to(good_unit)
            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0644),
                mock.patch("muse_doctor.os.geteuid", return_value=0),
            ):
                items_sym = run_preflight(wechat_config=wc_cfg, wechat_service_unit=symlink_unit)
            perm_sym = next(i for i in items_sym if i.name == "wechat.web_control_permissions")
            self.assertEqual(perm_sym.status, "warn")
            self.assertIn("symlink", perm_sym.detail)

            # 6. Zero secrets leaked in JSON or text output (hermetic even on stdlib-only Python)
            buf_json = io.StringIO()
            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0644),
                mock.patch("muse_doctor.importlib.util.find_spec", return_value=object()),
                redirect_stdout(buf_json),
            ):
                rc = main(
                    [
                        "preflight",
                        "--wechat-config",
                        str(wc_cfg),
                        "--wechat-python",
                        sys.executable,
                        "--wechat-service-unit",
                        str(good_unit),
                        "--json",
                    ]
                )
            self.assertEqual(rc, EXIT_OK)
            self.assertNotIn("WECHAT_SECRET_TOKEN_NEVER_LEAK", buf_json.getvalue())

            buf_text = io.StringIO()
            with (
                mock.patch("muse_doctor._WEB_CONTROL_SCRIPT", script_0644),
                mock.patch("muse_doctor.importlib.util.find_spec", return_value=object()),
                redirect_stdout(buf_text),
            ):
                rc_text = main(
                    [
                        "preflight",
                        "--wechat-config",
                        str(wc_cfg),
                        "--wechat-python",
                        sys.executable,
                        "--wechat-service-unit",
                        str(good_unit),
                    ]
                )
            self.assertEqual(rc_text, EXIT_OK)
            self.assertNotIn("WECHAT_SECRET_TOKEN_NEVER_LEAK", buf_text.getvalue())


if __name__ == "__main__":
    unittest.main()
