"""Rolling health history (pure ring buffer) and GET /api/health/summary."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from datetime import datetime, timedelta

import pytest

from skywatch.health import OUTCOMES, CounterSample, HealthHistory, quantile
from skywatch.ingest.base import RawMessage
from skywatch.ingest.registry import SourceEntry
from skywatch.models import Observation
from skywatch.service import TrackingService
from tests.fakes import FakeRepo
from tests.test_observability import make_client
from tests.traffic_helpers import T0, make_obs


class Clock:
    def __init__(self, t: datetime = T0) -> None:
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


def sample(
    msgs: dict[str, int], *, new: int = 0, dup: int = 0, ws: int = 0, q: int = 0
) -> CounterSample:
    return CounterSample(
        messages=msgs,
        outcomes={"new": new, "updated": 0, "late": 0, "duplicate": dup, "rejected": 0},
        ws_clients=ws,
        writer_queue_depth=q,
    )


def test_first_sample_is_baseline_then_deltas_go_to_current_bucket() -> None:
    clock = Clock()
    h = HealthHistory(clock, bucket_s=10, window_s=60)
    h.sample(sample({"opensky": 1000}, new=500))  # totals since start: baseline only
    clock.advance(4)
    h.sample(sample({"opensky": 1040}, new=510, dup=3, ws=2, q=7))
    clock.advance(4)
    h.sample(sample({"opensky": 1060, "ais": 5}, new=512, dup=3, ws=1, q=2))
    [b] = h.series()
    assert b["start"] == "2026-12-01T12:00:00Z"
    assert b["messages"] == {"ais": 5, "opensky": 60}
    assert b["seconds"] == 8  # partial current bucket
    assert b["messages_per_s"] == {"ais": 0.625, "opensky": 7.5}
    assert b["outcomes"] == {"new": 12, "updated": 0, "late": 0, "duplicate": 3, "rejected": 0}
    assert b["ws_clients"] == 1  # last sampled
    assert b["writer_queue_depth"] == 7  # max sampled
    assert b["lag_p50_ms"] is None and b["lag_samples"] == 0


def test_ring_is_bounded_and_gaps_are_empty_buckets() -> None:
    clock = Clock()
    h = HealthHistory(clock, bucket_s=10, window_s=60)
    h.sample(sample({"s": 0}))
    for i in range(1, 20):
        clock.advance(10)
        h.sample(sample({"s": i * 10}))
    assert len(h) == 6
    series = h.series()
    assert [b["messages"]["s"] for b in series] == [10] * 6
    assert series[-1]["start"] == "2026-12-01T12:03:10Z"

    clock.advance(35)  # quiet: no samples for 3.5 buckets
    series = h.series()
    assert len(series) == 6
    assert [b["ws_clients"] for b in series[-3:]] == [None, None, None]
    assert all(b["messages"] == {} for b in series[-3:])

    clock.advance(3600)  # far past the window: still bounded, all empty
    assert len(h.series()) == 6


def test_clock_going_backwards_uses_newest_bucket_and_counter_reset_counts_from_zero() -> None:
    clock = Clock()
    h = HealthHistory(clock, bucket_s=10, window_s=60)
    h.sample(sample({"s": 100}))
    clock.advance(-30)
    h.sample(sample({"s": 4}))  # counter restarted: 4 new messages, not -96
    [b] = h.series()
    assert b["messages"] == {"s": 4}


def test_lag_quantiles_and_bounded_reservoir() -> None:
    clock = Clock()
    h = HealthHistory(clock, bucket_s=10, window_s=60, max_lag_samples=100)
    for i in range(1, 101):
        h.record_lag(i / 1000)  # 1..100 ms
    h.record_lag(float("nan"))
    h.record_lag(-1.0)
    [b] = h.series()
    assert b["lag_p50_ms"] == 50
    assert b["lag_p99_ms"] == 99
    assert b["lag_samples"] == 100

    clock.advance(10)
    for _ in range(5000):
        h.record_lag(0.002)
    h.record_lag(0.5)
    assert len(h._buckets[-1].lags) == 100
    b = h.series()[-1]
    assert b["lag_samples"] == 5001
    assert b["lag_p50_ms"] == 2


def test_quantile_nearest_rank() -> None:
    assert quantile([1.0], 0.99) == 1.0
    assert quantile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.0
    assert quantile([1.0, 2.0, 3.0, 4.0], 0.99) == 4.0


def test_status_since_and_uptime() -> None:
    clock = Clock()
    h = HealthHistory(clock)
    h.note_status("opensky", "connected", T0)
    clock.advance(30)
    h.note_status("opensky", "connected", clock())  # unchanged: keeps the original time
    row = h.source_row({"name": "opensky", "status": "connected", "reconnects": 2})
    assert row["status_since"] == "2026-12-01T12:00:00Z"
    assert row["uptime_s"] == 30
    assert row["reconnects"] == 2
    h.note_status("opensky", "reconnecting", clock())
    row = h.source_row({"name": "opensky", "status": "reconnecting"})
    assert row["uptime_s"] is None and row["status_since"] == "2026-12-01T12:00:30Z"
    # A status we never saw a transition for (e.g. disabled): unknown.
    assert h.source_row({"name": "ais", "status": "disabled"})["status_since"] is None


def test_invalid_config() -> None:
    with pytest.raises(ValueError):
        HealthHistory(Clock(), bucket_s=10, window_s=5)


def test_outcomes_are_the_documented_set() -> None:
    assert OUTCOMES == ("new", "updated", "late", "duplicate", "rejected")


# --------------------------------------------------------------------- endpoint
class BurstSource:
    """Delivers ``n`` messages (two observations each, one a duplicate), then idles."""

    name = "burst"

    def __init__(self, n: int) -> None:
        self.n = n

    async def stream(self) -> AsyncIterator[RawMessage]:
        for i in range(self.n):
            yield RawMessage(source=self.name, received_at=T0, payload={"i": i})
        await asyncio.Event().wait()

    def parse(self, msg: RawMessage) -> Sequence[Observation]:
        i = int(msg.payload["i"])
        obs = make_obs(t=-30 + i, lon=-98.5 + i * 0.001, source=self.name)
        return (obs, obs)


def test_health_summary_endpoint() -> None:
    clock = Clock()
    service = TrackingService(
        FakeRepo(),  # type: ignore[arg-type]
        [SourceEntry("burst", BurstSource(5)), SourceEntry("ais", None, "no key")],
        clock=clock,
    )
    with make_client(service, start=True) as c:
        deadline = time.monotonic() + 5
        while service.pipeline.stats.received < 10 and time.monotonic() < deadline:
            time.sleep(0.01)
        clock.advance(5)
        resp = c.get("/api/health/summary")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ready"] is True
    assert body["checks"]["database"] == {"ok": True}
    assert body["bucket_s"] == 10 and body["window_s"] == 600
    assert body["uptime_s"] == 5
    [bucket] = body["buckets"]
    assert bucket["messages"] == {"ais": 0, "burst": 5}
    assert bucket["messages_per_s"]["burst"] == 1.0
    assert bucket["outcomes"] == {"new": 1, "updated": 4, "late": 0, "duplicate": 5, "rejected": 0}
    assert bucket["lag_samples"] == 5
    assert bucket["lag_p50_ms"] is not None and bucket["lag_p99_ms"] >= bucket["lag_p50_ms"]
    assert bucket["writer_queue_depth"] is not None
    sources = {s["name"]: s for s in body["sources"]}
    assert sources["burst"]["status"] == "connected"
    assert sources["burst"]["status_since"] == "2026-12-01T12:00:00Z"
    assert sources["burst"]["uptime_s"] == 5
    assert sources["ais"]["status"] == "disabled" and sources["ais"]["uptime_s"] is None
