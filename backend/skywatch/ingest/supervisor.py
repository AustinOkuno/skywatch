"""Keeps one :class:`~skywatch.ingest.base.Source` running forever.

The supervisor pulls raw messages from ``source.stream()``, parses them with
``source.parse()`` and hands each ``(raw, observations)`` pair to an async
``sink`` as an :class:`IngestBatch`. The raw message is included so a recorder
can persist exactly what upstream sent; the observations feed the live
pipeline.

When the stream raises (or ends) it reconnects with exponential backoff plus
jitter. The failure counter resets once a connection has stayed up for
``healthy_after_s``. :meth:`SourceSupervisor.health` returns a snapshot at any
time; ``on_health`` (optional) is awaited whenever the status changes.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from skywatch.ingest.base import RawMessage, Source
from skywatch.ingest.common import Sleep
from skywatch.models import Observation

log = logging.getLogger(__name__)


class SourceStatus(StrEnum):
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    DOWN = "down"
    DISABLED = "disabled"


@dataclass(frozen=True, slots=True)
class SourceHealth:
    """Snapshot matching ``GET /api/sources`` in docs/API.md."""

    name: str
    status: SourceStatus
    last_message_at: datetime | None = None
    messages_total: int = 0
    parse_errors: int = 0
    reconnects: int = 0
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status.value,
            "last_message_at": (
                self.last_message_at.isoformat().replace("+00:00", "Z")
                if self.last_message_at is not None
                else None
            ),
            "messages_total": self.messages_total,
            "parse_errors": self.parse_errors,
            "reconnects": self.reconnects,
            "last_error": self.last_error,
        }

    @classmethod
    def disabled(cls, name: str, reason: str) -> SourceHealth:
        return cls(name=name, status=SourceStatus.DISABLED, last_error=reason)


@dataclass(frozen=True, slots=True)
class IngestBatch:
    """One raw upstream message and the observations parsed from it."""

    raw: RawMessage
    observations: tuple[Observation, ...]


Sink = Callable[[IngestBatch], Awaitable[None]]
HealthCallback = Callable[[SourceHealth], Awaitable[None]]


def queue_sink(queue: asyncio.Queue[IngestBatch]) -> Sink:
    """A sink that puts every batch on ``queue`` (blocks when full = backpressure)."""

    async def put(batch: IngestBatch) -> None:
        await queue.put(batch)

    return put


_MAX_ERROR_LEN = 300


class SourceSupervisor:
    def __init__(
        self,
        source: Source,
        sink: Sink,
        *,
        on_health: HealthCallback | None = None,
        base_delay_s: float = 1.0,
        max_delay_s: float = 60.0,
        healthy_after_s: float = 60.0,
        down_after_failures: int = 5,
        restart_on_eof: bool = True,
        sleep: Sleep = asyncio.sleep,
        rand: Callable[[], float] = random.random,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.source = source
        self._sink = sink
        self._on_health = on_health
        self._base = base_delay_s
        self._cap = max_delay_s
        self._healthy_after = healthy_after_s
        self._down_after = down_after_failures
        self._restart_on_eof = restart_on_eof
        self._sleep = sleep
        self._rand = rand
        self._monotonic = monotonic

        self._status = SourceStatus.RECONNECTING
        self._last_message_at: datetime | None = None
        self._messages_total = 0
        self._parse_exceptions = 0
        self._reconnects = 0
        self._last_error: str | None = None
        self._failures = 0
        # Recent backoff delays, for introspection/tests.
        self.delays: deque[float] = deque(maxlen=32)

    @property
    def name(self) -> str:
        return self.source.name

    def health(self) -> SourceHealth:
        source_errors = getattr(self.source, "parse_errors", 0)
        return SourceHealth(
            name=self.source.name,
            status=self._status,
            last_message_at=self._last_message_at,
            messages_total=self._messages_total,
            parse_errors=self._parse_exceptions
            + (source_errors if isinstance(source_errors, int) else 0),
            reconnects=self._reconnects,
            last_error=self._last_error,
        )

    def backoff_delay(self, failures: int) -> float:
        """Equal-jitter exponential backoff: half fixed, half random, capped."""
        exp = min(self._cap, self._base * 2.0 ** max(failures - 1, 0))
        return exp / 2 + self._rand() * exp / 2

    async def _set_status(self, status: SourceStatus) -> None:
        if status == self._status:
            return
        self._status = status
        if self._on_health is not None:
            try:
                await self._on_health(self.health())
            except Exception:
                log.exception("health callback failed for %s", self.name)

    async def _handle(self, raw: RawMessage) -> None:
        self._messages_total += 1
        self._last_message_at = raw.received_at
        try:
            observations = tuple(self.source.parse(raw))
        except Exception:
            # parse() must not raise; count it so the bug is visible in health.
            self._parse_exceptions += 1
            log.exception("%s.parse raised", self.name)
            observations = ()
        try:
            await self._sink(IngestBatch(raw=raw, observations=observations))
        except Exception:
            log.exception("sink failed for %s", self.name)

    async def _run_once(self) -> tuple[str | None, float | None]:
        """Consume one connection. Returns (error or None on clean EOF, connected_at)."""
        connected_at: float | None = None
        agen = self.source.stream()
        try:
            async for raw in agen:
                if connected_at is None:
                    connected_at = self._monotonic()
                    await self._set_status(SourceStatus.CONNECTED)
                await self._handle(raw)
        except Exception as exc:
            text = f"{type(exc).__name__}: {exc}"
            return text[:_MAX_ERROR_LEN], connected_at
        finally:
            aclose = getattr(agen, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:
                    log.debug("error closing %s stream", self.name, exc_info=True)
        return None, connected_at

    async def run(self) -> None:
        """Run until cancelled (or until EOF when ``restart_on_eof=False``)."""
        try:
            while True:
                error, connected_at = await self._run_once()
                if error is None and not self._restart_on_eof:
                    await self._set_status(SourceStatus.DOWN)
                    return
                self._last_error = error or "stream ended"
                if (
                    connected_at is not None
                    and self._monotonic() - connected_at >= self._healthy_after
                ):
                    self._failures = 0
                self._failures += 1
                log.warning(
                    "%s disconnected (%s); failure %d",
                    self.name,
                    self._last_error,
                    self._failures,
                )
                await self._set_status(
                    SourceStatus.DOWN
                    if self._failures >= self._down_after
                    else SourceStatus.RECONNECTING
                )
                delay = self.backoff_delay(self._failures)
                self.delays.append(delay)
                await self._sleep(delay)
                self._reconnects += 1
        except asyncio.CancelledError:
            self._status = SourceStatus.DOWN
            raise
