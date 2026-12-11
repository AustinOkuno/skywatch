"""Prometheus metrics and readiness for the live service.

Metrics live in a per-app :class:`~prometheus_client.CollectorRegistry` (never the
process-global one) so two apps in one process — e.g. tests — don't share or
double-register anything.

Most numbers already exist as plain counters on the service (pipeline stats,
writer stats, source health, broadcaster, alert counts). :class:`ServiceCollector`
reads them at scrape time instead of duplicating them as Prometheus counters.
Only the two latency histograms are "live" instruments, fed through plain
callables on the service and writer so neither imports ``prometheus_client``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from typing import Any

from prometheus_client import CollectorRegistry, Histogram
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector

from skywatch.ingest.supervisor import SourceStatus
from skywatch.models import EntityKind
from skywatch.service import TrackingService

PREFIX = "skywatch"

# A batch write (all retries included) in flight longer than this = writer wedged.
# The default retry chain (0.5+1+2+4+8 s backoff) stays well below it.
WRITER_STALL_AFTER_S = 60.0
DB_PING_TIMEOUT_S = 2.0

_PIPELINE_OUTCOMES = (
    "new",
    "updated",
    "late",
    "duplicate",
    "rejected_future",
    "rejected_too_old",
)

ServiceGetter = Callable[[], TrackingService | None]


class ServiceCollector(Collector):
    """Turns the service's existing counters into metric families at scrape time."""

    def __init__(self, get_service: ServiceGetter) -> None:
        self._get_service = get_service

    def collect(self) -> Iterator[Metric]:
        service = self._get_service()
        if service is None:  # before startup / after shutdown
            return
        yield from self._sources(service)
        yield from self._pipeline(service)
        yield from self._writer(service)
        yield from self._alerts(service)
        yield from self._websocket(service)
        yield from self._receiver(service)

    @staticmethod
    def _sources(service: TrackingService) -> Iterator[Metric]:
        messages = CounterMetricFamily(
            f"{PREFIX}_source_messages", "Raw messages received per source", labels=["source"]
        )
        parse_errors = CounterMetricFamily(
            f"{PREFIX}_source_parse_errors",
            "Malformed upstream messages skipped per source",
            labels=["source"],
        )
        reconnects = CounterMetricFamily(
            f"{PREFIX}_source_reconnects", "Reconnect attempts per source", labels=["source"]
        )
        status = GaugeMetricFamily(
            f"{PREFIX}_source_status",
            "1 for the source's current status, 0 for the others",
            labels=["source", "status"],
        )
        age = GaugeMetricFamily(
            f"{PREFIX}_source_last_message_age_seconds",
            "Seconds since the source last delivered a message",
            labels=["source"],
        )
        now = service.clock()
        for h in service.source_health():
            messages.add_metric([h.name], h.messages_total)
            parse_errors.add_metric([h.name], h.parse_errors)
            reconnects.add_metric([h.name], h.reconnects)
            for s in SourceStatus:
                status.add_metric([h.name, s.value], 1.0 if h.status == s else 0.0)
            if h.last_message_at is not None:
                age.add_metric([h.name], max(0.0, (now - h.last_message_at).total_seconds()))
        yield from (messages, parse_errors, reconnects, status, age)

    @staticmethod
    def _pipeline(service: TrackingService) -> Iterator[Metric]:
        stats = service.pipeline.stats
        received = CounterMetricFamily(
            f"{PREFIX}_pipeline_received", "Observations entering the pipeline"
        )
        received.add_metric([], stats.received)
        outcomes = CounterMetricFamily(
            f"{PREFIX}_pipeline_outcomes",
            "Pipeline decision per observation",
            labels=["outcome"],
        )
        as_dict = stats.as_dict()
        for outcome in _PIPELINE_OUTCOMES:
            outcomes.add_metric([outcome], as_dict[outcome])
        expired = CounterMetricFamily(
            f"{PREFIX}_tracks_expired", "Tracks dropped after their stale window"
        )
        expired.add_metric([], stats.expired)
        evicted = CounterMetricFamily(
            f"{PREFIX}_tracks_evicted", "Tracks evicted by the max_tracks LRU bound"
        )
        evicted.add_metric([], stats.evicted)
        live = GaugeMetricFamily(f"{PREFIX}_live_tracks", "Live tracks by kind", labels=["kind"])
        by_kind = Counter(o.kind for o in service.pipeline.current().values())
        for kind in EntityKind:
            live.add_metric([kind.value], by_kind.get(kind, 0))
        yield from (received, outcomes, expired, evicted, live)

    @staticmethod
    def _writer(service: TrackingService) -> Iterator[Metric]:
        writer = service.writer
        st = writer.stats
        depth = GaugeMetricFamily(
            f"{PREFIX}_writer_queue_depth", "Observations waiting to be written"
        )
        depth.add_metric([], writer.pending)
        stalled = GaugeMetricFamily(
            f"{PREFIX}_writer_stalled_seconds",
            "Seconds the current batch write (with retries) has been in flight",
        )
        stalled.add_metric([], writer.stalled_for())
        yield depth
        yield stalled
        for name, value, doc in (
            ("writer_enqueued", st.enqueued, "Observations queued for writing"),
            ("writer_rows_written", st.written, "Observations written to the database"),
            ("writer_batches", st.batches, "Batches written successfully"),
            ("writer_errors", st.errors, "Failed batch write attempts"),
            ("writer_retries", st.retries, "Batch write retries"),
        ):
            c = CounterMetricFamily(f"{PREFIX}_{name}", doc)
            c.add_metric([], value)
            yield c
        dropped = CounterMetricFamily(
            f"{PREFIX}_writer_dropped",
            "Observations dropped by the writer",
            labels=["reason"],
        )
        dropped.add_metric(["queue_full"], st.dropped_queue_full)
        dropped.add_metric(["failed"], st.dropped_failed)
        yield dropped

    @staticmethod
    def _alerts(service: TrackingService) -> Iterator[Metric]:
        alerts = CounterMetricFamily(
            f"{PREFIX}_alerts",
            "Alerts raised by type and rule (rule is empty for geofence alerts)",
            labels=["type", "rule"],
        )
        for (type_, rule), n in sorted(service.alert_counts.items()):
            alerts.add_metric([type_, rule], n)
        yield alerts

    @staticmethod
    def _websocket(service: TrackingService) -> Iterator[Metric]:
        clients = GaugeMetricFamily(f"{PREFIX}_ws_clients", "Connected WebSocket clients")
        clients.add_metric([], service.broadcaster.client_count)
        dropped = CounterMetricFamily(
            f"{PREFIX}_ws_dropped_clients", "WebSocket clients dropped for being too slow"
        )
        dropped.add_metric([], service.broadcaster.dropped_clients)
        rejected = CounterMetricFamily(
            f"{PREFIX}_ws_rejected_clients", "WebSocket handshakes refused by the client cap"
        )
        rejected.add_metric([], service.broadcaster.rejected_clients)
        yield clients
        yield dropped
        yield rejected

    @staticmethod
    def _receiver(service: TrackingService) -> Iterator[Metric]:
        cov = service.coverage
        if cov is None:  # no RECEIVER_LAT/LON: no receiver series at all
            return
        now = service.clock()
        ranges = GaugeMetricFamily(
            f"{PREFIX}_receiver_max_range_meters",
            "Farthest position heard by the local receiver per bearing sector "
            "(label = sector start, degrees true)",
            labels=["sector"],
        )
        for i, r in enumerate(cov.sector_ranges()):
            ranges.add_metric([str(i * cov.sector_deg)], r)
        overall = GaugeMetricFamily(
            f"{PREFIX}_receiver_range_max_meters", "Farthest position heard in any sector"
        )
        overall.add_metric([], cov.max_range_m_overall)
        rate = GaugeMetricFamily(
            f"{PREFIX}_receiver_rate_per_second",
            "Local receiver rate over the sliding window, by kind (message, position)",
            labels=["kind"],
        )
        rate.add_metric(["message"], cov.messages_per_s(now))
        rate.add_metric(["position"], cov.positions_per_s(now))
        totals = CounterMetricFamily(
            f"{PREFIX}_receiver_events",
            "Local receiver messages and positions counted for coverage",
            labels=["kind"],
        )
        totals.add_metric(["message"], cov.messages_total)
        totals.add_metric(["position"], cov.positions_total)
        totals.add_metric(["ignored_far"], cov.ignored_far)
        yield from (ranges, overall, rate, totals)


class AppMetrics:
    """One registry per app: the scrape-time collector plus two latency histograms."""

    def __init__(self, get_service: ServiceGetter) -> None:
        self.registry = CollectorRegistry()
        self.registry.register(ServiceCollector(get_service))
        self.processing_seconds = Histogram(
            f"{PREFIX}_observation_processing_seconds",
            "Time to process one observation (pipeline, geofences, integrity, broadcast)",
            buckets=(1e-5, 2.5e-5, 5e-5, 1e-4, 2.5e-4, 5e-4, 1e-3, 2.5e-3, 5e-3, 1e-2, 5e-2, 0.1),
            registry=self.registry,
        )
        self.db_batch_seconds = Histogram(
            f"{PREFIX}_db_batch_write_seconds",
            "Duration of one store-writer batch write attempt",
            labelnames=["outcome"],
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
            registry=self.registry,
        )

    def attach(self, service: TrackingService) -> None:
        """Point the service's timing hooks at this app's histograms."""
        service.observe_processing = self.processing_seconds.observe
        service.writer.on_attempt = self._observe_db_batch

    def _observe_db_batch(self, seconds: float, ok: bool) -> None:
        self.db_batch_seconds.labels(outcome="ok" if ok else "error").observe(seconds)


async def readiness(
    service: TrackingService,
    *,
    db_timeout: float = DB_PING_TIMEOUT_S,
    writer_stall_after: float = WRITER_STALL_AFTER_S,
) -> tuple[bool, dict[str, Any]]:
    """Is the service able to do useful work right now? Returns (ready, details).

    Ready means: the database answers ``SELECT 1`` quickly, the store writer task
    is alive and not stuck on one batch, and at least one enabled source is not
    ``down``.
    """
    checks: dict[str, dict[str, Any]] = {}

    try:
        await service.repo.ping(within_s=db_timeout)
    except Exception as exc:  # any driver/timeout error means "not ready"
        checks["database"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
    else:
        checks["database"] = {"ok": True}

    writer = service.writer
    stalled = writer.stalled_for()
    writer_ok = writer.running and stalled < writer_stall_after
    checks["writer"] = {
        "ok": writer_ok,
        "running": writer.running,
        "stalled_s": round(stalled, 3),
        "queue_depth": writer.pending,
    }

    health = service.source_health()
    enabled = [h for h in health if h.status != SourceStatus.DISABLED]
    up = [h.name for h in enabled if h.status != SourceStatus.DOWN]
    checks["sources"] = {
        "ok": bool(up),
        "enabled": [h.name for h in enabled],
        "not_down": up,
    }

    ready = all(c["ok"] for c in checks.values())
    return ready, {"status": "ready" if ready else "not_ready", "checks": checks}
