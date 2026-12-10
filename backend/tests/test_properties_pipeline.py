"""Property tests: TrackPipeline under arbitrary duplicate / reorder / delay
interleavings of a ground-truth stream.

A ground-truth stream has strictly increasing ``observed_at`` per track. Each
point is delivered one or more times (possibly by different sources), each copy
after its own delay, and the copies are fed to the pipeline in delivery order.
A small reference model states what *should* happen; the pipeline must agree.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from hypothesis import given
from hypothesis import strategies as st

from skywatch.models import EntityKind, Observation
from skywatch.pipeline import Outcome, PipelineConfig, TrackPipeline
from tests.traffic_helpers import T0

KEYS = ["a1", "a2", "a3", "v1"]


@dataclass(frozen=True)
class Delivery:
    obs: Observation
    deliver_at: float  # seconds after T0
    seq: int  # tie-breaker that keeps hypothesis' order for equal delivery times


def _obs(entity: str, t: int, delay: float, source: str, future: bool) -> Observation:
    kind = EntityKind.VESSEL if entity.startswith("v") else EntityKind.AIRCRAFT
    at = T0 + timedelta(seconds=t)
    received = at - timedelta(seconds=120) if future else at + timedelta(seconds=delay)
    # Position encodes (entity, t) so "current" can be checked by value.
    return Observation(
        source=source,
        kind=kind,
        entity_id=entity,
        observed_at=at,
        received_at=received,
        lat=29.0 + t / 10_000.0,
        lon=-98.0 - KEYS.index(entity) / 10.0,
    )


@st.composite
def deliveries(draw: st.DrawFn, max_delay: int = 120, allow_future: bool = True) -> list[Delivery]:
    out: list[Delivery] = []
    seq = 0
    for entity in draw(st.lists(st.sampled_from(KEYS), min_size=1, max_size=4, unique=True)):
        steps = draw(st.lists(st.integers(1, 30), min_size=1, max_size=25))
        t = draw(st.integers(0, 60))
        for step in steps:
            t += step
            copies = draw(st.integers(1, 3))
            for _ in range(copies):
                delay = draw(st.integers(0, max_delay))
                source = draw(st.sampled_from(["opensky", "sbs", "aisstream"]))
                future = allow_future and draw(st.integers(0, 40)) == 0
                out.append(Delivery(_obs(entity, t, delay, source, future), t + delay, seq))
                seq += 1
    out.sort(key=lambda d: (d.deliver_at, d.seq))
    return out


class Reference:
    """What the pipeline should do, written as plainly as possible."""

    def __init__(self, cfg: PipelineConfig) -> None:
        self.cfg = cfg
        self.accepted: set[tuple[str, object]] = set()
        self.latest: dict[str, Observation] = {}
        self.watermark = None

    def expect(self, o: Observation) -> Outcome:
        if o.observed_at - o.received_at > self.cfg.future_skew:
            return Outcome.REJECTED
        if self.watermark is not None and o.observed_at < self.watermark - self.cfg.horizon:
            return Outcome.REJECTED
        pair = (o.track_key, o.observed_at)
        if pair in self.accepted:
            return Outcome.DUPLICATE
        self.accepted.add(pair)
        if self.watermark is None or o.observed_at > self.watermark:
            self.watermark = o.observed_at
        prev = self.latest.get(o.track_key)
        if prev is not None and o.observed_at < prev.observed_at:
            return Outcome.LATE
        self.latest[o.track_key] = o
        return Outcome.NEW if prev is None else Outcome.UPDATED


CFG = PipelineConfig(horizon=timedelta(seconds=90), dedupe_window=1000, max_tracks=1000)


@given(deliveries())
def test_pipeline_matches_reference_under_any_interleaving(stream: list[Delivery]) -> None:
    pipe = TrackPipeline(CFG)
    ref = Reference(CFG)
    accepted: list[tuple[str, object]] = []
    seen_current: dict[str, object] = {}
    for d in stream:
        expected = ref.expect(d.obs)
        result = pipe.process(d.obs)
        assert result.outcome == expected, d
        if result.accepted:
            accepted.append((d.obs.track_key, d.obs.observed_at))
        # Current position never regresses for any track.
        for key, cur in pipe.current().items():
            prev = seen_current.get(key)
            assert prev is None or cur.observed_at >= prev  # type: ignore[operator]
            seen_current[key] = cur.observed_at

    # Each distinct (track, observed_at) accepted at most once; duplicates never.
    assert len(accepted) == len(set(accepted))
    # Every pair whose first copy arrived within the horizon was accepted.
    assert set(accepted) == ref.accepted
    # Current = newest accepted observation per track (by value, not just time).
    assert pipe.current() == ref.latest
    # Stats add up.
    s = pipe.stats
    assert s.received == len(stream)
    assert s.new + s.updated + s.late + s.duplicate + s.rejected == s.received
    assert s.new == len(ref.latest)


@given(
    deliveries(max_delay=40),
    st.integers(1, 3),
    st.integers(1, 4),
)
def test_memory_bounds_hold_for_any_stream(
    stream: list[Delivery], max_tracks: int, dedupe_window: int
) -> None:
    cfg = PipelineConfig(max_tracks=max_tracks, dedupe_window=dedupe_window)
    pipe = TrackPipeline(cfg)
    for d in stream:
        pipe.process(d.obs)
        assert pipe.remembered_tracks <= max_tracks
        assert len(pipe) <= max_tracks
        assert all(len(m.recent) <= dedupe_window for m in pipe._memory.values())
        assert set(pipe.current()) <= set(pipe._memory)
    s = pipe.stats
    assert s.new + s.updated + s.late + s.duplicate + s.rejected == s.received == len(stream)


@given(deliveries(max_delay=60, allow_future=False), st.integers(1, 30), st.integers(0, 900))
def test_expiry_never_lets_a_straggler_regress_a_track(
    stream: list[Delivery], expire_every: int, clock_lead: int
) -> None:
    """With expiry interleaved, a track that comes back is never placed at a
    position older than one it already showed. ``clock_lead`` lets the wall
    clock run ahead of the data (all feeds quiet for a while)."""
    pipe = TrackPipeline(PipelineConfig(horizon=timedelta(seconds=90)))
    shown: dict[str, object] = {}
    for i, d in enumerate(stream):
        if i % expire_every == 0:
            pipe.expire(T0 + timedelta(seconds=d.deliver_at + clock_lead))
        result = pipe.process(d.obs)
        if result.is_current:
            prev = shown.get(d.obs.track_key)
            assert prev is None or d.obs.observed_at > prev  # type: ignore[operator]
            shown[d.obs.track_key] = d.obs.observed_at
