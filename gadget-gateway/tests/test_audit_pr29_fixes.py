"""Regression tests for PR #29 final polish:
- CamelCase & compound payment keyword detection without false-positive regression
- First-ever wake timeout still records last_active_at for idle reaping
- TaskStore.last_turn_activity() tracks cross-channel activity for shared idle watchdogs
- Group allowlist with use_side_chat=false emits a clear config warning
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_GW_DIR = Path(__file__).resolve().parent.parent
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from muse_delivery import TaskStore, strip_controls
from muse_native_approvals import _detect_sensitive_payment
from tg_muse_ondemand_gateway import AccountConfig, AccountRuntime, load_config


class _TimeoutSock:
    socket_path = "/tmp/fake.sock"

    async def probe_ready(self) -> tuple[bool, str | None]:
        return (False, None)


class _DummyTG:
    pass


class AuditPR29FinalPolishTests(unittest.IsolatedAsyncioTestCase):
    def test_payment_detection_catches_camelcase_and_compounds_without_false_positives(self) -> None:
        for risky in (
            "paymentCheckout",
            "applePay",
            "wechatPay",
            "confirm creditCard",
            "alipayQR",
            "prepay order",
            "stripeBilling",
        ):
            self.assertTrue(
                _detect_sensitive_payment({"reason": risky}, "tool", raw_kind="tool"),
                msg=f"Expected sensitive payment detection for {risky!r}",
            )

        # Benign text must still NOT false-positive
        self.assertFalse(
            _detect_sensitive_payment(
                {"reason": "file transfer on keyboard border"},
                "tool",
                raw_kind="tool",
            )
        )

    async def test_first_wake_timeout_still_sets_last_active_at_for_idle_reaper(self) -> None:
        acc = AccountConfig(
            name="demo",
            bot_token="123456:FAKE_TOKEN_FOR_TEST_ONLY",
            socket_path="/tmp/fake.sock",
            systemd_unit="musegadget@demo.service",
            wake_timeout_sec=1,
        )
        rt = AccountRuntime(cfg=acc, tg=_DummyTG(), sock=_TimeoutSock())
        self.assertEqual(rt.last_active_at, 0.0)
        with mock.patch.object(rt, "_run_cmd", return_value=(0, "", "")):
            with self.assertRaises(TimeoutError):
                await rt._wake_as_leader(deadline=time.monotonic() + 0.05)
        self.assertGreater(rt.last_active_at, 0.0)

    def test_last_turn_activity_tracks_latest_cross_channel_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "turns.sqlite3")
            try:
                self.assertEqual(store.last_turn_activity("demo"), 0.0)
                t1 = store.create_turn(
                    account="demo",
                    session_id=None,
                    session_key="__main__",
                    chat_id=1,
                    thread_id=None,
                    user_tg_msg_id=1,
                )
                store.update(t1, status="finished")
                ts1 = store.last_turn_activity("demo")
                self.assertGreater(ts1, 0.0)

                time.sleep(0.02)
                t2 = store.create_channel_turn(
                    channel="wechat",
                    account="demo",
                    session_id="wx-sess",
                    session_key="wechat:demo:u1",
                    external_chat_id="u1",
                    external_message_id="m1",
                )
                store.update(t2, status="finished")
                ts2 = store.last_turn_activity("demo")
                self.assertGreaterEqual(ts2, ts1)
            finally:
                store.close()

    def test_load_config_warns_when_group_allowlist_uses_shared_main_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "allowed_user_ids": [100],
                        "allowed_chat_ids": [-100999],
                        "accounts": [
                            {
                                "name": "demo",
                                "bot_token": "123456:FAKE_TOKEN_FOR_TEST_ONLY",
                                "socket_path": "/tmp/demo.sock",
                                "systemd_unit": "musegadget@demo.service",
                                "use_side_chat": False,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            if os.name == "posix":
                os.chmod(cfg_path, 0o600)
            with self.assertLogs("tg_muse_gateway", level="WARNING") as cm:
                load_config(cfg_path, check_permissions=True)
            self.assertTrue(any("use_side_chat=false" in line for line in cm.output))

    def test_strip_controls_removes_internal_hatch_widget_markup(self) -> None:
        raw = "回复正文\n\n[[hatch_widget:widget-230b19ad-59f3-4eaf-9f39-1ff9db042543]]\n"
        self.assertEqual(strip_controls(raw), "回复正文")


if __name__ == "__main__":
    unittest.main()
