"""Regression tests for PR #38: owner DM default-pool browser fallback and task details."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from muse_web_control import select_preview_candidates  # noqa: E402


class AuditPR38ScreenFallbackTests(unittest.TestCase):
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
        # Group / default strict mode: side-chat UUID MUST NOT match default pool
        m_strict, err_strict, _ = select_preview_candidates(
            default_tasks, session_id="dd406986-side-uuid", allow_default_fallback=False
        )
        self.assertEqual(m_strict, [])
        self.assertEqual(err_strict, "session_task_not_found")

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
        m_cross, err_cross, _ = select_preview_candidates(
            other_side, session_id="dd406986-side-uuid", allow_default_fallback=True
        )
        self.assertEqual(m_cross, [])
        self.assertEqual(err_cross, "session_task_not_found")


if __name__ == "__main__":
    unittest.main()
