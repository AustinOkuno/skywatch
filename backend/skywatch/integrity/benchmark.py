"""Reproducible Track Integrity benchmark on simulated Texas traffic.

Two experiments, both pure functions of :class:`BenchmarkConfig`:

1. **Injected faults** (detection quality). Clean ground-truth traffic from
   :func:`skywatch.sim.simulate` for disjoint *train*, *validation* and *test*
   seeds. The ML detector is fitted on train and calibrated on validation
   (clean only); faults are injected into the test seeds with
   :func:`~skywatch.integrity.faults.inject_faults`, and rules, ML and their
   union are scored with :func:`~skywatch.integrity.evaluate.evaluate`.
2. **Messy delivery, no faults** (false alarms from transport problems). The
   simulator's raw messages *with* duplicates, late delivery, drops and source
   outages are replayed end to end through the real adapter parsers and
   :class:`~skywatch.pipeline.TrackPipeline` (see
   :func:`skywatch.integrity.whatif.replay_through_engines`). The only real
   anomalies are the simulator's outages, labelled as ``source_dropout``; every
   other alert is a false alarm caused by delivery, not by the data.

Events vs alarms: detectors emit *events*; an operator sees *alarms*. Events of
the same rule on the same track chain into one alarm while consecutive events
are at most ``alarm_window_s`` apart (see :func:`group_alarms`), so one ML
"storm" over a 3-minute cloned-transponder episode counts once. Both levels are
reported; event-level precision punishes chatty detectors, alarm-level
precision is what an operator experiences. Recall and latency do not depend on
grouping.

Each seed runs in its own simulated day (``start + seed days``) and entity IDs
get a ``~s<seed>`` suffix before scoring, so concatenated seeds never merge
tracks (see docs/LESSONS.md) and track-hours stay per seed.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any, Literal

from skywatch.integrity.evaluate import (
    EvaluationResult,
    _matches,
    _track_hours,
    evaluate,
    render_markdown,
    run_rules,
)
from skywatch.integrity.faults import FaultConfig, FaultedData, FaultLabel, inject_faults
from skywatch.integrity.rules import IntegrityEvent, RulesConfig
from skywatch.integrity.whatif import ReplayRun, replay_through_engines
from skywatch.models import Observation
from skywatch.sim import DEFAULT_START, Messiness, SimConfig, SimResult, simulate

Split = Literal["train", "val", "test"]
_SPLIT_BASE: dict[Split, int] = {"train": 1000, "val": 2000, "test": 1}


@dataclass(frozen=True)
class BenchmarkConfig:
    n_seeds: int = 3
    """Seeds per split (train, validation, test)."""
    minutes: float = 30.0
    n_aircraft: int = 25
    n_vessels: int = 15
    faults: FaultConfig = field(default_factory=FaultConfig)
    rules: RulesConfig = field(default_factory=RulesConfig)
    tolerance_s: float = 30.0
    alarm_window_s: float = 60.0
    ml: bool = True
    target_false_alarm_rate: float = 0.001
    messy: bool = True

    def __post_init__(self) -> None:
        if self.n_seeds < 1 or self.minutes <= 0:
            raise ValueError("n_seeds must be >= 1 and minutes > 0")

    def seeds(self, split: Split) -> list[int]:
        return [_SPLIT_BASE[split] + i for i in range(self.n_seeds)]

    def sim(self, seed: int, messiness: Messiness | None = None) -> SimConfig:
        return SimConfig(
            seed=seed,
            start=DEFAULT_START + timedelta(days=seed),
            duration_s=self.minutes * 60.0,
            n_aircraft=self.n_aircraft,
            n_vessels=self.n_vessels,
            messiness=messiness or Messiness(),
        )


# --------------------------------------------------------------------------- alarms
@dataclass(frozen=True)
class Alarm:
    rule: str
    track_key: str
    events: tuple[IntegrityEvent, ...]

    @property
    def start(self) -> Any:
        return self.events[0].observed_at

    @property
    def end(self) -> Any:
        return self.events[-1].observed_at


def group_alarms(events: Iterable[IntegrityEvent], window_s: float) -> list[Alarm]:
    """Chain events with the same (rule, track) whose gap is <= ``window_s``."""
    window = timedelta(seconds=window_s)
    groups: dict[tuple[str, str], list[list[IntegrityEvent]]] = {}
    for ev in sorted(events, key=lambda e: (e.rule, e.track_key, e.observed_at)):
        chains = groups.setdefault((ev.rule, ev.track_key), [])
        if chains and ev.observed_at - chains[-1][-1].observed_at <= window:
            chains[-1].append(ev)
        else:
            chains.append([ev])
    alarms = [Alarm(r, k, tuple(c)) for (r, k), chains in groups.items() for c in chains]
    alarms.sort(key=lambda a: (a.start, a.track_key, a.rule))
    return alarms


@dataclass(frozen=True)
class AlarmMetrics:
    detector: str
    n_alarms: int
    true_alarms: int
    precision: float
    false_alarms_per_1k_clean_obs: float
    false_alarms_per_track_hour: float
    events_per_alarm: float


def evaluate_alarms(
    alarms: Sequence[Alarm], data: FaultedData, detector: str, tolerance_s: float = 30.0
) -> AlarmMetrics:
    """An alarm is true if any of its events matches a fault label."""
    tol = timedelta(seconds=tolerance_s)
    by_key: dict[str, list[FaultLabel]] = {}
    for lb in data.labels:
        by_key.setdefault(lb.track_key, []).append(lb)
    true = sum(
        1
        for a in alarms
        if any(_matches(ev, lb, tol) for ev in a.events for lb in by_key.get(a.track_key, ()))
    )
    n = len(alarms)
    false = n - true
    n_clean = sum(1 for o in data.observations if data.is_clean(o))
    hours = _track_hours(data.observations)
    n_events = sum(len(a.events) for a in alarms)
    return AlarmMetrics(
        detector,
        n,
        true,
        true / n if n else 1.0,
        1000.0 * false / n_clean if n_clean else 0.0,
        false / hours if hours else 0.0,
        n_events / n if n else 0.0,
    )


# --------------------------------------------------------------------------- seeds
def _tag_key(key: str, seed: int) -> str:
    return key if key.startswith("source:") else f"{key}~s{seed}"


def _tag_obs(o: Observation, seed: int) -> Observation:
    return o.model_copy(update={"entity_id": f"{o.entity_id}~s{seed}"})


def _tag_events(events: Iterable[IntegrityEvent], seed: int) -> list[IntegrityEvent]:
    out = []
    for e in events:
        out.append(
            IntegrityEvent(
                e.rule, e.severity, _tag_key(e.track_key, seed), e.observed_at, e.message, e.details
            )
        )
    return out


def _tag_data(data: FaultedData, seed: int) -> FaultedData:
    return FaultedData(
        [_tag_obs(o, seed) for o in data.observations],
        [
            FaultLabel(lb.fault_type, _tag_key(lb.track_key, seed), lb.start, lb.end)
            for lb in data.labels
        ],
        {(_tag_key(k, seed), t): ft for (k, t), ft in data.faulted_points.items()},
    )


def _merge(parts: Sequence[FaultedData]) -> FaultedData:
    merged = FaultedData([], [], {})
    for p in parts:
        merged.observations.extend(p.observations)
        merged.labels.extend(p.labels)
        merged.faulted_points.update(p.faulted_points)
    return merged


# --------------------------------------------------------------------------- results
@dataclass(frozen=True)
class MessyRun:
    delivery: str
    messages: int
    observations: int
    to_engines: int
    duplicates_dropped: int
    late_dropped: int
    rejected: int
    outages: int
    outages_detected: int
    rule_events: int
    rule_false_events: int
    rule_false_per_1k_obs: float
    ml_events: int | None
    ml_false_events: int | None
    ml_false_per_1k_obs: float | None
    false_by_rule: dict[str, int]


@dataclass
class BenchmarkResult:
    config: BenchmarkConfig
    volume: dict[str, Any]
    results: list[EvaluationResult]
    alarms: list[AlarmMetrics]
    messy: list[MessyRun]
    ml_threshold: float | None
    elapsed_s: float

    def to_dict(self) -> dict[str, Any]:
        cfg = asdict(self.config)
        cfg["faults"] = self.config.faults.model_dump(mode="json")
        cfg["rules"] = self.config.rules.model_dump(mode="json")
        return {
            "config": cfg,
            "volume": self.volume,
            "results": [asdict(r) for r in self.results],
            "alarms": [asdict(a) for a in self.alarms],
            "messy": [asdict(m) for m in self.messy],
            "ml_threshold": self.ml_threshold,
            "elapsed_s": round(self.elapsed_s, 2),
        }


# --------------------------------------------------------------------------- runner
def _pipeline_output(
    messages: Sequence[Any], rules: RulesConfig
) -> tuple[ReplayRun, list[Observation]]:
    """Replay raw messages end to end; also return what the pipeline fed the engines."""
    fed: list[Observation] = []

    def collect(o: Observation) -> list[IntegrityEvent]:
        fed.append(o)
        return []

    return replay_through_engines(messages, rules, extra_detectors=[collect]), fed


def _clean_training(cfg: BenchmarkConfig, split: Split) -> list[Observation]:
    """Fault-free data as production sees it: messy-delivery raw messages through
    the real parsers and the pipeline. Training only on ground truth left the
    model blind to the longer steps that drops cause, which then raised false
    alarms on messy (but fault-free) feeds."""
    out: list[Observation] = []
    for seed in cfg.seeds(split):
        _, fed = _pipeline_output(simulate(cfg.sim(seed, Messiness.messy())).messages, cfg.rules)
        out.extend(_tag_obs(o, seed) for o in fed)
    return out


def _messy_run(
    cfg: BenchmarkConfig,
    delivery: str,
    messiness: Messiness,
    detector: Any | None,
) -> MessyRun:
    parts: list[FaultedData] = []
    rule_events: list[IntegrityEvent] = []
    ml_events: list[IntegrityEvent] = []
    totals: Counter[str] = Counter()
    for seed in cfg.seeds("test"):
        sim: SimResult = simulate(cfg.sim(seed, messiness))
        run, fed = _pipeline_output(sim.messages, cfg.rules)
        rule_events += _tag_events(run.integrity_events(), seed)
        if detector is not None:
            from skywatch.integrity.ml import detect_batch

            # Equivalent to StreamingAnomalyDetector on the pipeline's output (only
            # in-order observations reach it, and features are per track), but
            # scores in one batch instead of one sklearn call per observation.
            ml_events += _tag_events(detect_batch(detector, fed), seed)
        labels = [
            FaultLabel("source_dropout", f"source:{o.source}", o.start, o.end) for o in sim.outages
        ]
        parts.append(_tag_data(FaultedData(fed, labels, {}), seed))
        totals.update(
            messages=run.messages,
            observations=run.observations,
            to_engines=run.to_engines,
            duplicates=run.pipeline["duplicate"],
            late=run.pipeline["late"],
            rejected=run.pipeline["rejected"],
        )
    data = _merge(parts)
    r = evaluate(rule_events, data, f"rules ({delivery})", cfg.tolerance_s)
    m = evaluate(ml_events, data, f"ml ({delivery})", cfg.tolerance_s) if detector else None
    false_by_rule = {k: v.events - v.true_events for k, v in r.per_rule.items()}
    if m is not None and m.false_events:
        false_by_rule["ml_anomaly"] = m.false_events
    detected = r.per_fault["source_dropout"].detected if "source_dropout" in r.per_fault else 0
    return MessyRun(
        delivery=delivery,
        messages=totals["messages"],
        observations=totals["observations"],
        to_engines=totals["to_engines"],
        duplicates_dropped=totals["duplicates"],
        late_dropped=totals["late"],
        rejected=totals["rejected"],
        outages=len(data.labels),
        outages_detected=detected,
        rule_events=r.n_events,
        rule_false_events=r.false_events,
        rule_false_per_1k_obs=r.false_alarms_per_1k_clean_obs,
        ml_events=None if m is None else m.n_events,
        ml_false_events=None if m is None else m.false_events,
        ml_false_per_1k_obs=None if m is None else m.false_alarms_per_1k_clean_obs,
        false_by_rule={k: v for k, v in sorted(false_by_rule.items()) if v},
    )


def run_benchmark(cfg: BenchmarkConfig | None = None) -> BenchmarkResult:
    cfg = cfg or BenchmarkConfig()
    t0 = time.perf_counter()

    detector: Any | None = None
    threshold: float | None = None
    volume: dict[str, Any] = {}
    if cfg.ml:
        from skywatch.integrity.ml import train_detector

        train, val = _clean_training(cfg, "train"), _clean_training(cfg, "val")
        detector = train_detector(train, val, cfg.target_false_alarm_rate, seed=0)
        threshold = detector.threshold
        volume.update(train_observations=len(train), val_observations=len(val))

    parts: list[FaultedData] = []
    rules_ev: list[IntegrityEvent] = []
    ml_ev: list[IntegrityEvent] = []
    for seed in cfg.seeds("test"):
        truth = simulate(cfg.sim(seed)).truth
        data = inject_faults(truth, cfg.faults, seed=seed)
        rules_ev += _tag_events(run_rules(data.observations, cfg.rules), seed)
        if detector is not None:
            from skywatch.integrity.ml import detect_batch

            ml_ev += _tag_events(detect_batch(detector, data.observations), seed)
        parts.append(_tag_data(data, seed))
    test = _merge(parts)

    detectors: list[tuple[str, list[IntegrityEvent]]] = [("rules", rules_ev)]
    if detector is not None:
        combined = sorted(rules_ev + ml_ev, key=lambda e: e.observed_at)
        detectors += [("ml", ml_ev), ("rules+ml", combined)]
    results = [evaluate(ev, test, name, cfg.tolerance_s) for name, ev in detectors]
    alarms = [
        evaluate_alarms(group_alarms(ev, cfg.alarm_window_s), test, name, cfg.tolerance_s)
        for name, ev in detectors
    ]
    volume.update(
        test_observations=len(test.observations),
        test_clean_observations=results[0].n_clean_observations,
        test_track_hours=round(results[0].track_hours, 2),
        test_tracks=len({o.track_key for o in test.observations}),
        faults=dict(sorted(Counter(lb.fault_type for lb in test.labels).items())),
    )

    messy: list[MessyRun] = []
    if cfg.messy:
        messy.append(_messy_run(cfg, "clean delivery", Messiness(), detector))
        messy.append(_messy_run(cfg, "messy delivery", Messiness.messy(), detector))
    return BenchmarkResult(cfg, volume, results, alarms, messy, threshold, time.perf_counter() - t0)


# --------------------------------------------------------------------------- report
def _pct(x: float) -> str:
    return f"{100 * x:.1f}%"


def render_alarm_table(alarms: Sequence[AlarmMetrics]) -> str:
    lines = [
        "| Detector | Alarms | Events / alarm | Alarm precision "
        "| False alarms / 1k clean obs | False alarms / track-hour |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for a in alarms:
        lines.append(
            f"| {a.detector} | {a.n_alarms} | {a.events_per_alarm:.2f} | {a.precision:.3f} "
            f"| {a.false_alarms_per_1k_clean_obs:.2f} | {a.false_alarms_per_track_hour:.2f} |"
        )
    return "\n".join(lines) + "\n"


def render_messy_table(runs: Sequence[MessyRun]) -> str:
    lines = [
        "| Delivery | Messages | Observations | To rules | Duplicates dropped "
        "| Late (history only) | Outages (detected) | Rule events | Rule false alarms "
        "| Rule FA / 1k obs "
        "| ML events | ML false alarms | ML FA / 1k obs |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for m in runs:
        ml = (
            "– | – | –"
            if m.ml_events is None
            else f"{m.ml_events} | {m.ml_false_events} | {m.ml_false_per_1k_obs:.2f}"
        )
        lines.append(
            f"| {m.delivery} | {m.messages} | {m.observations} | {m.to_engines} "
            f"| {m.duplicates_dropped} | {m.late_dropped} | {m.outages} ({m.outages_detected}) "
            f"| {m.rule_events} | {m.rule_false_events} | {m.rule_false_per_1k_obs:.2f} | {ml} |"
        )
    return "\n".join(lines) + "\n"


def render_report(res: BenchmarkResult, command: str | None = None) -> str:
    cfg, v = res.config, res.volume
    fc = cfg.faults
    faults = ", ".join(f"{k}: {n}" for k, n in v["faults"].items())
    out = [
        "# Track Integrity metrics",
        "",
        "Generated by "
        + (f"`{command}`" if command else "`skywatch evaluate`")
        + " (deterministic: same arguments, same numbers). Do not edit by hand.",
        "",
        "## Detection on injected faults",
        "",
        "Event level (every detector output counts):",
        "",
        render_markdown(res.results).rstrip(),
        "",
        f"Alarm level (events of one rule on one track <= {cfg.alarm_window_s:g} s apart "
        "form one alarm):",
        "",
        render_alarm_table(res.alarms).rstrip(),
        "",
    ]
    if res.messy:
        out += [
            "## Messy delivery, no injected faults",
            "",
            "Same test seeds, raw messages replayed end to end through the real OpenSky / "
            "aisstream parsers and the track pipeline. The only real anomalies are the "
            "simulator's source outages; every other alert is a false alarm caused by "
            "delivery (duplicates, late messages, drops, outages).",
            "",
            render_messy_table(res.messy).rstrip(),
            "",
        ]
        noisy = [m for m in res.messy if m.false_by_rule]
        for m in noisy:
            parts = ", ".join(f"{k}: {n}" for k, n in m.false_by_rule.items())
            out.append(f"False alarms by rule ({m.delivery}): {parts}.")
        if noisy:
            out.append("")
    ml_line = (
        f"IsolationForest + out-of-range term, fitted on {v.get('train_observations', 0)} clean "
        f"observations (train seeds {cfg.seeds('train')}) and calibrated on "
        f"{v.get('val_observations', 0)} (validation seeds {cfg.seeds('val')}) for a "
        f"{_pct(cfg.target_false_alarm_rate)} clean-step false-alarm target "
        f"(threshold {res.ml_threshold:.4f})."
        if res.ml_threshold is not None
        else "ML detector disabled for this run."
    )
    out += [
        "## Methodology",
        "",
        f"- **Data.** `skywatch.sim` Texas traffic, {cfg.n_aircraft} aircraft (OpenSky polls "
        f"every 10-15 s) and {cfg.n_vessels} vessels (AIS every 2-30 s) per seed, "
        f"{cfg.minutes:g} min per seed. Test seeds {cfg.seeds('test')}: "
        f"{v['test_observations']} observations ({v['test_clean_observations']} clean) on "
        f"{v['test_tracks']} tracks, {v['test_track_hours']} track-hours.",
        f"- **Faults** (`inject_faults`, seed = test seed): per track "
        f"{_pct(fc.position_jump_rate)} teleport, {_pct(fc.altitude_spike_rate)} altitude "
        f"spike (aircraft), {_pct(fc.kinematic_rate)} wrong reported speed (moving points "
        f"only), {_pct(fc.duplicate_id_rate)} cloned transponder for "
        f"{fc.duplicate_duration_s:g} s; {fc.spoof_clusters} spoof cluster(s) of "
        f"{fc.spoof_cluster_size} fake IDs and {fc.source_dropouts} {fc.dropout_duration_s:g} s "
        f"source dropout(s) per seed. Injected: {faults}.",
        f"- **ML.** {ml_line}",
        f"- **Matching.** An event matches a fault when it is on the same track "
        f"(`source:<name>` for dropouts) within [start - {cfg.tolerance_s:g} s, "
        f"end + {cfg.tolerance_s:g} s]. Matching ignores which rule fired.",
        "- **Metrics.** Precision = matching events (or alarms) / all events (alarms). "
        "Recall = faults with at least one matching event / all faults. False alarms are "
        "unmatched events (alarms), normalised per 1000 clean observations and per track-hour. "
        "Latency = first matching event - fault start (clamped at 0; dropouts are only "
        "detectable once the silence exceeds the threshold).",
        f"- **Events vs alarms.** Events of the same rule on the same track chain into one "
        f"alarm while consecutive events are <= {cfg.alarm_window_s:g} s apart, so a detector "
        "that fires on every message of a 3-minute episode is not rewarded (or punished) "
        "for its chattiness. Recall and latency are identical at both levels.",
        "- **Caveats.** All data is simulated: real feeds have receiver coverage holes, "
        "multipath, MLAT positions, ground clutter and genuinely odd but legal manoeuvres "
        "that the simulator does not produce, so real-world false-alarm rates will be higher. "
        "Faults are synthetic and mostly gross (km-scale jumps, x0 / x0.1 / x3 / x4 speeds); "
        "subtle spoofing (slow drift) is not measured. The rules were debugged against this "
        "simulator, so a perfect rule score here is an upper bound, not a field result. The ML "
        "detector is trained on the same simulator that produces the test data; its "
        "event-level precision is flattered by alarm storms (see events / alarm), so quote the "
        f"alarm-level figure. Numbers are from {cfg.n_seeds} test seed(s); expect seed-to-seed "
        "variation.",
        "",
    ]
    return "\n".join(out)
