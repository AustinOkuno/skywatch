from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from skywatch.api.app import create_app
from skywatch.config import Settings
from skywatch.ingest.registry import SourceEntry
from skywatch.service import TrackingService
from tests.fakes import FakeRepo
from tests.traffic_helpers import T0, make_obs

BOX = [[-98.6, 29.4], [-98.4, 29.4], [-98.4, 29.6], [-98.6, 29.6]]


@pytest.fixture
def svc() -> TrackingService:
    return TrackingService(
        FakeRepo(),
        [SourceEntry("aisstream", None, "AISSTREAM_API_KEY is not set")],
        clock=lambda: T0,
    )


@pytest.fixture
def client(svc: TrackingService) -> Iterator[TestClient]:
    async def factory(_: Settings) -> TrackingService:
        return svc

    app = create_app(Settings(cors_origins=""), factory, start_service=False)
    with TestClient(app) as c:
        yield c


async def _feed(svc: TrackingService) -> None:
    await svc.handle_observation(make_obs(t=-20, speed_mps=100, callsign="SWA1"))
    await svc.handle_observation(make_obs(t=-10, lon=-98.49, speed_mps=100, callsign="SWA1"))
    svc.writer.start()
    await svc.writer.stop()  # drain to the fake repo


def test_tracks_and_history(client: TestClient, svc: TrackingService) -> None:
    client.portal.call(_feed, svc)  # type: ignore[union-attr]
    tracks = client.get("/api/tracks").json()
    assert [t["track_key"] for t in tracks] == ["aircraft:abc123"]
    assert tracks[0]["callsign"] == "SWA1"
    assert tracks[0]["observed_at"].endswith("Z")
    assert client.get("/api/tracks?kind=vessel").json() == []
    hist = client.get("/api/tracks/aircraft:abc123/history?minutes=5").json()
    assert [p["lon"] for p in hist] == [-98.5, -98.49]
    assert client.get("/api/tracks/x/history?minutes=0").status_code == 422


def test_geofence_crud_updates_engine(client: TestClient, svc: TrackingService) -> None:
    resp = client.post("/api/geofences", json={"name": "SAT", "polygon": BOX})
    assert resp.status_code == 201
    fid = resp.json()["id"]
    assert fid in svc.geofences.fences
    assert [g["name"] for g in client.get("/api/geofences").json()] == ["SAT"]
    assert (
        client.post("/api/geofences", json={"name": "bad", "polygon": BOX[:2]}).status_code == 422
    )
    assert client.delete(f"/api/geofences/{fid}").status_code == 204
    assert fid not in svc.geofences.fences
    assert client.delete(f"/api/geofences/{fid}").status_code == 404


def test_sources_and_alerts(client: TestClient) -> None:
    (src,) = client.get("/api/sources").json()
    assert src == {
        "name": "aisstream",
        "status": "disabled",
        "last_message_at": None,
        "messages_total": 0,
        "reconnects": 0,
        "parse_errors": 0,
        "last_error": "AISSTREAM_API_KEY is not set",
    }
    assert client.get("/api/alerts?limit=5").json() == []
    assert client.get("/api/stats").json()["tracks"] == 0


def test_websocket_snapshot_then_updates(client: TestClient, svc: TrackingService) -> None:
    with client.websocket_connect("/ws/live") as ws:
        assert ws.receive_json() == {"type": "snapshot", "tracks": []}
        assert ws.receive_json()["type"] == "source"
        client.portal.call(svc.handle_observation, make_obs(t=0))  # type: ignore[union-attr]
        msg = ws.receive_json()
        assert msg["type"] == "track"
        assert msg["track"]["entity_id"] == "abc123"


async def test_seed_geofences_only_when_empty() -> None:
    from pathlib import Path

    from skywatch.api.app import seed_geofences

    path = str(Path(__file__).parents[1] / "examples" / "geofences_texas.json")
    repo = FakeRepo()
    n = await seed_geofences(repo, path)  # type: ignore[arg-type]
    assert n >= 3 and len(repo.fences) == n
    assert await seed_geofences(repo, path) == 0  # type: ignore[arg-type]
    assert await seed_geofences(FakeRepo(), "does-not-exist.json") == 0  # type: ignore[arg-type]


def test_input_limits(client: TestClient) -> None:
    long_key = "aircraft:" + "a" * 200
    assert client.get(f"/api/tracks/{long_key}/history").status_code == 422
    ring = [[-98.0 + i * 1e-4, 29.0 + (i % 2) * 1e-4] for i in range(1001)]
    assert client.post("/api/geofences", json={"name": "huge", "polygon": ring}).status_code == 422
    assert client.get("/api/stats").json()["now"] == T0.isoformat()  # service clock


def test_cors_allows_only_methods_the_frontend_uses(svc: TrackingService) -> None:
    async def factory(_: Settings) -> TrackingService:
        return svc

    app = create_app(Settings(cors_origins="http://localhost:5173"), factory, start_service=False)
    with TestClient(app) as c:
        headers = {"Origin": "http://localhost:5173", "Access-Control-Request-Method": "PUT"}
        assert c.options("/api/geofences", headers=headers).status_code == 400
        headers["Access-Control-Request-Method"] = "DELETE"
        ok = c.options("/api/geofences/1", headers=headers)
        assert ok.status_code == 200
        assert ok.headers["access-control-allow-origin"] == "http://localhost:5173"
        evil = {"Origin": "http://evil.example", "Access-Control-Request-Method": "GET"}
        assert c.options("/api/tracks", headers=evil).status_code == 400
