"""Repository + StoreWriter against a real PostgreSQL (TEST_DATABASE_URL)."""

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from skywatch.models import EntityKind, Observation
from skywatch.pipeline import stale_window
from skywatch.schemas import GeofenceCreate
from skywatch.store import AlertCreate, Repository, StoreWriter, WriteResult, observations

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def obs(
    t: float,
    *,
    entity_id: str = "a1b2c3",
    kind: EntityKind = EntityKind.AIRCRAFT,
    source: str = "opensky",
    lat: float = 29.5,
    callsign: str | None = None,
) -> Observation:
    at = T0 + timedelta(seconds=t)
    return Observation(
        source=source,
        kind=kind,
        entity_id=entity_id,
        observed_at=at,
        received_at=at + timedelta(seconds=1),
        lat=lat,
        lon=-98.5,
        altitude_m=3000.0,
        callsign=callsign,
    )


@pytest.fixture
def repo(engine: AsyncEngine) -> Repository:
    return Repository(engine)


async def count_observations(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        result = await conn.execute(select(func.count()).select_from(observations))
        return int(result.scalar_one())


async def test_insert_on_conflict_dedupe(repo: Repository, engine: AsyncEngine) -> None:
    assert await repo.insert_observations([obs(0), obs(5), obs(0)]) == 2
    assert await repo.insert_observations([obs(0), obs(10)]) == 1
    # same time from another source is a distinct row (unique on key, time, source)
    assert await repo.insert_observations([obs(0, source="sbs")]) == 1
    assert await repo.insert_observations([]) == 0
    assert await count_observations(engine) == 4


async def test_track_upsert_guard_rejects_out_of_order(repo: Repository) -> None:
    await repo.upsert_tracks([obs(10, lat=30.0, callsign="SWA1")])
    assert await repo.upsert_tracks([obs(5, lat=10.0)]) == 0  # older: ignored
    assert await repo.upsert_tracks([obs(10, lat=11.0)]) == 0  # equal: ignored
    [t] = await repo.get_tracks(T0 + timedelta(seconds=20))
    assert t.lat == 30.0 and t.observed_at == T0 + timedelta(seconds=10)
    assert await repo.upsert_tracks([obs(15, lat=31.0)]) == 1
    [t] = await repo.get_tracks(T0 + timedelta(seconds=20))
    assert t.lat == 31.0
    assert t.callsign == "SWA1"  # null callsign keeps the last known one
    assert t.observed_at.tzinfo is not None and t.observed_at.utcoffset() == timedelta(0)


async def test_track_upsert_batch_with_repeated_keys(repo: Repository) -> None:
    # Same key twice in one statement would raise "cannot affect row a second time".
    n = await repo.upsert_tracks([obs(5, lat=1.0), obs(9, lat=2.0), obs(7, lat=3.0)])
    assert n == 1
    [t] = await repo.get_tracks(T0 + timedelta(seconds=10))
    assert t.lat == 2.0


async def test_concurrent_writers_cannot_regress_track(repo: Repository) -> None:
    writes = [repo.upsert_tracks([obs(t, lat=float(t))]) for t in (3, 9, 1, 7, 5, 8, 2)]
    await asyncio.gather(*writes)
    [t] = await repo.get_tracks(T0 + timedelta(seconds=10))
    assert t.lat == 9.0


async def test_get_tracks_filters_kind_and_staleness(repo: Repository) -> None:
    await repo.upsert_tracks(
        [
            obs(0, entity_id="old_plane"),
            obs(100, entity_id="new_plane"),
            obs(0, entity_id="111", kind=EntityKind.VESSEL),
        ]
    )
    now = T0 + timedelta(seconds=121)  # opensky: 60 s window + 60 s delivery allowance
    live = await repo.get_tracks(now)
    assert [t.track_key for t in live] == ["aircraft:new_plane", "vessel:111"]
    assert all(not t.stale for t in live)
    vessels = await repo.get_tracks(now, EntityKind.VESSEL)
    assert [t.track_key for t in vessels] == ["vessel:111"]
    everything = await repo.get_tracks(now, include_stale=True)
    stale = {t.track_key: t.stale for t in everything}
    assert stale == {"aircraft:old_plane": True, "aircraft:new_plane": False, "vessel:111": False}


async def test_staleness_matches_pipeline_per_source(repo: Repository) -> None:
    """The SQL freshness test and pipeline.stale_window agree for every source."""
    await repo.upsert_tracks(
        [
            obs(0, entity_id="sbs_plane", source="sbs"),
            obs(0, entity_id="os_plane", source="opensky"),
            obs(0, entity_id="222", kind=EntityKind.VESSEL, source="aisstream"),
            obs(0, entity_id="333", kind=EntityKind.VESSEL, source="openwaters"),
        ]
    )
    for seconds in (61, 121, 601, 781):
        now = T0 + timedelta(seconds=seconds)
        rows = await repo.get_tracks(now, include_stale=True)
        for t in rows:
            window = stale_window(t.kind, t.source)
            assert t.stale == (now - t.observed_at > window), (seconds, t.track_key)
    warm = await repo.load_current(T0 + timedelta(seconds=700))
    assert {o.entity_id for o in warm} == {"333"}


async def test_history_ordered_and_windowed(repo: Repository) -> None:
    await repo.insert_observations(
        [obs(30, lat=3), obs(10, lat=1), obs(20, lat=2), obs(20, source="sbs", lat=2.1)]
    )
    await repo.insert_observations([obs(15, entity_id="other")])
    hist = await repo.get_history("aircraft:a1b2c3", since=T0 + timedelta(seconds=10))
    assert [h.lat for h in hist] == [1, 2, 3]  # one point per observed_at, oldest first
    hist = await repo.get_history(
        "aircraft:a1b2c3", since=T0 + timedelta(seconds=15), until=T0 + timedelta(seconds=25)
    )
    assert [h.lat for h in hist] == [2]
    assert await repo.get_history("aircraft:nope", since=T0) == []


async def test_write_batch_combines_history_and_current(repo: Repository) -> None:
    res = await repo.write_batch([obs(10), obs(5)], [obs(10)])
    assert res == WriteResult(observations_inserted=2, tracks_upserted=1)
    # retrying the same batch is idempotent
    assert await repo.write_batch([obs(10), obs(5)], [obs(10)]) == WriteResult(0, 0)


async def test_geofence_crud(repo: Repository) -> None:
    body = GeofenceCreate(
        name="Port of Corpus Christi",
        kinds=[EntityKind.VESSEL],
        polygon=[(-97.40, 27.80), (-97.30, 27.80), (-97.30, 27.85), (-97.40, 27.85)],
    )
    g = await repo.create_geofence(body)
    assert g.id > 0 and g.name == body.name and g.polygon == body.polygon
    assert g.kinds == [EntityKind.VESSEL] and g.enabled
    assert await repo.get_geofence(g.id) == g
    g2 = await repo.create_geofence(body.model_copy(update={"name": "B", "enabled": False}))
    assert [x.id for x in await repo.list_geofences()] == [g.id, g2.id]
    assert [x.id for x in await repo.list_geofences(enabled_only=True)] == [g.id]
    updated = await repo.set_geofence_enabled(g2.id, True)
    assert updated is not None and updated.enabled
    assert await repo.set_geofence_enabled(9999, True) is None
    assert await repo.delete_geofence(g.id) is True
    assert await repo.delete_geofence(g.id) is False
    assert await repo.get_geofence(g.id) is None
    assert g.model_dump(mode="json")["polygon"][0] == [-97.40, 27.80]


async def test_alerts_insert_and_list_newest_first(repo: Repository) -> None:
    g = await repo.create_geofence(
        GeofenceCreate(name="Z", polygon=[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)])
    )
    for i in range(3):
        await repo.insert_alert(
            AlertCreate(
                type="geofence_enter",
                severity="info",
                track_key="vessel:367000001",
                geofence_id=g.id,
                message=f"m{i}",
                lat=27.8,
                lon=-97.35,
                created_at=T0 + timedelta(seconds=i),
                details={"i": i},
            )
        )
    a = await repo.insert_alert(
        AlertCreate(
            type="integrity",
            severity="warning",
            track_key="aircraft:x",
            rule="position_jump",
            message="jump",
            lat=1.0,
            lon=2.0,
        )
    )
    assert a.created_at.utcoffset() == timedelta(0)  # server default now(), returned as UTC
    listed = await repo.list_alerts(limit=3)
    assert [x.message for x in listed] == ["jump", "m2", "m1"]
    assert listed[1].geofence_id == g.id and listed[0].rule == "position_jump"
    # deleting a geofence keeps its alerts but nulls the reference
    await repo.delete_geofence(g.id)
    assert all(x.geofence_id is None for x in await repo.list_alerts())


async def test_prune(repo: Repository) -> None:
    b = obs(0, entity_id="b")
    await repo.write_batch([obs(0), obs(100), b], [obs(100), b])
    await repo.insert_alert(
        AlertCreate("integrity", "info", "aircraft:a1b2c3", "x", 0.0, 0.0, created_at=T0)
    )
    res = await repo.prune(T0 + timedelta(seconds=50))
    assert (res.observations, res.alerts, res.tracks) == (2, 1, 1)
    assert [t.track_key for t in await repo.get_tracks(T0 + timedelta(seconds=110))] == [
        "aircraft:a1b2c3"
    ]


class FlakySink:
    """Wraps the real repository and fails the first ``fail_times`` batches."""

    def __init__(self, repo: Repository, fail_times: int) -> None:
        self.repo = repo
        self.fail_times = fail_times
        self.calls = 0

    async def write_batch(
        self, history: Sequence[Observation], current: Sequence[Observation]
    ) -> WriteResult:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ConnectionError("simulated outage")
        return await self.repo.write_batch(history, current)


async def test_store_writer_batches_into_db(repo: Repository, engine: AsyncEngine) -> None:
    w = StoreWriter(repo, max_batch=50, flush_interval=0.01)
    w.start()
    for i in range(120):
        w.offer(obs(i, entity_id=f"e{i % 4}"))
    w.offer(obs(0, entity_id="e0"), update_current=False)  # duplicate, ignored by DB
    await w.stop()
    assert w.stats.written == 121 and w.stats.batches >= 3
    assert await count_observations(engine) == 120
    live = await repo.get_tracks(T0 + timedelta(seconds=120))
    assert len(live) == 4
    assert max(t.observed_at for t in live) == T0 + timedelta(seconds=119)


async def test_store_writer_retries_after_db_failure(repo: Repository, engine: AsyncEngine) -> None:
    sink = FlakySink(repo, fail_times=2)
    w = StoreWriter(sink, flush_interval=0.01, retry_backoff=0.001)
    w.start()
    for i in range(10):
        w.offer(obs(i))
    await w.stop()
    assert w.stats.errors == 2 and w.stats.dropped_failed == 0
    assert await count_observations(engine) == 10
    [t] = await repo.get_tracks(T0 + timedelta(seconds=10))
    assert t.observed_at == T0 + timedelta(seconds=9)


async def test_load_current_returns_fresh_tracks_as_observations(repo: Repository) -> None:
    await repo.write_batch(
        [],
        [
            obs(0, entity_id="old", callsign="OLD1"),  # aircraft, 200 s old: stale
            obs(150, entity_id="new", callsign="NEW1"),
            obs(0, entity_id="ship", kind=EntityKind.VESSEL),  # vessel window is 10 min
        ],
    )
    loaded = await repo.load_current(T0 + timedelta(seconds=200))
    assert [o.track_key for o in loaded] == ["vessel:ship", "aircraft:new"]  # oldest first
    new = loaded[1]
    assert new == obs(150, entity_id="new", callsign="NEW1")
    assert new.observed_at.tzinfo is not None


async def test_batch_round_trips_every_column_including_all_null(repo: Repository) -> None:
    """Batches are sent as one array per column; a column that is NULL in every
    row (or mixed) must still round-trip, and values must stay aligned per row."""
    sparse = Observation(
        source="aisstream",
        kind=EntityKind.VESSEL,
        entity_id="367000001",
        observed_at=T0,
        received_at=T0 + timedelta(seconds=2),
        lat=29.3,
        lon=-94.7,
    )
    full = Observation(
        source="sbs",
        kind=EntityKind.AIRCRAFT,
        entity_id="abc123",
        observed_at=T0 + timedelta(seconds=1),
        received_at=T0 + timedelta(seconds=1, milliseconds=250),
        lat=29.9,
        lon=-95.3,
        altitude_m=1234.5,
        speed_mps=88.0,
        heading_deg=271.0,
        vertical_rate_mps=-3.5,
        callsign="SWA12",
        on_ground=False,
    )
    assert await repo.write_batch([sparse], [sparse]) == WriteResult(1, 1)
    assert await repo.write_batch([full, sparse], [full]) == WriteResult(1, 1)
    tracks = {t.track_key: t for t in await repo.get_tracks(T0, include_stale=True)}
    v, a = tracks["vessel:367000001"], tracks["aircraft:abc123"]
    assert (v.altitude_m, v.speed_mps, v.heading_deg, v.callsign) == (None, None, None, None)
    assert (a.altitude_m, a.speed_mps, a.heading_deg, a.callsign) == (1234.5, 88.0, 271.0, "SWA12")
    assert a.observed_at == full.observed_at and a.source == "sbs"
    hist = await repo.get_history("aircraft:abc123", T0)
    assert [(p.observed_at, p.altitude_m) for p in hist] == [(full.observed_at, 1234.5)]


async def test_ping_ok_and_fails_fast_when_unreachable(engine: AsyncEngine) -> None:
    await Repository(engine).ping()
    # Nothing listens on port 1: ping must raise (not hang) so /readyz answers 503.
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    dead = create_async_engine(
        "postgresql+psycopg://skywatch:skywatch@127.0.0.1:1/x", poolclass=NullPool
    )
    try:
        with pytest.raises(Exception):  # noqa: B017 - any driver/timeout error
            await Repository(dead).ping(within_s=1.0)
    finally:
        await dead.dispose()
