"""End-to-end: replay the recorded Texas fixture through the real parsers,
pipeline, geofence + integrity engines and the Postgres store."""

import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine

from skywatch.ingest.registry import default_parsers
from skywatch.replay.recorder import read_recording
from skywatch.schemas import GeofenceCreate
from skywatch.service import TrackingService
from skywatch.store.repository import Repository

FIXTURE = Path(__file__).parent / "fixtures" / "texas_sample.jsonl"
FENCES = Path(__file__).parents[1] / "examples" / "geofences_texas.json"


async def test_replay_fixture_end_to_end(engine: AsyncEngine) -> None:
    repo = Repository(engine)
    clock_now = [datetime(2026, 12, 1, 12, 0, tzinfo=UTC)]
    svc = TrackingService(repo, [], clock=lambda: clock_now[0])
    for item in json.loads(FENCES.read_text()):
        item.pop("id", None)
        svc.fence_changed(await repo.create_geofence(GeofenceCreate.model_validate(item)))

    parsers = default_parsers()
    svc.writer.start()
    for msg in read_recording(FIXTURE):
        clock_now[0] = msg.received_at
        for obs in parsers[msg.source](msg):
            await svc.handle_observation(obs)
    await svc.writer.stop()
    await svc.alert_writer.flush()

    stats = svc.pipeline.stats.as_dict()
    assert stats["duplicate"] > 0 and stats["late"] > 0  # the fixture is deliberately messy
    assert svc.writer.stats.as_dict()["dropped_failed"] == 0

    tracks = await repo.get_tracks(clock_now[0], include_stale=True)
    assert len(tracks) == 40  # 25 aircraft + 15 vessels in the fixture
    assert {t.kind for t in tracks} == {"aircraft", "vessel"}

    alerts = await repo.list_alerts(limit=1000)
    types = {a.type for a in alerts}
    assert "geofence_enter" in types
    # Messy delivery alone (duplicates, late, reordering) must not raise
    # track-level integrity alarms on this fault-free recording.
    track_level = [
        a for a in alerts if a.type == "integrity" and not a.track_key.startswith("source:")
    ]
    assert track_level == [], [a.message for a in track_level]
