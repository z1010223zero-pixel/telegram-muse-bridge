import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent / "wechat-bridge"))
from sessions import MainSessionUnsupported, SessionLimitError, WeChatSessionStore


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

    def test_command_replay_is_idempotent_across_restart(self):
        epoch, session_id = self.store.new_session("wechat1", "owner", event_id="event-new")
        self.assertEqual(
            WeChatSessionStore(self.path).new_session(
                "wechat1", "owner", event_id="event-new"
            ),
            (epoch, session_id),
        )
        self.assertEqual(len(self.store.list_sessions("wechat1", "owner")), 1)
        self.assertTrue(self.store.rename_session(
            "wechat1", "owner", epoch, "first", event_id="event-rename"
        ))
        self.assertTrue(self.store.rename_session(
            "wechat1", "owner", epoch, "second", event_id="event-rename-2"
        ))
        reloaded = WeChatSessionStore(self.path)
        self.assertTrue(reloaded.rename_session(
            "wechat1", "owner", epoch, "replayed", event_id="event-rename"
        ))
        self.assertEqual(reloaded.list_sessions("wechat1", "owner")[0]["label"], "second")

    def test_session_limit_and_command_cache_are_bounded(self):
        for epoch in range(1, 101):
            self.assertEqual(
                self.store.new_session("wechat1", "owner", event_id=f"event-{epoch}")[0],
                epoch,
            )
        with self.assertRaises(SessionLimitError):
            self.store.new_session("wechat1", "owner", event_id="overflow")
        state = json.loads(self.path.read_text(encoding="utf-8"))
        commands = state["chats"]["wechat1:owner"]["commands"]
        self.assertEqual(len(commands), 100)
        for index in range(300):
            self.assertTrue(self.store.rename_session(
                "wechat1", "owner", 1, f"label-{index}", event_id=f"rename-{index}"
            ))
        commands = json.loads(self.path.read_text(encoding="utf-8"))["chats"][
            "wechat1:owner"
        ]["commands"]
        self.assertEqual(len(commands), 256)
        self.assertNotIn("event-1", commands)
        self.assertNotIn("event-100", commands)
        self.assertNotIn("rename-0", commands)
        self.assertIn("rename-299", commands)
        self.assertNotIn("overflow", commands)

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
