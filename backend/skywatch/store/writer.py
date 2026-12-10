"""Batched, failure-tolerant writer between ingestion and the database.

Ingestion calls :meth:`StoreWriter.offer` (never blocks; drops and counts when the
queue is full) or ``await put`` (backpressure). A background task drains the queue
into batches of up to ``max_batch`` items or whatever arrived within
``flush_interval`` seconds, and writes each batch in one transaction. On a DB
error the batch is retried with exponential backoff up to ``max_retries`` times,
then dropped and counted — the writer itself never crashes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from skywatch.models import Observation

log = logging.getLogger(__name__)


class BatchSink(Protocol):
    async def write_batch(
        self, history: Sequence[Observation], current: Sequence[Observation]
    ) -> object: ...


@dataclass(frozen=True, slots=True)
class WriteItem:
    observation: Observation
    update_current: bool  # False for late observations: history only


@dataclass(slots=True)
class WriterStats:
    enqueued: int = 0
    written: int = 0
    batches: int = 0
    errors: int = 0
    retries: int = 0
    dropped_queue_full: int = 0
    dropped_failed: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "enqueued": self.enqueued,
            "written": self.written,
            "batches": self.batches,
            "errors": self.errors,
            "retries": self.retries,
            "dropped_queue_full": self.dropped_queue_full,
            "dropped_failed": self.dropped_failed,
        }


class StoreWriter:
    def __init__(
        self,
        sink: BatchSink,
        *,
        max_batch: int = 500,
        flush_interval: float = 0.25,
        max_queue: int = 50_000,
        max_retries: int = 5,
        retry_backoff: float = 0.5,
        max_backoff: float = 10.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_batch < 1 or max_queue < 1 or max_retries < 0:
            raise ValueError("max_batch/max_queue must be >= 1 and max_retries >= 0")
        self._sink = sink
        self.max_batch = max_batch
        self.flush_interval = flush_interval
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.max_backoff = max_backoff
        self.stats = WriterStats()
        self._queue: asyncio.Queue[WriteItem] = asyncio.Queue(maxsize=max_queue)
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._monotonic = monotonic
        self._batch_started: float | None = None
        # Optional hook, called with (seconds, ok) after every write_batch attempt
        # (e.g. a Prometheus histogram). Must not raise.
        self.on_attempt: Callable[[float, bool], None] | None = None

    @property
    def running(self) -> bool:
        """The background drain task exists and has not finished."""
        return self._task is not None and not self._task.done()

    def stalled_for(self) -> float:
        """Seconds the batch currently being written (retries included) has been in
        flight; 0 when idle. A large value means the writer is wedged."""
        if self._batch_started is None:
            return 0.0
        return max(0.0, self._monotonic() - self._batch_started)

    @property
    def pending(self) -> int:
        return self._queue.qsize()

    def offer(self, obs: Observation, *, update_current: bool = True) -> bool:
        """Enqueue without blocking. Returns False (and counts) if the queue is full."""
        try:
            self._queue.put_nowait(WriteItem(obs, update_current))
        except asyncio.QueueFull:
            self.stats.dropped_queue_full += 1
            return False
        self.stats.enqueued += 1
        return True

    async def put(self, obs: Observation, *, update_current: bool = True) -> None:
        """Enqueue, waiting for space if the queue is full."""
        await self._queue.put(WriteItem(obs, update_current))
        self.stats.enqueued += 1

    def start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._stopping.clear()
            self._task = asyncio.create_task(self.run(), name="store-writer")
        return self._task

    async def stop(self, drain_timeout: float | None = 10.0) -> None:
        """Flush what is queued, then stop. Cancels if draining exceeds ``drain_timeout``."""
        self._stopping.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(self._task), drain_timeout)
        except TimeoutError:
            log.warning("store writer did not drain within %ss; cancelling", drain_timeout)
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def run(self) -> None:
        while not (self._stopping.is_set() and self._queue.empty()):
            batch = await self._collect()
            if batch:
                await self._write(batch)

    async def _collect(self) -> list[WriteItem]:
        loop = asyncio.get_running_loop()
        batch: list[WriteItem] = []
        deadline = loop.time() + self.flush_interval
        while len(batch) < self.max_batch:
            try:
                batch.append(self._queue.get_nowait())
                continue
            except asyncio.QueueEmpty:
                pass
            remaining = deadline - loop.time()
            if remaining <= 0 or self._stopping.is_set():
                break
            try:
                batch.append(await asyncio.wait_for(self._queue.get(), remaining))
            except TimeoutError:
                break
        return batch

    async def _write(self, batch: list[WriteItem]) -> None:
        history = [i.observation for i in batch]
        current = [i.observation for i in batch if i.update_current]
        self._batch_started = self._monotonic()
        try:
            await self._write_with_retries(batch, history, current)
        finally:
            self._batch_started = None

    def _observe(self, started: float, ok: bool) -> None:
        if self.on_attempt is not None:
            self.on_attempt(time.perf_counter() - started, ok)

    async def _write_with_retries(
        self, batch: list[WriteItem], history: list[Observation], current: list[Observation]
    ) -> None:
        attempt = 0
        while True:
            started = time.perf_counter()
            try:
                await self._sink.write_batch(history, current)
            except Exception:  # any DB/driver error: log, count, retry
                self._observe(started, False)
                self.stats.errors += 1
                if attempt >= self.max_retries:
                    self.stats.dropped_failed += len(batch)
                    log.exception("dropping batch of %d after %d attempts", len(batch), attempt + 1)
                    return
                delay = min(self.retry_backoff * (2**attempt), self.max_backoff)
                attempt += 1
                self.stats.retries += 1
                log.warning(
                    "store write failed (attempt %d/%d), retrying in %.2fs",
                    attempt,
                    self.max_retries + 1,
                    delay,
                    exc_info=True,
                )
                await asyncio.sleep(delay)
            else:
                self._observe(started, True)
                self.stats.batches += 1
                self.stats.written += len(batch)
                return
