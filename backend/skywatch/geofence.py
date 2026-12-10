"""Geofence enter/exit detection with hysteresis (pure, no I/O).

Feed accepted observations to :meth:`GeofenceEngine.process` in time order; it
returns the enter/exit events that observation confirms. A transition is only
confirmed after ``confirm_count`` consecutive observations agree on the new side,
so GPS jitter across a fence line does not produce alert spam.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from skywatch.geo import Polygon
from skywatch.models import EntityKind, Observation

GeofenceEventType = Literal["geofence_enter", "geofence_exit"]
FenceId = int | str


@dataclass(frozen=True)
class Geofence:
    id: FenceId
    name: str
    polygon: Sequence[Sequence[float]]
    """Vertices as ``[lon, lat]`` pairs (GeoJSON order)."""
    kinds: frozenset[EntityKind] = frozenset()
    """Entity kinds this fence applies to; empty means all kinds."""
    enabled: bool = True
    shape: Polygon = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "polygon", tuple((float(p[0]), float(p[1])) for p in self.polygon))
        object.__setattr__(self, "shape", Polygon(self.polygon))
        object.__setattr__(self, "kinds", frozenset(EntityKind(k) for k in self.kinds))

    def applies_to(self, kind: EntityKind) -> bool:
        return self.enabled and (not self.kinds or kind in self.kinds)

    def contains(self, lat: float, lon: float) -> bool:
        return self.shape.contains(lon, lat)


@dataclass(frozen=True)
class GeofenceEvent:
    type: GeofenceEventType
    fence: Geofence
    observation: Observation | None
    """The observation that confirmed the transition (None for ``lost`` exits)."""
    track_key: str
    at: datetime
    reason: Literal["crossed", "lost"] = "crossed"


@dataclass(slots=True)
class _FenceState:
    inside: bool = False
    pending: int = 0


@dataclass(slots=True)
class _TrackState:
    last_seen: datetime
    last_obs: Observation
    fences: dict[FenceId, _FenceState] = field(default_factory=dict)


class GeofenceEngine:
    def __init__(self, fences: Iterable[Geofence] = (), confirm_count: int = 2) -> None:
        if confirm_count < 1:
            raise ValueError("confirm_count must be >= 1")
        self.confirm_count = confirm_count
        self._fences: dict[FenceId, Geofence] = {}
        self._tracks: dict[str, _TrackState] = {}
        for f in fences:
            self.upsert_fence(f)

    # -- fence management -------------------------------------------------
    @property
    def fences(self) -> dict[FenceId, Geofence]:
        return dict(self._fences)

    def upsert_fence(self, fence: Geofence) -> None:
        """Add or replace a fence. Track state for it is kept, so a fence edit
        does not re-fire enter events for tracks already inside; the next
        observations re-evaluate against the new shape with normal hysteresis.
        Disabling a fence drops its state silently."""
        self._fences[fence.id] = fence
        if not fence.enabled:
            self._drop_fence_state(fence.id)

    def remove_fence(self, fence_id: FenceId) -> None:
        self._fences.pop(fence_id, None)
        self._drop_fence_state(fence_id)

    def _drop_fence_state(self, fence_id: FenceId) -> None:
        for ts in self._tracks.values():
            ts.fences.pop(fence_id, None)

    # -- tracks -----------------------------------------------------------
    def inside(self, track_key: str) -> set[FenceId]:
        """Fences the track is currently confirmed inside."""
        ts = self._tracks.get(track_key)
        if ts is None:
            return set()
        return {fid for fid, s in ts.fences.items() if s.inside}

    def forget_track(
        self, track_key: str, at: datetime, emit_lost: bool = False
    ) -> list[GeofenceEvent]:
        """Drop a stale track. With ``emit_lost`` an exit event with reason
        ``lost`` is returned for every fence it was confirmed inside."""
        ts = self._tracks.pop(track_key, None)
        if ts is None or not emit_lost:
            return []
        return [
            GeofenceEvent("geofence_exit", self._fences[fid], None, track_key, at, "lost")
            for fid, s in ts.fences.items()
            if s.inside and fid in self._fences
        ]

    def restore(self, obs: Observation) -> None:
        """Seed a track as already confirmed on whichever side of each fence its
        position is (e.g. after a restart), emitting no events. Ignored if the
        engine already has newer state for the track."""
        ts = self._tracks.get(obs.track_key)
        if ts is not None and obs.observed_at <= ts.last_seen:
            return
        ts = _TrackState(last_seen=obs.observed_at, last_obs=obs)
        for fence in self._fences.values():
            if fence.applies_to(obs.kind):
                ts.fences[fence.id] = _FenceState(inside=fence.contains(obs.lat, obs.lon))
        self._tracks[obs.track_key] = ts

    @property
    def track_count(self) -> int:
        return len(self._tracks)

    def process(self, obs: Observation) -> list[GeofenceEvent]:
        key = obs.track_key
        ts = self._tracks.get(key)
        if ts is not None and obs.observed_at <= ts.last_seen:
            return []  # late or duplicate; defensive
        if ts is None:
            ts = _TrackState(last_seen=obs.observed_at, last_obs=obs)
            self._tracks[key] = ts
        ts.last_seen = obs.observed_at
        ts.last_obs = obs

        events: list[GeofenceEvent] = []
        for fence in self._fences.values():
            if not fence.applies_to(obs.kind):
                continue
            state = ts.fences.get(fence.id)
            if state is None:
                state = ts.fences[fence.id] = _FenceState()
            now_inside = fence.contains(obs.lat, obs.lon)
            if now_inside == state.inside:
                state.pending = 0
                continue
            state.pending += 1
            if state.pending >= self.confirm_count:
                state.inside = now_inside
                state.pending = 0
                etype: GeofenceEventType = "geofence_enter" if now_inside else "geofence_exit"
                events.append(GeofenceEvent(etype, fence, obs, key, obs.observed_at))
        return events
