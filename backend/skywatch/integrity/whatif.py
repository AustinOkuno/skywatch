"""Replay recorded raw messages through the real engines ("what-if" mode).

:func:`replay_through_engines` runs a recording the way production would:

1. the real adapter ``parse()`` for each message's source (OpenSky, aisstream,
   SBS; fresh parser state per run),
2. :class:`~skywatch.pipeline.TrackPipeline` (duplicates and rejected
   observations are dropped; *late* observations are kept as history but, like
   in production, never reach the alerting engines),
3. :class:`~skywatch.integrity.rules.IntegrityEngine` (+ optional
   :class:`~skywatch.geofence.GeofenceEngine` and any extra streaming
   detectors) for every observation that became a track's current state.

Time comes only from the recording: integrity ``tick`` and pipeline ``expire``
are driven by each message's ``received_at``. Same recording + same configs =
same result, byte for byte.

:func:`run_whatif` replays twice (baseline config, candidate config) and diffs
the alerts. Alerts are matched on ``(kind, rule, track_key, at)`` as a multiset;
the human-readable message is not part of the key because it embeds thresholds
that legitimately differ between configs.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from skywatch.geofence import Geofence, GeofenceEngine, GeofenceEvent
from skywatch.ingest.aisstream import AisStreamSource
from skywatch.ingest.base import RawMessage
from skywatch.ingest.opensky import OpenSkySource
from skywatch.ingest.sbs import SbsSource
from skywatch.integrity.rules import DetailValue, IntegrityEngine, IntegrityEvent, RulesConfig
from skywatch.models import Observation
from skywatch.pipeline import PipelineConfig, TrackPipeline

Parser = Callable[[RawMessage], Iterable[Observation]]
StreamingDetector = Callable[[Observation], list[IntegrityEvent]]
MessageSource = Iterable[RawMessage] | Callable[[], Iterable[RawMessage]]
AlertKind = Literal["integrity", "geofence"]

# Parsers never use the bbox or credentials; only stream() does.
_DUMMY_BBOX = (0.0, 0.0, 0.0, 0.0)


def default_parsers() -> dict[str, Parser]:
    """Fresh real adapter parsers (no network, dummy settings)."""
    return {
        "opensky": OpenSkySource(_DUMMY_BBOX).parse,
        "aisstream": AisStreamSource("", _DUMMY_BBOX).parse,
        "sbs": SbsSource("replay").parse,
    }


@dataclass(frozen=True)
class Alert:
    kind: AlertKind
    rule: str
    severity: str
    track_key: str
    at: datetime
    message: str
    lat: float | None = None
    lon: float | None = None
    details: dict[str, DetailValue] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str, str, datetime]:
        return (self.kind, self.rule, self.track_key, self.at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "rule": self.rule,
            "severity": self.severity,
            "track_key": self.track_key,
            "at": self.at.isoformat(),
            "message": self.message,
            "lat": self.lat,
            "lon": self.lon,
            "details": dict(self.details),
        }

    @classmethod
    def from_integrity(cls, ev: IntegrityEvent, obs: Observation | None = None) -> Alert:
        return cls(
            "integrity",
            ev.rule,
            ev.severity,
            ev.track_key,
            ev.observed_at,
            ev.message,
            None if obs is None else obs.lat,
            None if obs is None else obs.lon,
            dict(ev.details),
        )

    @classmethod
    def from_geofence(cls, ev: GeofenceEvent) -> Alert:
        verb = "entered" if ev.type == "geofence_enter" else "left"
        obs = ev.observation
        return cls(
            "geofence",
            ev.type,
            "info",
            ev.track_key,
            ev.at,
            f"{ev.track_key} {verb} {ev.fence.name}",
            None if obs is None else obs.lat,
            None if obs is None else obs.lon,
            {"fence_id": str(ev.fence.id), "fence": ev.fence.name, "reason": ev.reason},
        )


@dataclass
class ReplayRun:
    alerts: list[Alert]
    messages: int
    observations: int
    """Parsed observations (before the pipeline)."""
    to_engines: int
    """Observations that became current state and were fed to the engines."""
    parse_errors: int
    pipeline: dict[str, int]

    def per_rule(self) -> Counter[str]:
        return Counter(a.rule for a in self.alerts)

    def integrity_events(self) -> list[IntegrityEvent]:
        """Integrity alerts back as :class:`IntegrityEvent` (for evaluation)."""
        return [
            IntegrityEvent(a.rule, a.severity, a.track_key, a.at, a.message, dict(a.details))  # type: ignore[arg-type]
            for a in self.alerts
            if a.kind == "integrity"
        ]

    def summary(self) -> dict[str, Any]:
        return {
            "messages": self.messages,
            "observations": self.observations,
            "to_engines": self.to_engines,
            "parse_errors": self.parse_errors,
            "pipeline": dict(self.pipeline),
            "alerts": len(self.alerts),
            "per_rule": dict(sorted(self.per_rule().items())),
        }


def _materialize(messages: MessageSource) -> Callable[[], Iterable[RawMessage]]:
    if callable(messages):
        return messages
    cached = list(messages)
    return lambda: cached


def replay_through_engines(
    messages: MessageSource,
    rules: RulesConfig | None = None,
    fences: Sequence[Geofence] = (),
    *,
    pipeline_config: PipelineConfig | None = None,
    parsers: Mapping[str, Parser] | None = None,
    extra_detectors: Sequence[StreamingDetector] = (),
    tick_interval_s: float = 1.0,
    expire_interval_s: float = 10.0,
    geofence_confirm_count: int = 2,
) -> ReplayRun:
    """Replay ``messages`` (in file order) through parsers, pipeline and engines."""
    stream = messages() if callable(messages) else messages
    parse = dict(parsers) if parsers is not None else default_parsers()
    pipeline = TrackPipeline(pipeline_config)
    integrity = IntegrityEngine(rules)
    geofence = GeofenceEngine(fences, confirm_count=geofence_confirm_count) if fences else None
    tick_step = timedelta(seconds=tick_interval_s)
    expire_step = timedelta(seconds=expire_interval_s)
    last_tick: datetime | None = None
    last_expire: datetime | None = None

    alerts: list[Alert] = []
    n_msgs = n_obs = n_engine = n_errors = 0
    for msg in stream:
        n_msgs += 1
        now = msg.received_at
        if last_tick is None or now - last_tick >= tick_step:
            alerts.extend(Alert.from_integrity(e) for e in integrity.tick(now))
            last_tick = now
        if last_expire is None or now - last_expire >= expire_step:
            for key in pipeline.expire(now):
                if geofence is not None:
                    geofence.forget_track(key, now)
            integrity.prune(now)
            last_expire = now
        parser = parse.get(msg.source)
        if parser is None:
            n_errors += 1
            continue
        try:
            observations = list(parser(msg))
        except Exception:  # parsers must not raise; count it if one does
            n_errors += 1
            continue
        for obs in observations:
            n_obs += 1
            if not pipeline.process(obs).is_current:
                continue
            n_engine += 1
            alerts.extend(Alert.from_integrity(e, obs) for e in integrity.process(obs))
            for det in extra_detectors:
                alerts.extend(Alert.from_integrity(e, obs) for e in det(obs))
            if geofence is not None:
                alerts.extend(Alert.from_geofence(e) for e in geofence.process(obs))
    for fn in parse.values():
        n_errors += int(getattr(getattr(fn, "__self__", None), "parse_errors", 0))
    return ReplayRun(alerts, n_msgs, n_obs, n_engine, n_errors, pipeline.stats.as_dict())


# --------------------------------------------------------------------------- diff
@dataclass
class WhatIfResult:
    baseline: ReplayRun
    candidate: ReplayRun
    only_baseline: list[Alert]
    only_candidate: list[Alert]
    common: int

    def rule_table(self) -> list[tuple[str, int, int]]:
        """``(rule, baseline_count, candidate_count)`` for every rule seen."""
        b, c = self.baseline.per_rule(), self.candidate.per_rule()
        return [(r, b[r], c[r]) for r in sorted(set(b) | set(c))]

    def to_dict(self, limit: int | None = None) -> dict[str, Any]:
        return {
            "baseline": self.baseline.summary(),
            "candidate": self.candidate.summary(),
            "per_rule": [
                {"rule": r, "baseline": b, "candidate": c, "delta": c - b}
                for r, b, c in self.rule_table()
            ],
            "common": self.common,
            "only_baseline_count": len(self.only_baseline),
            "only_candidate_count": len(self.only_candidate),
            "only_baseline": [a.to_dict() for a in self.only_baseline[:limit]],
            "only_candidate": [a.to_dict() for a in self.only_candidate[:limit]],
        }


def diff_alerts(
    baseline: Sequence[Alert], candidate: Sequence[Alert]
) -> tuple[list[Alert], list[Alert], int]:
    """Multiset difference on :attr:`Alert.key`: (only_baseline, only_candidate, common)."""
    remaining = Counter(a.key for a in baseline)
    only_candidate: list[Alert] = []
    for a in candidate:
        if remaining[a.key] > 0:
            remaining[a.key] -= 1
        else:
            only_candidate.append(a)
    only_baseline: list[Alert] = []
    for a in reversed(baseline):  # keep the earliest of repeated keys as "common"
        if remaining[a.key] > 0:
            remaining[a.key] -= 1
            only_baseline.append(a)
    only_baseline.reverse()
    common = len(candidate) - len(only_candidate)
    order = lambda a: (a.at, a.track_key, a.rule)  # noqa: E731
    return sorted(only_baseline, key=order), sorted(only_candidate, key=order), common


def run_whatif(
    messages: MessageSource,
    candidate: RulesConfig,
    baseline: RulesConfig | None = None,
    fences: Sequence[Geofence] = (),
    **kwargs: Any,
) -> WhatIfResult:
    """Replay under ``baseline`` (defaults if None) and ``candidate`` and diff."""
    source = _materialize(messages)
    base = replay_through_engines(source, baseline or RulesConfig(), fences, **kwargs)
    cand = replay_through_engines(source, candidate, fences, **kwargs)
    only_b, only_c, common = diff_alerts(base.alerts, cand.alerts)
    return WhatIfResult(base, cand, only_b, only_c, common)


# --------------------------------------------------------------------------- files
def load_rules(path: str | Path) -> RulesConfig:
    """Load a :class:`RulesConfig` JSON file (unknown keys are rejected)."""
    return RulesConfig.model_validate_json(Path(path).read_text())


def load_geofences(path: str | Path) -> list[Geofence]:
    """Load fences from JSON: a list (or ``{"geofences": [...]}``) of objects in the
    ``POST /api/geofences`` shape, ``polygon`` as ``[lon, lat]`` pairs, optional ``id``."""
    from skywatch.schemas import GeofenceCreate

    raw = json.loads(Path(path).read_text())
    items = raw.get("geofences") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("geofence file must be a JSON list or {'geofences': [...]}")
    fences: list[Geofence] = []
    for i, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"geofence #{i} is not an object")
        body = dict(item)
        fid = body.pop("id", i)
        spec = GeofenceCreate.model_validate(body)
        fences.append(
            Geofence(
                id=fid,
                name=spec.name,
                polygon=spec.polygon,
                kinds=frozenset(spec.kinds),
                enabled=spec.enabled,
            )
        )
    return fences
