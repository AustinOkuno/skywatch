"""Replay a recording as if it were a live :class:`~skywatch.ingest.base.Source`."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from skywatch.ingest.base import RawMessage
from skywatch.models import Observation
from skywatch.replay.rebase import rebase_message
from skywatch.replay.recorder import ReadStats, read_recording

log = logging.getLogger(__name__)

Parser = Callable[[RawMessage], Iterable[Observation]]
Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]

# In as-fast-as-possible mode, yield to the event loop this often.
_FAST_YIELD_EVERY = 500


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ReplaySource:
    """Stream a recording, preserving inter-arrival gaps scaled by ``speed``.

    - ``speed``: 1.0 = real time, 10.0 = ten times faster; ``0`` or ``inf`` =
      as fast as possible (no sleeping).
    - ``loop``: restart from the beginning when the recording ends. Pass
      ``loop_gap_s`` of recording time between iterations.
    - ``rebase``: shift ``received_at`` and payload timestamps so the first
      message lands at ``now()`` when the stream starts. Later loop iterations
      are shifted further by the recording span so time keeps moving forward.
      The shift is a whole number of seconds and is constant within an
      iteration, so relative timing (and implied speeds) are preserved; with
      ``speed != 1`` the timestamps therefore drift away from the wall clock.
    - ``clock``/``sleep``/``now``: injectable for tests.

    ``parse`` delegates to ``parsers[msg.source]`` so the real adapters'
    parsers can be reused without this module importing them. Unknown sources
    and parser exceptions yield no observations.
    """

    def __init__(
        self,
        recording: str | Path | Iterable[RawMessage],
        parsers: Mapping[str, Parser] | None = None,
        *,
        speed: float = 1.0,
        loop: bool = False,
        loop_gap_s: float = 1.0,
        rebase: bool = False,
        name: str = "replay",
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        if speed < 0 or math.isnan(speed):
            raise ValueError("speed must be >= 0")
        self.name = name
        self.parsers: dict[str, Parser] = dict(parsers or {})
        self.speed = speed
        self.loop = loop
        self.loop_gap_s = loop_gap_s
        self.rebase = rebase
        self._clock = clock
        self._sleep = sleep
        self._now = now
        self._path: Path | None
        self._messages: list[RawMessage] | None
        if isinstance(recording, str | Path):
            self._path = Path(recording)
            self._messages = None
        else:
            self._path = None
            self._messages = list(recording)
        self.read_stats = ReadStats()
        self.messages_emitted = 0
        self.parse_errors = 0

    @property
    def as_fast_as_possible(self) -> bool:
        return self.speed == 0 or math.isinf(self.speed)

    def _iter_once(self) -> Iterator[RawMessage]:
        if self._messages is not None:
            return iter(self._messages)
        assert self._path is not None
        self.read_stats = ReadStats()
        return read_recording(self._path, self.read_stats)

    async def stream(self) -> AsyncIterator[RawMessage]:
        wall_start = self._clock()
        t0: datetime | None = None  # recording time of the very first message
        offset_s = 0.0  # recording-time offset of the current loop iteration
        base_shift: timedelta | None = None
        iteration = 0
        while True:
            first_in_iter: datetime | None = None
            last_in_iter: datetime | None = None
            for msg in self._iter_once():
                if t0 is None:
                    t0 = msg.received_at
                if first_in_iter is None:
                    first_in_iter = msg.received_at
                last_in_iter = msg.received_at
                elapsed_rec = offset_s + (msg.received_at - t0).total_seconds()
                if self.as_fast_as_possible:
                    if self.messages_emitted % _FAST_YIELD_EVERY == _FAST_YIELD_EVERY - 1:
                        await asyncio.sleep(0)
                else:
                    delay = wall_start + elapsed_rec / self.speed - self._clock()
                    if delay > 0:
                        await self._sleep(delay)
                out = msg
                if self.rebase:
                    if base_shift is None:
                        base_shift = timedelta(seconds=round((self._now() - t0).total_seconds()))
                    shift = base_shift + timedelta(seconds=round(offset_s))
                    out = rebase_message(msg, shift)
                self.messages_emitted += 1
                yield out
            if not self.loop or first_in_iter is None or last_in_iter is None:
                return
            iteration += 1
            span = (last_in_iter - first_in_iter).total_seconds()
            # Whole seconds so rebased integer epoch fields stay consistent.
            offset_s += math.ceil(span + self.loop_gap_s)
            log.info("replay %s: starting loop iteration %d", self.name, iteration)

    def parse(self, msg: RawMessage) -> Iterable[Observation]:
        parser = self.parsers.get(msg.source)
        if parser is None:
            return []
        try:
            return list(parser(msg))
        except Exception as exc:  # contract: never raise on bad data
            self.parse_errors += 1
            log.debug("parser for %s failed: %s", msg.source, exc)
            return []
