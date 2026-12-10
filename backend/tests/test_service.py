import asyncio
from datetime import timedelta

from skywatch.ingest.base import RawMessage
from skywatch.ingest.registry import SourceEntry
from skywatch.ingest.supervisor import IngestBatch
from skywatch.schemas import GeofenceCreate
from skywatch.service import Broadcaster, TrackingService
from tests.fakes import FakeRepo
from tests.traffic_helpers import T0, make_obs

BOX = [(-98.6, 29.4), (-98.4, 29.4), (-98.4, 29.6), (-98.6, 29.6)]


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self):  # type: ignore[no-untyped-def]
        return self.now


def make_service(repo: FakeRepo | None = None, clock: Clock | None = None) -> TrackingService:
    return TrackingService(repo or FakeRepo(), [], clock=clock or Clock())


async def test_current_observation_updates_track_and_broadcasts() -> None:
    svc = make_service()
    q = svc.broadcaster.subscribe()
    await svc.handle_observation(make_obs(t=0, speed_mps=100))
    assert [t.track_key for t in svc.current_tracks()] == ["aircraft:abc123"]
    msg = q.get_nowait()
    assert msg["type"] == "track"
    assert msg["track"]["track_key"] == "aircraft:abc123"
    assert svc.writer.pending == 1


async def test_late_and_duplicate_messages_do_not_move_track() -> None:
    svc = make_service()
    q = svc.broadcaster.subscribe()
    await svc.handle_observation(make_obs(lat=29.50, t=10))
    await svc.handle_observation(make_obs(lat=29.40, t=5))  # late
    await svc.handle_observation(make_obs(lat=29.50, t=10))  # duplicate
    (track,) = svc.current_tracks()
    assert track.lat == 29.50
    assert q.qsize() == 1  # only the first one was broadcast
    assert svc.writer.pending == 2  # late one kept as history, duplicate dropped
    stats = svc.pipeline.stats.as_dict()
    assert stats["late"] == 1 and stats["duplicate"] == 1


async def test_geofence_enter_raises_alert_after_confirmation() -> None:
    repo = FakeRepo()
    svc = make_service(repo)
    fence = await repo.create_geofence(GeofenceCreate(name="SAT box", polygon=BOX))
    svc.fence_changed(fence)
    q = svc.broadcaster.subscribe()
    for i, lon in enumerate([-98.70, -98.65, -98.50, -98.49, -98.48]):
        await svc.handle_observation(make_obs(lat=29.5, lon=lon, t=i * 5, speed_mps=100))
    enters = [a for a in repo.alerts if a.type == "geofence_enter"]
    assert len(enters) == 1
    assert enters[0].geofence_id == fence.id
    assert "SAT box" in enters[0].message
    msgs = []
    while not q.empty():
        msgs.append(q.get_nowait())
    assert any(m["type"] == "alert" for m in msgs)


async def test_integrity_alert_on_position_jump() -> None:
    repo = FakeRepo()
    svc = make_service(repo)
    await svc.handle_observation(make_obs(lat=29.5, lon=-98.5, t=0, speed_mps=100))
    await svc.handle_observation(make_obs(lat=29.5, lon=-98.49, t=10, speed_mps=100))
    await svc.handle_observation(make_obs(lat=31.5, lon=-98.49, t=20, speed_mps=100))  # 220 km
    rules = {a.rule for a in repo.alerts if a.type == "integrity"}
    assert "position_jump" in rules


async def test_alert_still_broadcast_when_db_is_down() -> None:
    repo = FakeRepo()
    repo.fail_alerts = True
    svc = make_service(repo)
    q = svc.broadcaster.subscribe()
    await svc.handle_observation(make_obs(lat=29.5, lon=-98.5, t=0, speed_mps=100))
    await svc.handle_observation(make_obs(lat=29.5, lon=-98.49, t=10, speed_mps=100))
    await svc.handle_observation(make_obs(lat=31.5, lon=-98.49, t=20, speed_mps=100))
    msgs = []
    while not q.empty():
        msgs.append(q.get_nowait())
    alerts = [m for m in msgs if m["type"] == "alert"]
    assert alerts and alerts[0]["alert"]["id"] < 0


async def test_housekeeping_expires_stale_tracks_and_prunes() -> None:
    repo = FakeRepo()
    clock = Clock()
    svc = make_service(repo, clock)
    await svc.handle_observation(make_obs(t=0))
    q = svc.broadcaster.subscribe()
    clock.now = T0 + timedelta(seconds=120)  # aircraft stale window is 60 s
    await svc.housekeeping_once()
    assert svc.current_tracks() == []
    assert q.get_nowait() == {"type": "remove", "track_key": "aircraft:abc123"}
    assert repo.pruned == [clock.now - svc.config.retention]


async def test_handle_batch_records_raw_message() -> None:
    written: list[RawMessage] = []

    class Rec:
        def write(self, msg: RawMessage) -> None:
            written.append(msg)

        def close(self) -> None:
            pass

    svc = TrackingService(FakeRepo(), [], recorder=Rec(), clock=Clock())  # type: ignore[arg-type]
    raw = RawMessage("test", T0, {"x": 1})
    await svc.handle_batch(IngestBatch(raw, (make_obs(),)))
    assert written == [raw]
    assert len(svc.current_tracks()) == 1


async def test_disabled_source_reported_in_health() -> None:
    svc = TrackingService(FakeRepo(), [SourceEntry("aisstream", None, "no key")], clock=Clock())
    (h,) = svc.source_health()
    assert h.status == "disabled" and h.last_error == "no key"


def test_broadcaster_drops_slow_clients() -> None:
    b = Broadcaster(max_queue=2)
    q = b.subscribe()
    for i in range(3):
        b.publish({"type": "track", "i": i})
    assert b.client_count == 0 and b.dropped_clients == 1
    assert {"type": "_dropped"} in [q.get_nowait() for _ in range(q.qsize())]


async def test_start_and_stop_with_replay_source() -> None:
    from skywatch.ingest.registry import default_parsers
    from skywatch.replay.source import ReplaySource

    raw = [
        RawMessage(
            "opensky",
            T0,
            {
                "time": int(T0.timestamp()),
                "states": [
                    [
                        "abc123",
                        "SWA1   ",
                        "United States",
                        int(T0.timestamp()),
                        int(T0.timestamp()),
                        -98.5,
                        29.5,
                        3000.0,
                        False,
                        120.0,
                        90.0,
                        0.0,
                        None,
                        3100.0,
                        None,
                        False,
                        0,
                    ]
                ],
            },
        )
    ]
    repo = FakeRepo()
    src = ReplaySource(raw, default_parsers(), speed=0)
    svc = TrackingService(repo, [SourceEntry("replay", src)], clock=Clock())
    await svc.start()
    for _ in range(100):
        if svc.current_tracks():
            break
        await asyncio.sleep(0.01)
    await svc.stop()
    assert [t.callsign for t in svc.current_tracks()] == ["SWA1"]
    assert len(repo.history) == 1  # writer drained on stop


async def test_track_going_stale_inside_fence_raises_lost_alert() -> None:
    repo = FakeRepo()
    clock = Clock()
    svc = make_service(repo, clock)
    svc.fence_changed(await repo.create_geofence(GeofenceCreate(name="SAT box", polygon=BOX)))
    for i in range(3):
        await svc.handle_observation(make_obs(lon=-98.5 + i * 0.001, t=i * 5, speed_mps=10))
    clock.now = T0 + timedelta(seconds=300)
    await svc.housekeeping_once()
    exits = [a for a in repo.alerts if a.type == "geofence_exit"]
    assert len(exits) == 1 and "lost contact inside SAT box" in exits[0].message
