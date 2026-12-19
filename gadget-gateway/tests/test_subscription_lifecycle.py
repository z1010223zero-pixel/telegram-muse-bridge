import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from muse_delivery import ChatSubscription, TaskStore


class SubscriptionLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = TaskStore(str(root / "turns.db"))
        self.addCleanup(self.store.close)
        self.sock = str(root / "sdk.sock")
        self.sub = ChatSubscription(account="a", session_id=None,
                                    socket_path=self.sock, store=self.store)
        self.addAsyncCleanup(self.sub.stop)

    async def test_idle_then_external_socket_then_shutdown(self):
        self.sub.start()
        await asyncio.sleep(0.05)
        self.assertFalse(self.sub._task.done())
        self.assertIsNone(self.sub._gap_id)

        async def accept(reader, writer):
            try:
                await reader.readline()
                writer.write(b'{"type":"ready"}\n')
                await writer.drain()
                await reader.read()
            finally:
                writer.close()

        server = await asyncio.start_unix_server(accept, path=self.sock)
        async with server:
            # No explicit notification: WeChat started the SDK independently.
            await asyncio.wait_for(self.sub.ready.wait(), 4)
            await self.sub.stop()

    async def test_active_missing_socket_records_gap_and_stop_closes_it(self):
        self.sub.views["turn"] = object()
        self.sub.start()
        for _ in range(100):
            if self.sub._gap_id is not None:
                break
            await asyncio.sleep(0.01)
        gid = self.sub._gap_id
        self.assertIsNotNone(gid)
        await self.sub.stop()
        row = self.store._db.execute(
            "SELECT ended_at FROM subscription_gaps WHERE id=?", (gid,)
        ).fetchone()
        self.assertIsNotNone(row[0])

    async def test_crash_gap_expires_only_after_retention(self):
        self.store.gap_open("a", None, "subscription dropped: active")
        self.store.gap_open("a", None, "subscription dropped: orphan")
        with self.store._db:
            self.store._db.execute("UPDATE subscription_gaps SET started_at=1 WHERE id=2")
        self.assertEqual(self.store.prune_expired(retention_days=1, now=100)["subscription_gaps"], 0)
        result = self.store.prune_expired(retention_days=1, now=time.time()+90000)
        self.assertEqual(result["subscription_gaps"], int(hasattr(time, "CLOCK_BOOTTIME")))
