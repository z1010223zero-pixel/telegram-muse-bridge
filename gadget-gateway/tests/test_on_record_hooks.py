"""Offline tests for hooks.on_record_script background execution.

Regression coverage for:
1. Records of one turn run in order (user before assistant). Previously the two
   hooks were started as independent tasks and could race.
2. Background hook tasks are strongly referenced (not garbage-collectable
   mid-run) and drained on shutdown.
3. A hook that hangs past the timeout is killed instead of being left running
   as an orphan process.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

GATEWAY_DIR = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for _p in (GATEWAY_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import tg_muse_ondemand_gateway as gw  # noqa: E402
from test_p1_telegram_ux import _make_gateway  # noqa: E402


def _write_script(path: Path, body: str) -> str:
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return str(path)


class OnRecordHookTests(unittest.IsolatedAsyncioTestCase):
    async def test_records_run_in_order_and_task_is_tracked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "records.jsonl"
            # The user record is deliberately slow: if hooks raced, the assistant
            # record would land first.
            script = _write_script(
                root / "hook.py",
                f"""
                import json, sys, time
                event = json.load(sys.stdin)
                if event["entry"]["role"] == "user":
                    time.sleep(0.4)
                with open({str(out)!r}, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event["entry"]["role"]) + "\\n")
                """,
            )
            gateway, rt, _tg = _make_gateway(root)
            gateway.cfg.on_record_script = script
            try:
                task = gateway._schedule_on_record(
                    rt, 1001, None, 42, (("user", "hi"), ("assistant", "hello"))
                )
                self.assertIn(task, gateway._background_tasks)
                await asyncio.wait_for(task, timeout=30.0)
                await asyncio.sleep(0)
                self.assertNotIn(task, gateway._background_tasks)
                roles = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(roles, ["user", "assistant"])
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_hung_hook_is_killed_after_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pid_file = root / "pid"
            script = _write_script(
                root / "hang.py",
                f"""
                import os, sys, time
                sys.stdin.read()
                with open({str(pid_file)!r}, "w") as fh:
                    fh.write(str(os.getpid()))
                time.sleep(120)
                """,
            )
            gateway, rt, _tg = _make_gateway(root)
            gateway.cfg.on_record_script = script
            try:
                with mock.patch.object(gw, "ON_RECORD_TIMEOUT_SEC", 1.5):
                    t0 = time.monotonic()
                    await gateway._fire_on_record_hook(rt, 1001, None, 7, "user", "hi")
                    self.assertLess(time.monotonic() - t0, 15.0)
                self.assertTrue(pid_file.exists())
                if os.name == "posix":
                    pid = int(pid_file.read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_missing_script_is_a_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, _tg = _make_gateway(root)
            gateway.cfg.on_record_script = str(root / "does-not-exist.py")
            try:
                task = gateway._schedule_on_record(rt, 1001, None, 1, (("user", "x"),))
                assert task is not None
                await asyncio.wait_for(task, timeout=5.0)
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_hung_hook_kills_process_group_grandchildren(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX process groups only")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child_pid_file = root / "child.pid"
            script = _write_script(
                root / "spawn_child.py",
                f"""
                import subprocess, sys, time
                sys.stdin.read()
                p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
                with open({str(child_pid_file)!r}, "w") as fh:
                    fh.write(str(p.pid))
                time.sleep(120)
                """,
            )
            gateway, rt, _tg = _make_gateway(root)
            gateway.cfg.on_record_script = script
            try:
                with mock.patch.object(gw, "ON_RECORD_TIMEOUT_SEC", 1.5):
                    await gateway._fire_on_record_hook(rt, 1001, None, 8, "user", "hi")
                self.assertTrue(child_pid_file.exists())
                child_pid = int(child_pid_file.read_text())
                # Give kernel a brief moment to reap the SIGKILLed grandchild.
                # In containers without a PID 1 reaper, zombies stay in /proc as state Z/X.
                def _pid_is_alive(pid: int) -> bool:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        return False
                    except PermissionError:
                        return True
                    if sys.platform.startswith("linux"):
                        try:
                            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
                            state = stat.rsplit(")", 1)[1].strip().split()[0]
                            if state in {"Z", "X", "x"}:
                                return False
                        except (FileNotFoundError, ProcessLookupError, IndexError):
                            return False
                    return True

                deadline = time.monotonic() + 2.0
                alive = True
                while time.monotonic() < deadline:
                    if not _pid_is_alive(child_pid):
                        alive = False
                        break
                    time.sleep(0.05)
                self.assertFalse(alive, f"Grandchild pid {child_pid} survived process-group kill")
            finally:
                gateway.store.close()
                gateway.lease_store.close()

    async def test_schedule_on_record_enforces_pending_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gateway, rt, _tg = _make_gateway(root)
            gate = asyncio.Event()

            async def _slow_hook(*_a, **_kw) -> None:
                await gate.wait()

            gateway._fire_on_record_hook = _slow_hook  # type: ignore[method-assign]
            try:
                with mock.patch.object(gw, "ON_RECORD_MAX_PENDING", 2):
                    t1 = gateway._schedule_on_record(rt, 1001, None, 1, (("user", "a"),))
                    t2 = gateway._schedule_on_record(rt, 1001, None, 2, (("user", "b"),))
                    t3 = gateway._schedule_on_record(rt, 1001, None, 3, (("user", "c"),))
                    self.assertIsNotNone(t1)
                    self.assertIsNotNone(t2)
                    self.assertIsNone(t3)
                    self.assertEqual(len(gateway._background_tasks), 2)
                gate.set()
                await asyncio.gather(*(t for t in (t1, t2) if t is not None))
            finally:
                gateway.store.close()
                gateway.lease_store.close()


if __name__ == "__main__":
    unittest.main()
