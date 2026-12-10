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
import json
import logging
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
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
    """Build live sources via ``skywatch.ingest.registry`` (written separately).

    Accepts either ``build_source(name) -> Source`` or a ``SOURCES``/``REGISTRY``
    mapping of name -> factory. Raises ``RuntimeError`` with a clear message
    if the registry is unavailable.
    """
    try:
        registry: Any = importlib.import_module("skywatch.ingest.registry")
    except ImportError as exc:
        raise RuntimeError(
            "live recording needs skywatch.ingest.registry, which is not available "
            f"in this build ({exc}). Use 'skywatch simulate' for synthetic data."
        ) from exc
    build = getattr(registry, "build_source", None)
    table = getattr(registry, "SOURCES", None) or getattr(registry, "REGISTRY", None)
    sources: list[Source] = []
    for name in names:
        if callable(build):
            sources.append(build(name))
        elif isinstance(table, dict) and name in table:
            sources.append(table[name]())
        else:
            raise RuntimeError(f"skywatch.ingest.registry cannot build source {name!r}")
    return sources


async def _record(sources: Sequence[Source], recorder: Callable[[RawMessage], Any]) -> None:
    log = logging.getLogger("skywatch.record")

    async def pump(src: Source) -> None:
        backoff = 1.0
        while True:
            try:
                async for msg in src.stream():
                    await recorder(msg)
                    backoff = 1.0
                log.warning("%s: stream ended, reconnecting in %.0fs", src.name, backoff)
            except Exception as exc:
                log.warning("%s: %s; reconnecting in %.0fs", src.name, exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    await asyncio.gather(*(pump(s) for s in sources))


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


# --------------------------------------------------------------------------- main

_REGISTRARS: list[Callable[[argparse._SubParsersAction[argparse.ArgumentParser]], None]] = [
    _register_simulate,
    _register_record,
    _register_replay_info,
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
