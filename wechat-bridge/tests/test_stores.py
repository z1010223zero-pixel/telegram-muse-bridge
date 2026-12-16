from __future__ import annotations

import _bootstrap  # noqa: F401

import os
import stat
import tempfile
import unittest
from pathlib import Path

from wechat_bridge.context_store import ContextTokenStore
from wechat_bridge.sync_store import SyncStore


class ContextTokenStoreTests(unittest.TestCase):
    def test_persistence_delete_and_mark_invalid_without_ttl(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ContextTokenStore(temp)
            record = store.set("account-1", "user-1", "context-secret")
            self.assertFalse(record.invalid)
            self.assertEqual(record.refreshed_at, store.get("account-1", "user-1").refreshed_at)
            self.assertIsNone(store.get("account-2", "user-1"))

            reopened = ContextTokenStore(temp)
            self.assertEqual(reopened.get("account-1", "user-1").token, "context-secret")
            invalid = reopened.mark_invalid("account-1", "user-1")
            self.assertTrue(invalid.invalid)
            self.assertEqual(invalid.refreshed_at, record.refreshed_at)
            self.assertTrue(ContextTokenStore(temp).get("account-1", "user-1").invalid)
            self.assertNotIn("context-secret", repr(invalid))

            reopened.delete("account-1", "user-1")
            self.assertIsNone(reopened.get("account-1", "user-1"))

    def test_corrupt_record_does_not_hide_healthy_record(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ContextTokenStore(temp)
            store.set("account", "healthy", "ok")
            path = store._path("account")
            import json

            value = json.loads(path.read_text(encoding="utf-8"))
            value["broken"] = {"token": "x"}
            path.write_text(json.dumps(value), encoding="utf-8")
            self.assertEqual(store.get("account", "healthy").token, "ok")
            self.assertIsNone(store.get("account", "broken"))

    def test_account_path_cannot_traverse(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ContextTokenStore(temp)
            store.set("../escape", "user", "token")
            self.assertEqual(len(list(Path(temp).rglob("*.json"))), 1)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(store.root.stat().st_mode), 0o700)


class SyncStoreTests(unittest.TestCase):
    def test_cursor_round_trip_and_clear(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SyncStore(temp)
            self.assertEqual(store.load(), "")
            store.save("opaque-cursor")
            self.assertEqual(SyncStore(temp).load(), "opaque-cursor")
            store.clear()
            self.assertEqual(store.load(), "")
            with self.assertRaises(ValueError):
                store.save(123)
