"""Offline tests for always-on (keep_awake) mode.

Covers:
1. Config parsing: ``keep_awake`` from ``defaults`` and per-account override.
2. The cross-channel ``keep_awake`` lease blocks idle sleep for every process
   sharing the ledger, and is released when the mode is turned off.
3. ``/keepawake on|off|default`` runtime toggle, allowlist enforcement, and
   ``/sleep`` refusal while always-on.
4. Prewarm failure backoff so a suspended VM is not hammered.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

GATEWAY_DIR = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for _p in (GATEWAY_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import runtime_lease  # noqa: E402
import tg_muse_ondemand_gateway as gw  # noqa: E402
from test_p1_telegram_ux import _make_gateway  # noqa: E402


class KeepAwakeConfigTests(unittest.TestCase):
    def test_template_default_is_off(self) -> None:
        cfg = gw.load_config(GATEWAY_DIR / "config.template.json", check_permissions=False)
        for acc in cfg.accounts:
            self.assertFalse(acc.keep_awake)

    def test_defaults_and_per_account_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            raw = {
                "allowed_user_ids": [1001],
                "defaults": {"keep_awake": True},
                "accounts": [
                    {
                        "name": "acc1",
                        "bot_token": "111:TOKEN_A_ABCDEFGHIJKLMNOPQRST",
                        "socket_path": "/tmp/a.sock",
                        "systemd_unit": "musegadget@a.service",
                    },
                    {
                        "name": "acc2",
                        "bot_token": "222:TOKEN_B_ABCDEFGHIJKLMNOPQRST",
                        "socket_path": "/tmp/b.sock",
                        "systemd_unit": "musegadget@b.service",
                        "keep_awake": False,
                    },
                ],
            }
            cfg_path.write_text(json.dumps(raw), encoding="utf-8")
            os.chmod(cfg_path, 0o600)
            loaded = gw.load_config(cfg_path)
            self.assertTrue(loaded.accounts[0].keep_awake)
            self.assertFalse(loaded.accounts[1].keep_awake)

    def test_keep_awake_lease_is_sleep_blocking(self) -> None:
        self.assertIn(runtime_lease.LEASE_KEEP_AWAKE, runtime_lease.SLEEP_BLOCKING_KINDS)

    def test_strict_boolean_validation_rejects_string_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            for bad in ("false", "true", "always", 1, 0):
                raw = {
                    "allowed_user_ids": [1001],
                    "accounts": [
                        {
                            "name": "acc1",
                            "bot_token": "111:TOKEN_A_ABCDEFGHIJKLMNOPQRST",
                            "socket_path": "/tmp/a.sock",
                            "systemd_unit": "musegadget@a.service",
                            "keep_awake": bad,
                        }
                    ],
                }
                cfg_path.write_text(json.dumps(raw), encoding="utf-8")
                os.chmod(cfg_path, 0o600)
                with self.assertRaises(ValueError, msg=f"bad={bad!r}"):
                    gw.load_config(cfg_path)

    def test_daemon_mode_defaults_and_per_account_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            raw = {
                "allowed_user_ids": [1001],
                "defaults": {"keep_awake": "daemon"},
                "accounts": [
                    {
                        "name": "acc1",
                        "bot_token": "111:TOKEN_A_ABCDEFGHIJKLMNOPQRST",
                        "socket_path": "/tmp/a.sock",
                        "systemd_unit": "musegadget@a.service",
                    },
                    {
                        "name": "acc2",
                        "bot_token": "222:TOKEN_B_ABCDEFGHIJKLMNOPQRST",
                        "socket_path": "/tmp/b.sock",
                        "systemd_unit": "musegadget@b.service",
                        "keep_awake": False,
                    },
                    {
                        "name": "acc3",
                        "bot_token": "333:TOKEN_C_ABCDEFGHIJKLMNOPQRST",
                        "socket_path": "/tmp/c.sock",
                        "systemd_unit": "musegadget@c.service",
                        "keep_awake": True,
                    },
                ],
            }
            cfg_path.write_text(json.dumps(raw), encoding="utf-8")
            os.chmod(cfg_path, 0o600)
            loaded = gw.load_config(cfg_path)
            self.assertEqual(loaded.accounts[0].keep_awake_mode, gw.KEEP_AWAKE_DAEMON)
            self.assertFalse(loaded.accounts[0].keep_awake)
            self.assertEqual(loaded.accounts[1].keep_awake_mode, gw.KEEP_AWAKE_OFF)
            self.assertFalse(loaded.accounts[1].keep_awake)
            self.assertEqual(loaded.accounts[2].keep_awake_mode, gw.KEEP_AWAKE_ALWAYS)
            self.assertTrue(loaded.accounts[2].keep_awake)


class DaemonAuthLogClassifierTests(unittest.TestCase):
    def test_normal_502_sleep_loops_never_trip(self) -> None:
        logs = "\n".join(
            [
                "VM fetch: 1 VMs",
                "session failed: InvalidStatus: server rejected WebSocket connection: HTTP 502",
                "session ended: closed after 0s",
            ]
            * 5
        )
        tripped, reason = gw.classify_daemon_auth_logs(logs)
        self.assertFalse(tripped)
        self.assertEqual(reason, "")

    def test_transient_auth_rejected_resets_after_healthy_register(self) -> None:
        logs = "\n".join(
            [
                "VM refused connection: HTTP 401",
                "session ended: auth_rejected after 0s",
                "VM refused connection: HTTP 401",
                "session ended: auth_rejected after 0s",
                "Noise session established",
                "registered with the Muse",
                "VM refused connection: HTTP 401",
                "session ended: auth_rejected after 0s",
            ]
        )
        tripped, reason = gw.classify_daemon_auth_logs(logs)
        self.assertFalse(tripped)
        self.assertEqual(reason, "")

    def test_three_consecutive_auth_rejections_trip_without_double_counting_401(self) -> None:
        # Matches real 184qq journal lines: HTTP 401 pairs with auth_rejected on each attempt.
        two_attempts = "\n".join(
            [
                "VM refused connection: HTTP 401",
                "session ended: auth_rejected after 0s",
                "VM refused connection: HTTP 401",
                "session ended: auth_rejected after 0s",
            ]
        )
        self.assertEqual(gw.classify_daemon_auth_logs(two_attempts), (False, ""))

        three_attempts = two_attempts + "\nVM refused connection: HTTP 401\nsession ended: auth_rejected after 0s"
        self.assertEqual(gw.classify_daemon_auth_logs(three_attempts), (True, "auth_rejected (3x)"))

    def test_pairing_revoked_trips_immediately(self) -> None:
        for line in (
            "pairing revoked; run `musegadget pair` to set up again",
            "pairing removed; run `musegadget pair` to set up again",
            "not paired; run `musegadget pair` to set up",
        ):
            self.assertEqual(gw.classify_daemon_auth_logs(line), (True, "pairing_revoked"))


class KeepAwakeRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_lease_blocks_sleep_and_is_released(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, _tg = _make_gateway(Path(tmp))
            calls: list[int] = []

            async def fake_ensure_awake() -> tuple[bool, bool]:
                calls.append(1)
                return True, True

            rt.ensure_awake = fake_ensure_awake  # type: ignore[method-assign]
            try:
                rt.keep_awake_override = True
                await gateway._maintain_keep_awake(rt)
                self.assertIsNotNone(rt.keep_awake_holder)
                await rt.keep_awake_task
                self.assertEqual(calls, [1])

                blockers = gateway.lease_store.sleep_blockers(
                    rt.cfg.name, open_turns_checker=lambda _a: 0
                )
                self.assertTrue(any("keep_awake" in b for b in blockers), blockers)

                # A second tick keeps the same holder (heartbeat, not re-acquire).
                holder = rt.keep_awake_holder
                await gateway._maintain_keep_awake(rt)
                self.assertEqual(rt.keep_awake_holder, holder)
                await rt.keep_awake_task

                rt.keep_awake_override = False
                await gateway._maintain_keep_awake(rt)
                self.assertIsNone(rt.keep_awake_holder)
                blockers = gateway.lease_store.sleep_blockers(
                    rt.cfg.name, open_turns_checker=lambda _a: 0
                )
                self.assertFalse(any("keep_awake" in b for b in blockers), blockers)
            finally:
                await gateway._release_keep_awake(rt)
                gateway.store.close()
                gateway.lease_store.close()

    async def test_release_awaits_cancelled_prewarm_before_releasing_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, _tg = _make_gateway(Path(tmp))
            started = asyncio.Event()
            cleanup_done = False

            async def blocking_ensure_awake() -> tuple[bool, bool]:
                nonlocal cleanup_done
                started.set()
                try:
                    await asyncio.sleep(60)
                    return True, True
                finally:
                    await asyncio.sleep(0.02)
                    cleanup_done = True

            rt.ensure_awake = blocking_ensure_awake  # type: ignore[method-assign]
            try:
                rt.keep_awake_override = True
                await gateway._maintain_keep_awake(rt)
                await asyncio.wait_for(started.wait(), timeout=2.0)
                await gateway._release_keep_awake(rt)
                self.assertTrue(cleanup_done)
                self.assertIsNone(rt.keep_awake_task)
                self.assertIsNone(rt.keep_awake_holder)
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_dynamic_ttl_scales_with_watchdog_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, _rt, _tg = _make_gateway(Path(tmp))
            try:
                gateway.cfg.watchdog_interval_sec = 10
                self.assertEqual(gateway._keep_awake_lease_ttl_sec(), runtime_lease.DEFAULT_KEEP_AWAKE_LEASE_TTL_SEC)
                gateway.cfg.watchdog_interval_sec = 60
                self.assertEqual(gateway._keep_awake_lease_ttl_sec(), 180.0)
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_prewarm_failure_backs_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, _tg = _make_gateway(Path(tmp))
            calls: list[int] = []

            async def failing_ensure_awake() -> tuple[bool, bool]:
                calls.append(1)
                raise TimeoutError("vm suspended")

            rt.ensure_awake = failing_ensure_awake  # type: ignore[method-assign]
            try:
                rt.keep_awake_override = True
                await gateway._maintain_keep_awake(rt)
                await rt.keep_awake_task
                self.assertEqual(rt.keep_awake_failures, 1)
                self.assertGreater(rt.keep_awake_retry_at, time.monotonic() + 20)

                # Within the backoff window no new prewarm is scheduled.
                await gateway._maintain_keep_awake(rt)
                await asyncio.sleep(0)
                self.assertEqual(len(calls), 1)
            finally:
                await gateway._release_keep_awake(rt)
                gateway.store.close()
                gateway.lease_store.close()

    async def test_keepawake_command_toggle_and_sleep_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, tg = _make_gateway(Path(tmp))

            async def fake_ensure_awake() -> tuple[bool, bool]:
                return True, False

            rt.ensure_awake = fake_ensure_awake  # type: ignore[method-assign]
            try:
                self.assertFalse(rt.keep_awake)
                handled = await gateway._handle_command(
                    rt, "/keepawake on", 1001, None, 1, sender_user_id=1001
                )
                self.assertTrue(handled)
                self.assertTrue(rt.keep_awake)
                self.assertIn("开启", tg.sent_messages[-1]["text"])

                # With web_wake_profile configured, reply warns about Chromium/VM cost
                rt.cfg.web_wake_profile = "muse-wake-demo"
                await gateway._handle_command(rt, "/keepawake on", 1001, None, 10, sender_user_id=1001)
                self.assertIn("Web Wake", tg.sent_messages[-1]["text"])

                handled = await gateway._handle_command(rt, "/sleep", 1001, None, 2, sender_user_id=1001)
                self.assertTrue(handled)
                self.assertIn("/keepawake off", tg.sent_messages[-1]["text"])

                await gateway._handle_command(rt, "/keepawake off", 1001, None, 3, sender_user_id=1001)
                self.assertFalse(rt.keep_awake)
                self.assertIsNone(rt.keep_awake_holder)

                await gateway._handle_command(rt, "/keepawake default", 1001, None, 4, sender_user_id=1001)
                self.assertIsNone(rt.keep_awake_override)

                await gateway._handle_command(rt, "/keepawake bogus", 1001, None, 5, sender_user_id=1001)
                self.assertIn("用法", tg.sent_messages[-1]["text"])
            finally:
                await gateway._release_keep_awake(rt)
                gateway.store.close()
                gateway.lease_store.close()

    async def test_keepawake_requires_allowlisted_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, tg = _make_gateway(Path(tmp))
            try:
                handled = await gateway._handle_command(
                    rt, "/keepawake on", -100123, None, 1, sender_user_id=999999
                )
                self.assertTrue(handled)
                self.assertIsNone(rt.keep_awake_override)
                self.assertIn("⛔", tg.sent_messages[-1]["text"])
            finally:
                gateway.store.close()
                gateway.lease_store.close()


class PingCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_ping_reports_latency_without_waking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, tg = _make_gateway(Path(tmp))
            woke: list[int] = []

            async def get_me() -> dict:
                return {"id": 1, "username": "demo_bot"}

            async def inactive() -> bool:
                return False

            async def ensure_awake() -> tuple[bool, bool]:
                woke.append(1)
                return True, True

            tg.get_me = get_me  # type: ignore[attr-defined]
            rt.is_service_active = inactive  # type: ignore[method-assign]
            rt.ensure_awake = ensure_awake  # type: ignore[method-assign]
            try:
                handled = await gateway._handle_command(rt, "/ping", 1001, None, 1, sender_user_id=1001)
                self.assertTrue(handled)
                text = tg.sent_messages[-1]["text"]
                self.assertIn("Pong", text)
                self.assertIn("ms", text)
                self.assertIn("已休眠", text)
                self.assertEqual(woke, [])
            finally:
                gateway.store.close()
                gateway.lease_store.close()


class PassiveDaemonModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_daemon_mode_starts_unit_without_calling_ensure_awake_and_attaches_hub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, _tg = _make_gateway(Path(tmp))
            active_state = {"up": False}
            ready_state = {"ready": False, "name": None}
            started_cmds: list[list[str]] = []
            ensure_calls: list[int] = []
            hub_calls: list[object] = []

            class _FakeHub:
                def get(self, session_id):
                    hub_calls.append(session_id)

            async def fake_is_active() -> bool:
                return active_state["up"]

            async def fake_run_cmd(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
                started_cmds.append(list(cmd))
                active_state["up"] = True
                return 0, "", ""

            async def fake_probe_ready() -> tuple[bool, str | None]:
                return ready_state["ready"], ready_state["name"]

            async def forbid_ensure_awake() -> tuple[bool, bool]:
                ensure_calls.append(1)
                raise AssertionError("ensure_awake must never be called in daemon mode")

            rt.is_service_active = fake_is_active  # type: ignore[method-assign]
            rt._run_cmd = fake_run_cmd  # type: ignore[method-assign]
            rt.sock.probe_ready = fake_probe_ready  # type: ignore[method-assign]
            rt.ensure_awake = forbid_ensure_awake  # type: ignore[method-assign]
            rt.hub = _FakeHub()  # type: ignore[assignment]
            rt.cfg.enable_native_approvals = True
            rt.cfg.web_wake_profile = "muse-wake-demo"
            rt.cfg.web_wake_vm_sha256 = "a" * 64
            try:
                rt.keep_awake_override = gw.KEEP_AWAKE_DAEMON
                # Tick 1: unit inactive -> start_cmd called, lease held, NO ensure_awake!
                await gateway._maintain_keep_awake(rt)
                self.assertIsNotNone(rt.keep_awake_holder)
                await rt.keep_awake_task
                self.assertEqual(len(started_cmds), 1)
                self.assertEqual(ensure_calls, [])
                blockers = gateway.lease_store.sleep_blockers(
                    rt.cfg.name, open_turns_checker=lambda _a: 0
                )
                self.assertTrue(any("keep_awake" in b for b in blockers), blockers)

                # Tick 2: unit active, cloud VM still sleeping -> NO restart, NO ensure_awake!
                await gateway._maintain_keep_awake(rt)
                await rt.keep_awake_task
                self.assertEqual(len(started_cmds), 1)
                self.assertEqual(ensure_calls, [])
                self.assertEqual(hub_calls, [])

                # Tick 3: cloud VM wakes on its own -> ready=True attaches hub!
                ready_state["ready"] = True
                ready_state["name"] = "Muse"
                await gateway._maintain_keep_awake(rt)
                await rt.keep_awake_task
                self.assertTrue(rt.awake)
                self.assertEqual(rt.muse_name, "Muse")
                self.assertEqual(hub_calls, [None])
                self.assertEqual(ensure_calls, [])
            finally:
                await gateway._release_keep_awake(rt)
                gateway.store.close()
                gateway.lease_store.close()

    async def test_daemon_mode_start_failure_backs_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, _tg = _make_gateway(Path(tmp))
            attempts: list[int] = []

            async def fake_is_active() -> bool:
                return False

            async def failing_run_cmd(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
                attempts.append(1)
                return 1, "", "unit failed"

            rt.is_service_active = fake_is_active  # type: ignore[method-assign]
            rt._run_cmd = failing_run_cmd  # type: ignore[method-assign]
            try:
                rt.keep_awake_override = gw.KEEP_AWAKE_DAEMON
                await gateway._maintain_keep_awake(rt)
                await rt.keep_awake_task
                self.assertEqual(rt.keep_awake_failures, 1)
                self.assertGreater(rt.keep_awake_retry_at, time.monotonic() + 20)

                await gateway._maintain_keep_awake(rt)
                await asyncio.sleep(0)
                self.assertEqual(len(attempts), 1)
            finally:
                await gateway._release_keep_awake(rt)
                gateway.store.close()
                gateway.lease_store.close()

    async def test_circuit_breaker_releases_lease_before_sleep_alerts_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, tg = _make_gateway(Path(tmp))
            active_state = {"up": True}
            events: list[str] = []
            start_calls: list[int] = []
            fake_logs = "\n".join(
                [
                    "VM refused connection: HTTP 401",
                    "session ended: auth_rejected after 0s",
                ]
                * 3
            )

            async def fake_is_active() -> bool:
                return active_state["up"]

            async def fake_probe_ready() -> tuple[bool, str | None]:
                return False, None

            async def fake_read_logs(_rt, *, since_wall: float) -> str:
                return fake_logs

            async def fake_sleep_now(reason: str = "") -> bool:
                # Lease MUST already be released before sleep_now runs!
                blockers = gateway.lease_store.sleep_blockers(
                    rt.cfg.name, open_turns_checker=lambda _a: 0
                )
                self.assertFalse(any("keep_awake" in b for b in blockers), blockers)
                events.append(f"sleep:{reason}")
                active_state["up"] = False
                return True

            async def fake_run_cmd(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
                start_calls.append(1)
                active_state["up"] = True
                return 0, "", ""

            rt.is_service_active = fake_is_active  # type: ignore[method-assign]
            rt.sock.probe_ready = fake_probe_ready  # type: ignore[method-assign]
            gateway._read_unit_recent_logs = fake_read_logs  # type: ignore[method-assign]
            rt.sleep_now = fake_sleep_now  # type: ignore[method-assign]
            rt._run_cmd = fake_run_cmd  # type: ignore[method-assign]
            try:
                rt.keep_awake_override = gw.KEEP_AWAKE_DAEMON
                # Pre-acquire a keep_awake holder so we prove it gets released prior to sleep_now.
                lease = gateway.lease_store.try_acquire(
                    rt.cfg.name,
                    runtime_lease.LEASE_KEEP_AWAKE,
                    account=rt.cfg.name,
                    holder_id="holder-cb-1",
                    channel=rt.channel,
                    ttl_sec=90.0,
                )
                self.assertIsNotNone(lease)
                rt.keep_awake_holder = "holder-cb-1"

                await gateway._maintain_keep_awake(rt)
                self.assertTrue(rt.daemon_circuit_tripped)
                self.assertEqual(rt.daemon_circuit_reason, "auth_rejected (3x)")
                self.assertEqual(rt.keep_awake_mode, gw.KEEP_AWAKE_OFF)
                self.assertIsNone(rt.keep_awake_holder)
                self.assertEqual(len(events), 1)
                self.assertIn("auth_rejected (3x)", events[0])
                self.assertTrue(any("熔断" in m["text"] for m in tg.sent_messages))

                # Subsequent watchdog ticks stay paused and do NOT restart the unit.
                await gateway._maintain_keep_awake(rt)
                await asyncio.sleep(0)
                self.assertEqual(start_calls, [])

                # /keepawake with no args explains paused state.
                await gateway._handle_command(rt, "/keepawake", 1001, None, 1, sender_user_id=1001)
                self.assertIn("熔断", tg.sent_messages[-1]["text"])

                # /keepawake daemon resets breaker and advances monitor timestamp.
                before_wall = rt.daemon_monitor_since_wall
                await asyncio.sleep(0.01)
                gateway._read_unit_recent_logs = fake_read_logs  # type: ignore[method-assign]
                async def clean_logs(_rt, *, since_wall: float) -> str:
                    self.assertGreater(since_wall, before_wall)
                    return ""
                gateway._read_unit_recent_logs = clean_logs  # type: ignore[method-assign]
                await gateway._handle_command(rt, "/keepawake daemon", 1001, None, 2, sender_user_id=1001)
                await rt.keep_awake_task
                self.assertGreater(rt.daemon_monitor_since_wall, before_wall)
                self.assertFalse(rt.daemon_circuit_tripped)
                self.assertEqual(rt.keep_awake_mode, gw.KEEP_AWAKE_DAEMON)
                self.assertIn("被动常驻", tg.sent_messages[-1]["text"])
                self.assertEqual(start_calls, [1])
            finally:
                await gateway._release_keep_awake(rt)
                gateway.store.close()
                gateway.lease_store.close()

    async def test_daemon_status_ping_sleep_and_keepawake_ux(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, tg = _make_gateway(Path(tmp))

            async def active() -> bool:
                return True

            async def not_ready() -> tuple[bool, str | None]:
                return False, None

            async def get_me() -> dict:
                return {"id": 1, "username": "demo_bot"}

            async def fake_run_cmd(cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
                return 0, "", ""

            rt.is_service_active = active  # type: ignore[method-assign]
            rt.sock.probe_ready = not_ready  # type: ignore[method-assign]
            rt._run_cmd = fake_run_cmd  # type: ignore[method-assign]
            tg.get_me = get_me  # type: ignore[attr-defined]
            rt.cfg.web_wake_profile = "muse-wake-demo"
            try:
                await gateway._handle_command(rt, "/keepawake daemon", 1001, None, 1, sender_user_id=1001)
                self.assertIn("被动常驻", tg.sent_messages[-1]["text"])
                await rt.keep_awake_task

                await gateway._handle_command(rt, "/status", 1001, None, 2, sender_user_id=1001)
                self.assertIn("被动常驻", tg.sent_messages[-1]["text"])

                await gateway._handle_command(rt, "/ping", 1001, None, 3, sender_user_id=1001)
                self.assertIn("被动常驻", tg.sent_messages[-1]["text"])

                await gateway._handle_command(rt, "/sleep", 1001, None, 4, sender_user_id=1001)
                self.assertIn("/keepawake off", tg.sent_messages[-1]["text"])

                await gateway._handle_command(rt, "/keepawake on", 1001, None, 5, sender_user_id=1001)
                self.assertIn("/keepawake daemon", tg.sent_messages[-1]["text"])

                await gateway._handle_command(rt, "/keepawake bogus", 1001, None, 6, sender_user_id=1001)
                self.assertIn("daemon|on|off|default", tg.sent_messages[-1]["text"])
            finally:
                await gateway._release_keep_awake(rt)
                gateway.store.close()
                gateway.lease_store.close()


if __name__ == "__main__":
    unittest.main()
