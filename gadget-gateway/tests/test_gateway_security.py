"""Security hardening tests for gadget-gateway (PR #5 / PR #6 / Agent C)."""

from __future__ import annotations

import asyncio
import copy
import http.server
import json
import logging
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tg_muse_ondemand_gateway as gw


CANARY_TOKEN = "123456789:AAECANARY_SECRET_TOKEN_DO_NOT_LEAK_987654321"


def _base_config() -> dict:
    tpl = json.loads((ROOT / "config.template.json").read_text(encoding="utf-8"))
    return tpl


def _write_cfg(td: str, data: dict, mode: int = 0o600) -> Path:
    path = Path(td) / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, mode)
    return path


class GatewayConfigSecurityTests(unittest.TestCase):
    def test_rejects_group_or_world_readable_config_on_posix(self):
        if os.name != "posix":
            self.skipTest("POSIX permissions test")
        with tempfile.TemporaryDirectory() as td:
            for bad_mode in (0o644, 0o640, 0o604, 0o666):
                with self.subTest(mode=oct(bad_mode)):
                    path = _write_cfg(td, _base_config(), mode=bad_mode)
                    with self.assertRaisesRegex(ValueError, "Insecure config file permissions"):
                        gw.load_config(path)
            good_path = _write_cfg(td, _base_config(), mode=0o600)
            cfg = gw.load_config(good_path)
            self.assertEqual(len(cfg.accounts), 2)

    def test_rejects_path_unsafe_and_duplicate_account_names(self):
        with tempfile.TemporaryDirectory() as td:
            for bad in ("", "  ", ".hidden", "..", "a..b", "a/b", "a\\b", "a\x00b", "a\nb", "a:b"):
                with self.subTest(bad=bad):
                    data = _base_config()
                    data["accounts"][0]["name"] = bad
                    path = _write_cfg(td, data)
                    with self.assertRaises(ValueError):
                        gw.load_config(path)

            dup = _base_config()
            dup["accounts"][1]["name"] = dup["accounts"][0]["name"]
            with self.assertRaisesRegex(ValueError, "Duplicate account name"):
                gw.load_config(_write_cfg(td, dup))

    def test_rejects_duplicate_bot_token(self):
        with tempfile.TemporaryDirectory() as td:
            data = _base_config()
            data["accounts"][1]["bot_token"] = data["accounts"][0]["bot_token"]
            with self.assertRaisesRegex(ValueError, "Duplicate bot_token"):
                gw.load_config(_write_cfg(td, data))

    def test_rejects_conflicting_socket_and_unit_unless_explicitly_shared(self):
        with tempfile.TemporaryDirectory() as td:
            data = _base_config()
            data["accounts"][1]["socket_path"] = data["accounts"][0]["socket_path"]
            with self.assertRaisesRegex(ValueError, "Conflicting socket_path"):
                gw.load_config(_write_cfg(td, data))

            data2 = _base_config()
            data2["accounts"][1]["systemd_unit"] = data2["accounts"][0]["systemd_unit"]
            with self.assertRaisesRegex(ValueError, "Conflicting systemd_unit"):
                gw.load_config(_write_cfg(td, data2))

            # Explicitly opting in on both accounts is permitted
            data3 = _base_config()
            data3["accounts"][1]["socket_path"] = data3["accounts"][0]["socket_path"]
            data3["accounts"][1]["systemd_unit"] = data3["accounts"][0]["systemd_unit"]
            for acc in data3["accounts"]:
                acc["allow_shared_socket"] = True
                acc["allow_shared_unit"] = True
            cfg = gw.load_config(_write_cfg(td, data3))
            self.assertEqual(len(cfg.accounts), 2)

    def test_validates_telegram_api_base(self):
        with tempfile.TemporaryDirectory() as td:
            for bad_url in (
                "http://api.telegram.org",
                "http://127.0.0.1:8080",
                "http://localhost:8080",
                "https://evil.example.com",
                "https://user:pass@api.telegram.org",
                "https://api.telegram.org:8443",
                "https://api.telegram.org/?q=1",
                "https://api.telegram.org/#frag",
            ):
                with self.subTest(bad_url=bad_url):
                    data = _base_config()
                    data["telegram_api_base"] = bad_url
                    with self.assertRaises(ValueError):
                        gw.load_config(_write_cfg(td, data))

            # Trusted custom HTTPS allowlist works
            custom = _base_config()
            custom["telegram_api_base"] = "https://tg-proxy.internal.example"
            custom["telegram_api_allowed_hosts"] = ["tg-proxy.internal.example"]
            cfg = gw.load_config(_write_cfg(td, custom))
            self.assertEqual(cfg.telegram_api_base, "https://tg-proxy.internal.example")

            # Localhost HTTP works only when explicitly enabled
            local = _base_config()
            local["telegram_api_base"] = "http://127.0.0.1:9999"
            local["allow_insecure_localhost"] = True
            cfg2 = gw.load_config(_write_cfg(td, local))
            self.assertEqual(cfg2.telegram_api_base, "http://127.0.0.1:9999")


class GatewayInboxSecurityTests(unittest.IsolatedAsyncioTestCase):
    def _make_gateway(
        self,
        inbox_dir: str,
        *,
        account_quota: int = 200 * 1024 * 1024,
        global_quota: int = 1024 * 1024 * 1024,
    ) -> gw.Gateway:
        cfg = gw.GatewayConfig(
            allowed_user_ids={1},
            allowed_chat_ids=set(),
            accounts=[],
            inbox_dir=inbox_dir,
            inbox_account_quota_bytes=account_quota,
            inbox_global_quota_bytes=global_quota,
            turn_db=":memory:",
            state_file=str(Path(inbox_dir) / "state.json"),
        )
        gateway = gw.Gateway(cfg)
        self.addCleanup(gateway.store.close)
        return gateway

    @staticmethod
    def _fake_rt(name: str, payload: bytes):
        class FakeTG:
            async def download_file_by_id(self, file_id, max_bytes):
                return "tmp.bin", payload

        class FakeCFG:
            bot_token = CANARY_TOKEN

        FakeCFG.name = name

        class FakeRT:
            cfg = FakeCFG()
            tg = FakeTG()

        return FakeRT()

    async def test_inbox_permissions_0700_and_0600_and_quotas(self):
        with tempfile.TemporaryDirectory() as td:
            inbox_root = Path(td) / "inbox"
            gateway = self._make_gateway(str(inbox_root), account_quota=15, global_quota=25)
            rt1 = self._fake_rt("acct1", b"0123456789")
            rt2 = self._fake_rt("acct2", b"0123456789")
            rt3 = self._fake_rt("acct3", b"0123456789")

            path1, err1, _ = await gateway._save_attachment(
                rt1, {"kind": "document", "file_id": "f1", "file_name": "a.bin", "mime_type": "", "size": 10}
            )
            self.assertEqual(err1, "")
            self.assertIsNotNone(path1)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(inbox_root.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(path1.parent.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(path1.stat().st_mode), 0o600)

            # Second 10-byte file in acct1 exceeds account quota (20 > 15)
            path2, err2, _ = await gateway._save_attachment(
                rt1, {"kind": "document", "file_id": "f2", "file_name": "b.bin", "mime_type": "", "size": 10}
            )
            self.assertIsNone(path2)
            self.assertIn("账号附件磁盘配额", err2)

            # First 10-byte file in acct2 succeeds (global 20 <= 25)
            path3, err3, _ = await gateway._save_attachment(
                rt2, {"kind": "document", "file_id": "f3", "file_name": "c.bin", "mime_type": "", "size": 10}
            )
            self.assertEqual(err3, "")
            self.assertIsNotNone(path3)

            # First 10-byte file in acct3 exceeds global quota (30 > 25)
            path4, err4, _ = await gateway._save_attachment(
                rt3, {"kind": "document", "file_id": "f4", "file_name": "d.bin", "mime_type": "", "size": 10}
            )
            self.assertIsNone(path4)
            self.assertIn("全局附件磁盘配额", err4)

    async def test_inbox_rejects_symlink_and_prune_skips_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()
            victim = outside / "victim.txt"
            victim.write_text("keep-me", encoding="utf-8")
            os.utime(victim, (1, 1))

            inbox_root = root / "inbox"
            inbox_root.mkdir(mode=0o700)
            acct_link = inbox_root / "acct1"
            acct_link.symlink_to(outside)

            gateway = self._make_gateway(str(inbox_root))
            # _prune_inbox must not follow symlinked directory and delete victim
            gateway._prune_inbox()
            self.assertTrue(victim.exists())

            # _save_attachment must reject symlinked account folder
            rt1 = self._fake_rt("acct1", b"data")
            path, err, _ = await gateway._save_attachment(
                rt1, {"kind": "document", "file_id": "f", "file_name": "a.bin", "mime_type": "", "size": 4}
            )
            self.assertIsNone(path)
            self.assertIn("写入本机失败", err)


class TelegramRedirectAndRedactionTests(unittest.TestCase):
    def test_no_redirects_and_canary_token_never_leaks(self):
        hits: list[str] = []

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(self.path)
                if "redirect" in self.path:
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/stolen")
                    self.end_headers()
                    return
                self.send_response(401)
                self.end_headers()
                self.wfile.write(f"Unauthorized for {self.path}".encode("utf-8"))

            def do_GET(self):
                hits.append(self.path)
                if "/file/" in self.path:
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/stolen-file")
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        base = f"http://127.0.0.1:{server.server_port}"
        client = gw.TelegramClient(CANARY_TOKEN, base, allow_insecure_localhost=True)

        # 1. repr hides token
        self.assertNotIn(CANARY_TOKEN, repr(client))
        acc = gw.AccountConfig(
            name="a1",
            bot_token=CANARY_TOKEN,
            socket_path="/run/a1.sock",
            systemd_unit="musegadget@a1.service",
        )
        self.assertNotIn(CANARY_TOKEN, repr(acc))

        # 2. POST redirect is rejected, never followed, and exception hides canary token
        with self.assertRaises(RuntimeError) as raised:
            client._post_sync("redirectMethod", {}, timeout=5.0)
        self.assertNotIn(CANARY_TOKEN, str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertFalse(any("stolen" in h for h in hits))

        # 3. POST HTTP error redacts canary token even if server echoed URL
        with self.assertRaises(RuntimeError) as raised:
            client._post_sync("getMe", {}, timeout=5.0)
        self.assertNotIn(CANARY_TOKEN, str(raised.exception))
        self.assertIn("[REDACTED]", str(raised.exception))

        # 4. File download redirect is rejected, never followed, and redacts canary token
        with self.assertRaises(RuntimeError) as raised:
            client._download_sync("docs/test.bin", timeout=5.0)
        self.assertNotIn(CANARY_TOKEN, str(raised.exception))
        self.assertFalse(any("stolen-file" in h for h in hits))

    def test_log_filter_redacts_canary_token_in_message_and_exception(self):
        filt = gw.TokenRedactingFilter((CANARY_TOKEN,))
        try:
            raise RuntimeError(f"boom https://api.telegram.org/bot{CANARY_TOKEN}/getMe")
        except RuntimeError:
            exc_info = sys.exc_info()

        record = logging.LogRecord(
            name="tg_muse_gateway",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="request failed for %s",
            args=(f"https://api.telegram.org/bot{CANARY_TOKEN}/sendMessage",),
            exc_info=exc_info,
        )
        self.assertTrue(filt.filter(record))
        self.assertNotIn(CANARY_TOKEN, record.getMessage())
        self.assertNotIn(CANARY_TOKEN, record.exc_text or "")
        self.assertIn("[REDACTED]", record.getMessage())


if __name__ == "__main__":
    unittest.main()
