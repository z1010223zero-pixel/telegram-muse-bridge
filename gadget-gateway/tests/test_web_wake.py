"""Offline protocol and account lifecycle tests."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import muse_web_wake as web
import tg_muse_ondemand_gateway as gw


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def run_wake(self, responses):
        with (patch.object(web, "_cookie", return_value="session=private"),
              patch.object(web, "_request", side_effect=responses) as request,
              patch.object(web.asyncio, "sleep", new_callable=AsyncMock),
              patch.object(web, "time") as clock):
            clock.monotonic.side_effect = range(100, 500, 6)
            await web.wake_vm("account", "file")
            return request.call_args_list

    async def test_cold_retry_and_stop(self):
        cold = {"vm_state": "STOPPED", "vm_id": "one"}
        get = call("session=private")
        calls = await self.run_wake([cold, {}, cold, cold, {}, {"vm_state": "LIVE"}])
        self.assertEqual(calls, [get, call("session=private", {"vm_id": "one", "retry_count": 0}),
                                 get, get, call("session=private", {"vm_id": "one", "retry_count": 1}), get])

    async def test_skip_unnecessary_or_invalid_wake(self):
        for state in ("running", "LIVE", "READY", "DISABLED", "", None):
            calls = await self.run_wake([{"vm_state": state, "vm_id": "one"}])
            self.assertEqual(len(calls), 1)
        self.assertEqual(len(await self.run_wake([{"vm_state": "STOPPED"}])), 1)

    async def test_unknown_after_failed_sdk_and_changed_vm(self):
        unknown = {"vm_state": "UNKNOWN", "vmId": "one"}
        for second in (unknown, {"vm_state": "OFF", "vm_id": "two"}):
            calls = await self.run_wake([unknown, {}, second])
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[1].args[1], {"vm_id": "one", "retry_count": 0})

    async def test_transient_failure_rechecks_before_retry(self):
        cold = {"vm_state": "OFF", "vm_id": "one"}
        calls = await self.run_wake([web.TemporaryFailure(), cold, TimeoutError(), {"vm_state": "READY"}])
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[-1], call("session=private"))

    def test_cookie_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "cookie"
            path.write_text("a=b\n", encoding="ascii")
            path.chmod(0o600)
            self.assertEqual(web._cookie(str(path)), "a=b")
            path.write_text("a=b\nInjected: x", encoding="ascii")
            with self.assertRaises(web.WakeError):
                web._cookie(str(path))

    async def test_redaction(self):
        with self.assertLogs(web.log, "WARNING") as logs:
            await self.run_wake([ValueError("session=private")])
        self.assertNotIn("private", str(logs.output))

    @patch.object(web.http.client, "HTTPSConnection")
    def test_wire_contract(self, https):
        conn = https.return_value
        response = conn.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"vm_id":"one"}'
        self.assertEqual(web._request("a=b"), {"vm_id": "one"})
        https.assert_called_with("muse.ai", timeout=5)
        self.assertEqual(conn.request.call_args.args, ("GET", "/api/session?vm_state=live"))
        self.assertEqual(conn.request.call_args.kwargs["headers"]["X-App-Id"], "hatch-web")
        data = {"vm_id": "one", "retry_count": 0}
        web._request("a=b", data)
        method, path, body, headers = conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/hatch/vm/wake"))
        self.assertEqual(json.loads(body), data)
        self.assertEqual(headers["Cookie"], "a=b")
        for status in (302, 401, 403, 429):
            response.status = status
            with self.assertRaises(web.WakeError):
                web._request("a=b")


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = gw.load_config(ROOT / "config.template.json").accounts[0]
        self.rt = gw.AccountRuntime(self.cfg, Mock(), Mock())
        self.rt._run_cmd = AsyncMock(return_value=(0, "", ""))
        self.rt.sock.probe_ready = AsyncMock(return_value=(False, None))
        patcher = patch.object(gw, "wake_vm", new_callable=AsyncMock)
        self.wake = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_disabled_and_grace(self):
        self.assertIsNone(self.cfg.web_wake_cookie_file)
        for cookie in (None, "file"):
            self.cfg.web_wake_cookie_file = cookie
            self.cfg.wake_timeout_sec = 0.03
            with self.assertRaises(TimeoutError):
                await self.rt.ensure_awake()
        self.wake.assert_not_called()

    async def test_ready_fast_path(self):
        self.cfg.web_wake_cookie_file = "file"
        self.rt.sock.probe_ready.return_value = (True, "Muse")
        self.assertEqual(await self.rt.ensure_awake(), (True, False))
        self.rt._run_cmd.assert_not_called()
        self.wake.assert_not_called()

    async def test_concurrent_wake_and_cleanup(self):
        self.cfg.web_wake_cookie_file = "file"
        self.cfg.web_wake_after_sec = 0
        cancelled = asyncio.Event()

        async def wake(*args):
            self.rt.sock.probe_ready.return_value = (True, "Muse")
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.wake.side_effect = wake
        results = await asyncio.wait_for(asyncio.gather(
            self.rt.ensure_awake(), self.rt.ensure_awake()), 3)
        self.assertCountEqual(results, [(True, True), (True, False)])
        self.wake.assert_awaited_once_with("account1", "file")
        self.assertTrue(cancelled.is_set())
        self.assertFalse(self.rt.web_waking)
        self.rt._run_cmd.assert_awaited_once()

    async def test_web_success_is_not_sdk_readiness(self):
        self.cfg.web_wake_cookie_file = "file"
        self.cfg.web_wake_after_sec = 0
        self.cfg.wake_timeout_sec = 0.1
        with self.assertRaises(TimeoutError):
            await self.rt.ensure_awake()
        self.wake.assert_awaited_once()
        self.assertFalse(self.rt.awake)
        self.assertFalse(self.rt.wake_lock.locked())
