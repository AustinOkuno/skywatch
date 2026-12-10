import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest

from skywatch.models import EntityKind, Observation
from skywatch.store.writer import StoreWriter

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def obs(t: int, entity_id: str = "abc") -> Observation:
    at = T0 + timedelta(seconds=t)
    return Observation(
        source="test",
        kind=EntityKind.AIRCRAFT,
        entity_id=entity_id,
        observed_at=at,
        received_at=at,
        lat=29.0,
        lon=-98.0,
    )


class FakeSink:
    def __init__(self, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.calls = 0
        self.batches: list[tuple[list[Observation], list[Observation]]] = []

    async def write_batch(
        self, history: Sequence[Observation], current: Sequence[Observation]
    ) -> None:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ConnectionError("db down")
        self.batches.append((list(history), list(current)))


async def test_flushes_by_size() -> None:
    sink = FakeSink()
    w = StoreWriter(sink, max_batch=3, flush_interval=5.0)
    for i in range(7):
        assert w.offer(obs(i))
    w.start()
    await w.stop()
    assert [len(h) for h, _ in sink.batches] == [3, 3, 1]
    assert w.stats.written == 7 and w.stats.batches == 3


async def test_flushes_by_time() -> None:
    sink = FakeSink()
    w = StoreWriter(sink, max_batch=100, flush_interval=0.02)
    w.start()
    w.offer(obs(0))
    for _ in range(100):
        if sink.batches:
            break
        await asyncio.sleep(0.01)
    assert len(sink.batches) == 1  # written well before stop()
    await w.stop()


async def test_late_items_are_history_only() -> None:
    sink = FakeSink()
    w = StoreWriter(sink, flush_interval=0.01)
    w.offer(obs(5))
    w.offer(obs(1), update_current=False)
    w.start()
    await w.stop()
    (history, current) = sink.batches[0]
    assert len(history) == 2 and current == [obs(5)]


async def test_retries_after_failure_then_succeeds() -> None:
    sink = FakeSink(fail_times=2)
    w = StoreWriter(sink, flush_interval=0.01, retry_backoff=0.001, max_retries=3)
    w.offer(obs(0))
    w.start()
    await w.stop()
    assert sink.calls == 3
    assert w.stats.errors == 2 and w.stats.retries == 2 and w.stats.written == 1
    assert w.stats.dropped_failed == 0


async def test_gives_up_after_max_retries_without_crashing() -> None:
    sink = FakeSink(fail_times=100)
    w = StoreWriter(sink, max_batch=1, flush_interval=0.01, retry_backoff=0.001, max_retries=1)
    w.offer(obs(0))
    w.offer(obs(1))
    task = w.start()
    await w.stop()
    assert not task.cancelled() and task.exception() is None
    assert w.stats.dropped_failed == 2 and w.stats.errors == 4 and w.stats.written == 0


async def test_offer_drops_when_full() -> None:
    w = StoreWriter(FakeSink(), max_queue=2)
    assert w.offer(obs(0)) and w.offer(obs(1))
    assert not w.offer(obs(2))
    assert w.stats.dropped_queue_full == 1 and w.pending == 2


async def test_put_and_stop_without_start() -> None:
    w = StoreWriter(FakeSink())
    await w.put(obs(0))
    assert w.stats.enqueued == 1
    await w.stop()  # no task: no-op


async def test_stop_cancels_when_drain_times_out() -> None:
    sink = FakeSink(fail_times=100)
    w = StoreWriter(sink, flush_interval=0.01, retry_backoff=10.0, max_retries=5)
    w.offer(obs(0))
    task = w.start()
    await w.stop(drain_timeout=0.05)
    assert task.cancelled()


def test_invalid_config() -> None:
    with pytest.raises(ValueError):
        StoreWriter(FakeSink(), max_batch=0)
