"""Regression tests for PR #38/#40: owner DM default-pool fallback & session-scoped task isolation."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from muse_web_control import cmd_capture_browser, select_preview_candidates  # noqa: E402


class AuditPR38ScreenFallbackTests(unittest.IsolatedAsyncioTestCase):
    def test_allow_default_fallback_matches_default_pool_but_never_crosses_side_sessions(self) -> None:
        default_tasks = [
            {
                "task_id": "browser-task:elpisz",
                "task_session_id": "default",
                "domain": "elpisz.com",
                "task_status": "Waiting",
                "path": "/fs/raw/workspace/.hatch-browser/a.jpg",
            }
        ]
        # Group / default strict mode: side-chat UUID MUST NOT match default pool or leak task IDs
        m_strict, err_strict, avail_strict = select_preview_candidates(
            default_tasks, session_id="dd406986-side-uuid", allow_default_fallback=False
        )
        self.assertEqual(m_strict, [])
        self.assertEqual(err_strict, "session_task_not_found")
        self.assertEqual(avail_strict, [])

        # Owner 1-on-1 DM opt-in: side-chat UUID matches Muse's VM-wide default pool
        m_dm, err_dm, _ = select_preview_candidates(
            default_tasks, session_id="dd406986-side-uuid", allow_default_fallback=True
        )
        self.assertIsNone(err_dm)
        self.assertEqual(len(m_dm), 1)
        self.assertEqual(m_dm[0]["task_id"], "browser-task:elpisz")

        # Explicit task_id on default pool also works with allow_default_fallback=True
        m_exp, err_exp, _ = select_preview_candidates(
            default_tasks,
            task_id="browser-task:elpisz",
            session_id="dd406986-side-uuid",
            allow_default_fallback=True,
        )
        self.assertIsNone(err_exp)
        self.assertEqual(len(m_exp), 1)

        # CRITICAL: even with allow_default_fallback=True, NEVER cross between two distinct side-chat UUIDs
        other_side = [
            {
                "task_id": "browser-task:other-side",
                "task_session_id": "other-side-uuid-999",
                "domain": "secret.example",
                "task_status": "Running",
                "path": "/fs/raw/workspace/.hatch-browser/b.jpg",
            }
        ]
        m_cross, err_cross, avail_cross = select_preview_candidates(
            other_side, session_id="dd406986-side-uuid", allow_default_fallback=True
        )
        self.assertEqual(m_cross, [])
        self.assertEqual(err_cross, "session_task_not_found")
        self.assertEqual(avail_cross, [])

    def test_select_preview_candidates_scopes_available_tasks_on_errors(self) -> None:
        private_and_other = [
            {
                "task_id": "private-default-task",
                "task_session_id": "default",
                "domain": "bank.private.example",
                "task_status": "Running",
                "path": "/fs/raw/workspace/.hatch-browser/p1.jpg",
            },
            {
                "task_id": "other-side-task",
                "task_session_id": "other-side",
                "domain": "secret-other.example",
                "task_status": "Waiting",
                "path": "/fs/raw/workspace/.hatch-browser/p2.jpg",
            },
        ]

        # 1. Group caller + bad task_id when only default & other-side exist -> task_not_found, avail == []
        m1, err1, avail1 = select_preview_candidates(
            private_and_other,
            task_id="bad-id",
            session_id="group-side-1",
            allow_default_fallback=False,
        )
        self.assertEqual(m1, [])
        self.assertEqual(err1, "task_not_found")
        self.assertEqual(avail1, [])

        # 2. Group caller + explicit private default task -> session_task_not_found, avail == []
        m2, err2, avail2 = select_preview_candidates(
            private_and_other,
            task_id="private-default-task",
            session_id="group-side-1",
            allow_default_fallback=False,
        )
        self.assertEqual(m2, [])
        self.assertEqual(err2, "session_task_not_found")
        self.assertEqual(avail2, [])

        # 3. Group caller + bad task_id when BOTH group-side-1 and default exist -> ONLY group-task-1
        mixed = private_and_other + [
            {
                "task_id": "group-task-1",
                "task_session_id": "group-side-1",
                "domain": "docs.public.example",
                "task_status": "Running",
                "path": "/fs/raw/workspace/.hatch-browser/g1.jpg",
            }
        ]
        m3, err3, avail3 = select_preview_candidates(
            mixed,
            task_id="bad-id",
            session_id="group-side-1",
            allow_default_fallback=False,
        )
        self.assertEqual(m3, [])
        self.assertEqual(err3, "task_not_found")
        self.assertEqual(avail3, ["group-task-1"])

        # 4. Group caller + explicit private default task when group task also exists -> ONLY group-task-1
        m3b, err3b, avail3b = select_preview_candidates(
            mixed,
            task_id="private-default-task",
            session_id="group-side-1",
            allow_default_fallback=False,
        )
        self.assertEqual(m3b, [])
        self.assertEqual(err3b, "session_task_not_found")
        self.assertEqual(avail3b, ["group-task-1"])

        # 5. Owner DM (allow_default_fallback=True) + bad task_id -> includes default ONLY, never other-side
        m4, err4, avail4 = select_preview_candidates(
            private_and_other,
            task_id="bad-id",
            session_id="dm-side-1",
            allow_default_fallback=True,
        )
        self.assertEqual(m4, [])
        self.assertEqual(err4, "task_not_found")
        self.assertEqual(avail4, ["private-default-task"])

    async def test_cmd_capture_browser_never_leaks_out_of_scope_domains_in_group_errors(self) -> None:
        class FakeSession:
            def __init__(self, tasks: list[dict]) -> None:
                self._tasks = tasks

            async def request(self, method: str, path: str, **kwargs):
                if path == "/api/computer/context":
                    return {
                        "status": 200,
                        "response": {"result": {"tasks": self._tasks}},
                    }
                raise AssertionError(f"unexpected path: {path}")

        tasks_payload = [
            {
                "browser_task_id": "private-default-task",
                "session_id": "default",
                "display_status": "Running",
                "current_site": {"domain": "bank.private.example", "page_title": "Private"},
                "latest_screenshot": {
                    "url": "sandbox://workspace/.hatch-browser/priv.jpg",
                    "sha256": "a" * 64,
                },
            },
            {
                "browser_task_id": "other-side-task",
                "session_id": "other-side",
                "display_status": "Waiting",
                "current_site": {"domain": "secret.other.example", "page_title": "Secret"},
                "latest_screenshot": {
                    "url": "sandbox://workspace/.hatch-browser/other.jpg",
                    "sha256": "b" * 64,
                },
            },
        ]

        async def _run_capture(tasks: list[dict], *, task_id: str | None, session_id: str, allow_default: bool):
            fake_sess = FakeSession(tasks)
            with (
                patch(
                    "muse_web_control._fetch_web_session",
                    new=AsyncMock(
                        return_value={
                            "ok": True,
                            "vm_id": "vm-1",
                            "vm_name": "vm-1",
                            "vm_state": "RUNNING",
                            "token": "tok",
                        }
                    ),
                ),
                patch(
                    "muse_web_control._open_noise_session",
                    new=AsyncMock(return_value=(fake_sess, asyncio.Event(), None)),
                ),
                patch("muse_web_control._close_noise_session", new=AsyncMock()),
            ):
                return await cmd_capture_browser(
                    "0" * 64,
                    task_id=task_id,
                    session_id=session_id,
                    allow_default_fallback=allow_default,
                )

        # Group /screen bad-id when only private/other tasks exist: zero leaked task IDs or domains
        res_bad = await _run_capture(
            tasks_payload,
            task_id="bad-id",
            session_id="group-side-1",
            allow_default=False,
        )
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["code"], "task_not_found")
        self.assertEqual(res_bad["available_tasks"], [])
        self.assertEqual(res_bad["available_task_details"], [])
        self.assertNotIn("bank.private.example", str(res_bad))
        self.assertNotIn("secret.other.example", str(res_bad))

        # Group /screen private-default-task: session_task_not_found with zero leaked details
        res_priv = await _run_capture(
            tasks_payload,
            task_id="private-default-task",
            session_id="group-side-1",
            allow_default=False,
        )
        self.assertFalse(res_priv["ok"])
        self.assertEqual(res_priv["code"], "session_task_not_found")
        self.assertEqual(res_priv["available_tasks"], [])
        self.assertEqual(res_priv["available_task_details"], [])

        # When group ALSO has its own task, group /screen bad-id shows ONLY the group task detail
        tasks_with_group = tasks_payload + [
            {
                "browser_task_id": "group-task-1",
                "session_id": "group-side-1",
                "display_status": "Running",
                "current_site": {"domain": "docs.group.example", "page_title": "Docs"},
                "latest_screenshot": {
                    "url": "sandbox://workspace/.hatch-browser/grp.jpg",
                    "sha256": "c" * 64,
                },
            }
        ]
        res_mixed = await _run_capture(
            tasks_with_group,
            task_id="bad-id",
            session_id="group-side-1",
            allow_default=False,
        )
        self.assertFalse(res_mixed["ok"])
        self.assertEqual(res_mixed["code"], "task_not_found")
        self.assertEqual(res_mixed["available_tasks"], ["group-task-1"])
        self.assertEqual(
            res_mixed["available_task_details"],
            [
                {
                    "task_id": "group-task-1",
                    "domain": "docs.group.example",
                    "task_status": "Running",
                }
            ],
        )
        self.assertNotIn("bank.private.example", str(res_mixed))
        self.assertNotIn("secret.other.example", str(res_mixed))

        # Owner DM (allow_default_fallback=True) /screen bad-id: sees default pool ONLY, never other-side
        res_dm = await _run_capture(
            tasks_payload,
            task_id="bad-id",
            session_id="dm-side-1",
            allow_default=True,
        )
        self.assertFalse(res_dm["ok"])
        self.assertEqual(res_dm["code"], "task_not_found")
        self.assertEqual(res_dm["available_tasks"], ["private-default-task"])
        self.assertEqual(
            [d["domain"] for d in res_dm["available_task_details"]],
            ["bank.private.example"],
        )
        self.assertNotIn("secret.other.example", str(res_dm))


if __name__ == "__main__":
    unittest.main()
