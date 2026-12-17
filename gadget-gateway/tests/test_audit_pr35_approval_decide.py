"""Regression tests for PR #35: payment_revision=0 placeholder handling and
cmd_decide_approval preflight against GET /approvals + wire deny mapping."""

from __future__ import annotations

import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from muse_native_approvals import _detect_sensitive_payment, parse_approval_item  # noqa: E402
from muse_web_control import cmd_decide_approval  # noqa: E402


class AuditPR35ApprovalDecideTests(unittest.IsolatedAsyncioTestCase):
    def test_payment_revision_zero_is_not_sensitive_but_nonzero_is(self) -> None:
        non_pay = {
            "approval_id": "connector-attempt-a130980c",
            "status": "pending",
            "payment_revision": 0,
            "payment_details": None,
            "checkout_url": "",
            "reason": 'Allow Muse to perform "Upload a file and create a public link"',
        }
        self.assertFalse(_detect_sensitive_payment(non_pay, "unknown", raw_kind=""))

        real_pay_rev = dict(non_pay, payment_revision=1)
        self.assertTrue(_detect_sensitive_payment(real_pay_rev, "unknown", raw_kind=""))

        real_pay_dict = dict(non_pay, payment={"amount": 0})
        self.assertTrue(_detect_sensitive_payment(real_pay_dict, "unknown", raw_kind=""))

    async def test_cmd_decide_approval_preflights_list_schema_and_maps_wire_deny(self) -> None:
        aid = "connector-attempt-a130980cd45c606fd7e626b9d6c5ff9a"
        list_item = {
            "approval_id": aid,
            "status": "pending",
            "display": {
                "reason": 'Allow Muse to perform "Upload a file and create a public link" for "test.txt"?'
            },
            "decision_options": [
                {"kind": "allow_once", "label_text": "Allow"},
                {"kind": "deny", "label_text": "Deny"},
            ],
            "requested_at_ms": 1797488700000,
        }
        expected_hash = parse_approval_item(list_item).request_hash
        posted_payloads: list[dict] = []

        class FakeSession:
            async def request(self, method, path, body=None, **_kw):
                if method == "GET" and path == "/approvals":
                    return {
                        "status": 200,
                        "response": {"result": {"pending_approvals": [list_item], "recent_approvals": []}},
                    }
                if method == "POST" and path.endswith("/decide"):
                    data = json.loads(body.decode("utf-8"))
                    posted_payloads.append(data)
                    rstat = "approved" if data["decision"] == "allow_once" else "denied"
                    return {
                        "status": 200,
                        "response": {
                            "result": {
                                "approval": {"approval_id": aid, "status": rstat},
                            }
                        },
                    }
                raise AssertionError(f"unexpected request {method} {path}")

        fake_env = types.ModuleType("musegadget.noise.envelope")
        fake_env.Header = lambda k, v: (k, v)
        fake_noise = types.ModuleType("musegadget.noise")
        fake_noise.envelope = fake_env
        fake_mg = types.ModuleType("musegadget")
        fake_mg.noise = fake_noise

        sha = "a" * 64
        with (
            patch.dict(
                sys.modules,
                {
                    "musegadget": fake_mg,
                    "musegadget.noise": fake_noise,
                    "musegadget.noise.envelope": fake_env,
                },
            ),
            patch(
                "muse_web_control._fetch_web_session",
                new=AsyncMock(return_value={"ok": True, "vm_id": "vm-1", "vm_name": "vm-1", "token": "t", "vm_state": "RUNNING"}),
            ),
            patch(
                "muse_web_control._open_noise_session",
                new=AsyncMock(return_value=(FakeSession(), object(), object())),
            ),
            patch("muse_web_control._close_noise_session", new=AsyncMock()),
        ):
            # 1) allow_once succeeds with matching list-schema request_hash
            res_allow = await cmd_decide_approval(
                sha, aid, "allow_once", expected_request_hash=expected_hash
            )
            self.assertTrue(res_allow["ok"])
            self.assertEqual(res_allow["outcome"], "accepted")
            self.assertEqual(res_allow["remote_status"], "approved")
            self.assertEqual(posted_payloads[-1]["decision"], "allow_once")

            # 2) deny_once maps to advertised wire decision "deny"
            res_deny = await cmd_decide_approval(
                sha, aid, "deny_once", expected_request_hash=expected_hash
            )
            self.assertTrue(res_deny["ok"])
            self.assertEqual(res_deny["outcome"], "accepted")
            self.assertEqual(res_deny["remote_status"], "denied")
            self.assertEqual(posted_payloads[-1]["decision"], "deny")


if __name__ == "__main__":
    unittest.main()
