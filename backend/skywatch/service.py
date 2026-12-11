"""The live tracking service: wires sources → pipeline → store / alerts → clients.

Data flow for every raw message a source delivers::

    SourceSupervisor ─► Recorder (optional, raw JSONL)
          │
          ▼ observations
    TrackPipeline ── duplicate / too old / future ──► dropped (counted)
          │ accepted
          ├──► StoreWriter (batched Postgres writes; late messages = history only)
          │ current (in-order) only
          ├──► GeofenceEngine  ─► enter/exit alerts
          ├──► IntegrityEngine ─► integrity alerts
          └──► Broadcaster     ─► WebSocket clients

A housekeeping loop expires stale tracks, runs time-based integrity checks
(silent receivers) and prunes old rows.

Everything that needs "now" uses an injectable clock so tests are deterministic.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from skywatch.coverage import ReceiverCoverage
from skywatch.geofence import Geofence as FenceShape
from skywatch.geofence import GeofenceEngine, GeofenceEvent
from skywatch.health import CounterSample, HealthHistory
from skywatch.ingest.registry import SourceEntry
from skywatch.ingest.supervisor import IngestBatch, SourceHealth, SourceSupervisor
from skywatch.integrity.rules import IntegrityEngine, IntegrityEvent, RulesConfig
from skywatch.models import EntityKind, Observation
from skywatch.pipeline import PipelineConfig, TrackPipeline
from skywatch.replay.recorder import Recorder
from skywatch.schemas import Alert, Geofence, Track
from skywatch.store.alert_writer import AlertWriter
from skywatch.store.repository import AlertCreate, Repository
from skywatch.store.writer import StoreWriter

log = logging.getLogger(__name__)

Clock = Callable[[], datetime]

#: Observations processed per batch before yielding to the event loop.
YIELD_EVERY = 50


def utc_now() -> datetime:
    return datetime.now(UTC)


def track_from_observation(obs: Observation, *, stale: bool = False) -> Track:
    return Track(
        track_key=obs.track_key,
        kind=obs.kind,
        entity_id=obs.entity_id,
        callsign=obs.callsign,
        source=obs.source,
        lat=obs.lat,
        lon=obs.lon,
        altitude_m=obs.altitude_m,
        speed_mps=obs.speed_mps,
        heading_deg=obs.heading_deg,
        observed_at=obs.observed_at,
        stale=stale,
    )


def fence_shape(g: Geofence) -> FenceShape:
    return FenceShape(
        id=g.id,
        name=g.name,
        polygon=g.polygon,
        kinds=frozenset(EntityKind(k) for k in g.kinds),
        enabled=g.enabled,
    )


class Broadcaster:
    """Fan-out of JSON messages to WebSocket clients.

    Each client gets a bounded queue. A client that can't keep up is dropped
    (it will reconnect and get a fresh snapshot) rather than slowing ingestion
    or growing memory without bound.
    """

    def __init__(self, max_queue: int = 1000) -> None:
        self._clients: set[asyncio.Queue[dict[str, Any]]] = set()
        self._max_queue = max_queue
        self.dropped_clients = 0
        self.rejected_clients = 0  # refused by the /ws/live connection cap

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(self._max_queue)
        self._clients.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._clients.discard(q)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def publish(self, message: dict[str, Any]) -> None:
        for q in list(self._clients):
            try:
                q.put_nowait(message)
            except asyncio.QueueFull:
                self._clients.discard(q)
                self.dropped_clients += 1
                # Wake the client loop so it notices it was dropped.
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                q.put_nowait({"type": "_dropped"})


@dataclass(frozen=True, slots=True)
class ServiceConfig:
    pipeline: PipelineConfig = PipelineConfig()
    rules: RulesConfig = RulesConfig()
    housekeeping_interval_s: float = 2.0
    retention: timedelta = timedelta(hours=24)
    prune_interval_s: float = 600.0
    integrity_alerts: bool = True


class TrackingService:
    def __init__(
        self,
        repo: Repository,
        sources: Sequence[SourceEntry],
        *,
        config: ServiceConfig | None = None,
        recorder: Recorder | None = None,
        coverage: ReceiverCoverage | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self.repo = repo
        self.config = config or ServiceConfig()
        self.clock = clock
        self.pipeline = TrackPipeline(self.config.pipeline)
        self.geofences = GeofenceEngine([])
        self.integrity = IntegrityEngine(self.config.rules)
        self.broadcaster = Broadcaster()
        self.writer = StoreWriter(repo)
        self.alert_writer = AlertWriter(repo, self._publish_alert, clock=clock)
        self.recorder = recorder
        # Local receiver range/rate statistics; None when no receiver location is set.
        self.coverage = coverage
        self._entries = list(sources)
        self._supervisors: dict[str, SourceSupervisor] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._last_obs_by_source: dict[str, Observation] = {}
        self._last_prune: datetime | None = None
        self.alerts_raised = 0
        # (type, rule or "") -> count; read by the Prometheus collector at scrape time.
        self.alert_counts: Counter[tuple[str, str]] = Counter()
        # Optional per-observation processing-time hook (seconds), e.g. a histogram.
        self.observe_processing: Callable[[float], None] | None = None
        # Rolling 10-minute history for GET /api/health/summary.
        self.health = HealthHistory(clock)
        for entry in self._entries:
            if entry.source is not None:
                self._supervisors[entry.name] = SourceSupervisor(
                    entry.source, self.handle_batch, on_health=self._on_health
                )

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        for g in await self.repo.list_geofences():
            self.geofences.upsert_fence(fence_shape(g))
        await self.warm_start()
        self.sample_health()  # baseline, so the first bucket holds only new traffic
        self.writer.start()
        self.alert_writer.start()
        for name, sup in self._supervisors.items():
            self._tasks.append(asyncio.create_task(sup.run(), name=f"source:{name}"))
        self._tasks.append(asyncio.create_task(self._housekeeping(), name="housekeeping"))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("task %s failed", t.get_name())
        self._tasks.clear()
        await self.alert_writer.stop()
        await self.writer.stop()
        if self.recorder is not None:
            self.recorder.close()

    # ------------------------------------------------------------------ ingestion
    async def handle_batch(self, batch: IngestBatch) -> None:
        if self.recorder is not None:
            try:
                self.recorder.write(batch.raw)
            except OSError:
                log.exception("recorder write failed")
        if self.coverage is not None:
            self.coverage.observe_message(batch.raw.source, batch.raw.received_at)
            for obs in batch.observations:
                self.coverage.observe(obs)
        ingested = time.perf_counter()
        for i, obs in enumerate(batch.observations, start=1):
            started = time.perf_counter()
            await self.handle_observation(obs, ingested_at=ingested)
            if self.observe_processing is not None:
                self.observe_processing(time.perf_counter() - started)
            if i % YIELD_EVERY == 0:
                # One OpenSky poll can carry ~1,000 states. Without yielding, the
                # whole poll runs before any WebSocket task gets to send, which
                # delays every client by tens of milliseconds.
                await asyncio.sleep(0)

    async def handle_observation(
        self, obs: Observation, *, ingested_at: float | None = None
    ) -> None:
        """``ingested_at`` is the ``time.perf_counter()`` when the batch was handed
        over by its source; if given, ingest-to-broadcast lag is recorded."""
        result = self.pipeline.process(obs)
        if not result.accepted:
            return
        self.writer.offer(obs, update_current=result.is_current)
        if not result.is_current:
            return  # late: kept as history, but must not drive alerts or the map

        self._last_obs_by_source[obs.source] = obs
        self.broadcaster.publish(
            {"type": "track", "track": track_from_observation(obs).model_dump(mode="json")}
        )
        if ingested_at is not None:
            self.health.record_lag(time.perf_counter() - ingested_at)
        for gev in self.geofences.process(obs):
            await self._raise(self._geofence_alert(gev))
        if self.config.integrity_alerts:
            for iev in self.integrity.process(obs):
                await self._raise(self._integrity_alert(iev, obs))

    # ------------------------------------------------------------------ alerts
    @staticmethod
    def _geofence_alert(ev: GeofenceEvent) -> AlertCreate:
        obs = ev.observation
        name = (obs.callsign if obs and obs.callsign else ev.track_key.split(":", 1)[-1]).upper()
        verb = "entered" if ev.type == "geofence_enter" else "left"
        if ev.reason == "lost":
            verb = "lost contact inside"
        lat, lon = (obs.lat, obs.lon) if obs else _centroid(ev.fence.polygon)
        return AlertCreate(
            type=ev.type,
            severity="info",
            track_key=ev.track_key,
            geofence_id=int(ev.fence.id) if isinstance(ev.fence.id, int) else None,
            message=f"{name} {verb} {ev.fence.name}",
            lat=lat,
            lon=lon,
            created_at=ev.at,
            details={"reason": ev.reason},
        )

    def _integrity_alert(self, ev: IntegrityEvent, obs: Observation | None) -> AlertCreate:
        if obs is None and ev.track_key.startswith("source:"):
            obs = self._last_obs_by_source.get(ev.track_key.split(":", 1)[1])
        lat, lon = (obs.lat, obs.lon) if obs else (31.0, -99.0)  # centre of Texas
        return AlertCreate(
            type="integrity",
            severity=ev.severity,
            track_key=ev.track_key,
            rule=ev.rule,
            message=ev.message,
            lat=lat,
            lon=lon,
            created_at=ev.observed_at,
            details=dict(ev.details),
        )

    async def _raise(self, alert: AlertCreate) -> None:
        # Persisted (then broadcast) by a background task, so a slow database
        # never stalls ingestion; on DB failure it is broadcast with a negative id.
        self.alerts_raised += 1
        self.alert_counts[(alert.type, alert.rule or "")] += 1
        self.alert_writer.offer(alert)

    def _publish_alert(self, stored: Alert) -> None:
        self.broadcaster.publish({"type": "alert", "alert": stored.model_dump(mode="json")})

    # ------------------------------------------------------------------ warm start
    async def warm_start(self) -> int:
        """Seed the pipeline and geofence state from non-stale DB tracks, so a
        restart neither shows an empty map nor re-fires enter alerts for tracks
        already inside a fence. Emits no alerts. Returns tracks restored."""
        try:
            rows = await self.repo.load_current(self.clock())
        except Exception:
            log.exception("warm start failed; starting with empty state")
            return 0
        self.pipeline.restore(rows)
        for obs in self.pipeline.current().values():
            self.geofences.restore(obs)
        log.info("warm start: restored %d tracks", len(self.pipeline))
        return len(self.pipeline)

    # ------------------------------------------------------------------ housekeeping
    async def housekeeping_once(self) -> None:
        now = self.clock()
        self.sample_health()
        for key in self.pipeline.expire(now):
            for gev in self.geofences.forget_track(key, now, emit_lost=True):
                await self._raise(self._geofence_alert(gev))
            self.integrity.forget(key)
            self.broadcaster.publish({"type": "remove", "track_key": key})
        if self.config.integrity_alerts:
            for iev in self.integrity.tick(now):
                await self._raise(self._integrity_alert(iev, None))
        self.integrity.prune(now)
        if (
            self._last_prune is None
            or (now - self._last_prune).total_seconds() >= self.config.prune_interval_s
        ):
            self._last_prune = now
            try:
                await self.repo.prune(now - self.config.retention)
            except Exception:
                log.exception("prune failed")

    async def _housekeeping(self) -> None:
        while True:
            await asyncio.sleep(self.config.housekeeping_interval_s)
            try:
                await self.housekeeping_once()
            except Exception:
                log.exception("housekeeping failed")

    # ------------------------------------------------------------------ queries
    def current_tracks(self, kind: EntityKind | None = None) -> list[Track]:
        return [
            track_from_observation(o)
            for o in self.pipeline.current().values()
            if kind is None or o.kind == kind
        ]

    def source_health(self) -> list[SourceHealth]:
        out: list[SourceHealth] = []
        for entry in self._entries:
            sup = self._supervisors.get(entry.name)
            out.append(sup.health() if sup is not None else entry.disabled_health())
        return out

    def sample_health(self) -> None:
        """Feed the current cumulative counters into the rolling health history."""
        stats = self.pipeline.stats
        self.health.sample(
            CounterSample(
                messages={h.name: h.messages_total for h in self.source_health()},
                outcomes={
                    "new": stats.new,
                    "updated": stats.updated,
                    "late": stats.late,
                    "duplicate": stats.duplicate,
                    "rejected": stats.rejected,
                },
                ws_clients=self.broadcaster.client_count,
                writer_queue_depth=self.writer.pending,
            )
        )

    def health_summary(self) -> dict[str, Any]:
        """Body of ``GET /api/health/summary`` (without readiness)."""
        self.sample_health()
        return self.health.summary([h.to_dict() for h in self.source_health()])

    def stats(self) -> dict[str, Any]:
        return {
            "pipeline": self.pipeline.stats.as_dict(),
            "writer": self.writer.stats.as_dict(),
            "alert_writer": self.alert_writer.stats.as_dict(),
            "tracks": len(self.pipeline),
            "alerts_raised": self.alerts_raised,
            "ws_clients": self.broadcaster.client_count,
            "ws_dropped_clients": self.broadcaster.dropped_clients,
            "ws_rejected_clients": self.broadcaster.rejected_clients,
        }

    # ------------------------------------------------------------------ geofences
    def fence_changed(self, g: Geofence) -> None:
        self.geofences.upsert_fence(fence_shape(g))

    def fence_removed(self, fence_id: int) -> None:
        self.geofences.remove_fence(fence_id)

    async def _on_health(self, health: SourceHealth) -> None:
        self.health.note_status(health.name, health.status.value, self.clock())
        self.broadcaster.publish({"type": "source", "source": health.to_dict()})


def _centroid(poly: Sequence[Sequence[float]]) -> tuple[float, float]:
    lons = [p[0] for p in poly]
    lats = [p[1] for p in poly]
    return sum(lats) / len(lats), sum(lons) / len(lons)
