"""Pure-stdlib unit and cross-process tests for gadget-gateway/channel_alerts.py."""

from __future__ import annotations

import ast
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_GW_DIR = _HERE.parent if (_HERE.parent / "channel_alerts.py").is_file() else _HERE
sys.path.insert(0, str(_GW_DIR))

import channel_alerts as ca


class ChannelAlertStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="channel-alerts-")
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)
        self.turn_db = self.tmp / "turns.sqlite3"
        self.alert_db = Path(ca.default_alert_db_path(self.turn_db))

    def test_pure_stdlib_imports_only(self) -> None:
        source = (_GW_DIR / "channel_alerts.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        stdlib = set(sys.stdlib_module_names)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    self.assertIn(root, stdlib, f"Non-stdlib import: {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                self.assertIn(root, stdlib, f"Non-stdlib import: {node.module}")

    def test_default_alert_db_path(self) -> None:
        self.assertEqual(
            ca.default_alert_db_path("/var/lib/tg-muse-gateway/turns.sqlite3"),
            "/var/lib/tg-muse-gateway/turns.alerts.sqlite3",
        )
        self.assertEqual(
            ca.default_alert_db_path(Path("/tmp/custom.db")),
            "/tmp/custom.alerts.sqlite3",
        )
        self.assertEqual(ca.default_alert_db_path(":memory:"), ":memory:")

    def test_wal_mode_permissions_and_symlink_rejection(self) -> None:
        private_dir = self.tmp / "private"
        db_path = private_dir / "turns.alerts.sqlite3"
        with ca.ChannelAlertStore(db_path) as store:
            mode = store._db.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(private_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o600)

        # Group-writable shared dir creates 0660 DB file (strips world bits).
        if os.name == "posix":
            shared_dir = self.tmp / "shared"
            shared_dir.mkdir(mode=0o775)
            shared_dir.chmod(0o775)
            shared_db = shared_dir / "turns.alerts.sqlite3"
            with ca.ChannelAlertStore(shared_db):
                self.assertEqual(stat.S_IMODE(shared_dir.stat().st_mode) & 0o007, 0)
                self.assertEqual(stat.S_IMODE(shared_db.stat().st_mode), 0o660)

            # Symlink DB target must be refused.
            link_path = self.tmp / "link.alerts.sqlite3"
            link_path.symlink_to(db_path)
            with self.assertRaises(ValueError):
                ca.ChannelAlertStore(link_path)

    def test_record_dedup_list_mark_and_multi_target(self) -> None:
        with ca.ChannelAlertStore(self.alert_db) as store:
            aid1 = store.record_alert(
                source_channel="wechat",
                account="acct1",
                event="session_expired",
                detail="WeChat session expired",
                dedup_key="wechat:acct1:session_expired:1000",
                now=1000.0,
            )
            self.assertIsInstance(aid1, int)

            # Duplicate dedup_key returns None and does not insert a second row.
            dup = store.record_alert(
                source_channel="wechat",
                account="acct1",
                event="session_expired",
                detail="WeChat session expired again",
                dedup_key="wechat:acct1:session_expired:1000",
                now=1005.0,
            )
            self.assertIsNone(dup)

            # None / blank dedup_key allows multiple distinct rows.
            aid2 = store.record_alert(
                source_channel="wechat",
                account="acct1",
                event="recovered",
                detail="Polling recovered",
                dedup_key=None,
                now=1010.0,
            )
            aid3 = store.record_alert(
                source_channel="wechat",
                account="acct1",
                event="recovered",
                detail="Polling recovered again",
                dedup_key="   ",
                now=1020.0,
            )
            self.assertIsInstance(aid2, int)
            self.assertIsInstance(aid3, int)
            self.assertLess(aid1, aid2)
            self.assertLess(aid2, aid3)

            undelivered_tg = store.list_undelivered(target_channel="telegram", limit=20)
            self.assertEqual([row["id"] for row in undelivered_tg], [aid1, aid2, aid3])
            self.assertEqual(undelivered_tg[0]["source_channel"], "wechat")
            self.assertEqual(undelivered_tg[0]["account"], "acct1")
            self.assertEqual(undelivered_tg[0]["event"], "session_expired")
            self.assertEqual(undelivered_tg[0]["detail"], "WeChat session expired")
            self.assertEqual(undelivered_tg[0]["created_at"], 1000.0)

            # Limit respected.
            self.assertEqual(len(store.list_undelivered("telegram", limit=2)), 2)
            self.assertEqual(store.list_undelivered("telegram", limit=0), [])

            # Mark delivered for telegram (idempotent) does not affect other targets.
            store.mark_delivered(aid1, target_channel="telegram", now=1030.0)
            store.mark_delivered(aid1, target_channel="telegram", now=1031.0)
            store.mark_delivered(999999, target_channel="telegram", now=1032.0)

            self.assertEqual(
                [row["id"] for row in store.list_undelivered("telegram")],
                [aid2, aid3],
            )
            self.assertEqual(
                [row["id"] for row in store.list_undelivered("slack")],
                [aid1, aid2, aid3],
            )

    def test_sanitize_alert_detail_strips_urls_secrets_and_caps_length(self) -> None:
        raw = (
            "Failed posting to https://hooks.example.com/services/T1/B2/SECRETTOKEN "
            "Authorization: Bearer supersecretvalue12345 "
            "bot=123456789:AAHfakeTelegramTokenSecretValue12345 "
            "api_key=sk-proj-1234567890abcdef "
            "vm_auth_token=vm_tok_999 cookie=sid_abc123 "
            "http://internal.local:8080/?token=leak\n\r\tline2"
        )
        sanitized = ca.sanitize_alert_detail(raw)
        self.assertNotIn("hooks.example.com", sanitized)
        self.assertNotIn("SECRETTOKEN", sanitized)
        self.assertNotIn("supersecretvalue12345", sanitized)
        self.assertNotIn("AAHfakeTelegramTokenSecretValue12345", sanitized)
        self.assertNotIn("sk-proj-1234567890abcdef", sanitized)
        self.assertNotIn("vm_tok_999", sanitized)
        self.assertNotIn("sid_abc123", sanitized)
        self.assertNotIn("internal.local", sanitized)
        self.assertNotIn("leak", sanitized)
        self.assertNotIn("\n", sanitized)
        self.assertNotIn("\r", sanitized)
        self.assertIn("[redacted-url]", sanitized)

        long_detail = "x" * 1200
        capped = ca.sanitize_alert_detail(long_detail)
        self.assertEqual(len(capped), 500)
        self.assertTrue(capped.endswith("..."))

        # Verify record_alert stores sanitized detail.
        with ca.ChannelAlertStore(":memory:") as store:
            store.record_alert(
                source_channel="wechat",
                account="acct1",
                event="poll_failed",
                detail=raw,
            )
            rows = store.list_undelivered("telegram")
            self.assertEqual(len(rows), 1)
            self.assertLessEqual(len(rows[0]["detail"]), 500)
            self.assertNotIn("SECRETTOKEN", rows[0]["detail"])
            self.assertNotIn("supersecretvalue12345", rows[0]["detail"])

    def test_prune_old_removes_expired_alerts_and_deliveries(self) -> None:
        with ca.ChannelAlertStore(self.alert_db) as store:
            old_ts = 1_700_000_000.0
            new_ts = old_ts + 40 * 86400.0
            old_id = store.record_alert(
                source_channel="wechat",
                account="acct1",
                event="session_expired",
                detail="old alert",
                now=old_ts,
            )
            new_id = store.record_alert(
                source_channel="wechat",
                account="acct1",
                event="recovered",
                detail="fresh alert",
                now=new_ts,
            )
            assert old_id is not None and new_id is not None
            store.mark_delivered(old_id, "telegram", now=old_ts + 10)

            deleted = store.prune_old(max_age_days=30, now=new_ts)
            self.assertEqual(deleted, 1)

            remaining = store.list_undelivered("telegram")
            self.assertEqual([r["id"] for r in remaining], [new_id])
            delivery_count = store._db.execute(
                "SELECT COUNT(*) FROM channel_alert_deliveries WHERE alert_id = ?",
                (old_id,),
            ).fetchone()[0]
            self.assertEqual(delivery_count, 0)

    def test_invalid_identifiers_raise_value_error(self) -> None:
        with ca.ChannelAlertStore(":memory:") as store:
            with self.assertRaises(ValueError):
                store.record_alert(source_channel="", account="a", event="e", detail="d")
            with self.assertRaises(ValueError):
                store.record_alert(source_channel="wechat", account="  ", event="e", detail="d")
            with self.assertRaises(ValueError):
                store.record_alert(source_channel="wechat", account="a", event="", detail="d")
            with self.assertRaises(ValueError):
                store.list_undelivered(target_channel="   ")

    def test_cross_process_wal_visibility_and_turns_db_untouched(self) -> None:
        # Ensure turns.sqlite3 is never created or altered by ChannelAlertStore.
        self.assertFalse(self.turn_db.exists())
        script = textwrap.dedent(
            f"""
            import sys
            sys.path.insert(0, {str(_GW_DIR)!r})
            from channel_alerts import ChannelAlertStore, default_alert_db_path
            with ChannelAlertStore(default_alert_db_path({str(self.turn_db)!r})) as s:
                aid = s.record_alert(
                    source_channel="wechat",
                    account="acct-proc",
                    event="session_expired",
                    detail="child process alert",
                    dedup_key="child-key-1",
                )
                assert isinstance(aid, int)
            """
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(self.turn_db.exists())

        with ca.ChannelAlertStore(self.alert_db) as store:
            rows = store.list_undelivered("telegram")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["account"], "acct-proc")
            self.assertEqual(rows[0]["event"], "session_expired")
            store.mark_delivered(rows[0]["id"], "telegram")
            self.assertEqual(store.list_undelivered("telegram"), [])

            # Double-check standalone DB has only alert tables.
            raw_conn = sqlite3.connect(self.alert_db)
            try:
                tables = {
                    row[0]
                    for row in raw_conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
            finally:
                raw_conn.close()
            self.assertIn("channel_alerts", tables)
            self.assertIn("channel_alert_deliveries", tables)
            self.assertNotIn("turns", tables)


if __name__ == "__main__":
    unittest.main()
