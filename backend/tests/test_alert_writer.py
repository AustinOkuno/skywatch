"""AlertWriter: alert persistence off the ingest path."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from skywatch.schemas import Alert
from skywatch.store.alert_writer import AlertWriter
from skywatch.store.repository import AlertCreate
from tests.fakes import FakeRepo
from tests.traffic_helpers import make_obs

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def alert(i: int = 0) -> AlertCreate:
    return AlertCreate(
        type="integrity",
        severity="warning",
        track_key=f"aircraft:{i}",
        message=f"m{i}",
        lat=29,
        lon=-98,
    )


def make(repo: object, **kw: object) -> tuple[AlertWriter, list[Alert]]:
    out: list[Alert] = []
    return AlertWriter(repo, out.append, clock=lambda: NOW, **kw), out  # type: ignore[arg-type]


async def test_persists_then_publishes_with_db_id() -> None:
    repo = FakeRepo()
    w, out = make(repo)
    w.start()
    w.offer(alert(1))
    w.offer(alert(2))
    await w.flush()
    assert [a.id for a in out] == [1, 2] == [a.id for a in repo.alerts]
    assert w.stats.as_dict() == {"queued": 2, "persisted": 2, "failed": 0, "overflow": 0}
    await w.stop()


async def test_db_failure_publishes_unique_negative_ids_and_counts() -> None:
    repo = FakeRepo()
    repo.fail_alerts = True
    w, out = make(repo)
    for i in range(3):
        w.offer(alert(i))
    await w.flush()  # works without start() too
    assert [a.id for a in out] == [-1, -2, -3]
    assert out[0].created_at == NOW
    assert w.stats.failed == 3 and w.stats.persisted == 0


class SlowRepo:
    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def insert_alert(self, a: AlertCreate) -> Alert:
        await self.release.wait()
        raise AssertionError("unreachable in these tests")


async def test_slow_insert_times_out_to_placeholder() -> None:
    w, out = make(SlowRepo(), insert_timeout=0.01)
    w.offer(alert())
    await w.flush()
    assert len(out) == 1 and out[0].id < 0 and w.stats.failed == 1


async def test_full_queue_publishes_immediately_without_blocking() -> None:
    w, out = make(SlowRepo(), max_queue=1)
    w.offer(alert(1))
    w.offer(alert(2))  # overflow
    assert [a.message for a in out] == ["m2"] and out[0].id < 0
    assert w.stats.overflow == 1 and w.pending == 1
    await w.stop(drain_timeout=0.01)  # cannot drain the stuck insert: gives up


async def test_slow_database_does_not_stall_ingestion() -> None:
    from skywatch.service import TrackingService

    repo = FakeRepo()
    gate = asyncio.Event()
    real_insert = repo.insert_alert

    async def slow_insert(a: AlertCreate) -> Alert:
        await gate.wait()
        return await real_insert(a)

    repo.insert_alert = slow_insert  # type: ignore[method-assign]
    svc = TrackingService(repo, [], clock=lambda: NOW)
    svc.alert_writer.start()
    q = svc.broadcaster.subscribe()
    # A 220 km jump raises an integrity alert; ingestion must not wait for the DB.
    for t, lat in [(0, 29.5), (10, 29.5), (20, 31.5), (30, 31.5)]:
        await asyncio.wait_for(svc.handle_observation(make_obs(lat=lat, t=t, speed_mps=100)), 0.5)
    assert svc.alerts_raised >= 1 and repo.alerts == []
    gate.set()
    await svc.alert_writer.flush()
    msgs = [q.get_nowait() for _ in range(q.qsize())]
    ids = [m["alert"]["id"] for m in msgs if m["type"] == "alert"]
    assert ids and ids == [a.id for a in repo.alerts] and all(i > 0 for i in ids)
    await svc.alert_writer.stop()
