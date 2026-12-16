"""Summarise a *real* recording: delivery quality, data age and integrity alarms.

``skywatch evaluate`` scores detectors on simulated traffic with ground truth.
A live recording has no ground truth, so this report only states what was
observed: how much traffic, how messy its delivery was, how old positions were
on arrival, and how many integrity alarms the default rules raised per
track-hour. Whether an alarm is false needs a person to look at it, so every
alarm is listed for review.

Pure function of the recording (time comes from ``received_at``), so the same
file always gives the same report.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from skywatch.ingest.base import RawMessage
from skywatch.ingest.registry import default_parsers
from skywatch.integrity.benchmark import group_alarms
from skywatch.integrity.rules import RulesConfig
from skywatch.integrity.whatif import replay_through_engines
from skywatch.models import Observation

Parser = Callable[[RawMessage], Iterable[Observation]]

# A track that goes quiet for longer than this is not "being tracked" during
# the gap, so the gap does not count towards track-hours.
TRACK_GAP_S = 300.0


def _quantiles(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    v = sorted(values)

    def q(p: float) -> float:
        return round(v[min(len(v) - 1, int(p * len(v)))], 2)

    return {"p50": q(0.5), "p95": q(0.95), "p99": q(0.99), "max": round(v[-1], 2)}


@dataclass
class _TrackSpan:
    last: datetime
    seconds: float = 0.0


@dataclass
class _SourceTally:
    observations: int = 0
    ages: list[float] = field(default_factory=list)
    tracks: dict[str, _TrackSpan] = field(default_factory=dict)

    def add(self, obs: Observation) -> None:
        self.observations += 1
        self.ages.append((obs.received_at - obs.observed_at).total_seconds())
        span = self.tracks.get(obs.track_key)
        if span is None:
            self.tracks[obs.track_key] = _TrackSpan(obs.observed_at)
            return
        dt = (obs.observed_at - span.last).total_seconds()
        if 0 < dt <= TRACK_GAP_S:
            span.seconds += dt
        span.last = max(span.last, obs.observed_at)

    @property
    def track_hours(self) -> float:
        return sum(s.seconds for s in self.tracks.values()) / 3600.0


def _tapped(parsers: Mapping[str, Parser], tally: dict[str, _SourceTally]) -> dict[str, Parser]:
    def wrap(name: str, fn: Parser) -> Parser:
        def parse(msg: RawMessage) -> Iterator[Observation]:
            for obs in fn(msg):
                tally[name].add(obs)
                yield obs

        return parse

    return {name: wrap(name, fn) for name, fn in parsers.items()}


def live_report(
    messages: Callable[[], Iterable[RawMessage]],
    rules: RulesConfig | None = None,
    *,
    alarm_window_s: float = 60.0,
) -> dict[str, Any]:
    """Replay ``messages`` through the production parsers, pipeline and rules."""
    tally: dict[str, _SourceTally] = defaultdict(_SourceTally)
    raw_counts: Counter[str] = Counter()
    first: datetime | None = None
    last: datetime | None = None

    def counted() -> Iterator[RawMessage]:
        nonlocal first, last
        for msg in messages():
            raw_counts[msg.source] += 1
            first = msg.received_at if first is None else min(first, msg.received_at)
            last = msg.received_at if last is None else max(last, msg.received_at)
            yield msg

    parsers = default_parsers()
    run = replay_through_engines(counted, rules, parsers=_tapped(parsers, tally))
    parse_errors = {
        name: int(getattr(getattr(fn, "__self__", None), "parse_errors", 0))
        for name, fn in parsers.items()
    }
    events = run.integrity_events()
    alarms = group_alarms(events, alarm_window_s)
    track_hours = sum(t.track_hours for t in tally.values())
    per_rule = Counter(a.rule for a in alarms)
    span_h = ((last - first).total_seconds() / 3600.0) if first and last else 0.0
    return {
        "start": first.isoformat() if first else None,
        "end": last.isoformat() if last else None,
        "span_hours": round(span_h, 3),
        "messages": run.messages,
        "observations": run.observations,
        "pipeline": run.pipeline,
        "parse_errors": {k: v for k, v in parse_errors.items() if v or k in raw_counts},
        "per_source": {
            name: {
                "messages": raw_counts[name],
                "observations": t.observations,
                "tracks": len(t.tracks),
                "track_hours": round(t.track_hours, 2),
                # received_at - observed_at: how old a position is when it arrives.
                "data_age_s": _quantiles(t.ages),
            }
            for name, t in sorted(tally.items())
        },
        "track_hours": round(track_hours, 2),
        "integrity_events": len(events),
        "alarms": len(alarms),
        "alarm_window_s": alarm_window_s,
        "alarms_per_track_hour": round(len(alarms) / track_hours, 4) if track_hours else None,
        "alarms_per_rule": dict(sorted(per_rule.items())),
        "alarm_list": [
            {
                "rule": a.rule,
                "track_key": a.track_key,
                "start": a.start.isoformat(),
                "end": a.end.isoformat(),
                "events": len(a.events),
                "message": a.events[0].message,
            }
            for a in alarms
        ],
    }


def render_markdown(report: Mapping[str, Any], command: str) -> str:
    """Markdown summary for docs/METRICS.md (numbers only, no interpretation)."""
    lines = [
        f"Generated by `{command}`.",
        "",
        f"- Recording: {report['start']} -> {report['end']} ({report['span_hours']:.2f} h), "
        f"{report['messages']} raw messages, {report['observations']} observations.",
        f"- Pipeline: {', '.join(f'{k} {v}' for k, v in report['pipeline'].items())}.",
        f"- Parse errors: {', '.join(f'{k} {v}' for k, v in report['parse_errors'].items())}.",
        "",
        "| Source | Messages | Observations | Tracks | Track-hours | "
        "Data age p50 / p95 / p99 (s) |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for name, s in report["per_source"].items():
        age = s["data_age_s"]
        age_s = f"{age['p50']} / {age['p95']} / {age['p99']}" if age else "-"
        lines.append(
            f"| {name} | {s['messages']} | {s['observations']} | {s['tracks']} | "
            f"{s['track_hours']} | {age_s} |"
        )
    rate = report["alarms_per_track_hour"]
    lines += [
        "",
        f"Integrity (default rules): {report['integrity_events']} events in "
        f"{report['alarms']} alarms (same rule + track within {report['alarm_window_s']:g} s) "
        f"over {report['track_hours']} track-hours = "
        f"{'-' if rate is None else f'{rate:.4f}'} alarms per track-hour.",
    ]
    if report["alarms_per_rule"]:
        lines.append(
            "Per rule: " + ", ".join(f"{k} {v}" for k, v in report["alarms_per_rule"].items()) + "."
        )
    return "\n".join(lines) + "\n"
