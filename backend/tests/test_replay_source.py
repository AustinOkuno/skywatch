from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from skywatch.ingest.base import RawMessage, Source
from skywatch.models import EntityKind, Observation
from skywatch.replay.rebase import payload_time
from skywatch.replay.source import ReplaySource

FIXTURES = Path(__file__).parent / "fixtures"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class FakeClock:
    """Monotonic clock that only advances when the replay sleeps."""

    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def msgs(offsets: Iterable[float], source: str = "x") -> list[RawMessage]:
    return [RawMessage(source, T0 + timedelta(seconds=o), {"i": i}) for i, o in enumerate(offsets)]


async def collect(src: ReplaySource, limit: int | None = None) -> list[RawMessage]:
    out: list[RawMessage] = []
    async for m in src.stream():
        out.append(m)
        if limit is not None and len(out) >= limit:
            break
    return out


@pytest.mark.parametrize("speed", [1.0, 4.0, 0.5])
async def test_gaps_scaled_by_speed(speed: float) -> None:
    clock = FakeClock()
    times: list[float] = []
    src = ReplaySource(msgs([0, 2, 2, 10, 11]), speed=speed, clock=clock, sleep=clock.sleep)
    async for _ in src.stream():
        times.append(clock.t - 1000.0)
    assert times == pytest.approx([0, 2 / speed, 2 / speed, 10 / speed, 11 / speed])
    assert all(s > 0 for s in clock.sleeps)


async def test_schedule_absorbs_consumer_time() -> None:
    """Time spent by the consumer counts towards the next gap (no drift)."""
    clock = FakeClock()
    src = ReplaySource(msgs([0, 10, 20]), clock=clock, sleep=clock.sleep)
    async for _ in src.stream():
        clock.t += 4.0  # slow consumer
    assert clock.sleeps == pytest.approx([6.0, 6.0])


@pytest.mark.parametrize("speed", [0.0, float("inf")])
async def test_as_fast_as_possible(speed: float) -> None:
    clock = FakeClock()
    src = ReplaySource(msgs(range(0, 5000, 7)), speed=speed, clock=clock, sleep=clock.sleep)
    out = await collect(src)
    assert len(out) == len(range(0, 5000, 7))
    assert clock.sleeps == []


def test_negative_speed_rejected() -> None:
    with pytest.raises(ValueError):
        ReplaySource([], speed=-1)


async def test_loop_repeats_and_keeps_time_moving() -> None:
    clock = FakeClock()
    src = ReplaySource(msgs([0, 5]), loop=True, loop_gap_s=1.0, clock=clock, sleep=clock.sleep)
    times: list[float] = []
    out: list[RawMessage] = []
    async for m in src.stream():
        out.append(m)
        times.append(clock.t - 1000.0)
        if len(out) == 6:
            break
    assert [m.payload["i"] for m in out] == [0, 1, 0, 1, 0, 1]
    assert times == pytest.approx([0, 5, 6, 11, 12, 17])
    # without rebase the payloads/timestamps are the recorded ones
    assert out[2].received_at == T0


async def test_loop_with_rebase_shifts_each_iteration() -> None:
    now = T0 + timedelta(days=30, seconds=0.4)
    src = ReplaySource(msgs([0, 5]), loop=True, speed=0, rebase=True, now=lambda: now)
    out = await collect(src, limit=4)
    base = T0 + timedelta(days=30)
    assert [m.received_at for m in out] == [
        base,
        base + timedelta(seconds=5),
        base + timedelta(seconds=6),
        base + timedelta(seconds=11),
    ]


async def test_rebase_makes_fixture_look_live_consistently() -> None:
    now = datetime(2027, 3, 1, 8, 30, 0, tzinfo=UTC)
    orig = await collect(ReplaySource(FIXTURES / "replay" / "small.jsonl", speed=0))
    src = ReplaySource(FIXTURES / "replay" / "small.jsonl", speed=0, rebase=True, now=lambda: now)
    out = await collect(src)
    assert len(out) == len(orig) == 10
    assert abs((out[0].received_at - now).total_seconds()) <= 0.5
    shift = out[0].received_at - orig[0].received_at
    assert shift.total_seconds() == int(shift.total_seconds())
    for a, b in zip(orig, out, strict=True):
        assert b.source == a.source
        assert b.received_at - a.received_at == shift
        pa, pb = payload_time(a), payload_time(b)
        assert pa is not None and pb is not None
        assert pb - pa == shift
    assert src.read_stats.truncated == 1 and src.read_stats.corrupt == 1


def _fake_parser(msg: RawMessage) -> Iterable[Observation]:
    yield Observation(
        source=msg.source,
        kind=EntityKind.AIRCRAFT,
        entity_id="abc123",
        observed_at=msg.received_at,
        received_at=msg.received_at,
        lat=29.5,
        lon=-98.5,
    )


def _broken_parser(msg: RawMessage) -> Iterable[Observation]:
    raise KeyError("boom")


def test_parse_delegates_by_source_and_never_raises() -> None:
    src = ReplaySource([], {"opensky": _fake_parser, "sbs": _broken_parser})
    m = RawMessage("opensky", T0, {})
    obs = list(src.parse(m))
    assert len(obs) == 1 and obs[0].source == "opensky"
    assert list(src.parse(RawMessage("sbs", T0, ""))) == []
    assert src.parse_errors == 1
    assert list(src.parse(RawMessage("unknown", T0, {}))) == []


def test_satisfies_source_protocol() -> None:
    src: Source = ReplaySource([])
    assert src.name == "replay"


async def test_full_fixture_replays_fast() -> None:
    src = ReplaySource(FIXTURES / "texas_sample.jsonl", speed=0)
    out = await collect(src)
    assert len(out) > 1000
    assert src.read_stats.corrupt == 0 and src.read_stats.truncated == 0
    assert all(a.received_at <= b.received_at for a, b in zip(out, out[1:], strict=False))
