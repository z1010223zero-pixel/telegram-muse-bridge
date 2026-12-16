import asyncio
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent / "wechat-bridge"))
from burst import BurstMerger


class BurstMergerTests(unittest.IsolatedAsyncioTestCase):
    async def test_coalesces_one_burst_into_one_turn(self):
        merger = BurstMerger(window_sec=0.02)
        first = asyncio.create_task(merger.add("chat", "one"))
        await asyncio.sleep(0)
        results = await asyncio.gather(
            first,
            merger.add("chat", "two"),
            merger.add("chat", "three"),
        )
        self.assertEqual(results[0], ["one", "two", "three"])
        self.assertEqual(results[1:], [[], []])
        await merger.close()

    async def test_zero_window_does_not_merge(self):
        merger = BurstMerger(window_sec=0)
        self.assertEqual(await merger.add("chat", "one"), ["one"])
        self.assertEqual(await merger.add("chat", "two"), ["two"])
        await merger.close()

    async def test_max_items_flushes_without_waiting_for_timer(self):
        merger = BurstMerger(window_sec=60, max_items=2)
        first = asyncio.create_task(merger.add("chat", "one"))
        await asyncio.sleep(0)
        second = await merger.add("chat", "two")
        self.assertEqual(second, [])
        self.assertEqual(await asyncio.wait_for(first, 0.2), ["one", "two"])
        await merger.close()

    async def test_close_flushes_pending_batch(self):
        merger = BurstMerger(window_sec=60)
        pending = asyncio.create_task(merger.add("chat", "one"))
        await asyncio.sleep(0)
        await merger.close()
        self.assertEqual(await asyncio.wait_for(pending, 0.2), ["one"])

    async def test_independent_chats_do_not_mix(self):
        merger = BurstMerger(window_sec=0.02)
        first = asyncio.create_task(merger.add("a", 1))
        second = asyncio.create_task(merger.add("b", 2))
        await asyncio.sleep(0)
        self.assertEqual(await asyncio.gather(first, second), [[1], [2]])
        await merger.close()


if __name__ == "__main__":
    unittest.main()
