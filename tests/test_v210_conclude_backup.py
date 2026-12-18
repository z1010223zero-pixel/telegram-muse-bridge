import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


class TestV210ConcludeClassifyBackup(unittest.TestCase):
    def test_conclude_saves_carryover_and_fires_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "state"
            hook_out = Path(tmp) / "hook.jsonl"
            hook_done = Path(tmp) / "hook.done"
            hs = Path(tmp) / "hook.sh"
            hs.write_text(
                "#!/usr/bin/env bash\n"
                f"cat >> '{hook_out}'\n"
                f"echo >> '{hook_out}'\n"
                f"touch '{hook_done}'\n"
            )
            os.chmod(hs, 0o755)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({"agent_name": "muse-tech", "hooks": {"on_record_script": str(hs)}}))

            p = subprocess.run([
                "python3", str(REPO / "telegram-bridge/bin/record-state.py"),
                "--conclude", "--chat-id", "-100432", "--thread-id", "234",
                "--text", "决定采用方案 B 并下周一上线", "--state-dir", str(sdir), "--config", str(cfg),
            ], capture_output=True, text=True, check=True)
            res = json.loads(p.stdout)
            self.assertTrue(res["ok"])
            st = json.loads((sdir / "-100432-t234.json").read_text())
            self.assertEqual(st["carryover_summary"], "决定采用方案 B 并下周一上线")
            self.assertIn("#归档", st["recent_turns"][-1]["text"])

            # Wait for detached on_record_script to finish writing before TemporaryDirectory cleanup
            deadline = time.monotonic() + 3.0
            while not hook_done.is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(hook_done.is_file(), "on_record_script did not finish within timeout")
            hook_lines = [ln for ln in hook_out.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(hook_lines), 1)
            hook_event = json.loads(hook_lines[0])
            self.assertEqual(hook_event["event"], "topic_concluded")
            self.assertIn("决定采用方案 B", hook_event["entry"]["text"])

    def test_approval_risk_classification(self):
        with tempfile.TemporaryDirectory() as tmp:
            qdir = Path(tmp) / "queue"
            ap = str(REPO / "telegram-bridge/bin/approval-store.py")
            low = json.loads(subprocess.run(
                ["python3", ap, "--queue-dir", str(qdir), "classify", "--action", "summarize", "--summary", "read notes"],
                capture_output=True, text=True, check=True,
            ).stdout)
            self.assertEqual(low["risk"], "low")
            self.assertFalse(low["require_approval"])

            high = json.loads(subprocess.run(
                ["python3", ap, "--queue-dir", str(qdir), "classify", "--action", "delete_file", "--summary", "rm old dir"],
                capture_output=True, text=True, check=True,
            ).stdout)
            self.assertEqual(high["risk"], "high")
            self.assertTrue(high["require_approval"])
            self.assertTrue((qdir / "approval_audit.jsonl").is_file())

    def test_backup_and_incremental_merge_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            dst = Path(tmp) / "dst"
            (src / "state").mkdir(parents=True)
            (src / "state/123.json").write_text('{"v":"from_backup"}')
            (src / "state/123.json.lock").write_text("")
            (src / "config.json").write_text('{"bot_username":"b1"}')

            arc = Path(tmp) / "mig.tar.gz"
            br = str(REPO / "telegram-bridge/bin/backup-restore.sh")
            b = subprocess.run(["bash", br, "backup", "--out", str(arc), "--base-dir", str(src)], capture_output=True, text=True, check=True)
            self.assertTrue(json.loads(b.stdout)["ok"])

            # Pre-populate dst with a newer local file -> --merge must NOT overwrite it, only add missing files
            (dst / "state").mkdir(parents=True)
            (dst / "state/123.json").write_text('{"v":"keep_local"}')
            r = subprocess.run(["bash", br, "restore", "--in", str(arc), "--base-dir", str(dst), "--merge"], capture_output=True, text=True, check=True)
            self.assertTrue(json.loads(r.stdout)["ok"])
            self.assertEqual(json.loads((dst / "state/123.json").read_text())["v"], "keep_local")
            self.assertTrue((dst / "config.json").is_file())
            self.assertFalse((dst / "state/123.json.lock").exists())


if __name__ == "__main__":
    unittest.main()
