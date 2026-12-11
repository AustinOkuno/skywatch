"""Short rolling health history for the in-app "System health" view.

Holds the last ``window_s`` seconds (default 10 minutes) in ``bucket_s``-second
buckets (default 10 s) in a bounded ring buffer. Pure logic: no I/O, no
``now()`` — the clock is injected, so tests and replays are deterministic.

The service's existing cumulative counters (per-source ``messages_total``,
pipeline outcome counters) are *sampled* periodically with :meth:`sample`; the
difference since the previous sample is added to the bucket the sample falls in.
Gauges (WebSocket clients, writer queue depth) are recorded at each sample.
Ingest-to-broadcast lag is the only per-event input (:meth:`record_lag`); each
bucket keeps a bounded, seeded reservoir of lag samples for its p50/p99.

Status changes (:meth:`note_status`) give each source a ``status_since`` so the
view can show uptime ("connected for 12 min").
"""

from __future__ import annotations

import math
import random
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

Clock = Callable[[], datetime]

OUTCOMES = ("new", "updated", "late", "duplicate", "rejected")


@dataclass(frozen=True, slots=True)
class CounterSample:
    """Cumulative counters and current gauges read from the service."""

    messages: Mapping[str, int]
    outcomes: Mapping[str, int]
    ws_clients: int
    writer_queue_depth: int


@dataclass(slots=True)
class Bucket:
    index: int  # floor(epoch seconds / bucket_s)
    messages: dict[str, int] = field(default_factory=dict)
    outcomes: dict[str, int] = field(default_factory=lambda: dict.fromkeys(OUTCOMES, 0))
    lags: list[float] = field(default_factory=list)  # reservoir, seconds
    lag_count: int = 0  # every lag recorded in this bucket
    ws_clients: int | None = None  # last sampled
    writer_queue_depth: int | None = None  # max sampled


def quantile(sorted_values: list[float], q: float) -> float:
    """Nearest-rank quantile of an ascending, non-empty list."""
    rank = max(1, math.ceil(q * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat().replace("+00:00", "Z")


class HealthHistory:
    def __init__(
        self,
        clock: Clock,
        *,
        bucket_s: float = 10.0,
        window_s: float = 600.0,
        max_lag_samples: int = 512,
        seed: int = 0,
    ) -> None:
        if bucket_s <= 0 or window_s < bucket_s:
            raise ValueError("need 0 < bucket_s <= window_s")
        self.clock = clock
        self.bucket_s = bucket_s
        self.window_s = window_s
        self.max_buckets = math.ceil(window_s / bucket_s)
        self.max_lag_samples = max_lag_samples
        self.started_at = clock()
        self._rand = random.Random(f"{seed}:health-lag")
        self._buckets: deque[Bucket] = deque(maxlen=self.max_buckets)
        self._last: CounterSample | None = None
        self._status_since: dict[str, tuple[str, datetime]] = {}

    # ------------------------------------------------------------------ ring
    def _index(self, t: datetime) -> int:
        return math.floor(t.timestamp() / self.bucket_s)

    def _current(self, now: datetime) -> Bucket:
        """The bucket for ``now``, appending empty buckets for any gap.

        A clock that goes backwards keeps using the newest bucket.
        """
        idx = self._index(now)
        if not self._buckets:
            self._buckets.append(Bucket(idx))
            return self._buckets[-1]
        last = self._buckets[-1].index
        if idx <= last:
            return self._buckets[-1]
        first_new = max(last + 1, idx - self.max_buckets + 1)
        for i in range(first_new, idx + 1):
            self._buckets.append(Bucket(i))  # deque(maxlen) drops the oldest
        return self._buckets[-1]

    def __len__(self) -> int:
        return len(self._buckets)

    # ------------------------------------------------------------------ inputs
    def record_lag(self, seconds: float) -> None:
        """One ingest-to-broadcast latency (seconds). Reservoir-sampled per bucket."""
        if not math.isfinite(seconds) or seconds < 0:
            return
        b = self._current(self.clock())
        b.lag_count += 1
        if len(b.lags) < self.max_lag_samples:
            b.lags.append(seconds)
        else:
            j = self._rand.randrange(b.lag_count)
            if j < self.max_lag_samples:
                b.lags[j] = seconds

    def sample(self, s: CounterSample) -> None:
        """Add counter deltas since the previous sample to the current bucket.

        The first sample is a baseline only (totals since process start are not
        attributed to one bucket). A counter that went down (restart) counts
        from zero.
        """
        b = self._current(self.clock())
        prev = self._last
        self._last = s
        b.ws_clients = s.ws_clients
        b.writer_queue_depth = max(b.writer_queue_depth or 0, s.writer_queue_depth)
        if prev is None:
            return
        for name, total in s.messages.items():
            d = _delta(prev.messages.get(name, 0), total)
            b.messages[name] = b.messages.get(name, 0) + d
        for name in OUTCOMES:
            b.outcomes[name] += _delta(prev.outcomes.get(name, 0), s.outcomes.get(name, 0))

    def note_status(self, name: str, status: str, at: datetime) -> None:
        """Remember when ``name`` entered ``status`` (ignored if unchanged)."""
        cur = self._status_since.get(name)
        if cur is None or cur[0] != status:
            self._status_since[name] = (status, at)

    def status_since(self, name: str, status: str) -> datetime | None:
        cur = self._status_since.get(name)
        return cur[1] if cur is not None and cur[0] == status else None

    # ------------------------------------------------------------------ output
    def series(self) -> list[dict[str, Any]]:
        """Oldest-first buckets within the window, ending at the current one."""
        now = self.clock()
        self._current(now)  # so a quiet period shows as empty buckets
        out: list[dict[str, Any]] = []
        for b in self._buckets:
            start = datetime.fromtimestamp(b.index * self.bucket_s, UTC)
            span = min(self.bucket_s, max((now - start).total_seconds(), 0.0))
            lags = sorted(b.lags)
            out.append(
                {
                    "start": _iso(start),
                    "seconds": round(span, 3),
                    "messages": dict(sorted(b.messages.items())),
                    "messages_per_s": {
                        k: round(v / span, 3) if span > 0 else 0.0
                        for k, v in sorted(b.messages.items())
                    },
                    "outcomes": dict(b.outcomes),
                    "lag_p50_ms": round(quantile(lags, 0.5) * 1000, 3) if lags else None,
                    "lag_p99_ms": round(quantile(lags, 0.99) * 1000, 3) if lags else None,
                    "lag_samples": b.lag_count,
                    "ws_clients": b.ws_clients,
                    "writer_queue_depth": b.writer_queue_depth,
                }
            )
        return out

    def source_row(self, health: Mapping[str, Any]) -> dict[str, Any]:
        """``GET /api/sources`` row plus ``status_since`` and ``uptime_s``."""
        now = self.clock()
        since = self.status_since(str(health["name"]), str(health["status"]))
        connected = health["status"] == "connected"
        return {
            **health,
            "status_since": _iso(since) if since is not None else None,
            "uptime_s": (
                round(max((now - since).total_seconds(), 0.0), 1)
                if connected and since is not None
                else None
            ),
        }

    def summary(self, sources: list[Mapping[str, Any]]) -> dict[str, Any]:
        now = self.clock()
        return {
            "now": _iso(now),
            "started_at": _iso(self.started_at),
            "uptime_s": round(max((now - self.started_at).total_seconds(), 0.0), 1),
            "bucket_s": self.bucket_s,
            "window_s": self.window_s,
            "buckets": self.series(),
            "sources": [self.source_row(h) for h in sources],
        }


def _delta(prev: int, cur: int) -> int:
    return cur - prev if cur >= prev else cur
