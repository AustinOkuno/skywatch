import asyncio
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, datetime, timedelta

import pytest

from skywatch.ingest.base import RawMessage
from skywatch.ingest.supervisor import (
    IngestBatch,
    SourceHealth,
    SourceStatus,
    SourceSupervisor,
    queue_sink,
)
from skywatch.models import EntityKind, Observation

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class FakeSource:
    """Each connection follows a script: (messages_to_yield, then 'raise'|'eof'|'block')."""

    name = "fake"

    def __init__(self, script: list[tuple[int, str]]) -> None:
        self.script = script
        self.connections = 0
        self.closed = 0
        self.parse_errors = 0
        self.seq = 0
        self.blocked = asyncio.Event()

    async def stream(self) -> AsyncIterator[RawMessage]:
        n, end = self.script[min(self.connections, len(self.script) - 1)]
        self.connections += 1
        try:
            for _ in range(n):
                self.seq += 1
                yield RawMessage("fake", T0 + timedelta(seconds=self.seq), {"seq": self.seq})
            if end == "raise":
                raise ConnectionError(f"boom {self.connections}")
            if end == "block":
                self.blocked.set()
                await asyncio.Event().wait()
        finally:
            self.closed += 1

    def parse(self, msg: RawMessage) -> Iterable[Observation]:
        if msg.payload.get("bad"):
            raise RuntimeError("parser bug")
        return [
            Observation(
                source="fake",
                kind=EntityKind.AIRCRAFT,
                entity_id="abc123",
                observed_at=msg.received_at,
                received_at=msg.received_at,
                lat=29.0,
                lon=-98.0,
            )
        ]


class Harness:
    def __init__(self) -> None:
        self.sleeps: list[float] = []
        self.t = 0.0
        self.statuses: list[SourceStatus] = []

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        await asyncio.sleep(0)

    def monotonic(self) -> float:
        return self.t

    async def on_health(self, h: SourceHealth) -> None:
        self.statuses.append(h.status)


def make(
    source: FakeSource, h: Harness, queue: asyncio.Queue[IngestBatch], **kw: object
) -> SourceSupervisor:
    return SourceSupervisor(
        source,
        queue_sink(queue),
        on_health=h.on_health,
        sleep=h.sleep,
        rand=lambda: 0.5,
        monotonic=h.monotonic,
        **kw,  # type: ignore[arg-type]
    )


async def test_reconnects_with_backoff_then_connects() -> None:
    src = FakeSource([(0, "raise")] * 3 + [(2, "block")])
    h = Harness()
    q: asyncio.Queue[IngestBatch] = asyncio.Queue()
    sup = make(src, h, q, down_after_failures=3)
    assert sup.health().status is SourceStatus.RECONNECTING

    task = asyncio.create_task(sup.run())
    batches = [await asyncio.wait_for(q.get(), 1) for _ in range(2)]
    assert [b.raw.payload["seq"] for b in batches] == [1, 2]
    assert len(batches[0].observations) == 1

    # equal jitter with rand=0.5: 0.75 * 1, 2, 4
    assert h.sleeps == [0.75, 1.5, 3.0]
    assert h.statuses == [SourceStatus.DOWN, SourceStatus.CONNECTED]
    health = sup.health()
    assert health.status is SourceStatus.CONNECTED
    assert health.reconnects == 3
    assert health.messages_total == 2
    assert health.last_message_at == T0 + timedelta(seconds=2)
    assert health.last_error == "ConnectionError: boom 3"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sup.health().status is SourceStatus.DOWN
    assert src.closed == src.connections == 4  # every stream generator was closed


async def test_backoff_is_capped_and_jittered() -> None:
    sup = SourceSupervisor(FakeSource([]), queue_sink(asyncio.Queue()), rand=lambda: 1.0)
    assert sup.backoff_delay(1) == 1.0
    assert sup.backoff_delay(30) == 60.0
    sup2 = SourceSupervisor(FakeSource([]), queue_sink(asyncio.Queue()), rand=lambda: 0.0)
    assert sup2.backoff_delay(30) == 30.0


async def test_backoff_resets_after_healthy_period() -> None:
    src = FakeSource([(0, "raise"), (0, "raise"), (1, "raise"), (0, "block")])
    h = Harness()
    q: asyncio.Queue[IngestBatch] = asyncio.Queue()

    async def sink(batch: IngestBatch) -> None:
        h.t += 120  # connection stays up past healthy_after_s before failing
        await q.put(batch)

    sup = SourceSupervisor(
        src, sink, sleep=h.sleep, rand=lambda: 0.5, monotonic=h.monotonic, healthy_after_s=60
    )
    task = asyncio.create_task(sup.run())
    await asyncio.wait_for(q.get(), 1)
    await asyncio.wait_for(src.blocked.wait(), 1)
    assert h.sleeps == [0.75, 1.5, 0.75]  # third failure restarted from base
    assert sup.health().status is SourceStatus.RECONNECTING
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_short_lived_connection_does_not_reset_backoff() -> None:
    src = FakeSource([(0, "raise"), (1, "raise"), (0, "block")])
    h = Harness()
    q: asyncio.Queue[IngestBatch] = asyncio.Queue()
    sup = make(src, h, q)
    task = asyncio.create_task(sup.run())
    await asyncio.wait_for(src.blocked.wait(), 1)
    assert h.sleeps == [0.75, 1.5]
    assert h.statuses == [SourceStatus.CONNECTED, SourceStatus.RECONNECTING]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_parse_and_sink_errors_do_not_kill_source() -> None:
    class Bad(FakeSource):
        async def stream(self) -> AsyncIterator[RawMessage]:
            self.connections += 1
            yield RawMessage("fake", T0, {"bad": True})
            yield RawMessage("fake", T0, {"seq": 1})
            yield RawMessage("fake", T0, {"seq": 2})

    src = Bad([])
    src.parse_errors = 4  # adapter-level skipped rows are included in health
    seen: list[IngestBatch] = []

    async def sink(batch: IngestBatch) -> None:
        seen.append(batch)
        if batch.raw.payload.get("seq") == 1:
            raise RuntimeError("downstream bug")

    sup = SourceSupervisor(src, sink, restart_on_eof=False)
    await asyncio.wait_for(sup.run(), 1)
    assert len(seen) == 3
    assert seen[0].observations == ()
    health = sup.health()
    assert health.parse_errors == 5
    assert health.messages_total == 3
    assert health.status is SourceStatus.DOWN


async def test_eof_triggers_reconnect_by_default() -> None:
    src = FakeSource([(1, "eof"), (0, "block")])
    h = Harness()
    q: asyncio.Queue[IngestBatch] = asyncio.Queue()
    sup = make(src, h, q)
    task = asyncio.create_task(sup.run())
    await asyncio.wait_for(src.blocked.wait(), 1)
    assert sup.health().last_error == "stream ended"
    assert sup.health().reconnects == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_health_to_dict_matches_api_shape() -> None:
    h = SourceHealth(
        name="opensky",
        status=SourceStatus.CONNECTED,
        last_message_at=T0,
        messages_total=1520,
        reconnects=2,
    )
    assert h.to_dict() == {
        "name": "opensky",
        "status": "connected",
        "last_message_at": "2026-12-01T12:00:00Z",
        "messages_total": 1520,
        "parse_errors": 0,
        "reconnects": 2,
        "last_error": None,
    }
    d = SourceHealth.disabled("sbs", "SBS_HOST is not set").to_dict()
    assert d["status"] == "disabled"
    assert d["last_error"] == "SBS_HOST is not set"
