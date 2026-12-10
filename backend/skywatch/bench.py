"""``skywatch bench``: measured, reproducible performance numbers.

Generates messy simulated Texas traffic with :mod:`skywatch.sim`, then measures

1. **parse** — raw upstream messages → :class:`Observation` through the real
   adapters (:func:`skywatch.ingest.registry.default_parsers`);
2. **service** — observations through :meth:`TrackingService.handle_observation`
   (pipeline, geofences, integrity rules, broadcast, writer queue) with an
   in-memory repository: throughput and per-observation latency percentiles;
3. **fan-out** — the same with ``subscribers`` WebSocket-style client queues:
   latency from ``handle_observation`` entry to the message sitting on every
   client queue, and to the first client's consumer task receiving it;
4. **postgres** (only with a database URL) — sustained write throughput of
   :class:`StoreWriter` + :class:`Repository`, and the whole service end to end
   including the final drain of the write queue;
5. **memory** — ``tracemalloc`` over a long simulated run (default one hour)
   to check that service state stays bounded.

Each timed section runs ``warmup`` untimed passes, then ``repeats`` timed
passes; the report gives the median. The service is driven like production:
one raw message at a time, yielding to the event loop after each, with a
housekeeping pass every 2 simulated seconds against a simulated clock.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import os
import platform
import statistics
import time
import tracemalloc
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from skywatch.ingest.base import RawMessage
from skywatch.ingest.registry import default_parsers
from skywatch.models import EntityKind, Observation
from skywatch.pipeline import TrackPipeline
from skywatch.schemas import GeofenceCreate
from skywatch.service import YIELD_EVERY, Broadcaster, TrackingService
from skywatch.sim import Messiness, SimConfig, SimResult, simulate
from skywatch.store.memory import MemoryRepository
from skywatch.store.writer import StoreWriter

HOUSEKEEPING_S = 2.0
REPORT_MARKER = "<!-- end of generated report: notes below this line are kept on regeneration -->"

# Fences around the simulated airports and ports, so geofence work and alerts
# are part of the measured load. [lon, lat] rings.


def _box(lat: float, lon: float, half_deg: float) -> list[tuple[float, float]]:
    return [
        (lon - half_deg, lat - half_deg),
        (lon + half_deg, lat - half_deg),
        (lon + half_deg, lat + half_deg),
        (lon - half_deg, lat + half_deg),
    ]


BENCH_FENCES: tuple[GeofenceCreate, ...] = (
    GeofenceCreate(name="KSAT area", kinds=[EntityKind.AIRCRAFT], polygon=_box(29.53, -98.47, 0.2)),
    GeofenceCreate(name="KAUS area", kinds=[EntityKind.AIRCRAFT], polygon=_box(30.19, -97.67, 0.2)),
    GeofenceCreate(name="KIAH area", kinds=[EntityKind.AIRCRAFT], polygon=_box(29.99, -95.34, 0.2)),
    GeofenceCreate(name="KHOU area", kinds=[EntityKind.AIRCRAFT], polygon=_box(29.65, -95.28, 0.1)),
    GeofenceCreate(name="Houston metro", polygon=_box(29.8, -95.3, 0.6)),
    GeofenceCreate(
        name="Bolivar Roads", kinds=[EntityKind.VESSEL], polygon=_box(29.35, -94.74, 0.05)
    ),
    GeofenceCreate(
        name="Barbours Cut", kinds=[EntityKind.VESSEL], polygon=_box(29.68, -94.99, 0.04)
    ),
    GeofenceCreate(
        name="Corpus jetties", kinds=[EntityKind.VESSEL], polygon=_box(27.83, -97.04, 0.04)
    ),
    GeofenceCreate(name="Freeport", kinds=[EntityKind.VESSEL], polygon=_box(28.94, -95.31, 0.04)),
    GeofenceCreate(
        name="Galveston anchorage", kinds=[EntityKind.VESSEL], polygon=_box(29.18, -94.53, 0.05)
    ),
)


@dataclass(frozen=True, slots=True)
class BenchConfig:
    aircraft: int = 300
    vessels: int = 200
    minutes: float = 10.0
    seed: int = 7
    repeats: int = 3
    warmup: int = 1
    subscribers: int = 50
    memory_minutes: float = 60.0
    db_url: str | None = None

    def __post_init__(self) -> None:
        if self.aircraft < 0 or self.vessels < 0 or self.aircraft + self.vessels == 0:
            raise ValueError("need at least one aircraft or vessel")
        if self.minutes <= 0 or self.memory_minutes < 0:
            raise ValueError("minutes must be > 0 and memory_minutes >= 0")
        if self.repeats < 1 or self.warmup < 0 or self.subscribers < 0:
            raise ValueError("repeats must be >= 1, warmup and subscribers >= 0")

    def sim(self, minutes: float) -> SimConfig:
        return SimConfig(
            seed=self.seed,
            duration_s=minutes * 60.0,
            n_aircraft=self.aircraft,
            n_vessels=self.vessels,
            # Messy delivery without outages: an outage only removes load.
            messiness=Messiness(duplicate_rate=0.03, late_rate=0.04, drop_rate=0.02),
        )


# --------------------------------------------------------------------------- helpers


def percentiles_us(samples_ns: Sequence[int]) -> dict[str, float]:
    """p50/p95/p99/max of nanosecond samples, in microseconds (nearest rank)."""
    if not samples_ns:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "n": 0}
    s = sorted(samples_ns)
    n = len(s)

    def rank(q: float) -> float:
        return s[min(n - 1, max(0, int(q * n + 0.5) - 1))] / 1000.0

    return {"p50": rank(0.50), "p95": rank(0.95), "p99": rank(0.99), "max": s[-1] / 1000.0, "n": n}


def _median_dicts(runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Element-wise median of numeric leaves; non-numeric leaves from the first run."""
    first = runs[0]
    out: dict[str, Any] = {}
    for k, v in first.items():
        if isinstance(v, dict):
            out[k] = _median_dicts([r[k] for r in runs])
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            med = statistics.median(r[k] for r in runs)
            out[k] = med if isinstance(v, float) or med != int(med) else int(med)
        else:
            out[k] = v
    return out


def environment() -> dict[str, Any]:
    cpu = platform.processor() or platform.machine()
    with contextlib.suppress(OSError):
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    import pydantic
    import sqlalchemy

    return {
        "cpu": cpu,
        "cores": os.cpu_count() or 0,
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "platform": platform.platform(terse=True),
        "pydantic": pydantic.VERSION,
        "sqlalchemy": sqlalchemy.__version__,
    }


Parsed = list[tuple[RawMessage, list[Observation]]]


def parse_all(messages: Sequence[RawMessage]) -> Parsed:
    parsers = default_parsers()
    out: Parsed = []
    for m in messages:
        parser = parsers.get(m.source)
        out.append((m, list(parser(m)) if parser is not None else []))
    return out


# --------------------------------------------------------------------------- parse


def bench_parse(messages: Sequence[RawMessage]) -> dict[str, Any]:
    by_source: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])  # msgs, obs, ns
    parsers = default_parsers()
    t_all = time.perf_counter_ns()
    for m in messages:
        parser = parsers.get(m.source)
        if parser is None:
            continue
        t0 = time.perf_counter_ns()
        n = len(list(parser(m)))
        dt = time.perf_counter_ns() - t0
        acc = by_source[m.source]
        acc[0] += 1
        acc[1] += n
        acc[2] += dt
    total_ns = time.perf_counter_ns() - t_all
    n_msgs = sum(v[0] for v in by_source.values())
    n_obs = sum(v[1] for v in by_source.values())
    return {
        "messages": n_msgs,
        "observations": n_obs,
        "seconds": total_ns / 1e9,
        "messages_per_s": n_msgs / (total_ns / 1e9),
        "observations_per_s": n_obs / (total_ns / 1e9),
        "per_source": {
            src: {
                "messages": v[0],
                "observations": v[1],
                "us_per_message": v[2] / v[0] / 1000.0 if v[0] else 0.0,
                "us_per_observation": v[2] / v[1] / 1000.0 if v[1] else 0.0,
            }
            for src, v in sorted(by_source.items())
        },
    }


# --------------------------------------------------------------------------- service


class TimedBroadcaster(Broadcaster):
    """Broadcaster that records, per message type, the time from the current
    ``handle_observation`` entry (``entry_ns``) to the message being on every
    client queue, and remembers messages so one consumer can time receipt."""

    def __init__(self, max_queue: int = 1000) -> None:
        super().__init__(max_queue)
        self.entry_ns: int | None = None
        self.enqueued_ns: dict[str, list[int]] = defaultdict(list)
        self.pending: dict[int, tuple[int, dict[str, Any]]] = {}
        self.track_receipt = False

    def publish(self, message: dict[str, Any]) -> None:
        super().publish(message)
        if self.entry_ns is None:
            return
        self.enqueued_ns[message["type"]].append(time.perf_counter_ns() - self.entry_ns)
        if self.track_receipt:
            # Keep the message alive so id() stays unique until it is received.
            self.pending[id(message)] = (self.entry_ns, message)


class _SimClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


async def make_service(repo: Any, clock: Callable[[], datetime]) -> TrackingService:
    """A service with the bench fences loaded and no sources or background loops."""
    svc = TrackingService(repo, [], clock=clock)
    if not await repo.list_geofences():
        for body in BENCH_FENCES:
            await repo.create_geofence(body)
    for g in await repo.list_geofences():
        svc.fence_changed(g)
    return svc


@dataclass(slots=True)
class DriveResult:
    observations: int = 0
    wall_s: float = 0.0
    drain_s: float = 0.0
    latency_ns: list[int] = field(default_factory=list)
    housekeeping_ns: list[int] = field(default_factory=list)


async def drive(
    svc: TrackingService,
    parsed: Parsed,
    clock: _SimClock,
    *,
    on_sample: Callable[[float, int], None] | None = None,
    sample_every_s: float = 300.0,
    record_latency: bool = True,
) -> DriveResult:
    """Feed pre-parsed messages through ``svc`` like the supervisor would, then
    drain the store writer. ``on_sample(sim_elapsed_s, observations)`` is called
    every ``sample_every_s`` simulated seconds (memory sampling). With
    ``record_latency=False`` no per-observation samples are kept, so the
    harness itself does not grow (memory runs)."""
    res = DriveResult()
    bc = svc.broadcaster if isinstance(svc.broadcaster, TimedBroadcaster) else None
    lat = res.latency_ns
    hk = res.housekeeping_ns
    perf = time.perf_counter_ns
    handle = svc.handle_observation
    hk_every = timedelta(seconds=HOUSEKEEPING_S)
    sample_td = timedelta(seconds=sample_every_s)
    start = parsed[0][0].received_at if parsed else clock.now
    last_hk = start
    next_sample = start + sample_td
    svc.writer.start()
    t_start = perf()
    for msg, observations in parsed:
        clock.now = msg.received_at
        if msg.received_at - last_hk >= hk_every:
            last_hk = msg.received_at
            t0 = perf()
            await svc.housekeeping_once()
            if record_latency:
                hk.append(perf() - t0)
        if on_sample is not None and msg.received_at >= next_sample:
            on_sample((msg.received_at - start).total_seconds(), res.observations)
            next_sample += sample_td
        for i, obs in enumerate(observations, start=1):
            t0 = perf()
            if bc is not None:
                bc.entry_ns = t0
            await handle(obs)
            if record_latency:
                lat.append(perf() - t0)
            if i % YIELD_EVERY == 0:
                await asyncio.sleep(0)  # same cadence as TrackingService.handle_batch
        if bc is not None:
            bc.entry_ns = None
        res.observations += len(observations)
        await asyncio.sleep(0)  # a real source awaits I/O between messages
    t_drain = perf()
    await svc.writer.stop(drain_timeout=None)
    t_end = perf()
    res.wall_s = (t_end - t_start) / 1e9
    res.drain_s = (t_end - t_drain) / 1e9
    return res


def _service_summary(svc: TrackingService, r: DriveResult) -> dict[str, Any]:
    return {
        "observations": r.observations,
        "wall_s": r.wall_s,
        "drain_s": r.drain_s,
        "observations_per_s": r.observations / r.wall_s if r.wall_s else 0.0,
        "handle_us": percentiles_us(r.latency_ns),
        "handle_mean_us": statistics.fmean(r.latency_ns) / 1000.0 if r.latency_ns else 0.0,
        "housekeeping_us": percentiles_us(r.housekeeping_ns),
        "alerts": svc.alerts_raised,
        "tracks_at_end": len(svc.pipeline),
        "pipeline": svc.pipeline.stats.as_dict(),
        "writer": svc.writer.stats.as_dict(),
    }


async def bench_service_once(parsed: Parsed) -> dict[str, Any]:
    clock = _SimClock(parsed[0][0].received_at)
    svc = await make_service(MemoryRepository(keep_history=False), clock)
    r = await drive(svc, parsed, clock)
    return _service_summary(svc, r)


async def bench_fanout_once(parsed: Parsed, subscribers: int) -> dict[str, Any]:
    clock = _SimClock(parsed[0][0].received_at)
    svc = await make_service(MemoryRepository(keep_history=False), clock)
    bc = TimedBroadcaster()
    bc.track_receipt = True
    svc.broadcaster = bc
    received_ns: dict[str, list[int]] = defaultdict(list)
    counts = [0] * subscribers

    async def consumer(idx: int, q: asyncio.Queue[dict[str, Any]]) -> None:
        while True:
            m = await q.get()
            counts[idx] += 1
            if idx == 0:
                entry = bc.pending.pop(id(m), None)
                if entry is not None:
                    received_ns[m["type"]].append(time.perf_counter_ns() - entry[0])

    tasks = [
        asyncio.create_task(consumer(i, bc.subscribe()), name=f"bench-client-{i}")
        for i in range(subscribers)
    ]
    r = await drive(svc, parsed, clock)
    await asyncio.sleep(0)
    for t in tasks:
        t.cancel()
    for t in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await t
    out = _service_summary(svc, r)
    out["subscribers"] = subscribers
    out["dropped_clients"] = bc.dropped_clients
    out["messages_per_client"] = statistics.median(counts) if counts else 0
    out["enqueued_us"] = {k: percentiles_us(v) for k, v in sorted(bc.enqueued_ns.items())}
    out["received_us"] = {k: percentiles_us(v) for k, v in sorted(received_ns.items())}
    return out


# --------------------------------------------------------------------------- postgres


async def _reset_db(engine: Any) -> None:
    from sqlalchemy import text

    from skywatch.store.tables import init_db, metadata

    await init_db(engine)
    names = ", ".join(t.name for t in metadata.sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


def accepted_items(parsed: Parsed) -> list[tuple[Observation, bool]]:
    """What the pipeline hands to the writer: (observation, update_current)."""
    pipe = TrackPipeline()
    out: list[tuple[Observation, bool]] = []
    for _, observations in parsed:
        for o in observations:
            res = pipe.process(o)
            if res.accepted:
                out.append((o, res.is_current))
    return out


async def bench_writer_once(url: str, items: Sequence[tuple[Observation, bool]]) -> dict[str, Any]:
    from sqlalchemy.pool import NullPool

    from skywatch.store.repository import Repository, make_engine

    engine = make_engine(url, poolclass=NullPool)
    try:
        await _reset_db(engine)
        writer = StoreWriter(Repository(engine))
        writer.start()
        t0 = time.perf_counter()
        for o, cur in items:
            await writer.put(o, update_current=cur)
        await writer.stop(drain_timeout=None)
        wall = time.perf_counter() - t0
    finally:
        await engine.dispose()
    s = writer.stats
    return {
        "rows": len(items),
        "wall_s": wall,
        "rows_per_s": len(items) / wall if wall else 0.0,
        "batches": s.batches,
        "mean_batch": s.written / s.batches if s.batches else 0.0,
        "errors": s.errors,
    }


async def bench_postgres_e2e_once(url: str, parsed: Parsed) -> dict[str, Any]:
    from skywatch.store.repository import Repository, make_engine

    engine = make_engine(url)
    try:
        await _reset_db(engine)
        clock = _SimClock(parsed[0][0].received_at)
        svc = await make_service(Repository(engine), clock)
        r = await drive(svc, parsed, clock)
    finally:
        await engine.dispose()
    return _service_summary(svc, r)


async def postgres_version(url: str) -> str:
    from sqlalchemy import text

    from skywatch.store.repository import make_engine

    engine = make_engine(url)
    try:
        async with engine.connect() as conn:
            v = (await conn.execute(text("SHOW server_version"))).scalar_one()
    finally:
        await engine.dispose()
    return str(v)


# --------------------------------------------------------------------------- memory


async def bench_memory(messages: Sequence[RawMessage], sample_every_s: float) -> dict[str, Any]:
    """Run parse + service over ``messages`` under tracemalloc (history discarded,
    so only service state is measured). Samples current traced memory over time."""
    samples: list[dict[str, float]] = []
    gc.collect()
    tracemalloc.start()
    try:
        parsers = default_parsers()
        parsed: Parsed = []
        for m in messages:
            p = parsers.get(m.source)
            parsed.append((m, list(p(m)) if p is not None else []))
        # Parsed observations are input data, not service state: measure from here.
        gc.collect()
        tracemalloc.reset_peak()
        base, _ = tracemalloc.get_traced_memory()
        clock = _SimClock(parsed[0][0].received_at)
        svc = await make_service(MemoryRepository(keep_history=False), clock)

        def sample(elapsed_s: float, n_obs: int) -> None:
            gc.collect()
            cur, _ = tracemalloc.get_traced_memory()
            samples.append(
                {
                    "minute": elapsed_s / 60.0,
                    "observations": float(n_obs),
                    "tracks": float(len(svc.pipeline)),
                    "mib": (cur - base) / 2**20,
                }
            )

        r = await drive(
            svc,
            parsed,
            clock,
            on_sample=sample,
            sample_every_s=sample_every_s,
            record_latency=False,
        )
        gc.collect()
        cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        "observations": r.observations,
        "final_mib": (cur - base) / 2**20,
        "peak_mib": (peak - base) / 2**20,
        "remembered_tracks": svc.pipeline.remembered_tracks,
        "samples": samples,
    }


# --------------------------------------------------------------------------- orchestration


@dataclass
class BenchResult:
    config: dict[str, Any]
    environment: dict[str, Any]
    workload: dict[str, Any]
    parse: dict[str, Any]
    service: dict[str, Any]
    fanout: dict[str, Any] | None
    postgres: dict[str, Any] | None
    memory: dict[str, Any] | None
    elapsed_s: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


async def _repeat(
    fn: Callable[[], Awaitable[dict[str, Any]]], warmup: int, repeats: int
) -> dict[str, Any]:
    for _ in range(warmup):
        await fn()
    runs = []
    for _ in range(repeats):
        gc.collect()
        runs.append(await fn())
    out = _median_dicts(runs)
    out["repeats"] = repeats
    return out


async def run_bench_async(
    cfg: BenchConfig, progress: Callable[[str], None] = lambda _: None
) -> BenchResult:
    t_start = time.perf_counter()

    def log(msg: str) -> None:
        progress(f"[{time.perf_counter() - t_start:6.1f}s] {msg}")

    env = environment()
    log(f"simulating {cfg.aircraft} aircraft + {cfg.vessels} vessels for {cfg.minutes:g} min")
    sim: SimResult = simulate(cfg.sim(cfg.minutes))
    messages = sim.messages
    parsed = parse_all(messages)
    n_obs = sum(len(o) for _, o in parsed)
    workload = {
        "messages": len(messages),
        "observations": n_obs,
        "opensky_polls": sum(1 for m in messages if m.source == "opensky"),
        "sim_stats": sim.stats,
    }

    log("parse throughput")
    for _ in range(cfg.warmup):
        bench_parse(messages)
    parse_runs = [bench_parse(messages) for _ in range(cfg.repeats)]
    parse = _median_dicts(parse_runs)

    log("service throughput (in-memory repository)")
    service = await _repeat(lambda: bench_service_once(parsed), cfg.warmup, cfg.repeats)

    fanout = None
    if cfg.subscribers:
        log(f"fan-out latency ({cfg.subscribers} subscribers)")
        fanout = await _repeat(
            lambda: bench_fanout_once(parsed, cfg.subscribers), cfg.warmup, cfg.repeats
        )

    pg = None
    if cfg.db_url:
        url = cfg.db_url
        env["postgres"] = await postgres_version(url)
        items = accepted_items(parsed)
        log("postgres: writer throughput")
        writer = await _repeat(lambda: bench_writer_once(url, items), 0, cfg.repeats)
        log("postgres: service end to end")
        e2e = await _repeat(lambda: bench_postgres_e2e_once(url, parsed), 0, cfg.repeats)
        pg = {"writer": writer, "e2e": e2e}

    memory = None
    if cfg.memory_minutes > 0:
        log(f"memory over {cfg.memory_minutes:g} simulated minutes")
        long_msgs = (
            messages
            if cfg.memory_minutes == cfg.minutes
            else simulate(cfg.sim(cfg.memory_minutes)).messages
        )
        every = max(60.0, cfg.memory_minutes * 60.0 / 12.0)
        memory = await bench_memory(long_msgs, every)

    return BenchResult(
        config=asdict(cfg) | {"db_url": "set" if cfg.db_url else None},
        environment=env,
        workload=workload,
        parse=parse,
        service=service,
        fanout=fanout,
        postgres=pg,
        memory=memory,
        elapsed_s=time.perf_counter() - t_start,
    )


def run_bench(cfg: BenchConfig, progress: Callable[[str], None] = lambda _: None) -> BenchResult:
    return asyncio.run(run_bench_async(cfg, progress))


# --------------------------------------------------------------------------- report


def _f(x: float, digits: int = 0) -> str:
    return f"{x:,.{digits}f}"


def _lat_row(name: str, p: dict[str, float]) -> str:
    cells = [_f(p["p50"], 1), _f(p["p95"], 1), _f(p["p99"], 1), _f(p["max"]), _f(p["n"])]
    return f"| {name} | " + " | ".join(cells) + " |"


TEXAS_OPENSKY_STATES = 1000


def render_report(res: BenchResult, command: str) -> str:
    env, w, cfg = res.environment, res.workload, res.config
    svc = res.service
    lines = [
        "# Performance",
        "",
        f"Generated by `{command}` in {res.elapsed_s:.0f} s. Regenerate rather than edit;",
        "notes below the marker at the end are kept.",
        "",
        "## Environment",
        "",
        f"- CPU: {env['cpu']} ({env['cores']} logical cores visible; the benchmark uses one)",
        f"- {env['implementation']} {env['python']} on {env['platform']}",
        f"- pydantic {env['pydantic']}, SQLAlchemy {env['sqlalchemy']}"
        + (f", PostgreSQL {env['postgres']} (same host)" if "postgres" in env else ""),
        "",
        "## Workload",
        "",
        f"`skywatch.sim` seed {cfg['seed']}: {cfg['aircraft']} aircraft (OpenSky polls every "
        f"10-15 s) and {cfg['vessels']} vessels (aisstream), {cfg['minutes']:g} simulated "
        "minutes with messy delivery (3 % duplicates, 4 % late, 2 % dropped; no "
        f"outages, since they only remove load). That is {_f(w['messages'])} raw messages "
        f"({_f(w['opensky_polls'])} "
        f"OpenSky polls) carrying {_f(w['observations'])} observations. "
        f"{len(BENCH_FENCES)} geofences around the simulated airports and ports.",
        "",
        "## Method",
        "",
        "- Each section: "
        f"{cfg['warmup']} warm-up pass(es), then {cfg['repeats']} timed passes; numbers are "
        "medians across passes (percentiles are computed within a pass, then the median "
        "taken).",
        "- The service is driven like production: one raw message at a time with "
        "`await asyncio.sleep(0)` after each (a live source awaits network I/O between "
        f"messages), housekeeping every {HOUSEKEEPING_S:g} simulated seconds against a "
        "simulated clock, the store writer running as its own task. Throughput is wall "
        "time for the whole run including the final writer drain.",
        "- Per-observation latency is `handle_observation` wall time (pipeline, geofences, "
        "integrity rules, broadcast, writer enqueue, and alert insert when one fires).",
        "- Fan-out latency is measured from `handle_observation` entry to the message "
        "being on every subscriber queue (synchronous), and to the first subscriber's "
        "consumer task actually receiving it.",
        "",
        "## Results",
        "",
        "| Stage | Throughput | Notes |",
        "|---|---:|---|",
        f"| Parse (real adapters) | {_f(res.parse['observations_per_s'])} obs/s | "
        f"{_f(res.parse['messages_per_s'])} raw msgs/s |",
        f"| Service, in-memory repo | {_f(svc['observations_per_s'])} obs/s | "
        f"{_f(svc['alerts'])} alerts, {_f(svc['tracks_at_end'])} live tracks at end |",
    ]
    fo = res.fanout
    if fo is not None:
        lines.append(
            f"| Service + {fo['subscribers']} subscribers | {_f(fo['observations_per_s'])} obs/s | "
            f"{_f(fo['messages_per_client'])} messages per client, "
            f"{fo['dropped_clients']} clients dropped |"
        )
    pg = res.postgres
    if pg is not None:
        wr, e2e = pg["writer"], pg["e2e"]
        lines.append(
            f"| StoreWriter → PostgreSQL | {_f(wr['rows_per_s'])} rows/s | "
            f"{_f(wr['rows'])} rows, mean batch {_f(wr['mean_batch'])} |"
        )
        lines.append(
            f"| Service end to end, PostgreSQL | {_f(e2e['observations_per_s'])} obs/s | "
            f"incl. {e2e['drain_s']:.2f} s final drain; {_f(e2e['alerts'])} alerts inserted; "
            f"writer dropped {e2e['writer']['dropped_queue_full']} |"
        )
    lines += [
        "",
        "Latency per observation (µs):",
        "",
        "| Path | p50 | p95 | p99 | max | samples |",
        "|---|---:|---:|---:|---:|---:|",
        _lat_row("`handle_observation`, in-memory repo", svc["handle_us"]),
    ]
    if fo is not None:
        lines.append(
            _lat_row(f"`handle_observation`, {fo['subscribers']} subscribers", fo["handle_us"])
        )
        for typ, p in fo["enqueued_us"].items():
            lines.append(_lat_row(f"entry → `{typ}` on all {fo['subscribers']} queues", p))
        for typ, p in fo["received_us"].items():
            lines.append(_lat_row(f"entry → `{typ}` received by a client task", p))
    if pg is not None:
        lines.append(_lat_row("`handle_observation`, PostgreSQL repo", pg["e2e"]["handle_us"]))
    lines.append(_lat_row("housekeeping pass (in-memory)", svc["housekeeping_us"]))

    mem = res.memory
    if mem is not None:
        lines += [
            "",
            f"Memory (tracemalloc, service state only, history discarded) over "
            f"{cfg['memory_minutes']:g} simulated minutes, {_f(mem['observations'])} observations:",
            "",
            "| Simulated minute | Observations so far | Live tracks | Traced MiB |",
            "|---:|---:|---:|---:|",
        ]
        for s in mem["samples"]:
            lines.append(
                f"| {s['minute']:.0f} | {_f(s['observations'])} | {_f(s['tracks'])} "
                f"| {s['mib']:.1f} |"
            )
        lines.append(
            f"| end | {_f(mem['observations'])} | – "
            f"| {mem['final_mib']:.1f} (peak {mem['peak_mib']:.1f}) |"
        )

    per_state_us = (
        res.parse["per_source"].get("opensky", {}).get("us_per_observation", 0.0)
        + svc["handle_mean_us"]
    )
    lines += [
        "",
        "## In plain terms",
        "",
        f"An OpenSky poll of the whole Texas bounding box at a busy hour holds on the order "
        f"of {TEXAS_OPENSKY_STATES:,} aircraft (order-of-magnitude assumption, not measured "
        f"here). At the measured mean of {per_state_us:.0f} µs per aircraft (parse + "
        f"service), SkyWatch processes such a poll in about "
        f"{per_state_us * TEXAS_OPENSKY_STATES / 1000:.0f} ms, against a 10 s polling interval.",
        "",
        "## Caveats",
        "",
        "- One Python process, one core, on a shared sandbox VM: absolute numbers vary "
        "run to run (compare medians, and only on the same machine).",
        "- Simulated traffic: real feeds have different message mixes and bursts.",
        "- PostgreSQL runs on the same VM with default settings, so it competes with the "
        "benchmark for CPU; no network latency to the database.",
        "- tracemalloc counts Python allocations only and slows the run; it backs the "
        '"memory is bounded" claim (state plateaus with track count, not message count), '
        "not an RSS figure.",
        "",
        REPORT_MARKER,
    ]
    return "\n".join(lines) + "\n"


def write_report(path: Path, report: str) -> None:
    """Write ``report``, keeping any notes after the marker in an existing file."""
    notes = ""
    if path.exists():
        old = path.read_text()
        if REPORT_MARKER in old:
            notes = old.split(REPORT_MARKER, 1)[1]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report + notes.lstrip("\n") if notes.strip() else report)
