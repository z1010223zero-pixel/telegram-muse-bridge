"""Offline unit tests for gadget-gateway/muse_scheduler.py.

Runs cleanly under both pure-stdlib ``/usr/bin/python3 -m unittest`` and pytest.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

import muse_scheduler as sched  # noqa: E402
from muse_scheduler import (  # noqa: E402
    CronExpr,
    CronScheduler,
    ScheduledJobConfig,
    SchedulerStore,
    default_scheduler_db_path,
    parse_scheduled_jobs,
    sanitize_scheduler_detail,
)


class TestPureStdlibOnly(unittest.TestCase):
    def test_muse_scheduler_uses_pure_stdlib_imports_only(self) -> None:
        source = (GATEWAY_DIR / "muse_scheduler.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        stdlib = set(sys.stdlib_module_names)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    self.fail(f"Unexpected relative import in muse_scheduler.py: {node.module}")
                if node.module:
                    imported.add(node.module.split(".")[0])
        non_stdlib = imported - stdlib
        self.assertEqual(non_stdlib, set(), f"Non-stdlib imports found: {non_stdlib}")


class TestCronExpr(unittest.TestCase):
    def test_wildcard_and_steps(self) -> None:
        expr = CronExpr.parse("*/15 */6 * * *")
        self.assertEqual(expr.minutes, frozenset({0, 15, 30, 45}))
        self.assertEqual(expr.hours, frozenset({0, 6, 12, 18}))
        self.assertEqual(expr.days_of_month, frozenset(range(1, 32)))
        self.assertEqual(expr.months, frozenset(range(1, 13)))
        self.assertEqual(expr.days_of_week, frozenset(range(0, 7)))
        self.assertTrue(expr.matches(datetime(2026, 12, 18, 6, 30, tzinfo=timezone.utc)))
        self.assertFalse(expr.matches(datetime(2026, 12, 18, 6, 31, tzinfo=timezone.utc)))
        self.assertFalse(expr.matches(datetime(2026, 12, 18, 7, 30, tzinfo=timezone.utc)))

    def test_single_range_stepped_range_and_comma_lists(self) -> None:
        expr = CronExpr.parse("0,15-30/5,59 9-17/2 1,15 1-6/2,12 1-5")
        self.assertEqual(expr.minutes, frozenset({0, 15, 20, 25, 30, 59}))
        self.assertEqual(expr.hours, frozenset({9, 11, 13, 15, 17}))
        self.assertEqual(expr.days_of_month, frozenset({1, 15}))
        self.assertEqual(expr.months, frozenset({1, 3, 5, 12}))
        self.assertEqual(expr.days_of_week, frozenset({1, 2, 3, 4, 5}))

    def test_sunday_zero_and_seven_equivalence(self) -> None:
        sun0 = CronExpr.parse("30 8 * * 0")
        sun7 = CronExpr.parse("30 8 * * 7")
        self.assertEqual(sun0.days_of_week, frozenset({0}))
        self.assertEqual(sun7.days_of_week, frozenset({0}))

        # 2026-12-20 is a Sunday; 2026-12-21 is a Monday
        sunday = datetime(2026, 12, 20, 8, 30, tzinfo=timezone.utc)
        monday = datetime(2026, 12, 21, 8, 30, tzinfo=timezone.utc)
        self.assertTrue(sun0.matches(sunday))
        self.assertTrue(sun7.matches(sunday))
        self.assertFalse(sun0.matches(monday))
        self.assertFalse(sun7.matches(monday))

        # Ranges crossing into 7 (Fri-Sun) and stepped ranges
        weekend = CronExpr.parse("0 10 * * 5-7")
        self.assertEqual(weekend.days_of_week, frozenset({5, 6, 0}))
        self.assertTrue(weekend.matches(datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)))  # Fri
        self.assertTrue(weekend.matches(datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)))  # Sat
        self.assertTrue(weekend.matches(datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)))  # Sun
        self.assertFalse(weekend.matches(datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)))  # Mon

        stepped = CronExpr.parse("0 0 * * 1-7/2")
        self.assertEqual(stepped.days_of_week, frozenset({1, 3, 5, 0}))

        every_other_dow = CronExpr.parse("0 0 * * */2")
        self.assertEqual(every_other_dow.days_of_week, frozenset({0, 2, 4, 6}))

    def test_vixie_dom_dow_or_semantics(self) -> None:
        # Both DOM (15) and DOW (1 = Monday) restricted -> match EITHER 15th OR Monday
        expr = CronExpr.parse("0 9 15 * 1")
        # 2026-12-15 is Tuesday (DOM matches, DOW doesn't) -> True
        self.assertTrue(expr.matches(datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)))
        # 2026-12-21 is Monday (DOM doesn't, DOW matches) -> True
        self.assertTrue(expr.matches(datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)))
        # 2026-12-16 is Wednesday (neither) -> False
        self.assertFalse(expr.matches(datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)))

        # Only DOM restricted -> must match DOM
        dom_only = CronExpr.parse("0 9 15 * *")
        self.assertTrue(dom_only.matches(datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)))
        self.assertFalse(dom_only.matches(datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)))

        # Only DOW restricted -> must match DOW
        dow_only = CronExpr.parse("0 9 * * 1")
        self.assertFalse(dow_only.matches(datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)))
        self.assertTrue(dow_only.matches(datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)))

    def test_slot_key_format_and_type_checks(self) -> None:
        expr = CronExpr.parse("* * * * *")
        dt_utc = datetime(2026, 12, 18, 1, 5, 42, tzinfo=timezone.utc)
        dt_sh = dt_utc.astimezone(ZoneInfo("Asia/Shanghai"))
        self.assertEqual(CronExpr.slot_key(dt_utc), "2026-12-18T01:05")
        self.assertEqual(expr.slot_key(dt_sh), "2026-12-18T09:05")

        with self.assertRaises(TypeError):
            expr.matches("2026-12-18T01:05")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            CronExpr.slot_key("2026-12-18T01:05")  # type: ignore[arg-type]

    def test_invalid_cron_expressions_raise_value_error(self) -> None:
        invalid_cases = [
            "",
            "   ",
            "* * * *",
            "* * * * * *",
            "60 * * * *",
            "* 24 * * *",
            "* * 0 * *",
            "* * 32 * *",
            "* * * 0 *",
            "* * * 13 *",
            "* * * * 8",
            "*/0 * * * *",
            "1-10/0 * * * *",
            "10-5 * * * *",
            "7-5 * * * *",
            "-1 * * * *",
            "5/2 * * * *",
            "*/2/3 * * * *",
            "1,,2 * * * *",
            ",1 * * * *",
            "1, * * * *",
            "1-2-3 * * * *",
            "abc * * * *",
            "² * * * *",
            "@daily",
        ]
        for bad in invalid_cases:
            with self.subTest(expr=bad):
                with self.assertRaises(ValueError):
                    CronExpr.parse(bad)
        with self.assertRaises(ValueError):
            CronExpr.parse(123)  # type: ignore[arg-type]


class TestScheduledJobsValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.accounts = {"main", "work"}
        self.users_by_acc = {"main": {1001, 1002}, "work": {2001}}
        self.chats_by_acc = {"main": {-100555}, "work": {-100999}}

    def _valid_item(self, **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "job_id": "daily-brief",
            "account": "main",
            "cron": "0 9 * * 1-5",
            "prompt": "Summarize today's inbox.",
            "chat_id": 1001,
        }
        base.update(overrides)
        return base

    def test_disabled_by_default_for_none_and_empty_list(self) -> None:
        self.assertEqual(
            parse_scheduled_jobs(
                None,
                allowed_accounts=self.accounts,
                allowed_user_ids_by_account=self.users_by_acc,
                allowed_chat_ids_by_account=self.chats_by_acc,
            ),
            (),
        )
        self.assertEqual(
            parse_scheduled_jobs(
                [],
                allowed_accounts=self.accounts,
                allowed_user_ids_by_account=self.users_by_acc,
                allowed_chat_ids_by_account=self.chats_by_acc,
            ),
            (),
        )
        with self.assertRaises(ValueError):
            parse_scheduled_jobs(
                {"not": "a list"},
                allowed_accounts=self.accounts,
                allowed_user_ids_by_account=self.users_by_acc,
                allowed_chat_ids_by_account=self.chats_by_acc,
            )

    def test_valid_private_and_group_jobs(self) -> None:
        jobs = parse_scheduled_jobs(
            [
                self._valid_item(),
                self._valid_item(
                    job_id="team.standup_1",
                    account="work",
                    cron="30 9 * * 1-5",
                    timezone="Asia/Shanghai",
                    prompt="A" * 4000,
                    chat_id=-100999,
                    thread_id=42,
                    session_mode="side",
                    enabled=False,
                ),
            ],
            allowed_accounts=self.accounts,
            allowed_user_ids_by_account=self.users_by_acc,
            allowed_chat_ids_by_account=self.chats_by_acc,
        )
        self.assertEqual(len(jobs), 2)
        j0, j1 = jobs
        self.assertEqual(j0.job_id, "daily-brief")
        self.assertEqual(j0.timezone, "UTC")
        self.assertIsNone(j0.thread_id)
        self.assertEqual(j0.session_mode, "main")
        self.assertTrue(j0.enabled)
        self.assertEqual(j1.job_id, "team.standup_1")
        self.assertEqual(j1.timezone, "Asia/Shanghai")
        self.assertEqual(j1.chat_id, -100999)
        self.assertEqual(j1.thread_id, 42)
        self.assertEqual(j1.session_mode, "side")
        self.assertFalse(j1.enabled)

    def test_fail_closed_allowlist_checks(self) -> None:
        # Private chat_id not in target account's allowed_user_ids (even if in another account)
        for bad_item in [
            self._valid_item(chat_id=9999),
            self._valid_item(chat_id=2001),  # allowed on 'work', NOT on 'main'
            self._valid_item(chat_id=9999, enabled=False),  # still rejected fail-closed
            self._valid_item(chat_id=-100999),  # group allowed on 'work', NOT on 'main'
            self._valid_item(chat_id=-100777),  # unknown group
            self._valid_item(chat_id=0),
            self._valid_item(chat_id=True),
            self._valid_item(chat_id="1001"),
        ]:
            with self.subTest(item=bad_item):
                with self.assertRaises(ValueError):
                    parse_scheduled_jobs(
                        [bad_item],
                        allowed_accounts=self.accounts,
                        allowed_user_ids_by_account=self.users_by_acc,
                        allowed_chat_ids_by_account=self.chats_by_acc,
                    )

    def test_rejects_duplicates_and_invalid_fields(self) -> None:
        # Duplicate job_id
        with self.assertRaises(ValueError):
            parse_scheduled_jobs(
                [self._valid_item(), self._valid_item(enabled=False)],
                allowed_accounts=self.accounts,
                allowed_user_ids_by_account=self.users_by_acc,
                allowed_chat_ids_by_account=self.chats_by_acc,
            )

        invalid_items = [
            self._valid_item(job_id=""),
            self._valid_item(job_id="-bad"),
            self._valid_item(job_id=".bad"),
            self._valid_item(job_id="bad id"),
            self._valid_item(job_id="a" * 65),
            self._valid_item(account="unknown"),
            self._valid_item(cron="bad cron"),
            self._valid_item(timezone="Mars/Olympus"),
            self._valid_item(timezone="../UTC"),
            self._valid_item(timezone="/etc/passwd"),
            self._valid_item(timezone=" UTC "),
            self._valid_item(prompt=""),
            self._valid_item(prompt="   \n\t  "),
            self._valid_item(prompt="x" * 4001),
            self._valid_item(session_mode="group"),
            self._valid_item(thread_id=0),
            self._valid_item(thread_id=-1),
            self._valid_item(thread_id=True),
            self._valid_item(enabled="false"),
        ]
        for bad in invalid_items:
            with self.subTest(item=bad):
                with self.assertRaises(ValueError):
                    parse_scheduled_jobs(
                        [bad],
                        allowed_accounts=self.accounts,
                        allowed_user_ids_by_account=self.users_by_acc,
                        allowed_chat_ids_by_account=self.chats_by_acc,
                    )

    def test_dataclass_direct_validation(self) -> None:
        with self.assertRaises(ValueError):
            ScheduledJobConfig(
                job_id="bad/id",
                account="main",
                cron="* * * * *",
                prompt="hi",
                chat_id=1001,
            )
        with self.assertRaises(ValueError):
            ScheduledJobConfig(
                job_id="ok-id",
                account="main",
                cron="* * * * *",
                prompt="   ",
                chat_id=1001,
            )


class TestSchedulerStore(unittest.TestCase):
    def test_default_scheduler_db_path(self) -> None:
        self.assertEqual(default_scheduler_db_path(":memory:"), ":memory:")
        self.assertEqual(
            default_scheduler_db_path("/var/lib/tg-muse-gateway/turns.sqlite3"),
            "/var/lib/tg-muse-gateway/turns.scheduler.sqlite3",
        )
        self.assertEqual(
            default_scheduler_db_path(Path("/tmp/custom.db")),
            "/tmp/custom.scheduler.sqlite3",
        )

    def test_permissions_wal_and_sibling_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            turn_db = Path(td) / "turns.sqlite3"
            sched_db = Path(default_scheduler_db_path(turn_db))
            store = SchedulerStore(sched_db)
            try:
                self.assertFalse(turn_db.exists(), "turns.sqlite3 must stay untouched")
                self.assertTrue(sched_db.exists())
                mode = stat.S_IMODE(os.lstat(sched_db).st_mode)
                self.assertEqual(mode, 0o600)
                with sqlite3.connect(sched_db) as check_conn:
                    jm = check_conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(jm).lower(), "wal")
            finally:
                store.close()

            # Group-writable parent -> 0660
            gw_dir = Path(td) / "group_shared"
            gw_dir.mkdir(mode=0o770)
            os.chmod(gw_dir, 0o770)
            gw_db = gw_dir / "turns.scheduler.sqlite3"
            with SchedulerStore(gw_db):
                gw_mode = stat.S_IMODE(os.lstat(gw_db).st_mode)
                self.assertEqual(gw_mode, 0o660)

            # Pre-existing world-readable file gets world/exec bits stripped
            loose_db = Path(td) / "loose.scheduler.sqlite3"
            loose_db.write_bytes(b"")
            os.chmod(loose_db, 0o755)
            with SchedulerStore(loose_db):
                fixed_mode = stat.S_IMODE(os.lstat(loose_db).st_mode)
                self.assertEqual(fixed_mode & 0o117, 0)

            with self.assertRaises(ValueError):
                SchedulerStore("")

    def test_symlink_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            real_file = td_path / "real.sqlite3"
            real_file.write_bytes(b"")

            # Direct symlink to existing file
            sym_db = td_path / "sym.sqlite3"
            sym_db.symlink_to(real_file)
            with self.assertRaises(ValueError):
                SchedulerStore(sym_db)

            # Dangling symlink
            dangling = td_path / "dangling.sqlite3"
            dangling.symlink_to(td_path / "does-not-exist.sqlite3")
            with self.assertRaises(ValueError):
                SchedulerStore(dangling)

            # Symlinked parent directory
            real_dir = td_path / "real_dir"
            real_dir.mkdir(mode=0o700)
            sym_dir = td_path / "sym_dir"
            sym_dir.symlink_to(real_dir)
            with self.assertRaises(ValueError):
                SchedulerStore(sym_dir / "sched.sqlite3")

            # Symlinked -wal and -shm sidecars
            normal_db = td_path / "normal.sqlite3"
            wal_sym = td_path / "normal.sqlite3-wal"
            wal_sym.symlink_to(real_file)
            with self.assertRaises(ValueError):
                SchedulerStore(normal_db)

            normal_db2 = td_path / "normal2.sqlite3"
            shm_sym = td_path / "normal2.sqlite3-shm"
            shm_sym.symlink_to(real_file)
            with self.assertRaises(ValueError):
                SchedulerStore(normal_db2)

    def test_atomic_claim_slot_across_restarts_and_threads(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "turns.scheduler.sqlite3"
            with SchedulerStore(db_path) as s1:
                self.assertTrue(s1.claim_slot("job1", "2026-12-18T09:00", now=1000.0))
                self.assertFalse(s1.claim_slot("job1", "2026-12-18T09:00", now=1001.0))
                self.assertTrue(s1.claim_slot("job1", "2026-12-18T09:01", now=1060.0))
                self.assertTrue(s1.claim_slot("job2", "2026-12-18T09:00", now=1001.0))

            # Restart simulation: reopen fresh store on same file
            with SchedulerStore(db_path) as s2:
                self.assertFalse(s2.claim_slot("job1", "2026-12-18T09:00", now=1005.0))

                # Concurrent thread contention on a fresh slot
                winners: list[bool] = []
                barrier = threading.Barrier(8)
                lock = threading.Lock()

                def _worker() -> None:
                    barrier.wait()
                    won = s2.claim_slot("race-job", "2026-12-18T10:00", now=2000.0)
                    with lock:
                        winners.append(won)

                threads = [threading.Thread(target=_worker) for _ in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(sum(1 for w in winners if w), 1)

    def test_record_outcome_sanitizes_secrets_and_prune_old(self) -> None:
        with SchedulerStore(":memory:") as store:
            self.assertTrue(store.claim_slot("j1", "2026-12-01T00:00", now=1000.0))
            secret_err = (
                "HTTP error https://api.telegram.org/bot123456789:ABCDEF1234567890abcdef1234567890/sendMessage "
                "Authorization: Bearer super_secret_token_999 bot_token=987654321:XYZ1234567890abcdef1234567890\n"
            )
            store.record_outcome("j1", "2026-12-01T00:00", "error", secret_err, now=1005.0)
            rec = store.get_run("j1", "2026-12-01T00:00")
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec["status"], "error")
            self.assertNotIn("123456789:ABCDEF", rec["detail"])
            self.assertNotIn("987654321:XYZ", rec["detail"])
            self.assertNotIn("super_secret_token_999", rec["detail"])
            self.assertNotIn("https://", rec["detail"])
            self.assertNotIn("\n", rec["detail"])

            # Direct record_outcome without prior claim_slot works (upsert)
            store.record_outcome("j2", "2026-12-18T00:00", "ok", "all good", now=1000.0 + 40 * 86400)
            rec2 = store.get_run("j2", "2026-12-18T00:00")
            self.assertIsNotNone(rec2)
            assert rec2 is not None
            self.assertEqual(rec2["status"], "ok")

            # Prune rows older than 30 days relative to day 40
            deleted = store.prune_old(max_age_days=30, now=1000.0 + 40 * 86400)
            self.assertEqual(deleted, 1)
            self.assertIsNone(store.get_run("j1", "2026-12-01T00:00"))
            self.assertIsNotNone(store.get_run("j2", "2026-12-18T00:00"))

            with self.assertRaises(ValueError):
                store.prune_old(max_age_days=-1)

    def test_sanitize_scheduler_detail_truncation(self) -> None:
        long_text = "x" * 1000
        cleaned = sanitize_scheduler_detail(long_text, max_len=50)
        self.assertEqual(len(cleaned), 50)
        self.assertTrue(cleaned.endswith("..."))


class TestCronScheduler(unittest.IsolatedAsyncioTestCase):
    async def test_tick_once_timezone_dedup_and_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "turns.scheduler.sqlite3"
            job_sh = ScheduledJobConfig(
                job_id="shanghai-9am",
                account="main",
                cron="0 9 * * *",
                timezone="Asia/Shanghai",
                prompt="Good morning Shanghai",
                chat_id=1001,
            )
            job_disabled = ScheduledJobConfig(
                job_id="disabled-job",
                account="main",
                cron="* * * * *",
                timezone="UTC",
                prompt="Should never run",
                chat_id=1001,
                enabled=False,
            )

            seen: list[str] = []

            async def _on_trigger(job: ScheduledJobConfig) -> None:
                seen.append(job.job_id)

            # 01:00 UTC == 09:00 Asia/Shanghai
            t_match_00 = datetime(2026, 12, 18, 1, 0, 5, tzinfo=timezone.utc)
            t_match_30 = datetime(2026, 12, 18, 1, 0, 35, tzinfo=timezone.utc)
            t_other = datetime(2026, 12, 18, 1, 1, 0, tzinfo=timezone.utc)

            with SchedulerStore(db_path) as store1:
                scheduler1 = CronScheduler([job_sh, job_disabled], store1, _on_trigger)
                fired1 = await scheduler1.tick_once(now_utc=t_match_00)
                self.assertEqual(fired1, [("shanghai-9am", "2026-12-18T09:00")])
                self.assertEqual(seen, ["shanghai-9am"])

                # Same minute again -> deduplicated
                fired2 = await scheduler1.tick_once(now_utc=t_match_30)
                self.assertEqual(fired2, [])
                self.assertEqual(seen, ["shanghai-9am"])

                # Different minute -> doesn't match cron
                fired3 = await scheduler1.tick_once(now_utc=t_other)
                self.assertEqual(fired3, [])

                rec = store1.get_run("shanghai-9am", "2026-12-18T09:00")
                self.assertIsNotNone(rec)
                assert rec is not None
                self.assertEqual(rec["status"], "ok")

            # Restart with fresh store and scheduler in the same minute -> still deduplicated
            with SchedulerStore(db_path) as store2:
                scheduler2 = CronScheduler([job_sh, job_disabled], store2, _on_trigger)
                fired_restart = await scheduler2.tick_once(now_utc=t_match_30)
                self.assertEqual(fired_restart, [])
                self.assertEqual(seen, ["shanghai-9am"])

    async def test_dst_fallback_does_not_double_fire(self) -> None:
        # 2026-11-01 in America/New_York falls back at 02:00 EDT -> 01:00 EST.
        # 01:30 local happens twice: 05:30 UTC (EDT) and 06:30 UTC (EST).
        job = ScheduledJobConfig(
            job_id="ny-dst",
            account="main",
            cron="30 1 * * *",
            timezone="America/New_York",
            prompt="NY check",
            chat_id=1001,
        )
        calls: list[str] = []

        async def _on_trigger(j: ScheduledJobConfig) -> None:
            calls.append(j.job_id)

        with SchedulerStore(":memory:") as store:
            scheduler = CronScheduler([job], store, _on_trigger)
            first = await scheduler.tick_once(
                now_utc=datetime(2026, 11, 1, 5, 30, 0, tzinfo=timezone.utc)
            )
            second = await scheduler.tick_once(
                now_utc=datetime(2026, 11, 1, 6, 30, 0, tzinfo=timezone.utc)
            )
            self.assertEqual(first, [("ny-dst", "2026-11-01T01:30")])
            self.assertEqual(second, [])
            self.assertEqual(calls, ["ny-dst"])

    async def test_error_resilience_and_zero_secret_or_prompt_logs(self) -> None:
        secret_prompt = "PRIVATE_PROMPT_BODY_SHOULD_NEVER_BE_LOGGED"
        fake_token = "123456789:AAFakeSecretTokenValue1234567890"
        job_bad = ScheduledJobConfig(
            job_id="bad-job",
            account="main",
            cron="* * * * *",
            timezone="UTC",
            prompt=secret_prompt,
            chat_id=1001,
        )
        job_good = ScheduledJobConfig(
            job_id="good-job",
            account="main",
            cron="* * * * *",
            timezone="UTC",
            prompt="Healthy job prompt",
            chat_id=1001,
        )
        ran: list[str] = []

        async def _on_trigger(job: ScheduledJobConfig) -> None:
            ran.append(job.job_id)
            if job.job_id == "bad-job":
                raise RuntimeError(
                    f"boom https://api.telegram.org/bot{fake_token}/sendMessage token={fake_token}"
                )

        with SchedulerStore(":memory:") as store:
            scheduler = CronScheduler([job_bad, job_good], store, _on_trigger)
            with self.assertLogs(sched.log.name, level=logging.INFO) as cm:
                fired = await scheduler.tick_once(
                    now_utc=datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
                )

            # Both jobs were dispatched despite bad-job raising
            self.assertEqual(ran, ["bad-job", "good-job"])
            self.assertEqual(
                fired,
                [
                    ("bad-job", "2026-12-18T12:00"),
                    ("good-job", "2026-12-18T12:00"),
                ],
            )

            bad_rec = store.get_run("bad-job", "2026-12-18T12:00")
            good_rec = store.get_run("good-job", "2026-12-18T12:00")
            assert bad_rec is not None and good_rec is not None
            self.assertEqual(bad_rec["status"], "error")
            self.assertNotIn(fake_token, bad_rec["detail"])
            self.assertNotIn("https://", bad_rec["detail"])
            self.assertEqual(good_rec["status"], "ok")

            joined_logs = "\n".join(cm.output)
            self.assertNotIn(fake_token, joined_logs)
            self.assertNotIn(secret_prompt, joined_logs)
            self.assertNotIn("https://", joined_logs)

    async def test_run_loop_exits_cleanly_on_stop_event(self) -> None:
        job = ScheduledJobConfig(
            job_id="every-min",
            account="main",
            cron="* * * * *",
            timezone="UTC",
            prompt="Ping",
            chat_id=1001,
        )
        stop_event = asyncio.Event()
        seen: list[str] = []

        async def _on_trigger(j: ScheduledJobConfig) -> None:
            seen.append(j.job_id)
            stop_event.set()

        with SchedulerStore(":memory:") as store:
            scheduler = CronScheduler([job], store, _on_trigger)
            await asyncio.wait_for(scheduler.run(stop_event, interval_sec=0.05), timeout=3.0)
            self.assertEqual(seen, ["every-min"])

            with self.assertRaises(ValueError):
                await scheduler.run(asyncio.Event(), interval_sec=0.0)

    async def test_naive_and_aware_now_utc_and_cancellation(self) -> None:
        job = ScheduledJobConfig(
            job_id="utc-noon",
            account="main",
            cron="0 12 * * *",
            timezone="UTC",
            prompt="Noon ping",
            chat_id=1001,
        )
        seen: list[str] = []

        async def _ok(j: ScheduledJobConfig) -> None:
            seen.append(j.job_id)

        with SchedulerStore(":memory:") as store:
            scheduler = CronScheduler([job], store, _ok)
            # Naive datetime treated as UTC
            fired = await scheduler.tick_once(now_utc=datetime(2026, 12, 18, 12, 0))
            self.assertEqual(fired, [("utc-noon", "2026-12-18T12:00")])
            # Equivalent non-UTC aware datetime (20:00 +08:00 == 12:00 UTC) deduplicated
            fired2 = await scheduler.tick_once(
                now_utc=datetime(2026, 12, 18, 20, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
            )
            self.assertEqual(fired2, [])
            self.assertEqual(seen, ["utc-noon"])

        # Cancellation during callback records 'cancelled' and propagates CancelledError
        started = asyncio.Event()

        async def _block(j: ScheduledJobConfig) -> None:
            started.set()
            await asyncio.sleep(30)

        with SchedulerStore(":memory:") as store:
            scheduler = CronScheduler([job], store, _block)
            task = asyncio.create_task(
                scheduler.tick_once(now_utc=datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc))
            )
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            rec = store.get_run("utc-noon", "2026-12-19T12:00")
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
