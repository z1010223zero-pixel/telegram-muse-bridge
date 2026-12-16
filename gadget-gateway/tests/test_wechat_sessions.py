import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent / "wechat-bridge"))
from sessions import MainSessionUnsupported, WeChatSessionStore


class WeChatSessionTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "state.json"
        self.store = WeChatSessionStore(self.path)

    def test_default_session_is_channel_isolated_and_stable(self):
        first = self.store.resolve("wechat1", "owner")
        second = self.store.resolve("wechat1", "owner")
        other = self.store.resolve("wechat1", "someone-else")
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertNotEqual(first, self.store.new_session("wechat1", "owner")[1])

    def test_new_select_and_rename_persist(self):
        epoch_one, session_one = self.store.new_session("wechat1", "owner")
        epoch_two, session_two = self.store.new_session("wechat1", "owner")
        self.assertEqual((epoch_one, epoch_two), (1, 2))
        self.assertNotEqual(session_one, session_two)
        self.assertEqual(self.store.select_session("wechat1", "owner", 1), session_one)
        self.assertTrue(self.store.rename_session("wechat1", "owner", 1, "work"))
        reloaded = WeChatSessionStore(self.path)
        self.assertEqual(reloaded.resolve("wechat1", "owner"), session_one)
        self.assertEqual(reloaded.list_sessions("wechat1", "owner")[0]["label"], "work")

    def test_invalid_selection_does_not_advance_state(self):
        _, session_one = self.store.new_session("wechat1", "owner")
        self.assertIsNone(self.store.select_session("wechat1", "owner", 2))
        self.assertFalse(self.store.rename_session("wechat1", "owner", 2, "bad"))
        self.assertEqual(self.store.resolve("wechat1", "owner"), session_one)

    def test_corrupt_main_mode_fails_closed(self):
        self.path.write_text(json.dumps({
            "version": 1,
            "chats": {"wechat1:owner": {"mode": "main", "epoch": 0, "created": {}, "labels": {}}},
        }), encoding="utf-8")
        store = WeChatSessionStore(self.path)
        with self.assertRaises(MainSessionUnsupported):
            store.resolve("wechat1", "owner")

    def test_state_file_is_valid_json_and_private_on_posix(self):
        self.store.new_session("wechat1", "owner")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["version"], 1)
        if sys.platform != "win32":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
