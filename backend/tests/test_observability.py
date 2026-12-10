"""Prometheus /metrics, /readyz, the Grafana dashboard, and writer stall detection."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from skywatch.api.app import create_app
from skywatch.config import Settings
from skywatch.ingest.base import RawMessage
from skywatch.ingest.registry import SourceEntry
from skywatch.ingest.supervisor import IngestBatch
from skywatch.models import EntityKind, Observation
from skywatch.service import TrackingService
from skywatch.store.writer import StoreWriter
from tests.fakes import FakeRepo
from tests.traffic_helpers import T0, make_obs

DASHBOARD = Path(__file__).resolve().parents[2] / "ops/grafana/dashboards/skywatch.json"


class IdleSource:
    """An enabled source that never delivers (status stays 'reconnecting')."""

    name = "idle"

    async def stream(self) -> AsyncIterator[RawMessage]:
        await asyncio.Event().wait()
        yield RawMessage(source=self.name, received_at=T0, payload={})  # pragma: no cover

    def parse(self, msg: RawMessage) -> Sequence[Observation]:
        return ()


def make_service(*entries: SourceEntry) -> TrackingService:
    return TrackingService(
        FakeRepo(),  # type: ignore[arg-type]
        list(entries) or [SourceEntry("aisstream", None, "AISSTREAM_API_KEY is not set")],
        clock=lambda: T0,
    )


def make_client(svc: TrackingService, *, start: bool = False) -> TestClient:
    async def factory(_: Settings) -> TrackingService:
        return svc

    return TestClient(create_app(Settings(cors_origins=""), factory, start_service=start))


@pytest.fixture
def svc() -> TrackingService:
    return make_service()


@pytest.fixture
def client(svc: TrackingService) -> Iterator[TestClient]:
    with make_client(svc) as c:
        yield c


def scrape(client: TestClient) -> dict[tuple[str, frozenset[tuple[str, str]]], float]:
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    return {
        (s.name, frozenset(s.labels.items())): s.value
        for fam in text_string_to_metric_families(resp.text)
        for s in fam.samples
    }


def val(
    samples: dict[tuple[str, frozenset[tuple[str, str]]], float], name: str, **labels: str
) -> float:
    return samples[(name, frozenset(labels.items()))]


async def _feed(svc: TrackingService) -> None:
    raw = RawMessage(source="test", received_at=T0, payload={})
    batch = (
        make_obs(t=-20, speed_mps=100, callsign="SWA1"),
        make_obs(t=-20, speed_mps=100, callsign="SWA1"),  # duplicate
        make_obs(t=-10, lon=-98.49, speed_mps=100, callsign="SWA1"),
        make_obs(t=-15, lon=-98.495, speed_mps=100, callsign="SWA1"),  # late
        make_obs(t=-10, lat=27.8, lon=-97.35, entity_id="367000001", kind=EntityKind.VESSEL),
        # 50 km in 5 s: position_jump integrity alert
        make_obs(t=-5, lon=-98.0, speed_mps=100, callsign="SWA1"),
    )
    await svc.handle_batch(IngestBatch(raw=raw, observations=batch))
    svc.writer.start()
    await svc.writer.stop()  # drain to the fake repo


def test_metrics_after_feeding_observations(client: TestClient, svc: TrackingService) -> None:
    client.portal.call(_feed, svc)  # type: ignore[union-attr]
    s = scrape(client)

    assert val(s, "skywatch_pipeline_received_total") == 6
    assert val(s, "skywatch_pipeline_outcomes_total", outcome="new") == 2
    assert val(s, "skywatch_pipeline_outcomes_total", outcome="updated") == 2
    assert val(s, "skywatch_pipeline_outcomes_total", outcome="late") == 1
    assert val(s, "skywatch_pipeline_outcomes_total", outcome="duplicate") == 1
    assert val(s, "skywatch_live_tracks", kind="aircraft") == 1
    assert val(s, "skywatch_live_tracks", kind="vessel") == 1

    assert val(s, "skywatch_writer_rows_written_total") == 5
    assert val(s, "skywatch_writer_queue_depth") == 0
    assert val(s, "skywatch_writer_dropped_total", reason="queue_full") == 0
    assert val(s, "skywatch_db_batch_write_seconds_count", outcome="ok") >= 1

    assert val(s, "skywatch_observation_processing_seconds_count") == 6
    assert val(s, "skywatch_alerts_total", type="integrity", rule="position_jump") == 1

    labels = frozenset({("source", "aisstream"), ("status", "disabled")})
    assert s[("skywatch_source_status", labels)] == 1
    assert val(s, "skywatch_source_messages_total", source="aisstream") == 0
    assert val(s, "skywatch_ws_clients") == 0


def test_last_message_age_uses_service_clock() -> None:
    service = make_service(SourceEntry("idle", IdleSource()))
    service._supervisors["idle"]._last_message_at = T0 - timedelta(seconds=42)
    with make_client(service) as c:
        s = scrape(c)
    assert val(s, "skywatch_source_last_message_age_seconds", source="idle") == 42
    assert val(s, "skywatch_source_status", source="idle", status="reconnecting") == 1


def test_registries_are_isolated_per_app() -> None:
    a, b = make_service(), make_service()
    with make_client(a) as ca, make_client(b) as cb:
        ca.portal.call(_feed, a)  # type: ignore[union-attr]
        sa, sb = scrape(ca), scrape(cb)
    assert val(sa, "skywatch_pipeline_received_total") == 6
    assert val(sb, "skywatch_pipeline_received_total") == 0
    assert val(sa, "skywatch_observation_processing_seconds_count") == 6
    assert val(sb, "skywatch_observation_processing_seconds_count") == 0


def test_readyz_ready_with_running_service() -> None:
    service = make_service(SourceEntry("idle", IdleSource()), SourceEntry("ais", None, "no key"))
    with make_client(service, start=True) as c:
        resp = c.get("/readyz")
        assert resp.status_code == 200, resp.json()
        body = resp.json()
        assert body["status"] == "ready"
        assert body["checks"]["database"] == {"ok": True}
        assert body["checks"]["writer"]["running"] is True
        assert body["checks"]["sources"]["enabled"] == ["idle"]
        assert c.get("/healthz").status_code == 200


def test_readyz_503_when_db_down() -> None:
    service = make_service(SourceEntry("idle", IdleSource()))
    assert isinstance(service.repo, FakeRepo)
    service.repo.ping_error = ConnectionError("db down")
    with make_client(service, start=True) as c:
        resp = c.get("/readyz")
    assert resp.status_code == 503
    checks = resp.json()["checks"]
    assert checks["database"] == {"ok": False, "error": "ConnectionError: db down"}
    assert checks["writer"]["ok"] and checks["sources"]["ok"]


def test_readyz_503_without_enabled_sources_or_writer(client: TestClient) -> None:
    # Only a disabled source, and the service (hence the writer) was never started.
    resp = client.get("/readyz")
    assert resp.status_code == 503
    checks = resp.json()["checks"]
    assert checks["sources"] == {"ok": False, "enabled": [], "not_down": []}
    assert checks["writer"]["ok"] is False and checks["writer"]["running"] is False
    # Liveness is independent of readiness.
    assert client.get("/healthz").status_code == 200


async def test_writer_reports_stall_while_a_batch_hangs() -> None:
    now = [100.0]
    gate = asyncio.Event()
    entered = asyncio.Event()

    class HangingSink:
        async def write_batch(
            self, history: Sequence[Observation], current: Sequence[Observation]
        ) -> None:
            entered.set()
            await gate.wait()

    writer = StoreWriter(HangingSink(), flush_interval=0.01, monotonic=lambda: now[0])
    attempts: list[bool] = []
    writer.on_attempt = lambda _s, ok: attempts.append(ok)
    assert writer.stalled_for() == 0 and not writer.running
    writer.start()
    writer.offer(make_obs())
    await asyncio.wait_for(entered.wait(), 1)
    now[0] += 90
    assert writer.running
    assert writer.stalled_for() == 90
    gate.set()
    await writer.stop()
    assert writer.stalled_for() == 0
    assert attempts == [True]


def _exposed_names(client: TestClient) -> set[str]:
    """Every sample name the app can expose (even if a labelled family is empty)."""
    app_metrics = client.app.state.metrics  # type: ignore[attr-defined]
    suffixes = {
        "counter": ("_total",),
        "gauge": ("",),
        "histogram": ("_bucket", "_sum", "_count"),
    }
    names: set[str] = set()
    for fam in app_metrics.registry.collect():
        names.update(fam.name + sfx for sfx in suffixes[fam.type])
    return names


def test_grafana_dashboard_queries_existing_metrics(client: TestClient) -> None:
    dashboard = json.loads(DASHBOARD.read_text())
    names = _exposed_names(client)
    panels = [p for p in dashboard["panels"] if p.get("type") != "row"]
    assert len(panels) >= 8
    for panel in panels:
        targets = panel.get("targets")
        assert targets, f"panel {panel['title']!r} has no targets"
        for t in targets:
            used = set(re.findall(r"\bskywatch_[a-z0-9_]+", t["expr"]))
            assert used, f"{panel['title']!r}: expr uses no skywatch metric: {t['expr']}"
            assert used <= names, f"{panel['title']!r}: unknown metrics {used - names}"
