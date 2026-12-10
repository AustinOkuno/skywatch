"""Score detectors against fault-injected data with known ground truth.

Matching: an event matches a :class:`FaultLabel` when it has the same track key
(``source:<name>`` for source dropouts) and its time is within
``[label.start - tolerance, label.end + tolerance]``. Matching is rule-agnostic:
a cloned transponder caught first by ``position_jump`` still counts as detected.

* precision = events matching any fault / all events
* recall    = faults with >= 1 matching event / all faults
* false-alarm rate = unmatched events per 1000 clean observations and per
  track-hour of traffic
* latency   = first matching event time - fault start (clamped at 0)
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from skywatch.integrity.faults import FAULT_TYPES, FaultedData, FaultLabel, FaultType
from skywatch.integrity.rules import IntegrityEngine, IntegrityEvent, RulesConfig
from skywatch.models import Observation


@dataclass(frozen=True)
class FaultTypeMetrics:
    fault_type: FaultType
    n_faults: int
    detected: int
    recall: float
    latency_mean_s: float | None
    latency_max_s: float | None


@dataclass(frozen=True)
class RuleMetrics:
    rule: str
    events: int
    true_events: int

    @property
    def precision(self) -> float:
        return self.true_events / self.events if self.events else 1.0


@dataclass(frozen=True)
class EvaluationResult:
    detector: str
    n_observations: int
    n_clean_observations: int
    track_hours: float
    n_events: int
    true_events: int
    precision: float
    recall: float
    f1: float
    false_alarms_per_1k_clean_obs: float
    false_alarms_per_track_hour: float
    latency_mean_s: float | None
    per_fault: dict[str, FaultTypeMetrics] = field(default_factory=dict)
    per_rule: dict[str, RuleMetrics] = field(default_factory=dict)

    @property
    def false_events(self) -> int:
        return self.n_events - self.true_events


def _matches(ev: IntegrityEvent, lb: FaultLabel, tol: timedelta) -> bool:
    return ev.track_key == lb.track_key and lb.start - tol <= ev.observed_at <= lb.end + tol


def _track_hours(observations: Iterable[Observation]) -> float:
    span: dict[str, tuple[datetime, datetime]] = {}
    for o in observations:
        lo, hi = span.get(o.track_key, (o.observed_at, o.observed_at))
        span[o.track_key] = (min(lo, o.observed_at), max(hi, o.observed_at))
    return sum((hi - lo).total_seconds() for lo, hi in span.values()) / 3600.0


def evaluate(
    events: list[IntegrityEvent],
    data: FaultedData,
    detector: str = "rules",
    tolerance_s: float = 30.0,
) -> EvaluationResult:
    tol = timedelta(seconds=tolerance_s)
    by_key: dict[str, list[FaultLabel]] = defaultdict(list)
    for lb in data.labels:
        by_key[lb.track_key].append(lb)

    first_hit: dict[int, datetime] = {}
    label_index = {id(lb): i for i, lb in enumerate(data.labels)}
    rule_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    true_events = 0
    for ev in events:
        hit = False
        for lb in by_key.get(ev.track_key, ()):
            if _matches(ev, lb, tol):
                hit = True
                i = label_index[id(lb)]
                if i not in first_hit or ev.observed_at < first_hit[i]:
                    first_hit[i] = ev.observed_at
        rule_counts[ev.rule][0] += 1
        if hit:
            rule_counts[ev.rule][1] += 1
            true_events += 1

    latencies: dict[str, list[float]] = defaultdict(list)
    for i, t in first_hit.items():
        lb = data.labels[i]
        latencies[lb.fault_type].append(max(0.0, (t - lb.start).total_seconds()))

    per_fault: dict[str, FaultTypeMetrics] = {}
    for ft in FAULT_TYPES:
        n = sum(1 for lb in data.labels if lb.fault_type == ft)
        if n == 0:
            continue
        lat = latencies.get(ft, [])
        per_fault[ft] = FaultTypeMetrics(
            ft,
            n,
            len(lat),
            len(lat) / n,
            statistics.fmean(lat) if lat else None,
            max(lat) if lat else None,
        )

    n_events = len(events)
    precision = true_events / n_events if n_events else 1.0
    recall = len(first_hit) / len(data.labels) if data.labels else 1.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    n_clean = sum(1 for o in data.observations if data.is_clean(o))
    hours = _track_hours(data.observations)
    false_events = n_events - true_events
    all_lat = [x for v in latencies.values() for x in v]
    return EvaluationResult(
        detector=detector,
        n_observations=len(data.observations),
        n_clean_observations=n_clean,
        track_hours=hours,
        n_events=n_events,
        true_events=true_events,
        precision=precision,
        recall=recall,
        f1=f1,
        false_alarms_per_1k_clean_obs=1000.0 * false_events / n_clean if n_clean else 0.0,
        false_alarms_per_track_hour=false_events / hours if hours else 0.0,
        latency_mean_s=statistics.fmean(all_lat) if all_lat else None,
        per_fault=per_fault,
        per_rule={r: RuleMetrics(r, c[0], c[1]) for r, c in sorted(rule_counts.items())},
    )


# --------------------------------------------------------------------------- runners
def run_rules(
    observations: list[Observation],
    config: RulesConfig | None = None,
    tick_interval_s: float = 1.0,
) -> list[IntegrityEvent]:
    """Replay a recording (in ``received_at`` order) through the rule engine,
    ticking the source monitor from the stream's own clock."""
    engine = IntegrityEngine(config)
    events: list[IntegrityEvent] = []
    last_tick: datetime | None = None
    step = timedelta(seconds=tick_interval_s)
    for o in sorted(observations, key=lambda o: o.received_at):
        if last_tick is None or o.received_at - last_tick >= step:
            events.extend(engine.tick(o.received_at))
            last_tick = o.received_at
        events.extend(engine.process(o))
    return events


def run_combined(
    observations: list[Observation],
    detectors: Iterable[Callable[[list[Observation]], list[IntegrityEvent]]],
) -> list[IntegrityEvent]:
    """Union of several detectors' events (each an ``observations -> events`` callable)."""
    out: list[IntegrityEvent] = []
    for d in detectors:
        out.extend(d(observations))
    out.sort(key=lambda e: e.observed_at)
    return out


# --------------------------------------------------------------------------- report
def _fmt_s(v: float | None) -> str:
    return "–" if v is None else f"{v:.1f}"


def render_markdown(results: list[EvaluationResult]) -> str:
    """Summary table plus per-fault-type recall table, for the README."""
    lines = [
        "| Detector | Events | Precision | Recall | F1 | False alarms / 1k clean obs "
        "| False alarms / track-hour | Mean latency (s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        lines.append(
            f"| {r.detector} | {r.n_events} | {r.precision:.3f} | {r.recall:.3f} | {r.f1:.3f} "
            f"| {r.false_alarms_per_1k_clean_obs:.2f} | {r.false_alarms_per_track_hour:.2f} "
            f"| {_fmt_s(r.latency_mean_s)} |"
        )
    fault_types = [ft for ft in FAULT_TYPES if any(ft in r.per_fault for r in results)]
    if fault_types:
        lines += ["", "| Fault type | Faults | " + " | ".join(r.detector for r in results) + " |"]
        lines.append("|---|---:|" + "---:|" * len(results))
        for ft in fault_types:
            n = next(r.per_fault[ft].n_faults for r in results if ft in r.per_fault)
            cells = []
            for r in results:
                m = r.per_fault.get(ft)
                cells.append("–" if m is None else f"{m.recall:.2f} ({_fmt_s(m.latency_mean_s)} s)")
            lines.append(f"| {ft} | {n} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
