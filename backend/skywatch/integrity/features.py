"""Per-observation feature extraction for the ML anomaly detector (pure Python).

Each feature vector describes the step from a track's previous accepted
observation to the current one. Heavy-tailed magnitudes are ``log1p``-scaled so
a tree model sees "how many orders of magnitude off", not raw metres. Raw
distance is deliberately not a feature: it grows with the time gap, so after a
legitimate coverage hole it looks anomalous while implied speed does not.
"""

from __future__ import annotations

import math
from collections import OrderedDict
from dataclasses import dataclass

from skywatch.geo import haversine_m, heading_delta_deg
from skywatch.models import EntityKind, Observation

FEATURE_NAMES: tuple[str, ...] = (
    "is_aircraft",
    "log_dt_s",
    "log_implied_speed_norm",
    "log_speed_ratio",
    "log_abs_accel",
    "log_turn_rate",
    "log_alt_rate",
    "log_implied_vs_prev_reported",
)

_MAX_DT_FEATURE_S = 120.0
DEFAULT_MAX_GAP_S = 60.0

# Normalisers so aircraft and vessel steps share one feature space.
_TYPICAL_SPEED = {EntityKind.AIRCRAFT: 200.0, EntityKind.VESSEL: 8.0}


@dataclass(frozen=True, slots=True)
class StepFeatures:
    observation: Observation
    values: tuple[float, ...]

    def as_dict(self) -> dict[str, float]:
        return dict(zip(FEATURE_NAMES, self.values, strict=True))


def step_features(prev: Observation, cur: Observation) -> tuple[float, ...]:
    dt = max((cur.observed_at - prev.observed_at).total_seconds(), 0.5)
    dist = haversine_m(prev.lat, prev.lon, cur.lat, cur.lon)
    implied = dist / dt
    typical = _TYPICAL_SPEED[cur.kind]

    if cur.speed_mps is not None:
        ratio = math.log((cur.speed_mps + 0.1 * typical) / (implied + 0.1 * typical))
    else:
        ratio = 0.0
    if prev.speed_mps is not None:
        prev_ratio = math.log((implied + 0.1 * typical) / (prev.speed_mps + 0.1 * typical))
    else:
        prev_ratio = 0.0
    if cur.speed_mps is not None and prev.speed_mps is not None:
        accel = abs(cur.speed_mps - prev.speed_mps) / dt / typical * 100.0
    else:
        accel = 0.0
    if cur.heading_deg is not None and prev.heading_deg is not None:
        turn = abs(heading_delta_deg(prev.heading_deg, cur.heading_deg)) / dt
    else:
        turn = 0.0
    if cur.altitude_m is not None and prev.altitude_m is not None:
        alt_rate = abs(cur.altitude_m - prev.altitude_m) / dt
    else:
        alt_rate = 0.0
    return (
        1.0 if cur.kind is EntityKind.AIRCRAFT else 0.0,
        math.log1p(min(dt, _MAX_DT_FEATURE_S)),
        math.log1p(implied / typical),
        ratio,
        math.log1p(accel),
        math.log1p(turn),
        math.log1p(alt_rate),
        prev_ratio,
    )


class FeatureExtractor:
    """Streaming extractor keeping the last observation per track (LRU-bounded).

    A step spanning more than ``max_gap_s`` is not scored: after a coverage hole
    or source outage the path has curved and speed changed, so the step is not
    comparable to the dense steps the model was trained on (it produced a burst of
    false alarms when a source came back). The rule engine still checks such
    steps for physically impossible jumps.
    """

    def __init__(self, max_tracks: int = 100_000, max_gap_s: float = DEFAULT_MAX_GAP_S) -> None:
        self.max_tracks = max_tracks
        self.max_gap_s = max_gap_s
        self._last: OrderedDict[str, Observation] = OrderedDict()

    def update(self, obs: Observation) -> StepFeatures | None:
        """Return features for ``obs`` or None for a track's first/late point."""
        key = obs.track_key
        prev = self._last.get(key)
        if prev is not None and obs.observed_at <= prev.observed_at:
            return None
        self._last[key] = obs
        self._last.move_to_end(key)
        while len(self._last) > self.max_tracks:
            self._last.popitem(last=False)
        if prev is None or (obs.observed_at - prev.observed_at).total_seconds() > self.max_gap_s:
            return None
        return StepFeatures(obs, step_features(prev, obs))

    def forget(self, track_key: str) -> None:
        self._last.pop(track_key, None)


def extract_all(observations: list[Observation]) -> list[StepFeatures]:
    """Features for a batch, processed in ``observed_at`` order."""
    fx = FeatureExtractor()
    out: list[StepFeatures] = []
    for o in sorted(observations, key=lambda o: o.observed_at):
        f = fx.update(o)
        if f is not None:
            out.append(f)
    return out
