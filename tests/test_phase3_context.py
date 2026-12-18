import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


class TestPhase3ContextAndCompanions(unittest.TestCase):
    def test_typing_keeper_sends_and_stops_when_handled(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "tb"
            (base / "state").mkdir(parents=True)
            logf = Path(tmp) / "typing_calls.txt"
            mh = Path(tmp) / "helper.py"
            mh.write_text(f'#!/usr/bin/env python3\nimport sys\nopen("{logf}", "a").write(" ".join(sys.argv[1:]) + "\\n")\nprint(\'{{"ok":true}}\')\n')
            os.chmod(mh, 0o755)

            proc = subprocess.Popen([
                "python3", str(REPO / "telegram-bridge/bin/typing_keeper.py"),
                "--chat-id", "-100432", "--message-id", "501", "--thread-id", "234",
                "--interval", "0.3", "--max-secs", "5",
                "--base-dir", str(base), "--helper", str(mh),
            ])
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not (logf.is_file() and logf.stat().st_size > 0):
                time.sleep(0.05)
            subprocess.run([
                "python3", str(REPO / "telegram-bridge/bin/record-state.py"),
                "--record", "--chat-id", "-100432", "--thread-id", "234",
                "--message-id", "501", "--role", "user", "--text", "hi",
                "--state-dir", str(base / "state"),
            ], check=True, capture_output=True)
            rc = proc.wait(timeout=4)
            self.assertEqual(rc, 0)
            logged = logf.read_text()
            self.assertIn("send-chat-action", logged)
            self.assertIn("--message-thread-id 234", logged)

    def test_stuck_watchdog_fires_once_with_idempotency_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "tb"
            (base / "state").mkdir(parents=True)
            logf = Path(tmp) / "stuck_calls.txt"
            mh = Path(tmp) / "helper.py"
            mh.write_text(f'#!/usr/bin/env python3\nimport sys\nopen("{logf}", "a").write(" ".join(sys.argv[1:]) + "\\n")\nprint(\'{{"ok":true}}\')\n')
            os.chmod(mh, 0o755)

            proc = subprocess.Popen([
                "python3", str(REPO / "telegram-bridge/bin/stuck_watchdog.py"),
                "--chat-id", "-100432", "--message-id", "601", "--thread-id", "236",
                "--threshold", "0.3", "--interval", "0.2", "--max-secs", "4",
                "--base-dir", str(base), "--helper", str(mh),
            ])
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not (logf.is_file() and logf.stat().st_size > 0):
                time.sleep(0.05)
            subprocess.run([
                "python3", str(REPO / "telegram-bridge/bin/record-state.py"),
                "--record", "--chat-id", "-100432", "--thread-id", "236",
                "--message-id", "601", "--role", "assistant", "--text", "done",
                "--state-dir", str(base / "state"),
            ], check=True, capture_output=True)
            self.assertEqual(proc.wait(timeout=4), 0)
            lines = [ln for ln in logf.read_text().splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1)
            self.assertIn("--message-thread-id 236", lines[0])
            self.assertIn("stuck:-100432:601", lines[0])

    def test_send_quote_html_escape_and_thread_id(self):
        mock_dc = types.ModuleType("dynamic_credentials")
        mock_dc.dynamic_credential_entry = lambda name: {"surrogate": "hsurr:TEST"}
        mock_dc.read_json_response = lambda resp: json.loads(resp.read().decode("utf-8"))
        sys.modules["dynamic_credentials"] = mock_dc
        spec = importlib.util.spec_from_file_location(
            "tb_p3", str(REPO / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
        )
        tb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tb)
        captured = []
        tb.call = lambda m, p=None, retries=None: (captured.append((m, p)), {"ok": True, "result": {"message_id": 77}})[1]
        old_argv = sys.argv
        try:
            sys.argv = [
                "telegram_bot.py", "send-quote", "--chat-id", "-100432",
                "--message-thread-id", "234", "--header", "同步自 Muse",
                "--text", "测试 <tag> & 内容",
            ]
            tb.main()
        finally:
            sys.argv = old_argv
        self.assertEqual(captured[0][0], "sendMessage")
        p = captured[0][1]
        self.assertEqual(p["parse_mode"], "HTML")
        self.assertEqual(p["message_thread_id"], 234)
        self.assertIn("<b>同步自 Muse</b>", p["text"])
        self.assertIn("<blockquote>测试 &lt;tag&gt; &amp; 内容</blockquote>", p["text"])

    def test_transcript_md_strict_dm_and_topic_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "state"
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({"features": {"transcript_md": True}}))
            for cid, tid, txt in [
                ("100001", None, "PRIVATE_DM_SECRET"),
                ("-100432", "232", "TOPIC_232_ONLY"),
                ("-100432", "234", "TOPIC_234_ONLY"),
            ]:
                cmd = [
                    "python3", str(REPO / "telegram-bridge/bin/record-state.py"),
                    "--record", "--chat-id", cid, "--message-id", "1",
                    "--role", "user", "--from-first-name", "Owner", "--text", txt,
                    "--state-dir", str(sdir), "--config", str(cfg),
                ]
                if tid:
                    cmd += ["--thread-id", tid]
                subprocess.run(cmd, check=True, capture_output=True)

            tdir = Path(tmp) / "transcripts"
            dm_t = (tdir / "100001.md").read_text()
            t232 = (tdir / "-100432-t232.md").read_text()
            t234 = (tdir / "-100432-t234.md").read_text()
            self.assertIn("PRIVATE_DM_SECRET", dm_t)
            self.assertNotIn("PRIVATE_DM_SECRET", t232)
            self.assertNotIn("TOPIC_232_ONLY", t234)
            self.assertIn("TOPIC_234_ONLY", t234)

            tail = subprocess.run([
                "python3", str(REPO / "telegram-bridge/bin/record-state.py"),
                "--tail-transcript", "10", "--chat-id", "-100432", "--thread-id", "234",
                "--state-dir", str(sdir),
            ], capture_output=True, text=True, check=True)
            self.assertIn("TOPIC_234_ONLY", tail.stdout)
            self.assertNotIn("PRIVATE_DM_SECRET", tail.stdout)


if __name__ == "__main__":
    unittest.main()
