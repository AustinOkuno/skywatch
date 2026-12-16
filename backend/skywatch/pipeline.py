"""Pure track pipeline: decide what to do with each incoming observation.

No I/O and no wall clock: every decision depends only on the observation itself
and on the ``now`` passed to :meth:`TrackPipeline.expire`, so live ingestion and
replay produce identical results.

Per observation, in order:

1. **future** — ``observed_at`` more than ``future_skew`` ahead of ``received_at``
   (bad transponder clock / parser bug) → rejected.
2. **too old** — ``observed_at`` more than ``horizon`` behind the newest accepted
   ``observed_at`` seen so far (the watermark) → rejected.
3. **duplicate** — same ``track_key`` and ``observed_at`` as a recently seen
   observation, from any source → dropped.
4. **late** — older than the track's latest ``observed_at`` → kept as history but
   does not move the current position.
5. otherwise **new** / **updated** → becomes the track's current state.

Memory is bounded: each track remembers at most ``dedupe_window`` recent
timestamps, and at most ``max_tracks`` tracks are remembered (LRU eviction).
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from types import MappingProxyType

from skywatch.models import EntityKind, Observation

DEFAULT_STALE_WINDOWS: Mapping[EntityKind, timedelta] = MappingProxyType(
    {
        EntityKind.AIRCRAFT: timedelta(seconds=60),
        EntityKind.VESSEL: timedelta(minutes=10),
    }
)
# Extra stale-window allowance for sources whose positions routinely arrive old:
# OpenSky is polled every 30 s and its positions are already 1-15 s old, so a
# 60 s aircraft window would expire tracks after one missed poll; Open Waters
# relays US AIS (via AISHub) about a minute behind.
DEFAULT_SOURCE_DELAYS: Mapping[str, timedelta] = MappingProxyType(
    {
        "opensky": timedelta(seconds=60),
        "openwaters": timedelta(minutes=3),
    }
)


def stale_window(
    kind: EntityKind,
    source: str,
    windows: Mapping[EntityKind, timedelta] = DEFAULT_STALE_WINDOWS,
    source_delays: Mapping[str, timedelta] = DEFAULT_SOURCE_DELAYS,
) -> timedelta:
    """How old a track's latest position may get before the track is stale."""
    return windows[kind] + source_delays.get(source, timedelta(0))


class Outcome(StrEnum):
    NEW = "new"
    UPDATED = "updated"
    LATE = "late"
    DUPLICATE = "duplicate"
    REJECTED = "rejected"


class RejectReason(StrEnum):
    FUTURE = "future"
    TOO_OLD = "too_old"


@dataclass(frozen=True, slots=True)
class PipelineResult:
    outcome: Outcome
    track_key: str
    reason: RejectReason | None = None

    @property
    def accepted(self) -> bool:
        """Should be stored as history (new, updated or late)."""
        return self.outcome in (Outcome.NEW, Outcome.UPDATED, Outcome.LATE)

    @property
    def is_current(self) -> bool:
        """Became the track's current state (new or updated)."""
        return self.outcome in (Outcome.NEW, Outcome.UPDATED)


@dataclass(frozen=True, slots=True)
class PipelineConfig:
    horizon: timedelta = timedelta(minutes=10)
    future_skew: timedelta = timedelta(seconds=30)
    stale_windows: Mapping[EntityKind, timedelta] = DEFAULT_STALE_WINDOWS
    source_delays: Mapping[str, timedelta] = DEFAULT_SOURCE_DELAYS
    dedupe_window: int = 64
    max_tracks: int = 50_000

    def __post_init__(self) -> None:
        if self.dedupe_window < 1 or self.max_tracks < 1:
            raise ValueError("dedupe_window and max_tracks must be >= 1")
        missing = set(EntityKind) - set(self.stale_windows)
        if missing:
            raise ValueError(f"stale_windows missing kinds: {sorted(missing)}")


@dataclass(slots=True)
class PipelineStats:
    received: int = 0
    new: int = 0
    updated: int = 0
    late: int = 0
    duplicate: int = 0
    rejected_future: int = 0
    rejected_too_old: int = 0
    expired: int = 0
    evicted: int = 0

    @property
    def rejected(self) -> int:
        return self.rejected_future + self.rejected_too_old

    def as_dict(self) -> dict[str, int]:
        return {
            "received": self.received,
            "new": self.new,
            "updated": self.updated,
            "late": self.late,
            "duplicate": self.duplicate,
            "rejected": self.rejected,
            "rejected_future": self.rejected_future,
            "rejected_too_old": self.rejected_too_old,
            "expired": self.expired,
            "evicted": self.evicted,
        }


@dataclass(slots=True)
class _TrackMemory:
    latest: datetime
    recent: deque[datetime] = field(default_factory=deque)


class TrackPipeline:
    def __init__(self, config: PipelineConfig | None = None) -> None:
        self.config = config or PipelineConfig()
        self.stats = PipelineStats()
        self._current: dict[str, Observation] = {}
        self._memory: OrderedDict[str, _TrackMemory] = OrderedDict()
        self._watermark: datetime | None = None
        # Tracks dropped from current state by LRU eviction, reported by the next
        # expire() so callers can release per-track state (geofences, integrity).
        self._evicted: list[str] = []

    # -- queries -------------------------------------------------------------
    @property
    def watermark(self) -> datetime | None:
        """Newest accepted ``observed_at`` across all tracks."""
        return self._watermark

    def current(self) -> dict[str, Observation]:
        """Snapshot of current state, keyed by track_key."""
        return dict(self._current)

    def get(self, track_key: str) -> Observation | None:
        return self._current.get(track_key)

    def __len__(self) -> int:
        return len(self._current)

    @property
    def remembered_tracks(self) -> int:
        return len(self._memory)

    # -- processing ----------------------------------------------------------
    def process(self, obs: Observation) -> PipelineResult:
        cfg = self.config
        key = obs.track_key
        self.stats.received += 1

        if obs.observed_at - obs.received_at > cfg.future_skew:
            self.stats.rejected_future += 1
            return PipelineResult(Outcome.REJECTED, key, RejectReason.FUTURE)

        if self._watermark is not None and obs.observed_at < self._watermark - cfg.horizon:
            self.stats.rejected_too_old += 1
            return PipelineResult(Outcome.REJECTED, key, RejectReason.TOO_OLD)

        mem = self._memory.get(key)
        if mem is not None:
            self._memory.move_to_end(key)
            if obs.observed_at in mem.recent:
                self.stats.duplicate += 1
                return PipelineResult(Outcome.DUPLICATE, key)
            mem.recent.append(obs.observed_at)
            if len(mem.recent) > cfg.dedupe_window:
                mem.recent.popleft()
        else:
            mem = _TrackMemory(latest=obs.observed_at, recent=deque([obs.observed_at]))
            self._memory[key] = mem
            while len(self._memory) > cfg.max_tracks:
                evicted, _ = self._memory.popitem(last=False)
                if self._current.pop(evicted, None) is not None:
                    self._evicted.append(evicted)
                self.stats.evicted += 1

        if self._watermark is None or obs.observed_at > self._watermark:
            self._watermark = obs.observed_at

        # Late relative to everything we have seen for this track, even if the track
        # has since expired from current state (so stragglers can't resurrect it).
        if obs.observed_at < mem.latest:
            self.stats.late += 1
            return PipelineResult(Outcome.LATE, key)

        mem.latest = obs.observed_at
        is_new = key not in self._current
        self._current[key] = obs
        if is_new:
            self.stats.new += 1
            return PipelineResult(Outcome.NEW, key)
        self.stats.updated += 1
        return PipelineResult(Outcome.UPDATED, key)

    def restore(self, observations: Iterable[Observation]) -> int:
        """Seed current state, e.g. from the database after a restart.

        Each observation becomes its track's current state (and is remembered for
        dedupe) unless the pipeline already knows something as new or newer.
        Stats are not touched: nothing was received. Returns tracks restored.
        """
        restored = 0
        for obs in observations:
            key = obs.track_key
            mem = self._memory.get(key)
            if mem is not None and obs.observed_at <= mem.latest:
                continue
            if mem is None:
                mem = self._memory[key] = _TrackMemory(latest=obs.observed_at)
            mem.latest = obs.observed_at
            mem.recent.append(obs.observed_at)
            if len(mem.recent) > self.config.dedupe_window:
                mem.recent.popleft()
            self._memory.move_to_end(key)
            self._current[key] = obs
            if self._watermark is None or obs.observed_at > self._watermark:
                self._watermark = obs.observed_at
            restored += 1
            while len(self._memory) > self.config.max_tracks:
                evicted, _ = self._memory.popitem(last=False)
                if self._current.pop(evicted, None) is not None:
                    self._evicted.append(evicted)
        return restored

    def expire(self, now: datetime) -> list[str]:
        """Remove and return tracks whose latest observation is older than their
        kind's stale window, plus tracks LRU-evicted since the last call (each
        reported once, unless it has come back since). Also forgets dedupe
        memory that can no longer matter."""
        windows = self.config.stale_windows
        delays = self.config.source_delays
        gone = [
            key
            for key, obs in self._current.items()
            if now - obs.observed_at > stale_window(obs.kind, obs.source, windows, delays)
        ]
        for key in gone:
            del self._current[key]
        self.stats.expired += len(gone)
        evicted = [k for k in dict.fromkeys(self._evicted) if k not in self._current]
        self._evicted.clear()
        gone.extend(k for k in evicted if k not in gone)

        longest = max(windows.values()) + max(delays.values(), default=timedelta(0))
        forget_before = now - max(self.config.horizon, longest)
        # Forgetting is only safe once every straggler for the track would be
        # rejected as too old anyway, i.e. its latest is behind watermark - horizon.
        # The watermark (data time) can lag ``now`` (quiet feeds, replay speed != 1);
        # judging by wall clock alone let a late straggler resurrect a track at an
        # older position than it had already shown.
        if self._watermark is not None:
            forget_before = min(forget_before, self._watermark - self.config.horizon)
        for key in [k for k, m in self._memory.items() if m.latest < forget_before]:
            if key not in self._current:
                del self._memory[key]
        return gone
