"""Receiver coverage statistics for a local ADS-B receiver (pure, no I/O).

Given the antenna location (``RECEIVER_LAT/LON``), :class:`ReceiverCoverage`
keeps, for the local receiver sources only (``sbs``, ``beast``, ``avr`` by
default):

- the farthest position heard in each bearing sector (36 x 10 degrees by
  default), with the aircraft, altitude and time of that record: the classic
  "polar range plot" that shows where the antenna is blocked;
- message and position counts, and their rates over a sliding window.

Everything is driven by the data's own ``received_at`` times plus a ``now``
passed to :meth:`ReceiverCoverage.snapshot`, so replays are deterministic.
Positions farther than ``max_range_km`` (default 600 km, past the radio horizon
of any airliner) are counted as ``ignored_far`` and do not set a record, so a
single bad decode or a spoofed position cannot inflate the plot forever.
Memory is O(sectors + rate window seconds).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from skywatch.geo import haversine_m, initial_bearing_deg
from skywatch.models import Observation

#: Sources that are a local receiver (as opposed to a network aggregator).
RECEIVER_SOURCES = frozenset({"sbs", "beast", "avr"})


@dataclass(slots=True)
class SectorRecord:
    range_m: float
    entity_id: str
    lat: float
    lon: float
    altitude_m: float | None
    at: datetime


class _RateCounter:
    """Events per whole UTC second, kept for the last ``window_s`` seconds."""

    def __init__(self, window_s: int) -> None:
        self.window_s = window_s
        self.total = 0
        self._buckets: deque[list[int]] = deque()  # [epoch_second, count], ascending

    def add(self, at: datetime) -> None:
        self.total += 1
        sec = int(at.timestamp())
        if self._buckets and self._buckets[-1][0] == sec:
            self._buckets[-1][1] += 1
            return
        if self._buckets and sec < self._buckets[-1][0]:
            # Out of order (late message): count it in the newest bucket it fits.
            for b in reversed(self._buckets):
                if b[0] <= sec:
                    b[1] += 1
                    return
            return  # older than everything we keep: total only
        self._buckets.append([sec, 1])
        self._prune(sec)

    def _prune(self, now_sec: int) -> None:
        while self._buckets and self._buckets[0][0] <= now_sec - self.window_s:
            self._buckets.popleft()

    def rate(self, now: datetime) -> float:
        now_sec = int(now.timestamp())
        self._prune(now_sec)
        n = sum(c for s, c in self._buckets if s <= now_sec)
        return n / self.window_s


class ReceiverCoverage:
    """Max range per bearing sector and message rate for one receiver."""

    def __init__(
        self,
        receiver: tuple[float, float],
        *,
        sources: Iterable[str] = RECEIVER_SOURCES,
        sectors: int = 36,
        max_range_km: float = 600.0,
        rate_window_s: int = 60,
    ) -> None:
        if sectors < 1 or 360 % sectors:
            raise ValueError("sectors must divide 360")
        if rate_window_s < 1:
            raise ValueError("rate_window_s must be >= 1")
        self.receiver = receiver
        self.sources = frozenset(sources)
        self.sector_deg = 360 // sectors
        self.max_range_m = max_range_km * 1000.0
        self._sectors: list[SectorRecord | None] = [None] * sectors
        self._sector_counts = [0] * sectors
        self._messages = _RateCounter(rate_window_s)
        self._positions = _RateCounter(rate_window_s)
        self.ignored_far = 0
        self.last_message_at: datetime | None = None

    def accepts(self, source: str) -> bool:
        return source in self.sources

    def sector_of(self, bearing_deg: float) -> int:
        return int(bearing_deg // self.sector_deg) % len(self._sectors)

    def observe_message(self, source: str, received_at: datetime) -> None:
        """Count one raw message (any type: ident, velocity, position...)."""
        if not self.accepts(source):
            return
        self._messages.add(received_at)
        if self.last_message_at is None or received_at > self.last_message_at:
            self.last_message_at = received_at

    def observe(self, obs: Observation) -> None:
        """Account for one decoded position from a receiver source."""
        if not self.accepts(obs.source):
            return
        lat0, lon0 = self.receiver
        range_m = haversine_m(lat0, lon0, obs.lat, obs.lon)
        if range_m > self.max_range_m:
            self.ignored_far += 1
            return
        self._positions.add(obs.received_at)
        i = self.sector_of(initial_bearing_deg(lat0, lon0, obs.lat, obs.lon))
        self._sector_counts[i] += 1
        rec = self._sectors[i]
        if rec is None or range_m > rec.range_m:
            self._sectors[i] = SectorRecord(
                range_m=range_m,
                entity_id=obs.entity_id,
                lat=obs.lat,
                lon=obs.lon,
                altitude_m=obs.altitude_m,
                at=obs.received_at,
            )

    @property
    def messages_total(self) -> int:
        return self._messages.total

    @property
    def positions_total(self) -> int:
        return self._positions.total

    @property
    def max_range_m_overall(self) -> float:
        return max((r.range_m for r in self._sectors if r is not None), default=0.0)

    def sector_ranges(self) -> list[float]:
        """Max range (m) per sector, 0 where nothing was heard."""
        return [r.range_m if r is not None else 0.0 for r in self._sectors]

    def messages_per_s(self, now: datetime) -> float:
        return self._messages.rate(now)

    def positions_per_s(self, now: datetime) -> float:
        return self._positions.rate(now)

    def snapshot(self, now: datetime) -> dict[str, Any]:
        """JSON-ready summary (see ``GET /api/receiver/coverage`` in docs/API.md).

        The receiver location is deliberately *not* included: the API must not
        hand out the operator's home coordinates. Each sector carries the
        position of its record aircraft (already public via ``/api/tracks``), so
        a client can draw the coverage outline without knowing the antenna site.
        """
        sectors = []
        for i, rec in enumerate(self._sectors):
            item: dict[str, Any] = {
                "bearing_from_deg": i * self.sector_deg,
                "bearing_to_deg": (i + 1) * self.sector_deg,
                "positions": self._sector_counts[i],
                "max_range_m": None,
                "entity_id": None,
                "lat": None,
                "lon": None,
                "altitude_m": None,
                "at": None,
            }
            if rec is not None:
                item.update(
                    max_range_m=round(rec.range_m, 1),
                    entity_id=rec.entity_id,
                    lat=rec.lat,
                    lon=rec.lon,
                    altitude_m=rec.altitude_m,
                    at=rec.at.astimezone(UTC).isoformat(),
                )
            sectors.append(item)
        return {
            "sources": sorted(self.sources),
            "sector_deg": self.sector_deg,
            "rate_window_s": self._messages.window_s,
            "messages_total": self.messages_total,
            "positions_total": self.positions_total,
            "ignored_far": self.ignored_far,
            "messages_per_s": round(self.messages_per_s(now), 3),
            "positions_per_s": round(self.positions_per_s(now), 3),
            "max_range_m": round(self.max_range_m_overall, 1),
            "last_message_at": (
                self.last_message_at.astimezone(UTC).isoformat() if self.last_message_at else None
            ),
            "sectors": sectors,
        }
