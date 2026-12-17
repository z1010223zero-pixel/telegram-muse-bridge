from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Hashable


@dataclass
class _Batch:
    items: list[Any]
    future: asyncio.Future[list[Any]]
    created_at: float
    timer: asyncio.Task[None] | None = None


class BurstMerger:
    def __init__(
        self,
        window_sec: float = 3.0,
        max_items: int = 20,
        *,
        idle_reset: bool = False,
        max_wait_sec: float | None = None,
    ) -> None:
        if window_sec < 0:
            raise ValueError("window_sec must be non-negative")
        if max_items < 1:
            raise ValueError("max_items must be positive")
        if max_wait_sec is not None and max_wait_sec < window_sec:
            raise ValueError("max_wait_sec must be >= window_sec")
        self.window_sec = float(window_sec)
        self.max_items = max_items
        self.idle_reset = bool(idle_reset)
        self.max_wait_sec = (
            float(max_wait_sec)
            if max_wait_sec is not None
            else min(max(self.window_sec * 4.0, self.window_sec), 30.0)
        )
        self._batches: dict[Hashable, _Batch] = {}
        self._lock = asyncio.Lock()

    async def add(self, key: Hashable, item: Any) -> list[Any]:
        if self.window_sec == 0:
            return [item]
        created = False
        async with self._lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            batch = self._batches.get(key)
            if batch is None:
                batch = _Batch(items=[], future=loop.create_future(), created_at=now)
                self._batches[key] = batch
                batch.timer = asyncio.create_task(
                    self._flush_after(key, batch, self.window_sec)
                )
                created = True
            batch.items.append(item)
            if len(batch.items) >= self.max_items:
                self._finish(key, batch)
                return []
            if not created and self.idle_reset:
                remaining_cap = self.max_wait_sec - (now - batch.created_at)
                if remaining_cap <= 0:
                    self._finish(key, batch)
                    return []
                if batch.timer is not None:
                    batch.timer.cancel()
                batch.timer = asyncio.create_task(
                    self._flush_after(key, batch, min(self.window_sec, remaining_cap))
                )
            future = batch.future
        if not created:
            return []
        return await asyncio.shield(future)

    async def _flush_after(
        self, key: Hashable, batch: _Batch, delay_sec: float
    ) -> None:
        try:
            await asyncio.sleep(delay_sec)
        except asyncio.CancelledError:
            return
        async with self._lock:
            if self._batches.get(key) is batch:
                self._finish(key, batch)

    def _finish(self, key: Hashable, batch: _Batch) -> None:
        self._batches.pop(key, None)
        if batch.timer is not None:
            batch.timer.cancel()
        if not batch.future.done():
            batch.future.set_result(list(batch.items))

    async def close(self) -> None:
        async with self._lock:
            batches = list(self._batches.items())
            self._batches.clear()
        for key, batch in batches:
            self._finish(key, batch)
        timers = [batch.timer for _, batch in batches if batch.timer is not None]
        if timers:
            await asyncio.gather(*timers, return_exceptions=True)
