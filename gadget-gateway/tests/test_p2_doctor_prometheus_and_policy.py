"""Offline unit tests for P2 packaging, shared Web Control policy, and Prometheus metrics."""

from __future__ import annotations

import ast
import io
import json
import os
import re
import socket
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

_GW_DIR = Path(__file__).resolve().parent.parent
_REPO_ROOT = _GW_DIR.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from channel_alerts import ChannelAlertStore, default_alert_db_path
from muse_delivery import TaskStore
from muse_doctor import (
    EXIT_CRIT,
    EXIT_OK,
    _escape_prom_label,
    collect_stats,
    format_prometheus_metrics,
    main as doctor_main,
    run_preflight,
)
from runtime_lease import RuntimeLeaseStore, default_lease_db_path
import web_control_policy as policy

_PROM_SAMPLE_RE = re.compile(
    r'^[a-zA-Z_:][a-zA-Z0-9_:]*'
    r'(?:\{[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n\r]|\\["\\n])*"'
    r'(?:,[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n\r]|\\["\\n])*")*\})?'
    r' -?[0-9]+(?:\.[0-9]+)?$'
)


def _write_private_json(path: Path, payload: dict, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, mode)
    return path


class PyprojectPackagingTests(unittest.TestCase):
    @unittest.skipIf(tomllib is None, "tomllib requires Python 3.11+")
    def test_pyproject_toml_pep621_metadata_and_ruff_config(self) -> None:
        pyproject_path = _REPO_ROOT / "pyproject.toml"
        self.assertTrue(pyproject_path.is_file(), "root pyproject.toml must exist")
        assert tomllib is not None
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

        project = data["project"]
        self.assertEqual(project["name"], "telegram-muse-bridge")
        self.assertEqual(project["version"], "3.6.5")
        self.assertEqual(project["requires-python"], ">=3.10")
        self.assertEqual(project["dependencies"], [])
        self.assertIn("build-system", data)
        self.assertIn("setuptools", data["tool"])
        self.assertIn("muse_profile", data["tool"]["setuptools"]["py-modules"])
        self.assertIn("muse_web_wake", data["tool"]["setuptools"]["py-modules"])
        self.assertIn("gadget-gateway", data["tool"]["pytest"]["ini_options"]["pythonpath"])

        optional = project["optional-dependencies"]
        self.assertTrue(any(dep.startswith("httpx>=") for dep in optional["wechat"]))
        self.assertTrue(any(dep.startswith("cryptography>=") for dep in optional["wechat"]))
        self.assertIn("ruff>=0.8", optional["dev"])
        self.assertIn("pytest>=8", optional["dev"])

        ruff = data["tool"]["ruff"]
        self.assertEqual(ruff["target-version"], "py310")
        self.assertGreaterEqual(int(ruff["line-length"]), 88)
        self.assertIn("E", ruff["lint"]["select"])
        self.assertIn("F", ruff["lint"]["select"])


class WebControlPolicyTests(unittest.TestCase):
    def test_web_control_policy_is_pure_stdlib(self) -> None:
        src = (_GW_DIR / "web_control_policy.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        stdlib_names = getattr(sys, "stdlib_module_names", frozenset())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    self.assertIn(top, stdlib_names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                self.assertIn(top, stdlib_names)

    def test_effective_flag_resolution(self) -> None:
        self.assertFalse(policy.effective_flag(None, False))
        self.assertTrue(policy.effective_flag(None, True))
        self.assertFalse(policy.effective_flag(False, True))
        self.assertTrue(policy.effective_flag(True, False))

    def test_tg_web_control_accounts_policy(self) -> None:
        acct_none = types.SimpleNamespace(
            name="none",
            enable_native_approvals=None,
            enable_browser_screenshots=None,
            enable_live_browser_preview=None,
            notify_native_approvals=True,
            web_wake_profile="muse-wake-ignored",
        )
        acct_false_override = types.SimpleNamespace(
            name="override-off",
            enable_native_approvals=False,
            enable_browser_screenshots=False,
            enable_live_browser_preview=False,
            notify_native_approvals=True,
        )
        acct_screen = types.SimpleNamespace(
            name="screen",
            enable_native_approvals=False,
            enable_browser_screenshots=True,
            enable_live_browser_preview=None,
        )
        acct_preview = types.SimpleNamespace(
            name="preview",
            enable_native_approvals=None,
            enable_browser_screenshots=None,
            enable_live_browser_preview=True,
        )

        cfg_notify_only = types.SimpleNamespace(
            enable_native_approvals=False,
            enable_browser_screenshots=False,
            enable_live_browser_preview=False,
            notify_native_approvals=True,
            accounts=[acct_none, acct_false_override],
        )
        self.assertEqual(policy.tg_web_control_accounts(cfg_notify_only), [])

        cfg_global_native = types.SimpleNamespace(
            enable_native_approvals=True,
            enable_browser_screenshots=False,
            enable_live_browser_preview=False,
            accounts=[acct_none, acct_false_override, acct_screen, acct_preview],
        )
        self.assertEqual(
            [a.name for a in policy.tg_web_control_accounts(cfg_global_native)],
            ["none", "screen", "preview"],
        )

    def test_wechat_web_control_accounts_excludes_notify_only_and_includes_profile(self) -> None:
        acct_notify_only = types.SimpleNamespace(
            name="notify-only",
            notify_native_approvals=True,
            enable_native_approvals=None,
            enable_browser_screenshots=None,
            web_wake_profile="   ",
        )
        acct_override_off = types.SimpleNamespace(
            name="override-off",
            notify_native_approvals=True,
            enable_native_approvals=False,
            enable_browser_screenshots=False,
            web_wake_profile=None,
        )
        acct_profile_only = types.SimpleNamespace(
            name="profile-only",
            notify_native_approvals=False,
            enable_native_approvals=False,
            enable_browser_screenshots=False,
            web_wake_profile="muse-wake-alice",
        )
        acct_screen = types.SimpleNamespace(
            name="screen-on",
            notify_native_approvals=None,
            enable_native_approvals=None,
            enable_browser_screenshots=True,
            web_wake_profile=None,
        )

        wcfg_notify = types.SimpleNamespace(
            notify_native_approvals=True,
            enable_native_approvals=False,
            enable_browser_screenshots=False,
            accounts=[acct_notify_only, acct_override_off],
        )
        self.assertEqual(policy.wechat_web_control_accounts(wcfg_notify), [])

        wcfg_mixed = types.SimpleNamespace(
            notify_native_approvals=True,
            enable_native_approvals=True,
            enable_browser_screenshots=False,
            accounts=[acct_notify_only, acct_override_off, acct_profile_only, acct_screen],
        )
        self.assertEqual(
            [a.name for a in policy.wechat_web_control_accounts(wcfg_mixed)],
            ["notify-only", "profile-only", "screen-on"],
        )

    def test_required_web_wake_profiles_dedupes_preserves_order_and_skips_empty(self) -> None:
        accounts = [
            types.SimpleNamespace(web_wake_profile=None),
            types.SimpleNamespace(web_wake_profile=""),
            types.SimpleNamespace(web_wake_profile="   "),
            types.SimpleNamespace(web_wake_profile="muse-wake-b"),
            types.SimpleNamespace(web_wake_profile=" muse-wake-a "),
            types.SimpleNamespace(web_wake_profile="muse-wake-b"),
            types.SimpleNamespace(web_wake_profile="muse-wake-c"),
        ]
        self.assertEqual(
            policy.required_web_wake_profiles(accounts),
            ["muse-wake-b", "muse-wake-a", "muse-wake-c"],
        )

    def test_preflight_uses_shared_policy_functions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg = _write_private_json(
                root / "tg.json",
                {
                    "turn_db": str(root / "turns.sqlite3"),
                    "state_file": str(root / "tg_state.json"),
                    "allowed_user_ids": [12345],
                    "notify_native_approvals": True,
                    "accounts": [
                        {
                            "name": "bot-a",
                            "bot_token": "123456:TG_POLICY_SECRET_CANARY",
                            "socket_path": str(root / "bot-a.sock"),
                            "systemd_unit": "musegadget-bot-a.service",
                        }
                    ],
                },
            )
            wc_cfg = _write_private_json(
                root / "wechat.json",
                {
                    "turn_db": str(root / "turns.sqlite3"),
                    "state_file": str(root / "wc_state.json"),
                    "credential_dir": str(root / "creds"),
                    "inbox_dir": str(root / "inbox"),
                    "notify_native_approvals": True,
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
            with (
                mock.patch(
                    "muse_doctor.tg_web_control_accounts",
                    wraps=policy.tg_web_control_accounts,
                ) as tg_spy,
                mock.patch(
                    "muse_doctor.wechat_web_control_accounts",
                    wraps=policy.wechat_web_control_accounts,
                ) as wc_spy,
            ):
                items = run_preflight(
                    tg_config=tg_cfg,
                    wechat_config=wc_cfg,
                    wechat_service_unit=None,
                )

            self.assertEqual(tg_spy.call_count, 1)
            self.assertEqual(wc_spy.call_count, 1)
            by_name = {i.name: i for i in items}
            self.assertEqual(by_name["tg.web_control_venv"].status, "skip")
            self.assertEqual(by_name["tg.web_control_worker"].status, "skip")
            self.assertEqual(by_name["wechat.web_control_venv"].status, "skip")
            self.assertEqual(by_name["wechat.web_control_permissions"].status, "skip")
            self.assertEqual(by_name["wechat.web_control_worker"].status, "skip")


class PrometheusMetricsAndReadOnlyStatsTests(unittest.TestCase):
    def _build_full_fixture(self, root: Path) -> tuple[Path, Path, dict[str, str]]:
        canaries = {
            "tg_token": "987654:TG_PROM_SECRET_TOKEN_CANARY_XYZ",
            "wx_token": "WX_PROM_SECRET_TOKEN_CANARY_XYZ",
            "wx_cookie": "COOKIE_PROM_SECRET_CANARY_XYZ",
            "vm_token": "VM_AUTH_PROM_SECRET_CANARY_XYZ",
            "payload": "PRIVATE_CHAT_PAYLOAD_CANARY_XYZ",
            "alert_detail": "RAW_ALERT_DETAIL_CANARY_XYZ",
            "quote_text": "PRIVATE_QUOTED_TEXT_CANARY_XYZ",
        }
        turn_db = root / "turns.sqlite3"
        cred_dir = root / "creds"
        inbox_dir = root / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        (inbox_dir / "sample.bin").write_bytes(b"12345")

        # Valid WeChat account credentials with known mtime
        cred_a = _write_private_json(
            cred_dir / "wx-a" / "credentials.json",
            {
                "token": canaries["wx_token"],
                "cookie": canaries["wx_cookie"],
                "vm_auth_token": canaries["vm_token"],
                "bot_id": "wx-bot-a",
                "user_id": "owner-a",
                "baseurl": "https://ilinkai.weixin.qq.com",
            },
        )
        past_mtime = time.time() - 3600
        os.utime(cred_a, (past_mtime, past_mtime))

        # Second account without credentials yet + active poll_fail alert
        _write_private_json(
            root / "alerts" / "wx-a.json",
            {"expired_alerted": True, "stale_first_seen": 1000.0},
        )
        _write_private_json(
            root / "alerts" / "wx-b.json",
            {"poll_fail_alerted": True, "poll_err_first_seen": 2000.0},
        )
        _write_private_json(
            root / "quotes" / "wx-a.json",
            {"by_id": {"m1": {"text": canaries["quote_text"], "at": 1}}, "svr_to_id": {}},
        )

        tg_cfg = _write_private_json(
            root / "tg.json",
            {
                "turn_db": str(turn_db),
                "state_file": str(root / "tg_state.json"),
                "allowed_user_ids": [12345],
                "accounts": [
                    {
                        "name": "bot-a",
                        "bot_token": canaries["tg_token"],
                        "socket_path": str(root / "bot-a.sock"),
                        "systemd_unit": "musegadget-bot-a.service",
                    }
                ],
            },
        )
        wc_cfg = _write_private_json(
            root / "wechat.json",
            {
                "turn_db": str(turn_db),
                "state_file": str(root / "wc_state.json"),
                "credential_dir": str(cred_dir),
                "inbox_dir": str(inbox_dir),
                "accounts": [
                    {
                        "name": "wx-a",
                        "muse_account": "bot-a",
                        "socket_path": str(root / "bot-a.sock"),
                        "systemd_unit": "musegadget-bot-a.service",
                    },
                    {
                        "name": "wx-b",
                        "muse_account": "bot-b",
                        "socket_path": str(root / "bot-b.sock"),
                        "systemd_unit": "musegadget-bot-b.service",
                    },
                ],
            },
        )

        store = TaskStore(str(turn_db))
        t1 = store.create_turn(
            account="bot-a",
            session_id="s1",
            session_key="__main__",
            chat_id=100,
            thread_id=None,
            user_tg_msg_id=1,
        )
        store.update(t1, status="finished")
        t2 = store.create_turn(
            account="bot-a",
            session_id="s1",
            session_key="__main__",
            chat_id=100,
            thread_id=None,
            user_tg_msg_id=2,
        )
        store.update(t2, status="running")
        t3 = store.create_turn(
            account="bot-a",
            session_id="s1",
            session_key="__main__",
            chat_id=100,
            thread_id=None,
            user_tg_msg_id=3,
        )
        store.update(t3, status="submitted")

        store.record_outbound_delivery(
            channel="telegram",
            account="bot-a",
            destination="100",
            turn_id=t1,
            idempotency_key="tg-1",
            status="delivered",
            payload_text=canaries["payload"],
        )
        store.record_outbound_delivery(
            channel="telegram",
            account="bot-a",
            destination="100",
            turn_id=t2,
            idempotency_key="tg-2",
            status="pending",
            payload_text=canaries["payload"],
        )
        store.record_outbound_delivery(
            channel="wechat",
            account="wx-a",
            destination="owner-a",
            turn_id=t3,
            idempotency_key="wx-1",
            status="delivered",
            payload_text=canaries["payload"],
        )
        store.close()

        lease_db = Path(default_lease_db_path(str(turn_db)))
        leases = RuntimeLeaseStore(str(lease_db))
        leases.try_acquire("bot-a", "session", holder_id="h1", ttl_sec=600.0)
        leases.try_acquire("bot-b", "session", holder_id="h2", ttl_sec=600.0)
        leases.try_acquire("bot-a", "wake", holder_id="expired-holder", now=1.0, ttl_sec=1.0)
        leases.close()

        alert_db = Path(default_alert_db_path(str(turn_db)))
        with ChannelAlertStore(alert_db) as alerts:
            a1 = alerts.record_alert(
                source_channel="wechat",
                account="wx-a",
                event="session_expired",
                detail=canaries["alert_detail"],
                dedup_key="k1",
            )
            a2 = alerts.record_alert(
                source_channel="wechat",
                account="wx-b",
                event="poll_failing",
                detail=canaries["alert_detail"],
                dedup_key="k2",
            )
            a3 = alerts.record_alert(
                source_channel="wechat",
                account="wx-b",
                event="poll_failing_repeat",
                detail=canaries["alert_detail"],
                dedup_key="k3",
            )
            assert a1 is not None and a2 is not None and a3 is not None
            alerts.mark_delivered(a1, target_channel="telegram")
            alerts.mark_delivered(a2, target_channel="webhook")

        return tg_cfg, wc_cfg, canaries

    def test_stats_prometheus_end_to_end_cli_no_network_and_zero_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tg_cfg, wc_cfg, canaries = self._build_full_fixture(root)

            def _forbid_socket(*_args, **_kwargs):
                raise AssertionError("stats --prometheus must never open sockets or HTTP ports")

            buf = io.StringIO()
            with (
                mock.patch.object(socket, "socket", side_effect=_forbid_socket),
                redirect_stdout(buf),
            ):
                rc = doctor_main(
                    [
                        "stats",
                        "--tg-config",
                        str(tg_cfg),
                        "--wechat-config",
                        str(wc_cfg),
                        "--prometheus",
                    ]
                )
            self.assertEqual(rc, EXIT_OK)
            prom_text = buf.getvalue()
            self.assertTrue(prom_text.endswith("\n"))

            # Zero-secret canary verification across both JSON snapshot and Prometheus text
            snap_json = json.dumps(collect_stats(tg_config=tg_cfg, wechat_config=wc_cfg))
            for name, secret in canaries.items():
                self.assertNotIn(secret, prom_text, f"canary {name} leaked into Prometheus text")
                self.assertNotIn(secret, snap_json, f"canary {name} leaked into stats JSON")

            # Strict Prometheus exposition syntax check on every line
            seen_help: set[str] = set()
            seen_type: set[str] = set()
            for raw_line in prom_text.splitlines():
                if raw_line.startswith("# HELP "):
                    metric = raw_line.split()[2]
                    self.assertNotIn(metric, seen_help, f"duplicate HELP for {metric}")
                    seen_help.add(metric)
                elif raw_line.startswith("# TYPE "):
                    parts = raw_line.split()
                    self.assertEqual(len(parts), 4)
                    self.assertEqual(parts[3], "gauge")
                    self.assertNotIn(parts[2], seen_type, f"duplicate TYPE for {parts[2]}")
                    seen_type.add(parts[2])
                else:
                    self.assertRegex(
                        raw_line,
                        _PROM_SAMPLE_RE,
                        f"invalid Prometheus exposition line: {raw_line!r}",
                    )

            # Assert exact required metrics and values (OpenMetrics-compliant gauge names)
            self.assertIn('# TYPE muse_bridge_ledger_turns gauge', prom_text)
            self.assertIn('muse_bridge_ledger_turns{status="finished"} 1', prom_text)
            self.assertIn('muse_bridge_ledger_turns{status="running"} 1', prom_text)
            self.assertIn('muse_bridge_ledger_turns{status="submitted"} 1', prom_text)
            self.assertIn('muse_bridge_ledger_open_turns 2', prom_text)
            self.assertIn(
                'muse_bridge_outbound_deliveries{channel="telegram",status="delivered"} 1',
                prom_text,
            )
            self.assertIn(
                'muse_bridge_outbound_deliveries{channel="telegram",status="pending"} 1',
                prom_text,
            )
            self.assertIn(
                'muse_bridge_outbound_deliveries{channel="wechat",status="delivered"} 1',
                prom_text,
            )
            self.assertIn('muse_bridge_active_leases 2', prom_text)
            self.assertIn(
                'muse_bridge_channel_alerts_undelivered{target_channel="telegram"} 2',
                prom_text,
            )
            self.assertIn(
                'muse_bridge_wechat_alert_active{account="wx-a",kind="expired"} 1',
                prom_text,
            )
            self.assertIn(
                'muse_bridge_wechat_alert_active{account="wx-a",kind="stale"} 1',
                prom_text,
            )
            self.assertIn(
                'muse_bridge_wechat_alert_active{account="wx-a",kind="poll_fail"} 0',
                prom_text,
            )
            self.assertIn(
                'muse_bridge_wechat_alert_active{account="wx-b",kind="poll_fail"} 1',
                prom_text,
            )
            self.assertIn(
                'muse_bridge_wechat_alert_active{account="wx-b",kind="poll_error"} 1',
                prom_text,
            )

            # wx-a has credentials aged ~3600s; wx-b has no credentials so omitted
            age_match = re.search(
                r'^muse_bridge_wechat_session_age_seconds\{account="wx-a"\} (\d+)$',
                prom_text,
                flags=re.MULTILINE,
            )
            self.assertIsNotNone(age_match)
            assert age_match is not None
            self.assertGreaterEqual(int(age_match.group(1)), 3500)
            self.assertNotIn(
                'muse_bridge_wechat_session_age_seconds{account="wx-b"}',
                prom_text,
            )

            # Mutually exclusive --json and --prometheus -> CRIT
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_conflict = doctor_main(
                    ["stats", "--tg-config", str(tg_cfg), "--json", "--prometheus"]
                )
            self.assertEqual(rc_conflict, EXIT_CRIT)
            self.assertIn("mutually exclusive", err_buf.getvalue())

    def test_readonly_sqlite_connections_and_no_db_creation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            turn_db = root / "turns.sqlite3"
            tg_cfg = _write_private_json(
                root / "tg.json",
                {
                    "turn_db": str(turn_db),
                    "state_file": str(root / "tg_state.json"),
                    "allowed_user_ids": [12345],
                    "accounts": [
                        {
                            "name": "bot-a",
                            "bot_token": "999999:RO_SECRET_CANARY",
                            "socket_path": str(root / "bot-a.sock"),
                            "systemd_unit": "musegadget-bot-a.service",
                        }
                    ],
                },
            )
            store = TaskStore(str(turn_db))
            store.close()

            lease_db = Path(default_lease_db_path(str(turn_db)))
            alert_db = Path(default_alert_db_path(str(turn_db)))
            self.assertFalse(lease_db.exists())
            self.assertFalse(alert_db.exists())

            # Collect stats when sibling lease/alert DBs do not exist -> must NOT create them
            seen_connects: list[tuple[str, bool]] = []
            real_connect = sqlite3.connect

            def _recording_connect(database, *args, **kwargs):
                seen_connects.append((str(database), bool(kwargs.get("uri", False))))
                return real_connect(database, *args, **kwargs)

            with mock.patch("muse_doctor.sqlite3.connect", side_effect=_recording_connect):
                snap = collect_stats(tg_config=tg_cfg)

            self.assertFalse(lease_db.exists(), "collect_stats must never create lease DB")
            self.assertFalse(alert_db.exists(), "collect_stats must never create alert DB")
            self.assertEqual(len(seen_connects), 1)
            self.assertTrue(seen_connects[0][0].endswith("?mode=ro"))
            self.assertTrue(seen_connects[0][1])

            prom = format_prometheus_metrics(snap)
            self.assertIn("muse_bridge_active_leases 0", prom)
            self.assertIn(
                'muse_bridge_channel_alerts_undelivered{target_channel="telegram"} 0',
                prom,
            )

            # Now create lease + alert DBs with an expired lease row and verify ?mode=ro + zero mutation
            leases = RuntimeLeaseStore(str(lease_db))
            leases.try_acquire("bot-a", "wake", holder_id="expired-1", now=1.0, ttl_sec=1.0)
            leases.close()
            with ChannelAlertStore(alert_db) as alerts:
                alerts.record_alert(
                    source_channel="wechat",
                    account="wx-a",
                    event="session_expired",
                    detail="expired",
                )

            seen_connects.clear()
            with mock.patch("muse_doctor.sqlite3.connect", side_effect=_recording_connect):
                snap2 = collect_stats(tg_config=tg_cfg)

            self.assertEqual(len(seen_connects), 3)
            for uri_str, is_uri in seen_connects:
                self.assertTrue(is_uri, f"expected uri=True for {uri_str}")
                self.assertTrue(uri_str.endswith("?mode=ro"), f"expected ?mode=ro for {uri_str}")

            # Expired lease row must still exist (proving strictly read-only inspection)
            with sqlite3.connect(str(lease_db)) as conn:
                total_rows = conn.execute("SELECT COUNT(*) FROM runtime_leases").fetchone()[0]
            self.assertEqual(total_rows, 1)
            self.assertEqual(snap2["ledger"][str(turn_db.resolve())]["active_leases"], 0)
            self.assertEqual(
                snap2["ledger"][str(turn_db.resolve())]["channel_alerts_undelivered"]["telegram"],
                1,
            )

    def test_prometheus_label_escaping_and_malformed_snapshot_resilience(self) -> None:
        self.assertEqual(
            _escape_prom_label('a\\b"c\nd\r\ne\rf'),
            r'a\\b\"c\nd\ne\nf',
        )

        tricky_snapshot = {
            "generated_at": 1700000000,
            "ledger": {
                "/tmp/db.sqlite3": {
                    "turns_by_status": {
                        'weird\\"status\nline2': 3,
                        "running": 2,
                    },
                    "outbound_by_channel_status": {
                        'ch"1\\a\nb': {'st"2\r\n': 4},
                    },
                    "active_leases": 1,
                    "channel_alerts_undelivered": {"telegram": 5},
                }
            },
            "wechat": {
                "session_age_seconds": {'acct"\\1\nline': 42},
                "alerts": {'acct"\\1\nline': {'kind"x': 1, "expired": 0}},
            },
        }
        prom = format_prometheus_metrics(tricky_snapshot)
        for line in prom.splitlines():
            if not line.startswith("#"):
                self.assertRegex(line, _PROM_SAMPLE_RE, f"bad escaped line: {line!r}")

        self.assertIn(r'status="weird\\\"status\nline2"} 3', prom)
        self.assertIn(r'channel="ch\"1\\a\nb",status="st\"2\n"} 4', prom)
        self.assertIn(r'account="acct\"\\1\nline"} 42', prom)
        self.assertIn(r'account="acct\"\\1\nline",kind="kind\"x"} 1', prom)
        # Fallback open_turns derived from turns_by_status when open_turns key omitted
        self.assertIn("muse_bridge_ledger_open_turns 2", prom)


if __name__ == "__main__":
    unittest.main()
