"""Streaming, rule-based track-integrity detectors (pure, no I/O, no wall clock).

Feed observations to :meth:`IntegrityEngine.process` in arrival order and call
:meth:`IntegrityEngine.tick` periodically with the current time; both return
:class:`IntegrityEvent` lists. All thresholds live in :class:`RulesConfig`, a
pydantic model that can be loaded from a dict/JSON so recorded data can be
replayed against alternative configs ("what-if" mode).

Per-track multi-hypothesis tracking
-----------------------------------
Each track keeps up to ``duplicate_id.max_branches`` *branches* (position
hypotheses). A new point is attached to the most recent branch it is physically
reachable from. If none is reachable, that is a ``position_jump`` and the point
starts a new branch. If the point attaches to an older branch while the newest
one is still live and both have >= ``min_branch_points`` points, two objects are
interleaving under one ID: ``duplicate_id``. A single teleport outlier therefore
yields one ``position_jump`` and no duplicate alarm, and a cloned transponder
yields one ``position_jump`` plus one ``duplicate_id`` (not a jump per message).
"""

from __future__ import annotations

import math
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from skywatch.geo import destination_point, haversine_m, heading_delta_deg
from skywatch.models import EntityKind, Observation

Severity = Literal["info", "warning", "critical"]
DetailValue = float | int | str | bool | None

RULE_NAMES = (
    "position_jump",
    "duplicate_id",
    "kinematic_inconsistency",
    "altitude_implausible",
    "spoofing_cluster",
    "silent_receiver",
)


@dataclass(frozen=True)
class IntegrityEvent:
    rule: str
    severity: Severity
    track_key: str
    """Track key, or ``source:<name>`` for source-level rules."""
    observed_at: datetime
    message: str
    details: dict[str, DetailValue] = field(default_factory=dict)


# --------------------------------------------------------------------------- config
class _RuleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = True
    cooldown_s: float = Field(default=0.0, ge=0)


class PositionJumpConfig(_RuleConfig):
    aircraft_max_speed_mps: float = Field(default=350.0, gt=0)
    vessel_max_speed_mps: float = Field(default=30.0, gt=0)
    aircraft_slack_m: float = Field(default=2000.0, ge=0)
    """Distance always considered reachable (absorbs position noise at tiny dt)."""
    vessel_slack_m: float = Field(default=300.0, ge=0)
    severity: Severity = "warning"

    def max_speed(self, kind: EntityKind) -> float:
        if kind is EntityKind.AIRCRAFT:
            return self.aircraft_max_speed_mps
        return self.vessel_max_speed_mps

    def slack(self, kind: EntityKind) -> float:
        return self.aircraft_slack_m if kind is EntityKind.AIRCRAFT else self.vessel_slack_m


class DuplicateIdConfig(_RuleConfig):
    cooldown_s: float = Field(default=120.0, ge=0)
    window_s: float = Field(default=60.0, gt=0)
    """The competing branch must have been updated this recently."""
    min_branch_points: int = Field(default=2, ge=1)
    branch_ttl_s: float = Field(default=120.0, gt=0)
    max_branches: int = Field(default=3, ge=2)
    severity: Severity = "critical"


class KinematicConfig(_RuleConfig):
    min_dt_s: float = Field(default=2.0, ge=0)
    max_dt_s: float = Field(default=60.0, gt=0)
    """Skip speed comparison over longer gaps (path may have curved)."""
    aircraft_speed_abs_tol_mps: float = 40.0
    vessel_speed_abs_tol_mps: float = 4.0
    speed_rel_tol: float = Field(default=0.5, gt=0)
    aircraft_max_accel_mps2: float = 10.0
    vessel_max_accel_mps2: float = 0.5
    aircraft_max_turn_rate_dps: float = 10.0
    vessel_max_turn_rate_dps: float = 10.0
    aircraft_turn_min_speed_mps: float = 30.0
    vessel_turn_min_speed_mps: float = 2.0
    heading_abs_tol_deg: float = 20.0
    maneuver_turn_deg: float = Field(default=30.0, gt=0)
    """Track change between two samples above which the path between them is treated
    as curved: the straight-line (chord) distance is then only a lower bound on the
    distance flown, so only an implied speed *above* the reported one is inconsistent."""
    severity: Severity = "warning"

    def abs_tol(self, kind: EntityKind) -> float:
        if kind is EntityKind.AIRCRAFT:
            return self.aircraft_speed_abs_tol_mps
        return self.vessel_speed_abs_tol_mps

    def max_accel(self, kind: EntityKind) -> float:
        if kind is EntityKind.AIRCRAFT:
            return self.aircraft_max_accel_mps2
        return self.vessel_max_accel_mps2

    def max_turn(self, kind: EntityKind) -> float:
        if kind is EntityKind.AIRCRAFT:
            return self.aircraft_max_turn_rate_dps
        return self.vessel_max_turn_rate_dps

    def turn_min_speed(self, kind: EntityKind) -> float:
        if kind is EntityKind.AIRCRAFT:
            return self.aircraft_turn_min_speed_mps
        return self.vessel_turn_min_speed_mps


class AltitudeConfig(_RuleConfig):
    min_altitude_m: float = -500.0
    max_altitude_m: float = 20000.0
    max_vertical_rate_mps: float = Field(default=50.0, gt=0)
    slack_m: float = Field(default=150.0, ge=0)
    severity: Severity = "warning"


class SpoofClusterConfig(_RuleConfig):
    cooldown_s: float = Field(default=60.0, ge=0)
    radius_m: float = Field(default=100.0, gt=0)
    time_window_s: float = Field(default=5.0, gt=0)
    max_speed_diff_mps: float = 5.0
    max_heading_diff_deg: float = 15.0
    min_ids: int = Field(default=3, ge=2)
    min_speed_mps: float = 5.0
    """Ignore slow/stationary objects (moored ships, parked aircraft cluster legitimately)."""
    severity: Severity = "critical"


class SilentReceiverConfig(_RuleConfig):
    expected_interval_s: dict[str, float] = Field(default_factory=dict)
    """Known per-source cadence; otherwise learned as an EWMA of arrival gaps."""
    silence_factor: float = Field(default=10.0, gt=0)
    min_silence_s: float = Field(default=60.0, ge=0)
    ewma_alpha: float = Field(default=0.05, gt=0, le=1)
    min_messages: int = Field(default=20, ge=1)
    batch_gap_s: float = Field(default=1.0, ge=0)
    """Arrival gaps at least this long separate *deliveries* (a poll, a relayed batch)."""
    batch_silence_factor: float = Field(default=3.0, gt=0)
    """Silence must also exceed this many typical delivery gaps. Batched sources (OpenSky
    polls every 30 s, Open Waters relays US data about once a minute) deliver many rows at
    one instant, so the per-row EWMA is near 0 and would alarm on one slow batch."""
    require_active_peer: bool = True
    severity: Severity = "warning"


class RulesConfig(BaseModel):
    """All rule thresholds. ``RulesConfig.model_validate(dict)`` or
    ``model_validate_json(text)``; unknown keys are rejected to catch typos."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    position_jump: PositionJumpConfig = PositionJumpConfig()
    duplicate_id: DuplicateIdConfig = DuplicateIdConfig()
    kinematic_inconsistency: KinematicConfig = KinematicConfig()
    altitude_implausible: AltitudeConfig = AltitudeConfig()
    spoofing_cluster: SpoofClusterConfig = SpoofClusterConfig()
    silent_receiver: SilentReceiverConfig = SilentReceiverConfig()
    max_tracks: int = Field(default=100_000, ge=1)
    """LRU bound on per-track state."""


# --------------------------------------------------------------------------- state
@dataclass(slots=True)
class _RefValue:
    """Last trusted value of a scalar (speed, altitude) with outlier memory.

    A flagged value does not become the reference, so a single spike produces
    one alarm (not a second one on recovery). If the next value agrees with the
    flagged one, the step was real and is adopted silently."""

    value: float | None = None
    at: datetime | None = None
    suspect: float | None = None
    suspect_at: datetime | None = None


@dataclass(slots=True)
class _Branch:
    last: Observation
    points: int = 1
    speed: _RefValue = field(default_factory=_RefValue)
    alt: _RefValue = field(default_factory=_RefValue)


@dataclass(slots=True)
class _TrackState:
    branches: list[_Branch]
    """Ordered oldest-updated first; ``branches[-1]`` is the primary."""
    last_seen: datetime
    last_fired: dict[str, datetime] = field(default_factory=dict)


def _dt(a: datetime, b: datetime) -> float:
    return (b - a).total_seconds()


def _check_ref(
    ref: _RefValue, value: float, at: datetime, limit_rate: float, slack: float
) -> tuple[bool, float]:
    """Return (flag, rate_vs_reference) and update ``ref``."""
    if ref.value is None or ref.at is None:
        ref.value, ref.at = value, at
        return False, 0.0
    dt = max(_dt(ref.at, at), 1e-3)
    delta = abs(value - ref.value)
    rate = delta / dt
    if delta <= slack or rate <= limit_rate:
        ref.value, ref.at, ref.suspect, ref.suspect_at = value, at, None, None
        return False, rate
    if ref.suspect is not None and ref.suspect_at is not None:
        sdt = max(_dt(ref.suspect_at, at), 1e-3)
        sdelta = abs(value - ref.suspect)
        if sdelta <= slack or sdelta / sdt <= limit_rate:
            # Two consecutive values agree on the new level: adopt it.
            ref.value, ref.at, ref.suspect, ref.suspect_at = value, at, None, None
            return False, rate
    ref.suspect, ref.suspect_at = value, at
    return True, rate


# --------------------------------------------------------------------------- engine
class _SpoofIndex:
    """Latest moving position per track in a coarse lat/lon grid."""

    CELL_DEG = 0.01  # ~1.1 km, larger than any sensible radius_m

    def __init__(self) -> None:
        self._latest: dict[str, tuple[tuple[int, int], Observation]] = {}
        self._cells: dict[tuple[int, int], set[str]] = {}

    def _cell(self, o: Observation) -> tuple[int, int]:
        return (math.floor(o.lat / self.CELL_DEG), math.floor(o.lon / self.CELL_DEG))

    def update(self, o: Observation) -> None:
        self.remove(o.track_key)
        c = self._cell(o)
        self._latest[o.track_key] = (c, o)
        self._cells.setdefault(c, set()).add(o.track_key)

    def remove(self, key: str) -> None:
        prev = self._latest.pop(key, None)
        if prev is not None:
            members = self._cells.get(prev[0])
            if members is not None:
                members.discard(key)
                if not members:
                    del self._cells[prev[0]]

    def neighbours(self, o: Observation) -> list[Observation]:
        cy, cx = self._cell(o)
        out: list[Observation] = []
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for key in self._cells.get((cy + dy, cx + dx), ()):
                    if key != o.track_key:
                        out.append(self._latest[key][1])
        return out

    def prune(self, before: datetime) -> None:
        for key in [k for k, (_, o) in self._latest.items() if o.observed_at < before]:
            self.remove(key)

    def __len__(self) -> int:
        return len(self._latest)


@dataclass(slots=True)
class _SourceState:
    last_at: datetime
    count: int = 1
    ewma_gap_s: float | None = None
    ewma_batch_gap_s: float | None = None
    alarmed: bool = False


class IntegrityEngine:
    def __init__(self, config: RulesConfig | None = None) -> None:
        self.config = config or RulesConfig()
        self._tracks: OrderedDict[str, _TrackState] = OrderedDict()
        self._spoof = _SpoofIndex()
        self._sources: dict[str, _SourceState] = {}
        self._spoof_fired: dict[str, datetime] = {}

    # -- bookkeeping ------------------------------------------------------
    @property
    def track_count(self) -> int:
        return len(self._tracks)

    def forget(self, track_key: str) -> None:
        self._tracks.pop(track_key, None)
        self._spoof.remove(track_key)
        self._spoof_fired.pop(track_key, None)

    def prune(self, now: datetime, max_age_s: float = 600.0) -> None:
        """Drop state for tracks not seen for ``max_age_s``."""
        cutoff = now - timedelta(seconds=max_age_s)
        for key in [k for k, s in self._tracks.items() if s.last_seen < cutoff]:
            self.forget(key)
        self._spoof.prune(cutoff)

    def _cooled(self, st: _TrackState, rule: str, at: datetime, cooldown_s: float) -> bool:
        last = st.last_fired.get(rule)
        if last is not None and _dt(last, at) < cooldown_s:
            return False
        st.last_fired[rule] = at
        return True

    # -- main entry points -------------------------------------------------
    def process(self, obs: Observation) -> list[IntegrityEvent]:
        events: list[IntegrityEvent] = []
        self._observe_source(obs)
        st = self._tracks.get(obs.track_key)
        if st is not None and obs.observed_at <= st.last_seen:
            return events  # late/duplicate message: ignore defensively
        events.extend(self._track_rules(obs, st))
        events.extend(self._spoof_rule(obs))
        return events

    def tick(self, now: datetime) -> list[IntegrityEvent]:
        """Source-level checks that fire on silence; call regularly."""
        cfg = self.config.silent_receiver
        if not cfg.enabled:
            return []
        silent: list[tuple[str, _SourceState, float, float]] = []
        active = 0
        for name, s in self._sources.items():
            threshold = self._silence_threshold(name, s)
            if threshold is None:
                continue
            gap = _dt(s.last_at, now)
            if gap > threshold:
                if not s.alarmed:
                    silent.append((name, s, gap, threshold))
            else:
                active += 1
        if cfg.require_active_peer and active == 0:
            return []
        events = []
        for name, s, gap, threshold in silent:
            s.alarmed = True
            events.append(
                IntegrityEvent(
                    "silent_receiver",
                    cfg.severity,
                    f"source:{name}",
                    now,
                    f"Source {name} silent for {gap:.0f}s while other sources deliver",
                    {"silence_s": round(gap, 1), "threshold_s": round(threshold, 1)},
                )
            )
        return events

    # -- silent receiver -------------------------------------------------------
    def _silence_threshold(self, name: str, s: _SourceState) -> float | None:
        cfg = self.config.silent_receiver
        cadence = cfg.expected_interval_s.get(name)
        if cadence is None:
            if s.count < cfg.min_messages or s.ewma_gap_s is None:
                return None
            cadence = s.ewma_gap_s
        batch = cfg.batch_silence_factor * (s.ewma_batch_gap_s or 0.0)
        return max(cfg.min_silence_s, cfg.silence_factor * cadence, batch)

    def _observe_source(self, obs: Observation) -> None:
        s = self._sources.get(obs.source)
        at = obs.received_at
        if s is None:
            self._sources[obs.source] = _SourceState(last_at=at)
            return
        gap = max(0.0, _dt(s.last_at, at))
        alpha = self.config.silent_receiver.ewma_alpha
        s.ewma_gap_s = gap if s.ewma_gap_s is None else (1 - alpha) * s.ewma_gap_s + alpha * gap
        if gap >= self.config.silent_receiver.batch_gap_s:
            b = s.ewma_batch_gap_s
            # Faster learning than the per-row EWMA: deliveries are rare events.
            s.ewma_batch_gap_s = gap if b is None else 0.8 * b + 0.2 * gap
        s.count += 1
        if at > s.last_at:
            s.last_at = at
        s.alarmed = False

    # -- per-track rules -----------------------------------------------------
    def _track_rules(self, obs: Observation, st: _TrackState | None) -> list[IntegrityEvent]:
        cfg = self.config
        key = obs.track_key
        t = obs.observed_at
        events: list[IntegrityEvent] = []
        if obs.kind is EntityKind.AIRCRAFT and obs.altitude_m is not None:
            ac = cfg.altitude_implausible
            if ac.enabled and not ac.min_altitude_m <= obs.altitude_m <= ac.max_altitude_m:
                events.append(
                    IntegrityEvent(
                        "altitude_implausible",
                        "critical",
                        key,
                        t,
                        f"Altitude {obs.altitude_m:.0f} m outside plausible range",
                        {"altitude_m": obs.altitude_m},
                    )
                )

        if st is None:
            st = _TrackState(branches=[_Branch(obs)], last_seen=t)
            self._init_refs(st.branches[0], obs)
            self._tracks[key] = st
            while len(self._tracks) > cfg.max_tracks:
                self.forget(next(iter(self._tracks)))
            return events
        self._tracks.move_to_end(key)
        st.last_seen = t

        dup = cfg.duplicate_id
        ttl = timedelta(seconds=dup.branch_ttl_s)
        st.branches = [b for b in st.branches if t - b.last.observed_at <= ttl]
        if not st.branches:
            st.branches.append(_Branch(obs))
            self._init_refs(st.branches[0], obs)
            return events

        pj = cfg.position_jump
        primary = st.branches[-1]
        match: _Branch | None = None
        for b in reversed(st.branches):
            d = haversine_m(b.last.lat, b.last.lon, obs.lat, obs.lon)
            dt = _dt(b.last.observed_at, t)
            if d <= pj.max_speed(obs.kind) * dt + pj.slack(obs.kind):
                match = b
                break

        if match is None:
            d = haversine_m(primary.last.lat, primary.last.lon, obs.lat, obs.lon)
            dt = _dt(primary.last.observed_at, t)
            implied = d / max(dt, 1e-3)
            if pj.enabled and self._cooled(st, "position_jump", t, pj.cooldown_s):
                events.append(
                    IntegrityEvent(
                        "position_jump",
                        pj.severity,
                        key,
                        t,
                        f"Jumped {d / 1000:.1f} km in {dt:.1f}s "
                        f"(implied {implied:.0f} m/s > {pj.max_speed(obs.kind):.0f} m/s)",
                        {"distance_m": round(d, 1), "dt_s": dt, "implied_speed_mps": implied},
                    )
                )
            nb = _Branch(obs)
            self._init_refs(nb, obs)
            st.branches.append(nb)
            del st.branches[: max(0, len(st.branches) - dup.max_branches)]
            return events

        if (
            match is not primary
            and dup.enabled
            and match.points + 1 >= dup.min_branch_points
            and primary.points >= dup.min_branch_points
            and _dt(primary.last.observed_at, t) <= dup.window_s
            and self._cooled(st, "duplicate_id", t, dup.cooldown_s)
        ):
            sep = haversine_m(primary.last.lat, primary.last.lon, obs.lat, obs.lon)
            events.append(
                IntegrityEvent(
                    "duplicate_id",
                    dup.severity,
                    key,
                    t,
                    f"Two objects reporting as {key} {sep / 1000:.1f} km apart",
                    {"separation_m": round(sep, 1)},
                )
            )

        events.extend(self._kinematics(obs, match, st))
        events.extend(self._altitude_rate(obs, match, st))
        match.last = obs
        match.points += 1
        st.branches.remove(match)
        st.branches.append(match)
        return events

    @staticmethod
    def _init_refs(b: _Branch, obs: Observation) -> None:
        if obs.speed_mps is not None:
            b.speed.value, b.speed.at = obs.speed_mps, obs.observed_at
        if obs.altitude_m is not None and not obs.on_ground:
            b.alt.value, b.alt.at = obs.altitude_m, obs.observed_at

    def _kinematics(self, obs: Observation, b: _Branch, st: _TrackState) -> list[IntegrityEvent]:
        kc = self.config.kinematic_inconsistency
        if not kc.enabled:
            return []
        prev = b.last
        dt = _dt(prev.observed_at, obs.observed_at)
        reasons: list[str] = []
        details: dict[str, DetailValue] = {"dt_s": dt}

        if obs.speed_mps is not None:
            v = obs.speed_mps
            # Speed at the previous point for the mean below: the trusted reference,
            # unless the previous point was a suspect that this one confirms.
            base = b.speed.value
            if (
                b.speed.suspect_at == prev.observed_at
                and prev.speed_mps is not None
                and base is not None
                and abs(v - prev.speed_mps) <= abs(v - base)
            ):
                base = prev.speed_mps
            flagged, accel = _check_ref(
                b.speed, v, obs.observed_at, kc.max_accel(obs.kind), kc.abs_tol(obs.kind)
            )
            if kc.min_dt_s <= dt <= kc.max_dt_s:
                implied = haversine_m(prev.lat, prev.lon, obs.lat, obs.lon) / dt
                # Distance/dt is the *average* speed over the step. On the ground
                # (takeoff roll, braking) speed changes fast enough that the end
                # speed is a poor estimate of it: a takeoff roll 0 -> 66 m/s over a
                # 32 s gap averages ~30 m/s and is not a fault. There, while the
                # change itself is plausible, compare with the mean of the previous
                # (trusted) speed and this one. Airborne/at sea the end speed is
                # kept: the mean would hide a x0.1 speed fault on a slow aircraft.
                expected = v
                on_ground = bool(obs.on_ground or prev.on_ground)
                if on_ground and not flagged and base is not None:
                    expected = (base + v) / 2.0
                tol = max(kc.abs_tol(obs.kind), kc.speed_rel_tol * max(expected, implied))
                # Chord <= arc: in a turn, distance/dt underestimates the speed flown
                # (a 180 deg turn can end near where it started), so a reported speed
                # well above the implied one is expected. Only implied > reported
                # (covering more ground than the speed allows) is still a fault then.
                turning = (
                    obs.heading_deg is not None
                    and prev.heading_deg is not None
                    and abs(heading_delta_deg(prev.heading_deg, obs.heading_deg))
                    > kc.maneuver_turn_deg
                )
                deviation = implied - expected if turning else abs(expected - implied)
                if deviation > tol:
                    reasons.append(f"reported {v:.0f} m/s vs implied {implied:.0f} m/s")
                    details.update(reported_speed_mps=v, implied_speed_mps=round(implied, 2))
            if flagged and not reasons:
                reasons.append(f"acceleration {accel:.1f} m/s^2")
                details["accel_mps2"] = round(accel, 2)

        if (
            obs.heading_deg is not None
            and prev.heading_deg is not None
            and obs.speed_mps is not None
            and prev.speed_mps is not None
            and min(obs.speed_mps, prev.speed_mps) >= kc.turn_min_speed(obs.kind)
            and dt >= kc.min_dt_s
        ):
            dh = abs(heading_delta_deg(prev.heading_deg, obs.heading_deg))
            if dh > kc.heading_abs_tol_deg and dh / dt > kc.max_turn(obs.kind):
                reasons.append(f"turn rate {dh / dt:.1f} deg/s")
                details["turn_rate_dps"] = round(dh / dt, 2)

        if not reasons or not self._cooled(
            st, "kinematic_inconsistency", obs.observed_at, kc.cooldown_s
        ):
            return []
        return [
            IntegrityEvent(
                "kinematic_inconsistency",
                kc.severity,
                obs.track_key,
                obs.observed_at,
                "Kinematics inconsistent: " + "; ".join(reasons),
                details,
            )
        ]

    def _altitude_rate(self, obs: Observation, b: _Branch, st: _TrackState) -> list[IntegrityEvent]:
        ac = self.config.altitude_implausible
        if not ac.enabled or obs.kind is not EntityKind.AIRCRAFT:
            return []
        if obs.altitude_m is None or obs.on_ground:
            return []
        flagged, rate = _check_ref(
            b.alt, obs.altitude_m, obs.observed_at, ac.max_vertical_rate_mps, ac.slack_m
        )
        if not flagged or not self._cooled(st, "altitude_rate", obs.observed_at, ac.cooldown_s):
            return []
        return [
            IntegrityEvent(
                "altitude_implausible",
                ac.severity,
                obs.track_key,
                obs.observed_at,
                f"Vertical rate {rate:.0f} m/s exceeds {ac.max_vertical_rate_mps:.0f} m/s",
                {"vertical_rate_mps": round(rate, 1), "altitude_m": obs.altitude_m},
            )
        ]

    # -- cross-track spoofing cluster -------------------------------------------
    def _spoof_rule(self, obs: Observation) -> list[IntegrityEvent]:
        sc = self.config.spoofing_cluster
        if not sc.enabled:
            return []
        if obs.on_ground or obs.speed_mps is None or obs.speed_mps < sc.min_speed_mps:
            self._spoof.remove(obs.track_key)
            return []
        twin: list[str] = []
        for other in self._spoof.neighbours(obs):
            if other.kind is not obs.kind:
                continue
            dt = _dt(other.observed_at, obs.observed_at)
            if abs(dt) > sc.time_window_s:
                continue
            # Dead-reckon the neighbour to this observation's time: co-moving
            # fakes reported a few seconds apart are otherwise ~1 km apart.
            olat, olon = other.lat, other.lon
            if other.speed_mps is not None and other.heading_deg is not None and dt:
                olat, olon = destination_point(olat, olon, other.heading_deg, other.speed_mps * dt)
            if haversine_m(olat, olon, obs.lat, obs.lon) > sc.radius_m:
                continue
            if other.speed_mps is None or abs(other.speed_mps - obs.speed_mps) > (
                sc.max_speed_diff_mps
            ):
                continue
            if (
                other.heading_deg is not None
                and obs.heading_deg is not None
                and abs(heading_delta_deg(other.heading_deg, obs.heading_deg))
                > sc.max_heading_diff_deg
            ):
                continue
            twin.append(other.track_key)
        self._spoof.update(obs)
        if len(twin) + 1 < sc.min_ids:
            return []
        last = self._spoof_fired.get(obs.track_key)
        if last is not None and _dt(last, obs.observed_at) < sc.cooldown_s:
            return []
        self._spoof_fired[obs.track_key] = obs.observed_at
        return [
            IntegrityEvent(
                "spoofing_cluster",
                sc.severity,
                obs.track_key,
                obs.observed_at,
                f"{len(twin) + 1} distinct IDs share one position/velocity",
                {"cluster_size": len(twin) + 1, "others": ",".join(sorted(twin))},
            )
        ]
