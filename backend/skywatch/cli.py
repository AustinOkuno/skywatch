"""``skywatch`` command-line entry point.

Each subcommand lives in its own ``_register_<name>`` function that adds a
subparser and sets ``func`` to a handler ``(args) -> int``. To add a command
(``serve``, ``whatif``, ``evaluate``...), write a register function and append
it to ``_REGISTRARS``. Heavy imports stay inside handlers so ``--help`` is fast.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import importlib.util
import json
import logging
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from skywatch.ingest.base import RawMessage, Source

Handler = Callable[[argparse.Namespace], int]


def _parse_dt(value: str) -> datetime:
    ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


# --------------------------------------------------------------------------- simulate


def _register_simulate(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("simulate", help="generate a synthetic Texas traffic recording")
    p.add_argument("--minutes", type=float, default=30.0)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--out", type=Path, required=True, help="output JSONL file")
    p.add_argument("--aircraft", type=int, default=25)
    p.add_argument("--vessels", type=int, default=15)
    p.add_argument("--start", type=_parse_dt, default=None, help="ISO UTC start time")
    p.add_argument("--messy", action="store_true", help="add duplicates/late/drops/outages")
    p.add_argument("--truth", type=Path, default=None, help="also write ground truth JSONL")
    p.set_defaults(func=_cmd_simulate)


def _cmd_simulate(args: argparse.Namespace) -> int:
    from skywatch.replay.recorder import write_recording
    from skywatch.sim import DEFAULT_START, Messiness, SimConfig, simulate

    cfg = SimConfig(
        seed=args.seed,
        start=args.start or DEFAULT_START,
        duration_s=args.minutes * 60.0,
        n_aircraft=args.aircraft,
        n_vessels=args.vessels,
        messiness=Messiness.messy() if args.messy else Messiness(),
    )
    result = simulate(cfg)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    n = write_recording(args.out, result.messages)
    if args.truth is not None:
        with args.truth.open("w") as fh:
            for obs in result.truth:
                fh.write(obs.model_dump_json() + "\n")
    print(f"wrote {n} messages to {args.out}")
    print("stats: " + ", ".join(f"{k}={v}" for k, v in result.stats.items()))
    for o in result.outages:
        print(f"outage: {o.source} {o.start.isoformat()} -> {o.end.isoformat()}")
    return 0


# --------------------------------------------------------------------------- record


def _load_sources(names: Sequence[str]) -> list[Source]:
    """Build live sources with the same registry (and env settings) as the server.

    Raises ``RuntimeError`` naming every source that can't run (e.g. a missing
    API key) so the user sees why instead of recording nothing.
    """
    from skywatch.config import Settings
    from skywatch.ingest.registry import build_sources

    entries = build_sources(Settings(skywatch_sources=",".join(names)))
    disabled = [f"{e.name}: {e.disabled_reason}" for e in entries if e.source is None]
    if disabled:
        raise RuntimeError("cannot record: " + "; ".join(disabled))
    return [e.source for e in entries if e.source is not None]


async def _record(sources: Sequence[Source], recorder: Callable[[RawMessage], Any]) -> None:
    """Record raw messages from every source; reconnects via :class:`SourceSupervisor`."""
    from skywatch.ingest.supervisor import IngestBatch, SourceSupervisor

    async def sink(batch: IngestBatch) -> None:
        await recorder(batch.raw)

    await asyncio.gather(*(SourceSupervisor(src, sink).run() for src in sources))


def _register_record(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("record", help="record live upstream messages to rotating JSONL")
    p.add_argument("--sources", required=True, help="comma-separated, e.g. opensky,aisstream")
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--rotate", choices=("hour", "none"), default="hour")
    p.add_argument("--max-mb", type=float, default=64.0, help="rotate when a file exceeds this")
    p.add_argument("--fsync", action="store_true", help="fsync after every line")
    p.set_defaults(func=_cmd_record)


def _cmd_record(args: argparse.Namespace) -> int:
    from skywatch.replay.recorder import Recorder

    names = [s.strip() for s in args.sources.split(",") if s.strip()]
    try:
        sources = _load_sources(names)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    recorder = Recorder(
        args.out_dir,
        rotate_by=args.rotate,
        max_bytes=int(args.max_mb * 1024 * 1024),
        fsync=args.fsync,
    )
    try:
        asyncio.run(_record(sources, recorder))
    except KeyboardInterrupt:
        pass
    finally:
        recorder.close()
        print(f"recorded {recorder.messages_written} messages", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------- replay-info


def recording_info(
    path: Path, gap_threshold_s: float = 60.0, late_threshold_s: float = 5.0
) -> dict[str, Any]:
    """Summarise a recording: counts, time span, gaps, disorder, lateness, duplicates.

    ``out_of_order`` counts messages whose ``received_at`` goes backwards in
    file order (should be 0 for a real recording). ``late`` counts messages
    received more than ``late_threshold_s`` after their payload timestamp;
    ``payload_time_regressions`` counts messages whose payload time is earlier
    than the latest one seen from the same source by more than ``late_threshold_s``.
    """
    from skywatch.replay.rebase import payload_time
    from skywatch.replay.recorder import ReadStats, read_recording

    stats = ReadStats()
    counts: Counter[str] = Counter()
    types: Counter[str] = Counter()
    first: dict[str, datetime] = {}
    last: dict[str, datetime] = {}
    gaps: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    out_of_order = 0
    prev: datetime | None = None
    seen: set[bytes] = set()
    duplicates = 0
    late = 0
    regressions = 0
    last_ptime: dict[str, datetime] = {}
    for msg in read_recording(path, stats):
        src = msg.source
        counts[src] += 1
        ptime = payload_time(msg)
        if ptime is not None:
            if (msg.received_at - ptime).total_seconds() > late_threshold_s:
                late += 1
            if src in last_ptime and ptime < last_ptime[src] - timedelta(seconds=late_threshold_s):
                regressions += 1
            last_ptime[src] = max(ptime, last_ptime.get(src, ptime))
        if isinstance(msg.payload, dict) and isinstance(msg.payload.get("MessageType"), str):
            types[f"{src}:{msg.payload['MessageType']}"] += 1
        if src in last:
            gap = (msg.received_at - last[src]).total_seconds()
            if gap >= gap_threshold_s:
                gaps[src].append((last[src], gap))
        first.setdefault(src, msg.received_at)
        last[src] = max(last.get(src, msg.received_at), msg.received_at)
        if prev is not None and msg.received_at < prev:
            out_of_order += 1
        prev = msg.received_at if prev is None else max(prev, msg.received_at)
        blob = (src + json.dumps(msg.payload, sort_keys=True)).encode()
        key = hashlib.blake2b(blob, digest_size=16).digest()
        if key in seen:
            duplicates += 1
        seen.add(key)
    return {
        "files": [str(f) for f in stats.files],
        "messages": stats.messages,
        "corrupt_lines": stats.corrupt,
        "truncated_lines": stats.truncated,
        "out_of_order": out_of_order,
        "duplicate_payloads": duplicates,
        "late": late,
        "payload_time_regressions": regressions,
        "per_source": {
            s: {
                "count": counts[s],
                "first": first[s].isoformat(),
                "last": last[s].isoformat(),
                "span_s": (last[s] - first[s]).total_seconds(),
                "gaps": [{"after": t.isoformat(), "gap_s": round(g, 1)} for t, g in gaps[s]],
            }
            for s in sorted(counts)
        },
        "message_types": dict(sorted(types.items())),
        "start": min(first.values()).isoformat() if first else None,
        "end": max(last.values()).isoformat() if last else None,
    }


def _register_replay_info(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("replay-info", help="summarise a recording file or directory")
    p.add_argument("path", type=Path)
    p.add_argument("--gap", type=float, default=60.0, help="report gaps >= this many seconds")
    p.add_argument("--late", type=float, default=5.0, help="lateness threshold in seconds")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    p.set_defaults(func=_cmd_replay_info)


def _cmd_replay_info(args: argparse.Namespace) -> int:
    if not args.path.exists():
        print(f"error: {args.path} does not exist", file=sys.stderr)
        return 2
    info = recording_info(args.path, args.gap, args.late)
    if args.json:
        print(json.dumps(info, indent=2))
        return 0
    print(f"messages: {info['messages']}  (files: {len(info['files'])})")
    print(f"span: {info['start']} -> {info['end']}")
    print(
        f"corrupt lines: {info['corrupt_lines']}  truncated: {info['truncated_lines']}  "
        f"out-of-order: {info['out_of_order']}  duplicate payloads: {info['duplicate_payloads']}"
    )
    print(
        f"late (> {args.late:g}s after payload time): {info['late']}  "
        f"payload-time regressions: {info['payload_time_regressions']}"
    )
    for src, s in info["per_source"].items():
        print(f"  {src}: {s['count']} msgs, {s['span_s']:.0f}s, {s['first']} -> {s['last']}")
        for g in s["gaps"]:
            print(f"    gap {g['gap_s']}s after {g['after']}")
    for t, n in info["message_types"].items():
        print(f"  {t}: {n}")
    return 0


# --------------------------------------------------------------------------- evaluate


LIVE_MARKER = "<!-- live-data-results: maintained by hand from `skywatch live-report`; "
LIVE_MARKER += "`skywatch evaluate` keeps everything from here down -->"


def keep_live_section(report: str, out: Path) -> str:
    """Append the existing hand-maintained live-data section (from LIVE_MARKER on).

    ``evaluate`` regenerates the simulated benchmark; real-traffic results come from
    recordings that are not in the repo, so they must survive a regeneration.
    """
    if not out.exists():
        return report
    old = out.read_text()
    i = old.find(LIVE_MARKER)
    if i < 0:
        return report
    return report.rstrip("\n") + "\n\n" + old[i:]


def _register_evaluate(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("evaluate", help="benchmark Track Integrity on simulated traffic")
    p.add_argument("--seeds", type=int, default=3, help="seeds per split (train/val/test)")
    p.add_argument("--minutes", type=float, default=30.0, help="simulated minutes per seed")
    p.add_argument("--aircraft", type=int, default=25)
    p.add_argument("--vessels", type=int, default=15)
    p.add_argument("--rules", type=Path, default=None, help="RulesConfig JSON (default: built-in)")
    p.add_argument("--no-ml", action="store_true", help="skip the ML detector")
    p.add_argument("--no-messy", action="store_true", help="skip the messy-delivery run")
    p.add_argument("--alarm-window", type=float, default=60.0, help="alarm grouping gap (s)")
    p.add_argument("--out", type=Path, default=Path("docs/METRICS.md"), help="markdown report")
    p.add_argument("--json", type=Path, default=None, help="also write raw results as JSON")
    p.set_defaults(func=_cmd_evaluate)


def _cmd_evaluate(args: argparse.Namespace) -> int:
    from skywatch.integrity.benchmark import BenchmarkConfig, render_report, run_benchmark
    from skywatch.integrity.rules import RulesConfig
    from skywatch.integrity.whatif import load_rules

    if args.seeds < 1 or args.minutes <= 0:
        print("error: --seeds must be >= 1 and --minutes > 0", file=sys.stderr)
        return 2
    ml = not args.no_ml
    if ml and importlib.util.find_spec("sklearn") is None:
        print("warning: scikit-learn not installed; running without ML", file=sys.stderr)
        ml = False
    cfg = BenchmarkConfig(
        n_seeds=args.seeds,
        minutes=args.minutes,
        n_aircraft=args.aircraft,
        n_vessels=args.vessels,
        rules=load_rules(args.rules) if args.rules else RulesConfig(),
        alarm_window_s=args.alarm_window,
        ml=ml,
        messy=not args.no_messy,
    )
    result = run_benchmark(cfg)
    command = f"skywatch evaluate --seeds {args.seeds} --minutes {args.minutes:g}"
    if args.aircraft != 25 or args.vessels != 15:
        command += f" --aircraft {args.aircraft} --vessels {args.vessels}"
    if args.rules:
        command += f" --rules {args.rules}"
    report = render_report(result, command)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(keep_live_section(report, args.out))
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(result.to_dict(), indent=2, default=str) + "\n")
    for r in result.results:
        print(
            f"{r.detector:>9}: precision {r.precision:.3f}  recall {r.recall:.3f}  "
            f"false alarms/1k clean obs {r.false_alarms_per_1k_clean_obs:.2f}"
        )
    for m in result.messy:
        print(f"{m.delivery}: rule false alarms {m.rule_false_events}")
    print(f"wrote {args.out} in {result.elapsed_s:.1f}s")
    return 0


# --------------------------------------------------------------------------- live-report


def _register_live_report(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "live-report",
        help="summarise a real recording: delivery, data age and integrity alarms per track-hour",
    )
    p.add_argument("recording", type=Path, help="JSONL recording file or directory")
    p.add_argument("--rules", type=Path, default=None, help="RulesConfig JSON (default: built-in)")
    p.add_argument("--alarm-window", type=float, default=60.0, help="alarm grouping gap (s)")
    p.add_argument("--json", type=Path, default=None, help="write the full report (with alarms)")
    p.add_argument("--start", type=_parse_dt, default=None, help="UTC start (inclusive, received)")
    p.add_argument("--end", type=_parse_dt, default=None, help="UTC end (exclusive, received)")
    p.set_defaults(func=_cmd_live_report)


def _cmd_live_report(args: argparse.Namespace) -> int:
    from skywatch.integrity.whatif import load_rules
    from skywatch.livereport import live_report, render_markdown
    from skywatch.replay.recorder import read_recording

    if not args.recording.exists():
        print(f"error: {args.recording} does not exist", file=sys.stderr)
        return 2
    start, end = args.start, args.end

    def messages() -> Iterator[RawMessage]:
        # A time slice (e.g. tune on the first half, test on the second) by receive time.
        for m in read_recording(args.recording):
            if (start is None or m.received_at >= start) and (end is None or m.received_at < end):
                yield m

    report = live_report(
        messages,
        load_rules(args.rules) if args.rules else None,
        alarm_window_s=args.alarm_window,
    )
    command = f"skywatch live-report {args.recording.name}"
    if start is not None:
        command += f" --start {start.isoformat()}"
    if end is not None:
        command += f" --end {end.isoformat()}"
    print(render_markdown(report, command), end="")
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2) + "\n")
    return 0


# --------------------------------------------------------------------------- import-marinecadastre


def _register_import_marinecadastre(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    p = sub.add_parser(
        "import-marinecadastre",
        help="turn a NOAA MarineCadastre AIS CSV (or clip) into a replayable recording",
    )
    p.add_argument("csv", type=Path, help="MarineCadastre daily CSV (decompressed) or a clip")
    p.add_argument("--out", type=Path, required=True, help="output JSONL recording")
    p.add_argument("--bbox", default=None, help="min_lat,min_lon,max_lat,max_lon filter")
    p.add_argument("--start", type=_parse_dt, default=None, help="UTC start (inclusive)")
    p.add_argument("--end", type=_parse_dt, default=None, help="UTC end (exclusive)")
    p.set_defaults(func=_cmd_import_marinecadastre)


def _cmd_import_marinecadastre(args: argparse.Namespace) -> int:
    from skywatch.config import _bbox
    from skywatch.ingest.marinecadastre import read_csv
    from skywatch.replay.recorder import write_recording

    if not args.csv.exists():
        print(f"error: {args.csv} does not exist", file=sys.stderr)
        return 2
    bbox = _bbox(args.bbox) if args.bbox else None
    n = write_recording(args.out, read_csv(args.csv, bbox=bbox, start=args.start, end=args.end))
    print(f"wrote {n} messages to {args.out}")
    return 0


# --------------------------------------------------------------------------- ais-probe


def _register_ais_probe(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "ais-probe", help="check an AIS recording against the fixed Texas coverage criteria"
    )
    p.add_argument("recording", type=Path, help="JSONL recording file or directory")
    p.add_argument("--source", default="openwaters", help="AIS source name in the recording")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    p.set_defaults(func=_cmd_ais_probe)


def _cmd_ais_probe(args: argparse.Namespace) -> int:
    from skywatch.config import Settings
    from skywatch.probe import ais_coverage
    from skywatch.replay.recorder import read_recording

    if not args.recording.exists():
        print(f"error: {args.recording} does not exist", file=sys.stderr)
        return 2
    bbox = Settings().ais_bbox_tuple
    r = ais_coverage(lambda: read_recording(args.recording), args.source, bbox)
    if args.json:
        print(json.dumps(r, indent=2))
    else:
        c = r["criteria"]
        print(f"{r['source']}: {r['messages']} messages over {r['minutes']} min")
        print(f"distinct MMSIs: {r['distinct_mmsis']} (need >= {c['min_mmsis']})")
        for name, n in r["per_area"].items():
            print(f"  {name}: {n} MMSIs (need >= {c['min_per_area']})")
        print(
            f"delay median {r['median_delay_s']} s, p95 {r['p95_delay_s']} s "
            f"(need median < {c['max_median_delay_s']:g} s)"
        )
        print(
            "PASS"
            if r["passed"]
            else "FAIL: " + ", ".join(k for k, v in r["checks"].items() if not v)
        )
    return 0 if r["passed"] else 1


# --------------------------------------------------------------------------- whatif


def _register_whatif(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "whatif", help="replay a recording against candidate alert rules and diff the alerts"
    )
    p.add_argument("recording", type=Path, help="JSONL recording file or directory")
    p.add_argument("--rules", type=Path, required=True, help="candidate RulesConfig JSON")
    p.add_argument("--baseline", type=Path, default=None, help="baseline RulesConfig JSON")
    p.add_argument("--geofences", type=Path, default=None, help="geofence JSON (both runs)")
    p.add_argument("--limit", type=int, default=20, help="alerts listed per side")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    p.set_defaults(func=_cmd_whatif)


def _fmt_alert(a: Any) -> str:
    return f"  {a.at.isoformat()}  {a.rule:<24} {a.track_key:<22} {a.message}"


def _cmd_whatif(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from skywatch.integrity.whatif import load_geofences, load_rules, run_whatif
    from skywatch.replay.recorder import read_recording

    for path in (args.recording, args.rules, args.baseline, args.geofences):
        if path is not None and not path.exists():
            print(f"error: {path} does not exist", file=sys.stderr)
            return 2
    try:
        candidate = load_rules(args.rules)
        baseline = load_rules(args.baseline) if args.baseline else None
        fences = load_geofences(args.geofences) if args.geofences else []
    except (ValidationError, ValueError) as exc:
        print(f"error: invalid config: {exc}", file=sys.stderr)
        return 2
    result = run_whatif(lambda: read_recording(args.recording), candidate, baseline, fences)
    if args.json:
        print(json.dumps(result.to_dict(limit=args.limit), indent=2))
        return 0
    b, c = result.baseline, result.candidate
    print(
        f"replayed {b.messages} messages -> {b.observations} observations, "
        f"{b.to_engines} to engines (duplicates {b.pipeline['duplicate']}, "
        f"late {b.pipeline['late']}, rejected {b.pipeline['rejected']})"
    )
    if fences:
        print(f"geofences: {len(fences)}")
    print(f"\n{'rule':<26}{'baseline':>10}{'candidate':>11}{'delta':>8}")
    for rule, nb, nc in result.rule_table():
        print(f"{rule:<26}{nb:>10}{nc:>11}{nc - nb:>+8}")
    print(f"{'total':<26}{len(b.alerts):>10}{len(c.alerts):>11}{len(c.alerts) - len(b.alerts):>+8}")
    print(
        f"\ncommon {result.common}, only in candidate {len(result.only_candidate)}, "
        f"only in baseline {len(result.only_baseline)}"
    )
    for title, alerts in (
        ("only in candidate", result.only_candidate),
        ("only in baseline", result.only_baseline),
    ):
        if not alerts:
            continue
        shown = alerts[: args.limit]
        print(f"\n{title} (first {len(shown)} of {len(alerts)}):")
        for a in shown:
            print(_fmt_alert(a))
    return 0


# --------------------------------------------------------------------------- bench


def _register_bench(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("bench", help="measure throughput, latency and memory on simulated traffic")
    p.add_argument("--aircraft", type=int, default=300)
    p.add_argument("--vessels", type=int, default=200)
    p.add_argument("--minutes", type=float, default=10.0, help="simulated minutes per pass")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--repeats", type=int, default=3, help="timed passes (median reported)")
    p.add_argument("--warmup", type=int, default=1, help="untimed passes first")
    p.add_argument("--subscribers", type=int, default=50, help="WebSocket-style client queues")
    p.add_argument(
        "--memory-minutes", type=float, default=60.0, help="simulated minutes for memory (0: skip)"
    )
    p.add_argument("--db", default=None, help="PostgreSQL URL for the database stages")
    p.add_argument("--out", type=Path, default=None, help="write a markdown report here")
    p.add_argument("--json", type=Path, default=None, help="write raw results as JSON here")
    p.set_defaults(func=_cmd_bench)


def _cmd_bench(args: argparse.Namespace) -> int:
    from skywatch.bench import BenchConfig, render_report, run_bench, write_report

    try:
        cfg = BenchConfig(
            aircraft=args.aircraft,
            vessels=args.vessels,
            minutes=args.minutes,
            seed=args.seed,
            repeats=args.repeats,
            warmup=args.warmup,
            subscribers=args.subscribers,
            memory_minutes=args.memory_minutes,
            db_url=args.db,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    res = run_bench(cfg, progress=lambda m: print(f"... {m}", file=sys.stderr))
    command = (
        f"skywatch bench --aircraft {cfg.aircraft} --vessels {cfg.vessels} "
        f"--minutes {cfg.minutes:g} --seed {cfg.seed}"
    )
    if cfg.db_url:
        command += " --db <url>"
    if args.out is not None:
        write_report(args.out, render_report(res, command))
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(res.to_dict(), indent=2, default=str) + "\n")
    svc = res.service
    print(f"parse:   {res.parse['observations_per_s']:,.0f} obs/s")
    print(
        f"service: {svc['observations_per_s']:,.0f} obs/s  handle p50/p95/p99 "
        f"{svc['handle_us']['p50']:.1f}/{svc['handle_us']['p95']:.1f}/"
        f"{svc['handle_us']['p99']:.1f} us"
    )
    if res.fanout is not None:
        print(
            f"fan-out: {res.fanout['observations_per_s']:,.0f} obs/s with "
            f"{res.fanout['subscribers']} subscribers"
        )
    if res.postgres is not None:
        print(
            f"postgres writer: {res.postgres['writer']['rows_per_s']:,.0f} rows/s; "
            f"e2e {res.postgres['e2e']['observations_per_s']:,.0f} obs/s"
        )
    if res.memory is not None:
        print(f"memory:  peak {res.memory['peak_mib']:.1f} MiB traced")
    print(f"done in {res.elapsed_s:.1f}s")
    return 0


# --------------------------------------------------------------------------- export-demo


def _register_export_demo(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "export-demo", help="replay a recording through the live service into a web-demo timeline"
    )
    p.add_argument("--recording", type=Path, required=True, help="JSONL recording file or dir")
    p.add_argument("--geofences", type=Path, default=None, help="geofence JSON")
    p.add_argument("--out", type=Path, required=True, help="output JSON (e.g. demo.json)")
    p.add_argument("--no-faults", action="store_true", help="don't inject demonstration faults")
    p.add_argument("--seed", type=int, default=7, help="fault injection seed")
    p.add_argument(
        "--marinecadastre",
        type=Path,
        default=None,
        help="MarineCadastre CSV clip: real ships replace the recording's AIS",
    )
    p.add_argument("--minutes", type=float, default=20.0, help="demo length with --marinecadastre")
    p.set_defaults(func=_cmd_export_demo)


def _cmd_export_demo(args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from skywatch.demo import export_demo, load_demo_geofences, write_demo
    from skywatch.replay.recorder import read_recording

    for path in (args.recording, args.geofences, args.marinecadastre):
        if path is not None and not path.exists():
            print(f"error: {path} does not exist", file=sys.stderr)
            return 2
    try:
        fences = load_demo_geofences(args.geofences) if args.geofences else []
    except (ValidationError, ValueError) as exc:
        print(f"error: invalid geofences: {exc}", file=sys.stderr)
        return 2
    kwargs: dict[str, Any] = {"seed": args.seed, "recording_name": args.recording.name}
    if args.no_faults:
        kwargs["faults"] = None
    try:
        messages: Iterable[RawMessage] = read_recording(args.recording)
        if args.marinecadastre is not None:
            from skywatch.demo import mix_real_ships

            messages, provenance, note = mix_real_ships(messages, args.marinecadastre, args.minutes)
            kwargs.update(
                provenance=provenance,
                note=note,
                recording_name=f"{args.marinecadastre.name} + {args.recording.name}",
            )
        export = export_demo(messages, fences, **kwargs)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    size = write_demo(export, args.out)
    print(
        f"wrote {args.out}: {len(export.data['messages'])} messages over "
        f"{export.data['duration_s']:.0f}s, {size / 1024:.0f} KiB"
    )
    print("  " + ", ".join(f"{k}={v}" for k, v in export.counts().items()))
    if export.labels:
        print(f"  injected faults (for demonstration): {len(export.labels)}")
    return 0


# --------------------------------------------------------------------------- main

_REGISTRARS: list[Callable[[argparse._SubParsersAction[argparse.ArgumentParser]], None]] = [
    _register_simulate,
    _register_record,
    _register_replay_info,
    _register_evaluate,
    _register_live_report,
    _register_ais_probe,
    _register_import_marinecadastre,
    _register_whatif,
    _register_bench,
    _register_export_demo,
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="skywatch", description="SkyWatch tools")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    for register in _REGISTRARS:
        register(sub)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    func: Handler = args.func
    return func(args)


if __name__ == "__main__":
    sys.exit(main())
