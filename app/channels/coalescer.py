"""Channel-neutral per-session inbound message coalescing (idle debounce & busy queue)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Generic, TypeVar

from .base import normalize_session_key

logger = logging.getLogger(__name__)

T = TypeVar("T")
R = TypeVar("R")


@dataclass
class _PendingEntry(Generic[T, R]):
    item: T
    future: asyncio.Future[R]


@dataclass
class _SessionBucket(Generic[T, R]):
    pending: deque[_PendingEntry[T, R]] = field(default_factory=deque)
    running: bool = False
    first_pending_at: float | None = None
    has_media_in_window: bool = False
    timer_task: asyncio.Task[None] | None = None
    runner_task: asyncio.Task[None] | None = None


class InboundCoalescer(Generic[T, R]):
    """Coalesce rapid idle bursts and busy-period follow-ups per canonical Session Key."""

    def __init__(
        self,
        *,
        handler: Callable[[str, list[T]], Awaitable[R]],
        cancelled_result: Callable[[], R],
        text_debounce_ms: int = 800,
        media_debounce_ms: int = 1500,
        max_wait_ms: int = 8000,
        max_batch_size: int = 20,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._handler = handler
        self._cancelled_result = cancelled_result
        self.text_debounce_ms = max(0, int(text_debounce_ms))
        self.media_debounce_ms = max(0, int(media_debounce_ms))
        self.max_wait_ms = max(0, int(max_wait_ms))
        self.max_batch_size = max(1, int(max_batch_size))
        self._clock = clock
        self._buckets: dict[str, _SessionBucket[T, R]] = {}

    async def submit(self, session_key: str, item: T, *, is_media: bool = False) -> R:
        """Enqueue an inbound item for `session_key` and await the merged turn outcome."""
        key = normalize_session_key(session_key)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[R] = loop.create_future()
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _SessionBucket()
            self._buckets[key] = bucket

        bucket.pending.append(_PendingEntry(item=item, future=future))
        if not bucket.running:
            now = self._clock()
            if bucket.first_pending_at is None:
                bucket.first_pending_at = now
            if is_media:
                bucket.has_media_in_window = True

            debounce_ms = (
                max(self.text_debounce_ms, self.media_debounce_ms)
                if bucket.has_media_in_window
                else self.text_debounce_ms
            )

            if len(bucket.pending) >= self.max_batch_size or debounce_ms <= 0:
                self._cancel_timer(bucket)
                self._ensure_runner(key, bucket)
            else:
                debounce_s = debounce_ms / 1000.0
                if self.max_wait_ms > 0:
                    deadline = bucket.first_pending_at + (self.max_wait_ms / 1000.0)
                    remaining_cap = max(0.0, deadline - now)
                    delay = min(debounce_s, remaining_cap)
                else:
                    delay = debounce_s

                self._cancel_timer(bucket)
                if delay <= 0.0:
                    self._ensure_runner(key, bucket)
                else:
                    bucket.timer_task = asyncio.create_task(
                        self._timer_fire(key, delay),
                        name=f"coalesce-timer-{key}",
                    )

        return await future

    @staticmethod
    def _cancel_timer(bucket: _SessionBucket[T, R]) -> None:
        timer = bucket.timer_task
        bucket.timer_task = None
        if timer is not None and not timer.done():
            timer.cancel()

    async def _timer_fire(self, key: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        bucket = self._buckets.get(key)
        if bucket is None:
            return
        if bucket.timer_task is asyncio.current_task():
            bucket.timer_task = None
        if bucket.pending and not bucket.running:
            self._ensure_runner(key, bucket)

    def _ensure_runner(self, key: str, bucket: _SessionBucket[T, R]) -> None:
        if bucket.running or bucket.runner_task is not None:
            return
        bucket.running = True
        bucket.runner_task = asyncio.create_task(
            self._drain_loop(key, bucket),
            name=f"coalesce-drain-{key}",
        )

    async def _drain_loop(self, key: str, bucket: _SessionBucket[T, R]) -> None:
        try:
            while bucket.pending:
                batch: list[_PendingEntry[T, R]] = []
                while bucket.pending and len(batch) < self.max_batch_size:
                    batch.append(bucket.pending.popleft())
                bucket.first_pending_at = None
                bucket.has_media_in_window = False
                items = [entry.item for entry in batch]
                try:
                    result = await self._handler(key, items)
                except asyncio.CancelledError:
                    for entry in batch:
                        if not entry.future.done():
                            entry.future.cancel()
                    raise
                except Exception as exc:
                    delivered_error = False
                    for entry in batch:
                        if not entry.future.done():
                            entry.future.set_exception(exc)
                            delivered_error = True
                    if not delivered_error:
                        logger.exception("Coalesced batch handler failed for session %s", key)
                else:
                    for entry in batch:
                        if not entry.future.done():
                            entry.future.set_result(result)
        finally:
            bucket.running = False
            if bucket.runner_task is asyncio.current_task():
                bucket.runner_task = None
            if not bucket.pending and bucket.timer_task is None:
                self._buckets.pop(key, None)

    def clear_pending(self, session_key: str) -> int:
        """Cancel idle debounce timers and drop queued entries for `session_key`."""
        key = normalize_session_key(session_key)
        bucket = self._buckets.get(key)
        if bucket is None:
            return 0
        self._cancel_timer(bucket)
        bucket.first_pending_at = None
        bucket.has_media_in_window = False
        cleared = 0
        while bucket.pending:
            entry = bucket.pending.popleft()
            cleared += 1
            if not entry.future.done():
                entry.future.set_result(self._cancelled_result())
        if not bucket.running and bucket.runner_task is None:
            self._buckets.pop(key, None)
        return cleared

    async def shutdown(self) -> None:
        """Cancel all timers, resolve pending futures, and stop active drain tasks."""
        tasks: list[asyncio.Task[None]] = []
        for key in list(self._buckets):
            bucket = self._buckets.get(key)
            if bucket is None:
                continue
            if bucket.timer_task is not None and not bucket.timer_task.done():
                tasks.append(bucket.timer_task)
            self.clear_pending(key)
            if bucket.runner_task is not None and not bucket.runner_task.done():
                bucket.runner_task.cancel()
                tasks.append(bucket.runner_task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._buckets.clear()
