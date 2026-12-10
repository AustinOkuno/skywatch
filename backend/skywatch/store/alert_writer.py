"""Alert persistence off the ingest path.

Ingestion calls :meth:`AlertWriter.offer`, which never awaits the database. A
background task inserts each alert and then publishes it with its database id,
so the id a WebSocket client sees is the same one ``/api/alerts`` returns (the
frontend merges the two by id). The insert normally takes milliseconds, so the
broadcast follows at once; a slow database delays only the alert, never ingest.

If the insert fails or times out, or the bounded queue is full, the alert is
still published at once with a unique negative placeholder id, and counted.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from skywatch.schemas import Alert
from skywatch.store.repository import AlertCreate

log = logging.getLogger(__name__)


class AlertSink(Protocol):
    async def insert_alert(self, alert: AlertCreate) -> Alert: ...


@dataclass(slots=True)
class AlertWriterStats:
    queued: int = 0
    persisted: int = 0
    failed: int = 0  # insert raised or timed out
    overflow: int = 0  # queue full: published unsaved

    def as_dict(self) -> dict[str, int]:
        return {
            "queued": self.queued,
            "persisted": self.persisted,
            "failed": self.failed,
            "overflow": self.overflow,
        }


class AlertWriter:
    def __init__(
        self,
        sink: AlertSink,
        publish: Callable[[Alert], None],
        *,
        clock: Callable[[], datetime],
        max_queue: int = 1000,
        insert_timeout: float = 5.0,
    ) -> None:
        if max_queue < 1:
            raise ValueError("max_queue must be >= 1")
        self._sink = sink
        self._publish = publish
        self._clock = clock
        self.insert_timeout = insert_timeout
        self.stats = AlertWriterStats()
        self._queue: asyncio.Queue[AlertCreate] = asyncio.Queue(maxsize=max_queue)
        self._task: asyncio.Task[None] | None = None
        self._next_placeholder = 0

    @property
    def pending(self) -> int:
        return self._queue.qsize()

    def offer(self, alert: AlertCreate) -> None:
        """Queue for persistence; never blocks. A full queue publishes unsaved."""
        try:
            self._queue.put_nowait(alert)
        except asyncio.QueueFull:
            self.stats.overflow += 1
            log.warning("alert queue full; publishing alert without saving it")
            self._publish(self._placeholder(alert))
            return
        self.stats.queued += 1

    def _placeholder(self, alert: AlertCreate) -> Alert:
        self._next_placeholder -= 1
        return Alert(
            id=self._next_placeholder,
            type=alert.type,
            severity=alert.severity,
            track_key=alert.track_key,
            geofence_id=alert.geofence_id,
            rule=alert.rule,
            message=alert.message,
            lat=alert.lat,
            lon=alert.lon,
            created_at=alert.created_at or self._clock(),
        )

    async def _handle(self, alert: AlertCreate) -> None:
        try:
            stored = await asyncio.wait_for(self._sink.insert_alert(alert), self.insert_timeout)
        except Exception:  # DB down, slow or erroring: the alert must still go out
            self.stats.failed += 1
            log.exception("failed to persist alert")
            stored = self._placeholder(alert)
        else:
            self.stats.persisted += 1
        self._publish(stored)

    async def run(self) -> None:
        while True:
            alert = await self._queue.get()
            try:
                await self._handle(alert)
            finally:
                self._queue.task_done()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="alert-writer")

    async def flush(self) -> None:
        """Persist and publish everything queued so far."""
        if self._task is not None and not self._task.done():
            await self._queue.join()
            return
        while not self._queue.empty():  # not started (tests, one-shot tools)
            alert = self._queue.get_nowait()
            try:
                await self._handle(alert)
            finally:
                self._queue.task_done()

    async def stop(self, drain_timeout: float = 10.0) -> None:
        try:
            await asyncio.wait_for(self.flush(), drain_timeout)
        except TimeoutError:
            log.warning(
                "alert writer did not drain within %ss; %d unsaved", drain_timeout, self.pending
            )
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
