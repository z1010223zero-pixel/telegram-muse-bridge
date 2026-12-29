import importlib.util
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ROUTER = str(REPO / "telegram-bridge/bin/router.py")


class TestPhase4GroupsAndMultiBot(unittest.TestCase):
    def test_100_irrelevant_group_messages_zero_wake_and_30_cap_with_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "tb"
            base.mkdir()
            cfg = base / "config.json"
            cfg.write_text(json.dumps({
                "security": {"fail_closed_allowlist": True, "fail_closed_groups": True, "allowed_group_ids": ["-100999"]},
                "group_prefilter": {"require_mention_default": True, "ambient_buffer_enabled": True, "ambient_buffer_max_entries": 30, "ambient_buffer_window_secs": 3600},
            }))

            # Send 100 unmentioned group messages -> MUST yield 0 wakes, 100 ambient, capped at 30 on disk
            msgs_100 = [
                {
                    "message_id": i, "chat_id": -100999, "message_thread_id": 12,
                    "from_id": 555, "from_username": "member", "from_first_name": "M",
                    "mentions_bot": False, "reply_to_bot": False, "media_kind": "text",
                    "text": f"chatter #{i}",
                }
                for i in range(100)
            ]
            p = subprocess.run([
                "python3", ROUTER, "--bot-id", "muse_b_bot", "--base-dir", str(base),
                "--config", str(cfg), "--allowlist", "[12345]", "--now", "10000",
            ], input=json.dumps(msgs_100), text=True, capture_output=True, check=True)
            res = json.loads(p.stdout)
            self.assertEqual(len(res["wake"]), 0)
            self.assertEqual(res["ambient_count"], 100)

            amb_file = base / "ambient/muse_b_bot/-100999-t12.jsonl"
            self.assertTrue(amb_file.is_file())
            lines = [json.loads(ln) for ln in amb_file.read_text().splitlines() if ln.strip()]
            self.assertEqual(len(lines), 30)
            self.assertEqual(lines[0]["text"], "chatter #70")
            self.assertEqual(lines[-1]["text"], "chatter #99")

            # After 4000s (> 3600s window), mentioning bot should get 0 stale ambient entries!
            wake_msg = [{
                "message_id": 200, "chat_id": -100999, "message_thread_id": 12,
                "from_id": 12345, "from_username": "owner", "mentions_bot": True,
                "reply_to_bot": False, "media_kind": "text", "text": "@muse_b_bot status?",
            }]
            p2 = subprocess.run([
                "python3", ROUTER, "--bot-id", "muse_b_bot", "--base-dir", str(base),
                "--config", str(cfg), "--allowlist", "[12345]", "--now", "14001",
            ], input=json.dumps(wake_msg), text=True, capture_output=True, check=True)
            res2 = json.loads(p2.stdout)
            self.assertEqual(len(res2["wake"]), 1)
            self.assertEqual(res2["ambient_by_bucket"]["-100999:12"], [])

    def test_fail_closed_unauthorized_dm_and_group_and_multibot_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "tb"
            base.mkdir()
            cfg = base / "config.json"
            cfg.write_text(json.dumps({
                "security": {"fail_closed_allowlist": True, "fail_closed_groups": True, "allowed_group_ids": ["-100111"]},
            }))

            msgs = [
                # Unauthorized DM -> DROP + recorded in unknown_senders.json
                {"message_id": 1, "chat_id": 99999, "from_id": 99999, "from_username": "stranger", "text": "hack", "media_kind": "text"},
                # Unauthorized group -> DROP
                {"message_id": 2, "chat_id": -100777, "from_id": 12345, "mentions_bot": True, "text": "@muse_a_bot hi", "media_kind": "text"},
                # Authorized group unmentioned -> AMBIENT under muse_a_bot
                {"message_id": 3, "chat_id": -100111, "message_thread_id": 5, "from_id": 12345, "mentions_bot": False, "text": "note A", "media_kind": "text"},
            ]
            p = subprocess.run([
                "python3", ROUTER, "--bot-id", "muse_a_bot", "--base-dir", str(base),
                "--config", str(cfg), "--allowlist", "[12345]", "--now", "5000",
            ], input=json.dumps(msgs), text=True, capture_output=True, check=True)
            res = json.loads(p.stdout)
            self.assertEqual(len(res["wake"]), 0)
            self.assertEqual(res["drop_count"], 2)
            self.assertEqual(res["ambient_count"], 1)
            unk = json.loads((base / "queue/unknown_senders.json").read_text())
            self.assertIn("99999:99999", unk)
            self.assertIn("-100777:12345", unk)

            # Bot B has its own isolated ambient namespace (cannot see Bot A's file)
            self.assertTrue((base / "ambient/muse_a_bot/-100111-t5.jsonl").is_file())
            self.assertFalse((base / "ambient/muse_b_bot/-100111-t5.jsonl").exists())

    def test_is_group_admin_helper(self):
        mock_dc = types.ModuleType("dynamic_credentials")
        mock_dc.dynamic_credential_entry = lambda name: {"surrogate": "hsurr:TEST"}
        mock_dc.read_json_response = lambda resp: json.loads(resp.read().decode("utf-8"))
        sys.modules["dynamic_credentials"] = mock_dc
        spec = importlib.util.spec_from_file_location(
            "tb_p4", str(REPO / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
        )
        tb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tb)
        tb.call = lambda m, p=None, retries=None: {
            "ok": True,
            "result": [{"user": {"id": 12345}, "status": "creator"}, {"user": {"id": 888}, "status": "member"}],
        }
        import io
        old_argv, old_stdout = sys.argv, sys.stdout
        try:
            buf = io.StringIO()
            sys.stdout = buf
            sys.argv = ["telegram_bot.py", "is-group-admin", "--chat-id", "-100111", "--user-id", "12345"]
            tb.main()
            self.assertTrue(json.loads(buf.getvalue())["is_admin"])

            buf2 = io.StringIO()
            sys.stdout = buf2
            sys.argv = ["telegram_bot.py", "is-group-admin", "--chat-id", "-100111", "--user-id", "888"]
            tb.main()
            self.assertFalse(json.loads(buf2.getvalue())["is_admin"])
        finally:
            sys.argv, sys.stdout = old_argv, old_stdout


if __name__ == "__main__":
    unittest.main()
