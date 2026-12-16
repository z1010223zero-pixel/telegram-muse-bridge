import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent / "wechat-bridge"))
import service_config as cfg


class WeChatConfigTests(unittest.TestCase):
    def setUp(self):
        self.template = json.loads((ROOT.parent / "wechat-bridge" / "config.template.json").read_text(encoding="utf-8"))

    def load(self, data):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return cfg.load_wechat_config(path)

    def test_template_loads_without_telegram_credentials(self):
        parsed = cfg.load_wechat_config(ROOT.parent / "wechat-bridge" / "config.template.json")
        self.assertEqual(parsed.accounts[0].name, "wechat1")
        self.assertEqual(parsed.accounts[0].muse_account, "account1")
        self.assertTrue(parsed.accounts[0].use_side_chat)
        self.assertFalse(hasattr(parsed.accounts[0], "bot_token"))

    def test_rejects_non_https_or_embedded_credentials(self):
        for value in (
            "http://ilinkai.weixin.qq.com",
            "https://user:pass@ilinkai.weixin.qq.com",
            "https://ilinkai.weixin.qq.com:8443",
            "https://ilinkai.weixin.qq.com/?token=x",
        ):
            with self.subTest(value=value):
                data = copy.deepcopy(self.template)
                data["ilink_api_base"] = value
                with self.assertRaises(ValueError):
                    self.load(data)

    def test_rejects_shared_main_session(self):
        data = copy.deepcopy(self.template)
        data["accounts"][0]["use_side_chat"] = False
        with self.assertRaises(ValueError):
            self.load(data)

    def test_rejects_duplicate_muse_account(self):
        data = copy.deepcopy(self.template)
        second = copy.deepcopy(data["accounts"][0])
        second["name"] = "wechat2"
        data["accounts"].append(second)
        with self.assertRaises(ValueError):
            self.load(data)

    def test_rejects_invalid_bounds_and_wake_binding(self):
        data = copy.deepcopy(self.template)
        data["burst_window_sec"] = 31
        with self.assertRaises(ValueError):
            self.load(data)
        data = copy.deepcopy(self.template)
        data["accounts"][0]["web_wake_profile"] = "muse-wake-example"
        data["accounts"][0]["web_wake_vm_sha256"] = "bad"
        with self.assertRaises(ValueError):
            self.load(data)

    def test_requires_absolute_runtime_paths(self):
        data = copy.deepcopy(self.template)
        data["turn_db"] = "relative.sqlite3"
        with self.assertRaises(ValueError):
            self.load(data)

    def test_rejects_shell_string_commands(self):
        data = copy.deepcopy(self.template)
        data["accounts"][0]["start_cmd"] = "systemctl start muse"
        with self.assertRaises(ValueError):
            self.load(data)


if __name__ == "__main__":
    unittest.main()
