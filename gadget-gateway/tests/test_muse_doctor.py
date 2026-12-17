"""Unit tests for gadget-gateway/muse_doctor.py ops diagnostics CLI."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
