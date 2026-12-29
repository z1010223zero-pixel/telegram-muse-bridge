import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
QUEUE_STORE = str(REPO / "telegram-bridge/bin/queue_store.py")


def load_tb():
    mock_dc = types.ModuleType("dynamic_credentials")
    mock_dc.dynamic_credential_entry = lambda name: {"surrogate": "hsurr:TEST"}
    mock_dc.read_json_response = lambda resp: json.loads(resp.read().decode("utf-8"))
    sys.modules["dynamic_credentials"] = mock_dc
    spec = importlib.util.spec_from_file_location(
        "telegram_bot_p2",
        str(REPO / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestPhase2Reliability(unittest.TestCase):
    def test_10_consecutive_messages_and_dedupe_by_event_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            qdir = Path(tmp) / "queue"
            batches = [
                {
                    "batch_id": f"b_{i}",
                    "chat_id": 123,
                    "messages": [{"message_id": i, "event_id": f"tg:bot:123:{i}", "text": f"msg {i}"}],
                    "callbacks": [],
                }
                for i in range(10)
            ]
            p = subprocess.run(
                ["python3", QUEUE_STORE, "--queue-dir", str(qdir), "enqueue", "--now", "1000"],
                input=json.dumps(batches), text=True, capture_output=True, check=True,
            )
            self.assertEqual(len(json.loads(p.stdout)), 10)
            # Re-enqueuing the same event_ids must be deduped to 0!
            p2 = subprocess.run(
                ["python3", QUEUE_STORE, "--queue-dir", str(qdir), "enqueue", "--now", "1001"],
                input=json.dumps(batches), text=True, capture_output=True, check=True,
            )
            self.assertEqual(len(json.loads(p2.stdout)), 0)

    def test_state_machine_retry_and_dead_letter(self):
        with tempfile.TemporaryDirectory() as tmp:
            qdir = Path(tmp) / "queue"
            b = [{"batch_id": "b_fail", "chat_id": 1, "messages": [{"event_id": "e1"}], "callbacks": []}]
            subprocess.run(
                ["python3", QUEUE_STORE, "--queue-dir", str(qdir), "enqueue", "--now", "1000", "--max-retries", "2"],
                input=json.dumps(b), text=True, check=True, capture_output=True,
            )
            # Retry 1 -> RETRY (backoff 30s)
            subprocess.run(["python3", QUEUE_STORE, "--queue-dir", str(qdir), "mark-processing", "--now", "1001", "b_fail"], check=True)
            out1 = subprocess.run(["python3", QUEUE_STORE, "--queue-dir", str(qdir), "reclaim-and-list", "--now", "1200", "--reclaim-secs", "120"], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(out1.stdout), [])  # waiting backoff
            # After backoff (1230s) -> promoted back to PENDING
            out2 = subprocess.run(["python3", QUEUE_STORE, "--queue-dir", str(qdir), "reclaim-and-list", "--now", "1235", "--reclaim-secs", "120"], capture_output=True, text=True, check=True)
            self.assertEqual(len(json.loads(out2.stdout)), 1)
            # Retry 2 -> RETRY; Retry 3 (> max_retries=2) -> DEAD_LETTER
            subprocess.run(["python3", QUEUE_STORE, "--queue-dir", str(qdir), "mark-retry", "--now", "1240", "--reason", "err2", "b_fail"], check=True)
            subprocess.run(["python3", QUEUE_STORE, "--queue-dir", str(qdir), "mark-retry", "--now", "1300", "--reason", "err3", "b_fail"], check=True)
            insp = json.loads(subprocess.run(["python3", QUEUE_STORE, "--queue-dir", str(qdir), "inspect"], capture_output=True, text=True, check=True).stdout)
            self.assertEqual(insp["DEAD_LETTER"], 1)
            self.assertEqual(insp["PENDING"], 0)
            self.assertTrue((qdir / "dead_letter.jsonl").is_file())

    def test_send_timeout_records_unknown_and_blocks_blind_resend(self):
        tb = load_tb()
        with tempfile.TemporaryDirectory() as tmp:
            tb.LEDGER_PATH = os.path.join(tmp, "ledger.json")
            call_count = {"n": 0}

            def timeout_call(method, payload=None, retries=None):
                call_count["n"] += 1
                raise TimeoutError("simulated read timeout")

            tb.call = timeout_call
            r1 = tb.send_text("123", "hello", idempotency_key="k_timeout")
            self.assertFalse(r1["ok"])
            self.assertEqual(r1["status"], "UNKNOWN")
            self.assertTrue(r1["ambiguous"])
            self.assertEqual(call_count["n"], 1)

            # Second call with same key must NOT hit API again (blocks blind double-send)
            r2 = tb.send_text("123", "hello", idempotency_key="k_timeout")
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["status"], "UNKNOWN")
            self.assertEqual(call_count["n"], 1)

    def test_real_send_transport_does_not_retry_ambiguous_response(self):
        import io
        import urllib.error
        from unittest.mock import patch
        tb = load_tb()
        def make_timeout():
            return TimeoutError("accepted then timeout")
        def make_http_503():
            return urllib.error.HTTPError(
                "https://mock.invalid",
                503,
                "ambiguous",
                {},
                io.BytesIO(b'{"ok":false,"error_code":503}'),
            )
        for label, factory in (("TimeoutError", make_timeout), ("HTTPError", make_http_503)):
            with self.subTest(failure=label), tempfile.TemporaryDirectory() as tmp:
                tb.LEDGER_PATH = os.path.join(tmp, "ledger.json")
                attempts = []
                class Opener:
                    def open(self, request, timeout):
                        attempts.append(request)
                        if len(attempts) == 1:
                            raise factory()
                        raise AssertionError("sendMessage must not retry an ambiguous response")
                with patch.object(tb.urllib.request, "build_opener", return_value=Opener()), patch.object(tb.time, "sleep"):
                    r = tb.send_text("123", "hello", idempotency_key="ambiguous")
                    self.assertEqual(r["status"], "UNKNOWN")
                    self.assertEqual(len(attempts), 1)
                    r = tb.send_text("123", "hello", idempotency_key="ambiguous")
                    self.assertEqual(r["status"], "UNKNOWN")
                    self.assertEqual(len(attempts), 1)

    def test_http_error_read_handles_str_none_and_bytes(self):
        import urllib.error
        from unittest.mock import patch

        tb = load_tb()

        class WeirdHTTPError(urllib.error.HTTPError):
            def __init__(self, body):
                super().__init__("https://mock.invalid", 400, "bad request", {}, None)
                self._body = body

            def read(self, amt=None):
                return self._body

        for label, body, expect_json in (
            ("str_empty", "", False),
            ("none", None, False),
            ("bytes_json", b'{"ok":false,"error_code":400,"description":"bad"}', True),
        ):
            with self.subTest(body=label):
                class Opener:
                    def open(self, request, timeout):
                        raise WeirdHTTPError(body)

                with patch.object(tb.urllib.request, "build_opener", return_value=Opener()), patch.object(tb.time, "sleep"):
                    if expect_json:
                        res = tb.call("getMe", retries=0)
                        self.assertEqual(res["error_code"], 400)
                    else:
                        with self.assertRaises(urllib.error.HTTPError):
                            tb.call("getMe", retries=0)

                    with tempfile.NamedTemporaryFile(delete=False) as tf:
                        tf.write(b"data")
                        fpath = tf.name
                    try:
                        if expect_json:
                            res = tb.call_multipart("sendDocument", {"chat_id": "123"}, "document", fpath)
                            self.assertEqual(res["error_code"], 400)
                        else:
                            with patch.object(tb, "MAX_RETRIES", 0):
                                with self.assertRaises(urllib.error.HTTPError):
                                    tb.call_multipart("sendDocument", {"chat_id": "123"}, "document", fpath)
                    finally:
                        os.unlink(fpath)

    def test_send_transport_defers_rate_limit_to_queue(self):
        import io
        import urllib.error
        from unittest.mock import Mock, patch

        tb = load_tb()
        bodies = [
            (b'{"ok":false,"error_code":429,"parameters":{"retry_after":120}}', "FAILED"),
            (b"not JSON", "UNKNOWN"),
            (b'{"ok":false,"error_code":429,"parameters":{"retry_after":"oops"}}', "UNKNOWN"),
            (b'{"ok":true,"result":{"message_id":123}}', "UNKNOWN"),
        ]
        for body, ledger_status in bodies:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as tmp:
                tb.LEDGER_PATH = os.path.join(tmp, "ledger.json")
                opener = Mock()
                opener.open.side_effect = urllib.error.HTTPError(
                    "https://mock.invalid", 429, "rate limited", {}, io.BytesIO(body))
                with patch.object(tb.urllib.request, "build_opener", return_value=opener), patch.object(tb.time, "sleep") as sleep:
                    result = tb.send_text("123", "hello", idempotency_key="rate-limit", structured_failure=True)
                    self.assertFalse(result["ok"])
                    if ledger_status == "FAILED":
                        self.assertEqual((result["error_code"], result["parameters"]["retry_after"]), (429, 120))
                    else:
                        self.assertEqual(result["status"], "UNKNOWN")
                    self.assertEqual(tb._ledger_lookup("123", "rate-limit")["status"], ledger_status)
                    self.assertEqual(opener.open.call_count, 1)
                    sleep.assert_not_called()

    def test_direct_send_retries_short_rate_limit_and_defers_long_one(self):
        import io
        import urllib.error
        from unittest.mock import Mock, patch

        tb = load_tb()
        with tempfile.TemporaryDirectory() as tmp:
            tb.LEDGER_PATH = os.path.join(tmp, "ledger.json")
            ok_resp = Mock()
            ok_resp.__enter__ = Mock(return_value=ok_resp)
            ok_resp.__exit__ = Mock(return_value=False)
            ok_resp.read.return_value = b'{"ok":true,"result":{"message_id":777}}'
            err_429 = urllib.error.HTTPError(
                "https://mock.invalid", 429, "rate limited", {},
                io.BytesIO(b'{"ok":false,"error_code":429,"parameters":{"retry_after":2}}'),
            )
            opener = Mock()
            opener.open.side_effect = [err_429, ok_resp]
            with patch.object(tb.urllib.request, "build_opener", return_value=opener), patch.object(tb.time, "sleep") as sleep:
                result = tb.send_text("123", "hello", idempotency_key="direct-short")
                self.assertTrue(result["ok"])
                self.assertEqual(opener.open.call_count, 2)
                sleep.assert_called_once_with(2)

            long_err = urllib.error.HTTPError(
                "https://mock.invalid", 429, "rate limited", {},
                io.BytesIO(b'{"ok":false,"error_code":429,"parameters":{"retry_after":120}}'),
            )
            opener2 = Mock()
            opener2.open.side_effect = long_err
            with patch.object(tb.urllib.request, "build_opener", return_value=opener2), patch.object(tb.time, "sleep") as sleep:
                result = tb.send_text("123", "hello", idempotency_key="direct-long")
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], 429)
                self.assertEqual(opener2.open.call_count, 1)
                sleep.assert_not_called()

    def test_incomplete_or_invalid_transport_response_is_journaled_unknown(self):
        import http.client
        from unittest.mock import patch
        tb = load_tb()
        for failure in (http.client.IncompleteRead(b'{"ok":'), ValueError("malformed JSON")):
            with self.subTest(failure=type(failure).__name__), tempfile.TemporaryDirectory() as tmp:
                tb.LEDGER_PATH = os.path.join(tmp, "ledger.json")
                attempts = []
                def broken(method, payload=None, retries=None):
                    attempts.append(method)
                    raise failure
                with patch.object(tb, "call", side_effect=broken):
                    first = tb.send_text("123", "hello", idempotency_key="bad-response")
                    second = tb.send_text("123", "hello", idempotency_key="bad-response")
                    self.assertEqual((first["status"], second["status"], len(attempts)), ("UNKNOWN", "UNKNOWN", 1))
                    self.assertEqual(tb._ledger_lookup("123", "bad-response")["status"], "UNKNOWN")

    def test_malformed_rate_limit_even_in_success_http_is_unknown(self):
        from unittest.mock import patch
        tb = load_tb()
        with tempfile.TemporaryDirectory() as tmp:
            tb.LEDGER_PATH = os.path.join(tmp, "ledger.json")
            malformed = {"ok": False, "error_code": 429, "parameters": {"retry_after": "soon"}}
            with patch.object(tb, "call", return_value=malformed) as call:
                first = tb.send_text("123", "hello", idempotency_key="bad-delay")
                second = tb.send_text("123", "hello", idempotency_key="bad-delay")
                self.assertEqual((first["status"], second["status"], call.call_count), ("UNKNOWN", "UNKNOWN", 1))

    def test_structured_multichunk_rejection_allows_safe_retry(self):
        tb = load_tb()
        with tempfile.TemporaryDirectory() as tmp:
            tb.LEDGER_PATH = os.path.join(tmp, "ledger.json")
            calls = []
            def fake(method, payload=None, retries=None, defer_rate_limit=False):
                calls.append(payload)
                if len(calls) == 2:
                    return {"ok": False, "error_code": 429, "description": "rate limited"}
                return {"ok": True, "result": {"message_id": 900 + len(calls)}}
            tb.call = fake
            long_text = "A" * 2500 + "\n\n" + "B" * 2500
            r = tb.send_text("123", long_text, idempotency_key="group", structured_failure=True)
            self.assertEqual((r["ok"], r["error_code"], r["failed_chunk"]), (False, 429, 1))
            r = tb.send_text("123", long_text, idempotency_key="group", structured_failure=True)
            self.assertTrue(r["ok"])
            self.assertEqual(len(calls), 3, "already confirmed chunk must not be sent again")

    def test_dry_run_and_bridge_stop_and_failure_throttle(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / "workspace/telegram-bridge/bin").mkdir(parents=True)
            (home / "workspace/custom-connectors/custom.telegram-bot/bin").mkdir(parents=True)
            # Symlink real queue_store.py
            os.symlink(QUEUE_STORE, home / "workspace/telegram-bridge/bin/queue_store.py")
            (home / "workspace/telegram-bridge/config.json").write_text('{"bot_username":"demo_bot"}')

            mh = home / "workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py"
            mh.write_text('#!/usr/bin/env python3\nimport os, sys\nif os.environ.get("SIMULATE_FAIL") == "1": sys.exit(1)\nprint(open(os.environ["MOCK_UPDATES"]).read())\n')
            os.chmod(mh, 0o755)

            rt = Path(tmp) / "rt.sh"
            sf = Path(tmp) / "st.json"
            sf.write_text('{"offset": 10, "allowlist": [1]}')
            wk = Path(tmp) / "wk.txt"
            rt.write_text(f'hook_state_get() {{ cat "{sf}"; }}\nhook_state_set() {{ printf "%s" "$1" > "{sf}"; }}\nlog() {{ :; }}\nsilent() {{ exit 0; }}\nwake() {{ printf "%s" "$1" > "{wk}"; exit 0; }}\n')
            uf = Path(tmp) / "u.json"
            uf.write_text(json.dumps({"ok": True, "result": [{"update_id": 11, "message": {"message_id": 1, "date": 1000, "chat": {"id": 1}, "from": {"id": 1}, "text": "hi"}}]}))

            # 1) HATCH_HOOK_DRY_RUN=1 must NOT advance offset or wake
            env_dry = dict(os.environ, HOME=str(home), HATCH_HOOK_RUNTIME=str(rt), MOCK_UPDATES=str(uf), HATCH_HOOK_DRY_RUN="1")
            subprocess.run(["bash", str(REPO / "hooks/telegram-bridge.template.sh")], env=env_dry, check=True)
            self.assertEqual(json.loads(sf.read_text())["offset"], 10)
            self.assertFalse(wk.exists())

            # 2) Consecutive failure throttle: fails 1 & 2 stay silent, fail 3 wakes telegram-poll-error, fail 4 suppressed by 3600s cooldown
            env_fail = dict(os.environ, HOME=str(home), HATCH_HOOK_RUNTIME=str(rt), MOCK_UPDATES=str(uf), SIMULATE_FAIL="1")
            for attempt in (1, 2):
                subprocess.run(["bash", str(REPO / "hooks/telegram-bridge.template.sh")], env=env_fail, check=True)
                self.assertFalse(wk.exists())
            subprocess.run(["bash", str(REPO / "hooks/telegram-bridge.template.sh")], env=env_fail, check=True)
            self.assertEqual(wk.read_text(), "telegram-poll-error")
            wk.unlink()
            subprocess.run(["bash", str(REPO / "hooks/telegram-bridge.template.sh")], env=env_fail, check=True)
            self.assertFalse(wk.exists())

            # 3) bridge.stop exits silently without polling
            (home / "workspace/telegram-bridge/queue/bridge.stop").write_text("maintenance")
            subprocess.run(["bash", str(REPO / "hooks/telegram-bridge.template.sh")], env=env_fail, check=True)
            self.assertFalse(wk.exists())


if __name__ == "__main__":
    unittest.main()
