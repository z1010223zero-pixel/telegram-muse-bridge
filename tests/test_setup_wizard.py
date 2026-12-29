from __future__ import annotations

import io
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _sub in ("gadget-gateway", "wechat-bridge", "scripts"):
    _p = str(_REPO_ROOT / _sub)
    if _p not in sys.path:
        sys.path.insert(0, _p)

import muse_doctor  # type: ignore[import-not-found]
import service_config  # type: ignore[import-not-found]
import setup as setup_wizard  # type: ignore[import-not-found]
import tg_muse_ondemand_gateway as tg_gw  # type: ignore[import-not-found]

_FAKE_TOKEN = "999999999:AAFakeDemoTokenDoNotUseInProd_0123456789"
_VALID_SHA256 = "a" * 64


class SetupWizardInteractiveTests(unittest.TestCase):
    def _run_interactive(
        self,
        answers: list[str],
        *,
        extra_argv: list[str] | None = None,
        secret: str = _FAKE_TOKEN,
    ) -> tuple[setup_wizard.WizardResult, list[str]]:
        it = iter(answers)
        outputs: list[str] = []

        def fake_input(_prompt: str) -> str:
            return next(it)

        def fake_secret(_prompt: str) -> str:
            return secret

        res = setup_wizard.run_wizard(
            extra_argv or [],
            input_fn=fake_input,
            secret_fn=fake_secret,
            output_fn=outputs.append,
        )
        return res, outputs

    def test_interactive_both_channels_defaults_and_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tg_cfg = root / "etc" / "tg" / "config.json"
            wx_cfg = root / "etc" / "wx" / "config.json"
            turn_db = root / "var" / "db" / "turns.sqlite3"
            systemd_dir = root / "systemd"
            tg_state = root / "var" / "tg" / "state.json"
            tg_inbox = root / "var" / "tg-inbox"
            wx_state = root / "var" / "wx" / "state.json"
            wx_creds = root / "var" / "wx" / "credentials"
            wx_inbox = root / "var" / "wx-inbox"

            answers = [
                "both",  # channels
                "demo-muse",  # account
                "",  # socket path default
                "",  # muse unit default
                "123456789",  # tg allowed_user_ids
                "-1001234567890",  # tg allowed_chat_ids -> triggers side chat prompt
                "y",  # enable use_side_chat
                "demo-wechat",  # wechat account name
                "",  # wechat allowed_user_ids
                "n",  # allow_fake_ip_dns
                "n",  # enable_native_approvals
                "n",  # enable_browser_screenshots
                "n",  # enable_live_browser_preview
                "muse-bridge",  # shared group
                str(turn_db),  # turn_db
                str(tg_cfg),  # tg config path
                str(wx_cfg),  # wechat config path
                "y",  # generate systemd units
                str(systemd_dir),  # systemd dir
                "n",  # run preflight now
            ]
            res, outputs = self._run_interactive(
                answers,
                extra_argv=[
                    "--tg-state-file",
                    str(tg_state),
                    "--tg-inbox-dir",
                    str(tg_inbox),
                    "--wechat-state-file",
                    str(wx_state),
                    "--wechat-credential-dir",
                    str(wx_creds),
                    "--wechat-inbox-dir",
                    str(wx_inbox),
                ],
            )

            self.assertEqual(res.channels, "both")
            self.assertTrue(tg_cfg.is_file())
            self.assertTrue(wx_cfg.is_file())

            # Zero secret leakage in wizard output
            joined_out = "\n".join(outputs)
            self.assertNotIn(_FAKE_TOKEN, joined_out)

            # Strict 0600 permissions on configs, 0644 on systemd units
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(tg_cfg.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(wx_cfg.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(res.tg_unit_path.stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE(res.wechat_unit_path.stat().st_mode), 0o644)

            # Validate against real loaders
            loaded_tg = tg_gw.load_config(tg_cfg, check_permissions=True)
            loaded_wx = service_config.load_wechat_config(wx_cfg)

            self.assertEqual(loaded_tg.turn_db, str(turn_db))
            self.assertEqual(loaded_wx.turn_db, str(turn_db))
            self.assertEqual(loaded_tg.allowed_user_ids, {123456789})
            self.assertEqual(loaded_tg.allowed_chat_ids, {-1001234567890})
            self.assertTrue(loaded_tg.accounts[0].use_side_chat)

            # Fail-closed defaults verified
            self.assertFalse(loaded_tg.enable_native_approvals)
            self.assertFalse(loaded_tg.notify_native_approvals)
            self.assertFalse(loaded_tg.enable_browser_screenshots)
            self.assertFalse(loaded_tg.enable_live_browser_preview)
            self.assertFalse(loaded_tg.allow_legacy_text_approvals)
            self.assertFalse(loaded_tg.enable_voice_entry)
            self.assertFalse(loaded_wx.enable_native_approvals)
            self.assertFalse(loaded_wx.notify_native_approvals)
            self.assertFalse(loaded_wx.enable_browser_screenshots)

            # Overwrite protection without --force
            with self.assertRaises(FileExistsError):
                self._run_interactive(
                    answers,
                    extra_argv=[
                        "--tg-state-file",
                        str(tg_state),
                        "--tg-inbox-dir",
                        str(tg_inbox),
                        "--wechat-state-file",
                        str(wx_state),
                        "--wechat-credential-dir",
                        str(wx_creds),
                        "--wechat-inbox-dir",
                        str(wx_inbox),
                    ],
                )

            # Overwrite succeeds with --force
            res2, _ = self._run_interactive(
                answers,
                extra_argv=[
                    "--force",
                    "--tg-state-file",
                    str(tg_state),
                    "--tg-inbox-dir",
                    str(tg_inbox),
                    "--wechat-state-file",
                    str(wx_state),
                    "--wechat-credential-dir",
                    str(wx_creds),
                    "--wechat-inbox-dir",
                    str(wx_inbox),
                ],
            )
            self.assertEqual(res2.tg_config_path, tg_cfg)

    def test_interactive_telegram_only_and_wechat_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tg_cfg = root / "tg.json"
            wx_cfg = root / "wx.json"
            turn_db = root / "turns.sqlite3"

            tg_answers = [
                "telegram",
                "demo-muse",
                "",
                "",
                "123456789",
                "",
                "n",
                "n",
                "n",
                "muse-bridge",
                str(turn_db),
                str(tg_cfg),
                "n",
                "n",
            ]
            res_tg, out_tg = self._run_interactive(tg_answers)
            self.assertEqual(res_tg.channels, "telegram")
            self.assertIsNotNone(res_tg.tg_config_path)
            self.assertIsNone(res_tg.wechat_config_path)
            self.assertNotIn(_FAKE_TOKEN, "\n".join(out_tg))
            loaded_tg = tg_gw.load_config(tg_cfg, check_permissions=True)
            self.assertFalse(loaded_tg.accounts[0].use_side_chat)
            self.assertEqual(loaded_tg.turn_db, str(turn_db))

            wx_answers = [
                "wechat",
                "demo-muse",
                "",
                "",
                "assistant",
                "wx_owner_1",
                "y",
                "n",
                "n",
                "muse-bridge",
                str(turn_db),
                str(wx_cfg),
                "n",
                "n",
            ]
            res_wx, _ = self._run_interactive(wx_answers)
            self.assertEqual(res_wx.channels, "wechat")
            self.assertIsNone(res_wx.tg_config_path)
            self.assertIsNotNone(res_wx.wechat_config_path)
            loaded_wx = service_config.load_wechat_config(wx_cfg)
            self.assertTrue(loaded_wx.allow_fake_ip_dns)
            self.assertEqual(loaded_wx.accounts[0].allowed_user_ids, frozenset({"wx_owner_1"}))


class SetupWizardSecurityAndValidationTests(unittest.TestCase):
    def test_symlink_refusal_on_target_and_parent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_target = root / "real.json"
            real_target.write_text("{}", encoding="utf-8")

            link_target = root / "link.json"
            os.symlink(real_target, link_target)
            with self.assertRaises(PermissionError):
                setup_wizard.write_private_json(link_target, {"ok": True}, force=True)

            dangling_link = root / "dangling.json"
            os.symlink(root / "does_not_exist.json", dangling_link)
            with self.assertRaises(PermissionError):
                setup_wizard.write_private_json(dangling_link, {"ok": True}, force=True)

            real_dir = root / "real_dir"
            real_dir.mkdir()
            link_dir = root / "link_dir"
            os.symlink(real_dir, link_dir)
            with self.assertRaises(PermissionError):
                setup_wizard.write_private_json(link_dir / "config.json", {"ok": True}, force=True)

            # Symlinked systemd unit refused too
            unit_link = root / "tg-muse-gateway.service"
            os.symlink(root / "victim.service", unit_link)
            with self.assertRaises(PermissionError):
                setup_wizard.write_atomic_text(unit_link, "[Unit]\n", mode=0o644, dir_mode=0o755, force=True)

            # Symlinked grandparent with existing child directory refused
            victim_root = root / "victim_root"
            existing_child = victim_root / "existing_sub"
            existing_child.mkdir(parents=True)
            sym_grandparent = root / "sym_dir"
            os.symlink(victim_root, sym_grandparent)
            with self.assertRaises(PermissionError):
                setup_wizard.write_private_json(
                    sym_grandparent / "existing_sub" / "config.json",
                    {"ok": True},
                    force=True,
                )
            self.assertFalse((existing_child / "config.json").exists())

    def test_validate_posix_group_rejects_whitespace_and_control_chars(self) -> None:
        self.assertIsNone(setup_wizard.validate_posix_group(None))
        self.assertIsNone(setup_wizard.validate_posix_group(""))
        self.assertEqual(setup_wizard.validate_posix_group("muse-bridge"), "muse-bridge")
        for bad in ("\n", "\r\n", "   ", "\t", "\x00", "muse-bridge\n", " muse-bridge", "muse-bridge "):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                setup_wizard.validate_posix_group(bad)

    def test_systemd_directive_injection_rejected(self) -> None:
        bad_values = [
            "/opt/bridge\nExecStartPre=/bin/evil",
            "/opt/bridge\rExecStart=/bin/evil",
            "/opt/bridge\x00/bad",
        ]
        for bad in bad_values:
            with self.assertRaises(ValueError):
                setup_wizard.render_tg_systemd_unit(install_dir=bad)
            with self.assertRaises(ValueError):
                setup_wizard.render_tg_systemd_unit(config_path=bad)
            with self.assertRaises(ValueError):
                setup_wizard.render_wechat_systemd_unit(turn_db=f"{bad}/turns.sqlite3")
            with self.assertRaises(ValueError):
                setup_wizard.render_wechat_systemd_unit(install_dir=bad)

        for bad_group in ("muse bridge", "bad/group", "bad:group", "-leadingdash", "bad\ngroup"):
            with self.assertRaises(ValueError):
                setup_wizard.render_tg_systemd_unit(shared_group=bad_group)
            with self.assertRaises(ValueError):
                setup_wizard.render_wechat_systemd_unit(shared_group=bad_group)

    def test_web_wake_profile_sha256_pairing_validation(self) -> None:
        # Both absent -> valid
        self.assertEqual(setup_wizard.validate_web_wake_binding(None, ""), (None, ""))

        # Missing counterpart -> ValueError
        with self.assertRaises(ValueError):
            setup_wizard.validate_web_wake_binding("muse-wake-demo", "")
        with self.assertRaises(ValueError):
            setup_wizard.validate_web_wake_binding(None, _VALID_SHA256)

        # Bad profile syntax / bad sha256 -> ValueError
        with self.assertRaises(ValueError):
            setup_wizard.validate_web_wake_binding("demo-user", _VALID_SHA256)
        with self.assertRaises(ValueError):
            setup_wizard.validate_web_wake_binding("muse-wake-demo", "A" * 64)
        with self.assertRaises(ValueError):
            setup_wizard.validate_web_wake_binding("muse-wake-demo", "deadbeef")

        # Valid pair -> accepted and validates in both loaders
        self.assertEqual(
            setup_wizard.validate_web_wake_binding("muse-wake-demo", _VALID_SHA256),
            ("muse-wake-demo", _VALID_SHA256),
        )

    def test_keep_awake_flag_is_written_to_config(self) -> None:
        base = dict(account_name="demo", bot_token=_FAKE_TOKEN, allowed_user_ids=[123456789])
        self.assertFalse(setup_wizard.build_tg_config(**base)["defaults"]["keep_awake"])
        self.assertTrue(setup_wizard.build_tg_config(**base, keep_awake=True)["defaults"]["keep_awake"])
        self.assertEqual(
            setup_wizard.build_tg_config(**base, keep_awake="daemon")["defaults"]["keep_awake"],
            "daemon",
        )
        with self.assertRaises(ValueError):
            setup_wizard.build_tg_config(**base, keep_awake="invalid")
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(
                json.dumps(setup_wizard.build_tg_config(**base, keep_awake=True)), encoding="utf-8"
            )
            loaded = tg_gw.load_config(cfg_path, check_permissions=False)
            self.assertTrue(loaded.accounts[0].keep_awake)
            self.assertEqual(loaded.accounts[0].keep_awake_mode, "always")

            cfg_path.write_text(
                json.dumps(setup_wizard.build_tg_config(**base, keep_awake="daemon")),
                encoding="utf-8",
            )
            loaded_daemon = tg_gw.load_config(cfg_path, check_permissions=False)
            self.assertFalse(loaded_daemon.accounts[0].keep_awake)
            self.assertEqual(loaded_daemon.accounts[0].keep_awake_mode, "daemon")

    def test_plaintext_bot_token_cli_flag_not_accepted(self) -> None:
        parser = setup_wizard.build_arg_parser()
        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args(["--non-interactive", "--bot-token", _FAKE_TOKEN])
        self.assertNotEqual(ctx.exception.code, 0)


class SetupWizardNonInteractiveAndSystemdTests(unittest.TestCase):
    def test_non_interactive_env_and_sdk_only_systemd_units(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tg_cfg = root / "tg" / "config.json"
            wx_cfg = root / "wx" / "config.json"
            turn_db = root / "shared-db" / "turns.sqlite3"
            tg_state = root / "tg-data" / "state.json"
            tg_inbox = root / "tg-inbox"
            wx_state = root / "wx-data" / "state.json"
            wx_creds = root / "wx-creds"
            wx_inbox = root / "wx-inbox"
            systemd_dir = root / "systemd"

            outputs: list[str] = []
            with mock.patch.dict(os.environ, {"CUSTOM_TG_TOKEN": _FAKE_TOKEN}, clear=False):
                res = setup_wizard.run_wizard(
                    [
                        "--non-interactive",
                        "--channels",
                        "both",
                        "--account",
                        "demo-muse",
                        "--wechat-account",
                        "assistant",
                        "--tg-user-ids",
                        "123456789",
                        "--bot-token-env",
                        "CUSTOM_TG_TOKEN",
                        "--tg-config",
                        str(tg_cfg),
                        "--wechat-config",
                        str(wx_cfg),
                        "--turn-db",
                        str(turn_db),
                        "--tg-state-file",
                        str(tg_state),
                        "--tg-inbox-dir",
                        str(tg_inbox),
                        "--wechat-state-file",
                        str(wx_state),
                        "--wechat-credential-dir",
                        str(wx_creds),
                        "--wechat-inbox-dir",
                        str(wx_inbox),
                        "--shared-group",
                        "muse-bridge",
                        "--systemd-dir",
                        str(systemd_dir),
                        "--skip-preflight",
                    ],
                    output_fn=outputs.append,
                )

            self.assertNotIn(_FAKE_TOKEN, "\n".join(outputs))
            tg_gw.load_config(tg_cfg, check_permissions=True)
            service_config.load_wechat_config(wx_cfg)

            tg_unit_text = res.tg_unit_path.read_text(encoding="utf-8")
            self.assertIn("Group=muse-bridge", tg_unit_text)
            self.assertIn("UMask=0007", tg_unit_text)

            wx_unit_text = res.wechat_unit_path.read_text(encoding="utf-8")
            # SDK-only hardening directives present
            for directive in (
                "User=wechat-muse",
                "Group=wechat-muse",
                "SupplementaryGroups=muse-bridge",
                "UMask=0007",
                "NoNewPrivileges=true",
                "ProtectSystem=strict",
                "ProtectHome=true",
                "RestrictSUIDSGID=true",
                "CapabilityBoundingSet=",
            ):
                self.assertIn(directive, wx_unit_text)

            # Dynamic ReadWritePaths derived from custom paths (no hardcoded /var/lib/)
            rw_lines = [ln for ln in wx_unit_text.splitlines() if ln.startswith("ReadWritePaths=")]
            self.assertEqual(len(rw_lines), 1)
            rw_val = rw_lines[0]
            self.assertNotIn("/var/lib/", rw_val)
            self.assertIn(str(turn_db.parent), rw_val)
            self.assertIn(str(wx_state.parent), rw_val)
            self.assertIn(str(wx_creds), rw_val)
            self.assertIn(str(wx_inbox), rw_val)

    def test_wechat_systemd_unit_web_control_omits_non_root_and_no_setuid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wx_cfg = root / "wx.json"
            turn_db = root / "db" / "turns.sqlite3"
            wx_state = root / "wx" / "state.json"
            wx_creds = root / "wx" / "creds"
            wx_inbox = root / "inbox"
            systemd_dir = root / "systemd"

            res = setup_wizard.run_wizard(
                [
                    "--non-interactive",
                    "--channels",
                    "wechat",
                    "--account",
                    "demo-muse",
                    "--wechat-config",
                    str(wx_cfg),
                    "--turn-db",
                    str(turn_db),
                    "--wechat-state-file",
                    str(wx_state),
                    "--wechat-credential-dir",
                    str(wx_creds),
                    "--wechat-inbox-dir",
                    str(wx_inbox),
                    "--shared-group",
                    "muse-bridge",
                    "--systemd-dir",
                    str(systemd_dir),
                    "--enable-native-approvals",
                    "--web-wake-profile",
                    "muse-wake-demo",
                    "--web-wake-vm-sha256",
                    _VALID_SHA256,
                    "--skip-preflight",
                ],
                output_fn=lambda _msg: None,
            )

            loaded_wx = service_config.load_wechat_config(wx_cfg)
            self.assertTrue(loaded_wx.enable_native_approvals)
            self.assertEqual(loaded_wx.accounts[0].web_wake_profile, "muse-wake-demo")
            self.assertEqual(loaded_wx.accounts[0].web_wake_vm_sha256, _VALID_SHA256)

            unit_text = res.wechat_unit_path.read_text(encoding="utf-8")
            for forbidden in (
                "User=wechat-muse",
                "Group=wechat-muse",
                "NoNewPrivileges=true",
                "ProtectHome=true",
                "RestrictSUIDSGID=true",
                "CapabilityBoundingSet=",
            ):
                self.assertNotIn(forbidden, unit_text)

            self.assertIn("SupplementaryGroups=muse-bridge", unit_text)
            self.assertIn("UMask=0007", unit_text)
            self.assertIn("/var/lib/muse-wake-demo", unit_text)

            # Verify muse_doctor unit inspector finds zero conflicts WITH required_profiles
            inspected, conflicts = muse_doctor._inspect_systemd_unit_web_control_directives(
                res.wechat_unit_path, required_profiles=["muse-wake-demo"]
            )
            self.assertTrue(inspected)
            self.assertEqual(conflicts, [])

    def test_non_interactive_bot_token_stdin_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tg_cfg = root / "tg.json"
            turn_db = root / "db" / "turns.sqlite3"
            systemd_dir = root / "systemd"

            proc = subprocess.run(
                [
                    sys.executable,
                    str(_REPO_ROOT / "scripts" / "setup.py"),
                    "--non-interactive",
                    "--channels",
                    "telegram",
                    "--account",
                    "demo-muse",
                    "--tg-user-ids",
                    "123456789",
                    "--bot-token-stdin",
                    "--tg-config",
                    str(tg_cfg),
                    "--turn-db",
                    str(turn_db),
                    "--tg-state-file",
                    str(root / "state.json"),
                    "--tg-inbox-dir",
                    str(root / "inbox"),
                    "--systemd-dir",
                    str(systemd_dir),
                    "--skip-preflight",
                ],
                input=f"{_FAKE_TOKEN}\n",
                text=True,
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertNotIn(_FAKE_TOKEN, proc.stdout)
            self.assertNotIn(_FAKE_TOKEN, proc.stderr)
            loaded = tg_gw.load_config(tg_cfg, check_permissions=True)
            self.assertEqual(loaded.accounts[0].bot_token, _FAKE_TOKEN)

    def test_hermetic_muse_doctor_preflight_integration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_dir = root / "db"
            db_dir.mkdir(mode=0o700)
            wx_creds = root / "wx-creds"
            wx_creds.mkdir(mode=0o700)

            tg_cfg = root / "tg" / "config.json"
            wx_cfg = root / "wx" / "config.json"
            turn_db = db_dir / "turns.sqlite3"
            systemd_dir = root / "systemd"

            outputs: list[str] = []
            with (
                mock.patch.dict(os.environ, {setup_wizard.DEFAULT_BOT_TOKEN_ENV: _FAKE_TOKEN}, clear=False),
                mock.patch("muse_doctor.importlib.util.find_spec", return_value=object()),
            ):
                res = setup_wizard.run_wizard(
                    [
                        "--non-interactive",
                        "--channels",
                        "both",
                        "--account",
                        "demo-muse",
                        "--tg-user-ids",
                        "123456789",
                        "--tg-config",
                        str(tg_cfg),
                        "--wechat-config",
                        str(wx_cfg),
                        "--turn-db",
                        str(turn_db),
                        "--tg-state-file",
                        str(root / "tg-state.json"),
                        "--tg-inbox-dir",
                        str(root / "tg-inbox"),
                        "--wechat-state-file",
                        str(root / "wx-state.json"),
                        "--wechat-credential-dir",
                        str(wx_creds),
                        "--wechat-inbox-dir",
                        str(root / "wx-inbox"),
                        "--systemd-dir",
                        str(systemd_dir),
                    ],
                    output_fn=outputs.append,
                )

            self.assertIn(res.preflight_exit_code, (0, 1), msg="\n".join(outputs))
            self.assertFalse(
                any(item.status == "crit" for item in res.preflight_items),
                msg="\n".join(outputs),
            )
            by_name = {item.name: item.status for item in res.preflight_items}
            self.assertEqual(by_name.get("tg.config_permissions"), "ok")
            self.assertEqual(by_name.get("tg.config_schema"), "ok")
            self.assertEqual(by_name.get("tg.turn_db_dir"), "ok")
            self.assertEqual(by_name.get("wechat.config_permissions"), "ok")
            self.assertEqual(by_name.get("wechat.config_schema"), "ok")
            self.assertEqual(by_name.get("wechat.turn_db_dir"), "ok")
            self.assertEqual(by_name.get("wechat.credential_dir"), "ok")
            self.assertEqual(by_name.get("wechat.credentials.demo-muse-wechat"), "warn")
            self.assertNotIn(_FAKE_TOKEN, "\n".join(outputs))

            # Telegram-only hermetic preflight yields strict EXIT_OK (0)
            tg_only_cfg = root / "tg-only" / "config.json"
            tg_only_out: list[str] = []
            with mock.patch.dict(os.environ, {setup_wizard.DEFAULT_BOT_TOKEN_ENV: _FAKE_TOKEN}, clear=False):
                res_tg = setup_wizard.run_wizard(
                    [
                        "--non-interactive",
                        "--channels",
                        "telegram",
                        "--account",
                        "demo-muse",
                        "--tg-user-ids",
                        "123456789",
                        "--tg-config",
                        str(tg_only_cfg),
                        "--turn-db",
                        str(turn_db),
                        "--tg-state-file",
                        str(root / "tg-only-state.json"),
                        "--tg-inbox-dir",
                        str(root / "tg-only-inbox"),
                        "--no-systemd",
                        "--run-preflight",
                    ],
                    output_fn=tg_only_out.append,
                )
            self.assertEqual(res_tg.preflight_exit_code, 0, msg="\n".join(tg_only_out))
            self.assertNotIn(_FAKE_TOKEN, "\n".join(tg_only_out))

    def test_single_vs_dual_channel_shared_group_and_umask(self) -> None:
        # Single-channel defaults: no shared group, UMask=0077
        tg_single = setup_wizard.render_tg_systemd_unit(dual_channel=False)
        self.assertIn("UMask=0077", tg_single)
        self.assertNotIn("Group=", tg_single)
        self.assertNotIn("UMask=0007", tg_single)

        wx_single = setup_wizard.render_wechat_systemd_unit(dual_channel=False)
        self.assertIn("UMask=0077", wx_single)
        self.assertNotIn("SupplementaryGroups=", wx_single)
        self.assertNotIn("UMask=0007", wx_single)

        # Dual-channel defaults: muse-bridge + UMask=0007
        tg_dual = setup_wizard.render_tg_systemd_unit(dual_channel=True)
        self.assertIn("Group=muse-bridge", tg_dual)
        self.assertIn("UMask=0007", tg_dual)

        wx_dual = setup_wizard.render_wechat_systemd_unit(dual_channel=True)
        self.assertIn("SupplementaryGroups=muse-bridge", wx_dual)
        self.assertIn("UMask=0007", wx_dual)

        # Explicit empty string disables shared group even when dual_channel=True
        tg_disabled = setup_wizard.render_tg_systemd_unit(shared_group="", dual_channel=True)
        self.assertIn("UMask=0077", tg_disabled)
        self.assertNotIn("Group=", tg_disabled)

        wx_disabled = setup_wizard.render_wechat_systemd_unit(shared_group="", dual_channel=True)
        self.assertIn("UMask=0077", wx_disabled)
        self.assertNotIn("SupplementaryGroups=", wx_disabled)

        # Explicit custom group enables shared group + UMask=0007 even on single-channel
        tg_custom = setup_wizard.render_tg_systemd_unit(shared_group="custom-grp", dual_channel=False)
        self.assertIn("Group=custom-grp", tg_custom)
        self.assertIn("UMask=0007", tg_custom)

        # Verify CLI --channels telegram without --shared-group produces UMask=0077
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with (
                mock.patch.dict(os.environ, {setup_wizard.DEFAULT_BOT_TOKEN_ENV: _FAKE_TOKEN}, clear=False),
                mock.patch("muse_doctor.importlib.util.find_spec", return_value=object()),
            ):
                res = setup_wizard.run_wizard(
                    [
                        "--non-interactive",
                        "--channels",
                        "telegram",
                        "--account",
                        "demo-muse",
                        "--tg-user-ids",
                        "123456789",
                        "--tg-config",
                        str(root / "tg.json"),
                        "--turn-db",
                        str(root / "turns.sqlite3"),
                        "--systemd-dir",
                        str(root / "systemd"),
                        "--skip-preflight",
                    ],
                    output_fn=lambda _m: None,
                )
            unit_text = res.tg_unit_path.read_text(encoding="utf-8")
            self.assertIn("UMask=0077", unit_text)
            self.assertNotIn("Group=", unit_text)

    def test_working_directory_unquoted_on_paths_with_spaces(self) -> None:
        spaced_install = "/opt/my muse bridge"
        spaced_db = "/var/lib/my muse db/turns.sqlite3"
        tg_unit = setup_wizard.render_tg_systemd_unit(install_dir=spaced_install)
        self.assertIn(f"WorkingDirectory={spaced_install}\n", tg_unit)
        self.assertNotIn(f'WorkingDirectory="{spaced_install}"', tg_unit)
        self.assertIn(f'"{spaced_install}/gadget-gateway/tg_muse_ondemand_gateway.py"', tg_unit)

        wx_unit = setup_wizard.render_wechat_systemd_unit(
            install_dir=spaced_install,
            turn_db=spaced_db,
        )
        self.assertIn(f"WorkingDirectory={spaced_install}\n", wx_unit)
        self.assertNotIn(f'WorkingDirectory="{spaced_install}"', wx_unit)
        self.assertIn(f'"{spaced_install}/wechat-bridge/service.py"', wx_unit)
        self.assertIn('"/var/lib/my muse db"', wx_unit)

    def test_dual_channel_overwrite_conflict_leaves_zero_partial_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tg_cfg = root / "tg" / "config.json"
            wx_cfg = root / "wx" / "config.json"
            systemd_dir = root / "systemd"
            # Pre-create ONLY the second config file to trigger conflict on second write
            wx_cfg.parent.mkdir(parents=True)
            wx_cfg.write_text('{"existing": true}\n', encoding="utf-8")

            with mock.patch.dict(os.environ, {setup_wizard.DEFAULT_BOT_TOKEN_ENV: _FAKE_TOKEN}, clear=False):
                with self.assertRaises(FileExistsError):
                    setup_wizard.run_wizard(
                        [
                            "--non-interactive",
                            "--channels",
                            "both",
                            "--account",
                            "demo-muse",
                            "--tg-user-ids",
                            "123456789",
                            "--tg-config",
                            str(tg_cfg),
                            "--wechat-config",
                            str(wx_cfg),
                            "--turn-db",
                            str(root / "db" / "turns.sqlite3"),
                            "--systemd-dir",
                            str(systemd_dir),
                            "--skip-preflight",
                        ],
                        output_fn=lambda _m: None,
                    )

            # Zero partial files written
            self.assertFalse(tg_cfg.exists())
            self.assertFalse((systemd_dir / "tg-muse-gateway.service").exists())
            self.assertFalse((systemd_dir / "wechat-muse-bridge.service").exists())
            self.assertEqual(wx_cfg.read_text(encoding="utf-8"), '{"existing": true}\n')


class ShowcaseAssetsAndReadmeTests(unittest.TestCase):
    def test_showcase_png_assets_valid_and_linked_in_readmes(self) -> None:
        expected_assets = {
            "docs/assets/feature-showcase.png": (1600, 920),
            "docs/assets/architecture-overview.png": (1600, 760),
        }
        png_magic = b"\x89PNG\r\n\x1a\n"

        for rel_path, expected_dims in expected_assets.items():
            fp = _REPO_ROOT / rel_path
            self.assertTrue(fp.is_file(), f"Missing asset: {rel_path}")
            self.assertFalse(fp.is_symlink(), f"Asset must not be a symlink: {rel_path}")
            data = fp.read_bytes()
            self.assertTrue(data.startswith(png_magic), f"Invalid PNG magic header: {rel_path}")
            self.assertLess(len(data), 500 * 1024, f"Asset should be optimized (<500 KiB): {rel_path}")
            # Parse PNG IHDR width/height directly from bytes 16..24
            width, height = struct.unpack(">II", data[16:24])
            self.assertEqual((width, height), expected_dims, f"Unexpected dimensions for {rel_path}")

        for readme_name in ("README.md", "README_ZH.md"):
            content = (_REPO_ROOT / readme_name).read_text(encoding="utf-8")
            self.assertIn("docs/assets/social-preview.png", content)
            self.assertIn("docs/assets/feature-showcase.png", content)
            self.assertIn("docs/assets/architecture-overview.png", content)
            self.assertIn("scripts/setup.py", content)
            self.assertIn("scripts/deploy.sh", content)
            self.assertIn(
                "img.shields.io/github/v/release/z1010223zero-pixel/telegram-muse-bridge",
                content,
            )
            h1_lines = [line for line in content.splitlines() if line.startswith("# ")]
            self.assertTrue(h1_lines, f"Missing H1 heading in {readme_name}")
            self.assertNotRegex(h1_lines[0], r"\bv3\.\d", f"H1 should not hardcode version in {readme_name}")


if __name__ == "__main__":
    unittest.main()
