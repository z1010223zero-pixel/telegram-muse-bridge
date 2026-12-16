"""Unit and real multi-process tests for cross-process runtime_lease coordination."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_HERE = Path(__file__).resolve().parent
_GW_DIR = _HERE.parent if (_HERE.parent / "runtime_lease.py").is_file() else _HERE
sys.path.insert(0, str(_GW_DIR))

import muse_delivery as ledger
import runtime_lease as rl
import tg_muse_ondemand_gateway as gw


class RuntimeLeaseUnitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)
        self.turn_db = self.tmp / "turns.sqlite3"
        self.lease_db = Path(rl.default_lease_db_path(self.turn_db))
        self.store = ledger.TaskStore(self.turn_db)
        self.addCleanup(self.store.close)
        self.leases = rl.RuntimeLeaseStore(self.lease_db, turn_db_path=self.turn_db)
        self.addCleanup(self.leases.close)

    def test_lease_fields_metadata_wal_and_permissions(self) -> None:
        rec = self.leases.try_acquire(
            "acct-a",
            rl.LEASE_WAKE,
            channel="telegram",
            ttl_sec=30.0,
            metadata={"unit": "musegadget@acct-a.service", "attempt": 1},
            now=1000.0,
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec.resource_key, "acct-a")
        self.assertEqual(rec.lease_kind, rl.LEASE_WAKE)
        self.assertEqual(rec.account, "acct-a")
        self.assertEqual(rec.holder_pid, os.getpid())
        self.assertEqual(rec.channel, "telegram")
        self.assertEqual(rec.acquired_at, 1000.0)
        self.assertEqual(rec.heartbeat_at, 1000.0)
        self.assertEqual(rec.expires_at, 1030.0)
        self.assertEqual(rec.metadata, {"unit": "musegadget@acct-a.service", "attempt": 1})

        # Verify WAL mode and private permissions on POSIX.
        mode = self.leases._db.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")
        if os.name == "posix":
            file_mode = stat.S_IMODE(self.lease_db.stat().st_mode)
            self.assertEqual(file_mode, 0o600)

        # Heartbeat updates timestamp and expiry.
        self.assertTrue(
            self.leases.heartbeat("acct-a", rl.LEASE_WAKE, rec.holder_id, ttl_sec=45.0, now=1010.0)
        )
        fetched = self.leases.get_lease("acct-a", rl.LEASE_WAKE, now=1010.0)
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched.heartbeat_at, 1010.0)
        self.assertEqual(fetched.expires_at, 1055.0)

        # Wrong holder cannot release.
        self.assertFalse(self.leases.release("acct-a", rl.LEASE_WAKE, "wrong-holder"))
        self.assertTrue(self.leases.release("acct-a", rl.LEASE_WAKE, rec.holder_id))
        self.assertIsNone(self.leases.get_lease("acct-a", rl.LEASE_WAKE, now=1010.0))

    def test_ttl_expiry_reclamation(self) -> None:
        first = self.leases.try_acquire(
            "acct-a", rl.LEASE_WAKE, holder_id="h1", channel="telegram", ttl_sec=5.0, now=2000.0
        )
        self.assertIsNotNone(first)
        # Blocked before expiry.
        blocked = self.leases.try_acquire(
            "acct-a", rl.LEASE_WAKE, holder_id="h2", channel="wechat", ttl_sec=5.0, now=2004.9
        )
        self.assertIsNone(blocked)
        # Automatically reclaimed at/after expiry.
        second = self.leases.try_acquire(
            "acct-a", rl.LEASE_WAKE, holder_id="h2", channel="wechat", ttl_sec=10.0, now=2005.0
        )
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second.holder_id, "h2")
        self.assertEqual(second.channel, "wechat")

    def test_dead_pid_reclamation_and_permission_error_safety(self) -> None:
        # Insert a lease held by a mocked dead PID with long TTL.
        first = self.leases.try_acquire(
            "acct-a",
            rl.LEASE_TURN_SUBMIT,
            holder_id="dead-holder",
            holder_pid=999_999,
            channel="wechat",
            ttl_sec=600.0,
            now=3000.0,
        )
        self.assertIsNotNone(first)

        # PermissionError means PID exists under another UID -> must NOT reclaim.
        with patch.object(rl.os, "kill", side_effect=PermissionError("Operation not permitted")):
            blocked = self.leases.try_acquire(
                "acct-a",
                rl.LEASE_TURN_SUBMIT,
                holder_id="tg-holder",
                channel="telegram",
                ttl_sec=60.0,
                now=3001.0,
            )
            self.assertIsNone(blocked)

        # ProcessLookupError means PID is genuinely dead -> must reclaim immediately.
        with patch.object(rl.os, "kill", side_effect=ProcessLookupError("No such process")):
            reclaimed = self.leases.try_acquire(
                "acct-a",
                rl.LEASE_TURN_SUBMIT,
                holder_id="tg-holder",
                channel="telegram",
                ttl_sec=60.0,
                now=3002.0,
            )
            self.assertIsNotNone(reclaimed)
            assert reclaimed is not None
            self.assertEqual(reclaimed.holder_id, "tg-holder")

        # Lease from a different host is NOT reclaimed by local PID check before TTL.
        other_host = rl.RuntimeLeaseStore(
            self.lease_db, turn_db_path=self.turn_db, hostname="remote-host"
        )
        self.addCleanup(other_host.close)
        remote = other_host.try_acquire(
            "acct-b",
            rl.LEASE_WAKE,
            holder_id="remote-h1",
            holder_pid=999_998,
            channel="telegram",
            ttl_sec=600.0,
            now=3000.0,
        )
        self.assertIsNotNone(remote)
        with patch.object(rl.os, "kill", side_effect=ProcessLookupError("No such process")):
            self.assertIsNone(
                self.leases.try_acquire(
                    "acct-b", rl.LEASE_WAKE, holder_id="local-h2", ttl_sec=60.0, now=3005.0
                )
            )

    def test_sleep_gate_blocks_on_all_lease_kinds_and_open_turns(self) -> None:
        # Every blocking lease kind (including extensible approval_pending & browser_session)
        # must block sleep until released.
        for kind in (
            rl.LEASE_WAKE,
            rl.LEASE_TURN_SUBMIT,
            rl.LEASE_SESSION,
            rl.LEASE_APPROVAL_PENDING,
            rl.LEASE_BROWSER_SESSION,
        ):
            rkey = (
                rl.session_resource_key("acct-a", "sess-1")
                if kind in (rl.LEASE_SESSION, rl.LEASE_TURN_SUBMIT)
                else f"acct-a:{kind}" if kind == rl.LEASE_APPROVAL_PENDING else "acct-a"
            )
            held = self.leases.try_acquire(
                rkey, kind, account="acct-a", channel="wechat", ttl_sec=60.0
            )
            self.assertIsNotNone(held, f"failed to acquire {kind}")
            assert held is not None

            sleep_lease, reason = self.leases.try_acquire_sleep_gate("acct-a", channel="telegram")
            self.assertIsNone(sleep_lease, f"{kind} must block sleep")
            self.assertIsNotNone(reason)
            assert reason is not None
            self.assertIn(f"active_lease:{kind}", reason)

            self.leases.release(rkey, kind, held.holder_id)

        # Active open turn in TaskStore must block sleep even with zero leases.
        turn_id = self.store.create_channel_turn(
            channel="wechat",
            account="acct-a",
            session_id="sess-1",
            session_key="wechat:acct-a:u1",
            external_chat_id="u1",
            external_message_id="m1",
        )
        sleep_lease, reason = self.leases.try_acquire_sleep_gate("acct-a", channel="telegram")
        self.assertIsNone(sleep_lease)
        self.assertEqual(reason, "open_turns:1")
        # Sleep lease must NOT remain leaked after open_turns rejection.
        self.assertIsNone(self.leases.get_lease("acct-a", rl.LEASE_SLEEP))

        # Checker error fails closed (refuses sleep, cleans up sleep lease).
        sleep_lease, reason = self.leases.try_acquire_sleep_gate(
            "acct-a",
            channel="telegram",
            open_turns_checker=lambda _acct: (_ for _ in ()).throw(sqlite3.OperationalError("boom")),
        )
        self.assertIsNone(sleep_lease)
        self.assertIn("open_turns_check_error", reason or "")
        self.assertIsNone(self.leases.get_lease("acct-a", rl.LEASE_SLEEP))

        # Once the open turn finishes, sleep gate succeeds!
        self.store.update(turn_id, status="finished")
        sleep_lease, reason = self.leases.try_acquire_sleep_gate("acct-a", channel="telegram")
        self.assertIsNotNone(sleep_lease)
        self.assertIsNone(reason)
        assert sleep_lease is not None
        self.leases.release("acct-a", rl.LEASE_SLEEP, sleep_lease.holder_id)

    def test_unknown_submission_outcome_never_blindly_retried(self) -> None:
        self.assertFalse(rl.can_retry_turn_submission("unknown", "unknown"))
        self.assertFalse(rl.can_retry_turn_submission("unknown", "submitting"))
        self.assertFalse(rl.can_retry_turn_submission("pending", "unknown"))
        self.assertFalse(rl.can_retry_turn_submission("acked", "submitted"))
        self.assertFalse(rl.can_retry_turn_submission("rejected", "submitted"))
        self.assertFalse(rl.can_retry_turn_submission("pending", "failed"))
        # Only explicit rejection before delivery is retryable.
        self.assertTrue(rl.can_retry_turn_submission("rejected", "failed"))
        self.assertTrue(rl.can_retry_turn_submission("rejected", "submitting"))

    async def test_account_runtime_duplicate_wake_suppression_and_sleep_gate(self) -> None:
        start_calls = 0
        stop_calls = 0
        ready_state = {"ready": False, "active": False}

        def make_rt(channel: str) -> gw.AccountRuntime:
            cfg = gw.AccountConfig(
                name="shared-acct",
                bot_token="unused",
                socket_path="/tmp/unused.sock",
                systemd_unit="musegadget@shared-acct.service",
                wake_timeout_sec=5,
            )
            sock = AsyncMock()
            sock.socket_path = "/tmp/unused.sock"
            sock.probe_ready.side_effect = lambda: (ready_state["ready"], "Muse" if ready_state["ready"] else None)
            rt = gw.AccountRuntime(
                cfg=cfg,
                tg=None,
                sock=sock,
                lease_store=self.leases,
                turn_store=self.store,
                channel=channel,
            )

            async def fake_run_cmd(cmd: list[str], timeout: float = 20.0):
                nonlocal start_calls, stop_calls
                if "start" in cmd:
                    start_calls += 1
                    ready_state["active"] = True
                    await asyncio.sleep(0.25)
                    ready_state["ready"] = True
                    return 0, "", ""
                if "stop" in cmd:
                    stop_calls += 1
                    ready_state["active"] = False
                    ready_state["ready"] = False
                    return 0, "", ""
                if "is-active" in cmd:
                    return (0 if ready_state["active"] else 3), "", ""
                return 0, "", ""

            rt._run_cmd = fake_run_cmd  # type: ignore[method-assign]
            return rt

        rt_tg = make_rt("telegram")
        rt_wx = make_rt("wechat")

        res_tg, res_wx = await asyncio.gather(rt_tg.ensure_awake(), rt_wx.ensure_awake())
        self.assertEqual(start_calls, 1)
        self.assertEqual(sorted([res_tg, res_wx]), [(True, False), (True, True)])

        # Active WeChat turn_submit lease blocks Telegram sleep_now.
        held = self.leases.try_acquire(
            rl.session_resource_key("shared-acct", "s1"),
            rl.LEASE_TURN_SUBMIT,
            account="shared-acct",
            channel="wechat",
            ttl_sec=30.0,
        )
        self.assertIsNotNone(held)
        assert held is not None
        self.assertFalse(await rt_tg.sleep_now(reason="idle"))
        self.assertEqual(stop_calls, 0)

        # Releasing the lease allows Telegram sleep_now.
        self.leases.release(held.resource_key, rl.LEASE_TURN_SUBMIT, held.holder_id)
        self.assertTrue(await rt_tg.sleep_now(reason="idle"))
        self.assertEqual(stop_calls, 1)


class RuntimeLeaseMultiProcessTests(unittest.TestCase):
    """Real multi-process (OS subprocess) coordination tests."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)
        self.turn_db = self.tmp / "turns.sqlite3"
        self.lease_db = Path(rl.default_lease_db_path(self.turn_db))
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = str(_GW_DIR)

    def _spawn_worker(self, code: str) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", textwrap.dedent(code)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self.env,
        )
        self.addCleanup(self._cleanup_proc, proc)
        return proc

    @staticmethod
    def _cleanup_proc(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def test_multiprocess_crash_reclamation_on_sigkill(self) -> None:
        worker_code = f"""
        import time
        import runtime_lease as rl
        store = rl.RuntimeLeaseStore({str(self.lease_db)!r})
        lease = store.try_acquire("acct-crash", rl.LEASE_WAKE, channel="wechat", ttl_sec=120.0)
        assert lease is not None
        print("ACQUIRED", flush=True)
        time.sleep(60)
        """
        proc = self._spawn_worker(worker_code)
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        self.assertEqual(line, "ACQUIRED")

        parent_store = rl.RuntimeLeaseStore(self.lease_db)
        self.addCleanup(parent_store.close)

        # While child is alive, parent cannot acquire the wake lease.
        self.assertIsNone(
            parent_store.try_acquire("acct-crash", rl.LEASE_WAKE, channel="telegram", ttl_sec=30.0)
        )

        # Crash child with SIGKILL (no cleanup / no release).
        proc.kill()
        proc.wait(timeout=5)

        # Parent immediately reclaims the dead PID's lease despite 120s TTL!
        reclaimed = parent_store.try_acquire(
            "acct-crash", rl.LEASE_WAKE, channel="telegram", ttl_sec=30.0
        )
        self.assertIsNotNone(reclaimed)
        assert reclaimed is not None
        self.assertEqual(reclaimed.holder_pid, os.getpid())
        self.assertEqual(reclaimed.channel, "telegram")

    def test_multiprocess_wechat_wake_and_submit_blocks_telegram_sleep(self) -> None:
        # Initialize shared ledger first.
        tg_store = ledger.TaskStore(self.turn_db)
        self.addCleanup(tg_store.close)
        tg_leases = rl.RuntimeLeaseStore(self.lease_db, turn_db_path=self.turn_db)
        self.addCleanup(tg_leases.close)

        worker_code = f"""
        import sys
        import muse_delivery as ledger
        import runtime_lease as rl

        store = ledger.TaskStore({str(self.turn_db)!r})
        leases = rl.RuntimeLeaseStore({str(self.lease_db)!r}, turn_db_path={str(self.turn_db)!r})
        skey = rl.session_resource_key("acct-race", "wx-sess")

        # Phase 1: WeChat holds session + turn_submit + wake before turn row exists.
        l_sess = leases.try_acquire(skey, rl.LEASE_SESSION, account="acct-race", channel="wechat", ttl_sec=60.0)
        l_sub = leases.try_acquire(skey, rl.LEASE_TURN_SUBMIT, account="acct-race", channel="wechat", ttl_sec=60.0)
        l_wake = leases.try_acquire("acct-race", rl.LEASE_WAKE, account="acct-race", channel="wechat", ttl_sec=60.0)
        assert l_sess and l_sub and l_wake
        print("PHASE1_READY", flush=True)
        assert sys.stdin.readline().strip() == "CREATE_TURN"

        # Phase 2: WeChat creates durable open turn and releases wake/turn_submit/session.
        turn_id = store.create_channel_turn(
            channel="wechat",
            account="acct-race",
            session_id="wx-sess",
            session_key="wechat:acct-race:u1",
            external_chat_id="u1",
            external_message_id="msg-1",
        )
        store.update(turn_id, status="submitted", submit_state="acked")
        leases.release("acct-race", rl.LEASE_WAKE, l_wake.holder_id)
        leases.release(skey, rl.LEASE_TURN_SUBMIT, l_sub.holder_id)
        leases.release(skey, rl.LEASE_SESSION, l_sess.holder_id)
        print("PHASE2_READY", flush=True)
        assert sys.stdin.readline().strip() == "FINISH_TURN"

        # Phase 3: Turn completes.
        store.update(turn_id, status="finished")
        store.close()
        leases.close()
        print("PHASE3_DONE", flush=True)
        """
        proc = self._spawn_worker(worker_code)
        assert proc.stdout is not None and proc.stdin is not None

        # Phase 1: WeChat is waking/submitting -> Telegram sleep MUST be blocked by lease.
        self.assertEqual(proc.stdout.readline().strip(), "PHASE1_READY")
        sleep_lease, reason = tg_leases.try_acquire_sleep_gate(
            "acct-race", channel="telegram", open_turns_checker=tg_store.count_open
        )
        self.assertIsNone(sleep_lease)
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertTrue(reason.startswith("active_lease:"), reason)

        # Phase 2: WeChat created open turn & released leases -> Telegram sleep MUST be blocked by open turn.
        proc.stdin.write("CREATE_TURN\n")
        proc.stdin.flush()
        self.assertEqual(proc.stdout.readline().strip(), "PHASE2_READY")
        sleep_lease, reason = tg_leases.try_acquire_sleep_gate(
            "acct-race", channel="telegram", open_turns_checker=tg_store.count_open
        )
        self.assertIsNone(sleep_lease)
        self.assertEqual(reason, "open_turns:1")

        # Phase 3: WeChat turn finishes -> Telegram sleep MUST succeed!
        proc.stdin.write("FINISH_TURN\n")
        proc.stdin.flush()
        self.assertEqual(proc.stdout.readline().strip(), "PHASE3_DONE")
        proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 0)

        sleep_lease, reason = tg_leases.try_acquire_sleep_gate(
            "acct-race", channel="telegram", open_turns_checker=tg_store.count_open
        )
        self.assertIsNotNone(sleep_lease)
        self.assertIsNone(reason)
        assert sleep_lease is not None
        tg_leases.release("acct-race", rl.LEASE_SLEEP, sleep_lease.holder_id)

    def test_multiprocess_duplicate_wake_suppression(self) -> None:
        start_log = self.tmp / "starts.log"
        ready_flag = self.tmp / "ready.flag"
        barrier_file = self.tmp / "go.flag"

        def make_worker(channel: str) -> str:
            return f"""
            import asyncio
            import json
            import time
            from pathlib import Path
            import runtime_lease as rl
            import tg_muse_ondemand_gateway as gw

            start_log = Path({str(start_log)!r})
            ready_flag = Path({str(ready_flag)!r})
            barrier = Path({str(barrier_file)!r})

            class FakeSock:
                socket_path = "/tmp/fake.sock"
                async def probe_ready(self):
                    if ready_flag.exists():
                        return True, "FakeMuse"
                    return False, None

            async def main():
                leases = rl.RuntimeLeaseStore({str(self.lease_db)!r})
                cfg = gw.AccountConfig(
                    name="dup-acct",
                    bot_token="unused",
                    socket_path="/tmp/fake.sock",
                    systemd_unit="musegadget@dup-acct.service",
                    wake_timeout_sec=10,
                )
                rt = gw.AccountRuntime(
                    cfg=cfg,
                    tg=None,
                    sock=FakeSock(),
                    lease_store=leases,
                    channel={channel!r},
                )
                async def fake_run_cmd(cmd, timeout=20.0):
                    with start_log.open("a", encoding="utf-8") as fh:
                        fh.write({channel!r} + "\\n")
                    await asyncio.sleep(0.35)
                    ready_flag.write_text("1", encoding="utf-8")
                    return 0, "", ""
                rt._run_cmd = fake_run_cmd

                print("READY", flush=True)
                while not barrier.exists():
                    await asyncio.sleep(0.01)
                ready, woken = await rt.ensure_awake()
                leases.close()
                print(json.dumps({{"channel": {channel!r}, "ready": ready, "woken": woken}}), flush=True)

            asyncio.run(main())
            """

        p_tg = self._spawn_worker(make_worker("telegram"))
        p_wx = self._spawn_worker(make_worker("wechat"))
        assert p_tg.stdout is not None and p_wx.stdout is not None
        self.assertEqual(p_tg.stdout.readline().strip(), "READY")
        self.assertEqual(p_wx.stdout.readline().strip(), "READY")

        # Release both OS processes simultaneously.
        barrier_file.write_text("go", encoding="utf-8")

        out_tg = json.loads(p_tg.stdout.readline().strip())
        out_wx = json.loads(p_wx.stdout.readline().strip())
        p_tg.wait(timeout=10)
        p_wx.wait(timeout=10)
        self.assertEqual(p_tg.returncode, 0)
        self.assertEqual(p_wx.returncode, 0)

        self.assertTrue(out_tg["ready"])
        self.assertTrue(out_wx["ready"])
        # Exactly one process acted as wake leader; the other coalesced!
        self.assertEqual(sorted([out_tg["woken"], out_wx["woken"]]), [False, True])
        starts = [ln for ln in start_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(starts), 1, f"expected 1 start_cmd invocation, got {starts}")

    def test_multiprocess_shared_session_and_turn_submit_serialization(self) -> None:
        event_log = self.tmp / "events.jsonl"
        barrier_file = self.tmp / "go_sess.flag"

        def make_worker(channel: str) -> str:
            return f"""
            import asyncio
            import json
            import time
            from pathlib import Path
            import runtime_lease as rl

            event_log = Path({str(event_log)!r})
            barrier = Path({str(barrier_file)!r})

            async def main():
                leases = rl.RuntimeLeaseStore({str(self.lease_db)!r})
                skey = rl.session_resource_key("shared-acct", "shared-session-42")
                print("READY", flush=True)
                while not barrier.exists():
                    await asyncio.sleep(0.01)
                async with leases.hold_lease(
                    skey,
                    rl.LEASE_SESSION,
                    account="shared-acct",
                    channel={channel!r},
                    ttl_sec=10.0,
                    wait_timeout_sec=10.0,
                    poll_interval_sec=0.02,
                    conflict_kinds=rl.SESSION_CONFLICTING_KINDS,
                ):
                    async with leases.hold_lease(
                        skey,
                        rl.LEASE_TURN_SUBMIT,
                        account="shared-acct",
                        channel={channel!r},
                        ttl_sec=10.0,
                        wait_timeout_sec=10.0,
                        poll_interval_sec=0.02,
                        conflict_kinds=rl.TURN_SUBMIT_CONFLICTING_KINDS,
                    ):
                        enter_ts = time.time()
                        with event_log.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps({{"channel": {channel!r}, "event": "enter", "ts": enter_ts}}) + "\\n")
                        await asyncio.sleep(0.25)
                        exit_ts = time.time()
                        with event_log.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps({{"channel": {channel!r}, "event": "exit", "ts": exit_ts}}) + "\\n")
                leases.close()
                print("DONE", flush=True)

            asyncio.run(main())
            """

        p_tg = self._spawn_worker(make_worker("telegram"))
        p_wx = self._spawn_worker(make_worker("wechat"))
        assert p_tg.stdout is not None and p_wx.stdout is not None
        self.assertEqual(p_tg.stdout.readline().strip(), "READY")
        self.assertEqual(p_wx.stdout.readline().strip(), "READY")

        barrier_file.write_text("go", encoding="utf-8")
        self.assertEqual(p_tg.stdout.readline().strip(), "DONE")
        self.assertEqual(p_wx.stdout.readline().strip(), "DONE")
        p_tg.wait(timeout=10)
        p_wx.wait(timeout=10)
        self.assertEqual(p_tg.returncode, 0)
        self.assertEqual(p_wx.returncode, 0)

        events = [json.loads(line) for line in event_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(events), 4)
        # Strict non-overlapping serialization: [enter A, exit A, enter B, exit B].
        self.assertEqual(events[0]["event"], "enter")
        self.assertEqual(events[1]["event"], "exit")
        self.assertEqual(events[0]["channel"], events[1]["channel"])
        self.assertEqual(events[2]["event"], "enter")
        self.assertEqual(events[3]["event"], "exit")
        self.assertEqual(events[2]["channel"], events[3]["channel"])
        self.assertNotEqual(events[0]["channel"], events[2]["channel"])
        self.assertLessEqual(events[1]["ts"], events[2]["ts"])


if __name__ == "__main__":
    unittest.main()
