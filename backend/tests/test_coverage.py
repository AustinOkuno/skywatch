"""Receiver coverage statistics: sectors, rates, privacy, service/API/metrics wiring."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from prometheus_client.parser import text_string_to_metric_families

from skywatch.api.app import build_coverage, create_app
from skywatch.config import Settings
from skywatch.coverage import ReceiverCoverage
from skywatch.geo import destination_point
from skywatch.ingest.base import RawMessage
from skywatch.ingest.registry import SourceEntry
from skywatch.ingest.supervisor import IngestBatch
from skywatch.models import EntityKind, Observation
from skywatch.service import TrackingService
from tests.fakes import FakeRepo

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
# Made-up receiver site in the Hill Country (not anyone's antenna).
RX = (30.1234, -99.4321)


def obs_at(
    bearing: float,
    range_km: float,
    t: float = 0.0,
    *,
    source: str = "beast",
    entity_id: str = "a1b2c3",
    alt: float | None = 10000.0,
) -> Observation:
    lat, lon = destination_point(*RX, bearing, range_km * 1000)
    at = T0 + timedelta(seconds=t)
    return Observation(
        source=source,
        kind=EntityKind.AIRCRAFT,
        entity_id=entity_id,
        observed_at=at,
        received_at=at,
        lat=lat,
        lon=lon,
        altitude_m=alt,
    )


def test_sector_assignment_and_wraparound() -> None:
    cov = ReceiverCoverage(RX)
    assert [cov.sector_of(b) for b in (0, 5, 9.999, 10, 15, 355, 359.9999999, 360.0)] == [
        0,
        0,
        0,
        1,
        1,
        35,
        35,
        0,
    ]
    for bearing, sector in ((5, 0), (15, 1), (185, 18), (355, 35)):
        cov.observe(obs_at(bearing, 100))
        assert cov.sector_ranges()[sector] == pytest.approx(100_000, rel=1e-3)
    assert sum(r > 0 for r in cov.sector_ranges()) == 4


def test_keeps_the_farthest_record_per_sector() -> None:
    cov = ReceiverCoverage(RX)
    cov.observe(obs_at(45, 120, entity_id="aaaaaa", t=0))
    cov.observe(obs_at(42, 250, entity_id="bbbbbb", t=1, alt=11000))
    cov.observe(obs_at(48, 200, entity_id="cccccc", t=2))
    snap = cov.snapshot(T0 + timedelta(seconds=3))
    s = snap["sectors"][4]
    assert (s["bearing_from_deg"], s["bearing_to_deg"]) == (40, 50)
    assert s["max_range_m"] == pytest.approx(250_000, rel=1e-3)
    assert s["entity_id"] == "bbbbbb" and s["altitude_m"] == 11000
    assert s["at"] == (T0 + timedelta(seconds=1)).isoformat()
    assert s["positions"] == 3
    assert snap["max_range_m"] == s["max_range_m"]
    assert snap["sectors"][0]["max_range_m"] is None and snap["sectors"][0]["positions"] == 0


def test_only_receiver_sources_count() -> None:
    cov = ReceiverCoverage(RX)
    cov.observe(obs_at(90, 300, source="opensky"))
    cov.observe_message("opensky", T0)
    cov.observe_message("aisstream", T0)
    assert cov.max_range_m_overall == 0 and cov.messages_total == 0
    for src in ("sbs", "beast", "avr"):
        cov.observe(obs_at(90, 100, source=src))
        cov.observe_message(src, T0)
    assert cov.positions_total == 3 and cov.messages_total == 3
    assert ReceiverCoverage(RX, sources=["sbs"]).accepts("sbs")
    assert not ReceiverCoverage(RX, sources=["sbs"]).accepts("beast")


def test_far_positions_are_ignored() -> None:
    cov = ReceiverCoverage(RX, max_range_km=400)
    cov.observe(obs_at(10, 450))
    assert cov.ignored_far == 1 and cov.max_range_m_overall == 0 and cov.positions_total == 0


def test_rates_over_sliding_window() -> None:
    cov = ReceiverCoverage(RX, rate_window_s=10)
    for i in range(100):  # 10 messages/s for 10 s
        cov.observe_message("avr", T0 + timedelta(seconds=i / 10))
    for i in range(10):  # 1 position/s
        cov.observe(obs_at(0, 50, t=i))
    now = T0 + timedelta(seconds=9.5)
    assert cov.messages_per_s(now) == pytest.approx(10.0)
    assert cov.positions_per_s(now) == pytest.approx(1.0)
    # 5 s later half the window has no traffic; 30 s later none.
    assert cov.messages_per_s(T0 + timedelta(seconds=14.5)) == pytest.approx(5.0)
    assert cov.messages_per_s(T0 + timedelta(seconds=40)) == 0.0
    assert cov.messages_total == 100  # totals are not windowed
    assert cov.last_message_at == T0 + timedelta(seconds=9.9)


def test_late_messages_count_without_breaking_order() -> None:
    cov = ReceiverCoverage(RX, rate_window_s=10)
    cov.observe_message("sbs", T0 + timedelta(seconds=5))
    cov.observe_message("sbs", T0 + timedelta(seconds=2))  # late, older than every bucket
    cov.observe_message("sbs", T0 + timedelta(seconds=6))
    cov.observe_message("sbs", T0 + timedelta(seconds=5.5))  # late, fits bucket 5
    assert cov.messages_total == 4
    assert cov.messages_per_s(T0 + timedelta(seconds=7)) == pytest.approx(0.3)
    assert cov.last_message_at == T0 + timedelta(seconds=6)


def test_snapshot_never_contains_receiver_location() -> None:
    cov = ReceiverCoverage(RX)
    cov.observe(obs_at(200, 80))
    text = json.dumps(cov.snapshot(T0))
    assert "30.1234" not in text and "99.4321" not in text


def test_bad_config_rejected() -> None:
    with pytest.raises(ValueError):
        ReceiverCoverage(RX, sectors=7)
    with pytest.raises(ValueError):
        ReceiverCoverage(RX, rate_window_s=0)
    assert ReceiverCoverage(RX, sectors=72).snapshot(T0)["sector_deg"] == 5


@given(
    st.lists(
        st.tuples(
            st.floats(-90, 90),
            st.floats(-180, 180),
            st.floats(0, 3600),
            st.sampled_from(["beast", "avr", "sbs", "opensky"]),
        ),
        max_size=60,
    )
)
def test_random_positions_never_raise_and_records_only_grow(
    points: list[tuple[float, float, float, str]],
) -> None:
    cov = ReceiverCoverage(RX)
    prev = cov.sector_ranges()
    for lat, lon, t, src in points:
        at = T0 + timedelta(seconds=t)
        cov.observe_message(src, at)
        cov.observe(
            Observation(
                source=src,
                kind=EntityKind.AIRCRAFT,
                entity_id="abcdef",
                observed_at=at,
                received_at=at,
                lat=lat,
                lon=lon,
            )
        )
        cur = cov.sector_ranges()
        assert all(c >= p for c, p in zip(cur, prev, strict=True))
        assert all(0 <= c <= cov.max_range_m for c in cur)
        prev = cur
    snap = cov.snapshot(T0 + timedelta(hours=1))
    assert snap["positions_total"] + snap["ignored_far"] <= len(points)
    assert snap["messages_per_s"] >= 0
    json.dumps(snap)


# ------------------------------------------------------------- wiring


def settings(**kw: object) -> Settings:
    base: dict[str, object] = dict(_env_file=None, cors_origins="")
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


def test_build_coverage_from_settings() -> None:
    assert build_coverage(settings()) is None
    assert build_coverage(settings(receiver_lat=30.0)) is None  # half set
    cov = build_coverage(settings(receiver_lat=RX[0], receiver_lon=RX[1]))
    assert cov is not None and cov.receiver == RX


def make_service(coverage: ReceiverCoverage | None) -> TrackingService:
    return TrackingService(
        FakeRepo(),  # type: ignore[arg-type]
        [SourceEntry("beast", None, "BEAST_HOST is not set")],
        coverage=coverage,
        clock=lambda: T0 + timedelta(seconds=30),
    )


def client_for(svc: TrackingService) -> TestClient:
    async def factory(_: Settings) -> TrackingService:
        return svc

    return TestClient(create_app(settings(), factory, start_service=False))


async def _feed(svc: TrackingService) -> None:
    for i, bearing in enumerate((15, 105, 105)):  # sector centres: no 9.999 vs 10
        o = obs_at(bearing, 150 + 10 * i, t=i, entity_id=f"a0000{i}")
        await svc.handle_batch(IngestBatch(RawMessage("beast", o.received_at, {}), (o,)))
    await svc.handle_batch(IngestBatch(RawMessage("beast", T0, {}), ()))  # ident frame


def test_endpoint_404_without_receiver() -> None:
    with client_for(make_service(None)) as c:
        resp = c.get("/api/receiver/coverage")
        assert resp.status_code == 404
        assert "RECEIVER_LAT" in resp.json()["detail"]
        assert "skywatch_receiver" not in c.get("/metrics").text


def test_endpoint_and_metrics_with_receiver() -> None:
    svc = make_service(ReceiverCoverage(RX))
    with client_for(svc) as c:
        c.portal.call(_feed, svc)  # type: ignore[union-attr]
        body = c.get("/api/receiver/coverage").json()
        assert body["messages_total"] == 4 and body["positions_total"] == 3
        assert len(body["sectors"]) == 36
        assert body["sectors"][10]["max_range_m"] == pytest.approx(170_000, rel=1e-3)
        assert body["sectors"][10]["positions"] == 2
        assert body["sectors"][1]["entity_id"] == "a00000"
        assert str(RX[0]) not in json.dumps(body)

        samples = {
            (s.name, frozenset(s.labels.items())): s.value
            for fam in text_string_to_metric_families(c.get("/metrics").text)
            for s in fam.samples
        }
    rng = samples[("skywatch_receiver_max_range_meters", frozenset({("sector", "100")}))]
    assert rng == pytest.approx(170_000, rel=1e-3)
    assert samples[("skywatch_receiver_max_range_meters", frozenset({("sector", "0")}))] == 0
    assert samples[("skywatch_receiver_range_max_meters", frozenset())] == rng
    pos = frozenset({("kind", "position")})
    assert samples[("skywatch_receiver_events_total", pos)] == 3
    assert samples[("skywatch_receiver_rate_per_second", pos)] == pytest.approx(3 / 60)
