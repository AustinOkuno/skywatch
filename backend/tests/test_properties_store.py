"""Property test: the SQL upsert guard keeps ``tracks.observed_at`` at the max
observed value under any batching / ordering / concurrency of writers."""

from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import select, text
from sqlalchemy.pool import NullPool

from skywatch.models import EntityKind, Observation
from skywatch.store import Repository, init_db, make_engine, observations, tracks
from tests.traffic_helpers import T0

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not set")


def _obs(entity: str, t: int) -> Observation:
    at = T0 + timedelta(seconds=t)
    return Observation(
        source="test",
        kind=EntityKind.AIRCRAFT,
        entity_id=entity,
        observed_at=at,
        received_at=at,
        lat=29.0 + t / 1000.0,
        lon=-98.0,
    )


writes = st.lists(
    st.tuples(st.sampled_from(["a", "b", "c", "d"]), st.integers(0, 50)), min_size=1, max_size=40
)


async def _run(items: list[tuple[str, int]], n_batches: int, concurrent: bool) -> None:
    assert URL
    engine = make_engine(URL, poolclass=NullPool)
    try:
        await init_db(engine)
        async with engine.begin() as conn:
            await conn.execute(text("TRUNCATE tracks, observations"))
        repo = Repository(engine)
        obs = [_obs(e, t) for e, t in items]
        batches = [obs[i::n_batches] for i in range(n_batches)]
        if concurrent:
            # write_batch also inserts history: both statements must be deadlock-free.
            await asyncio.gather(*(repo.write_batch(b, b) for b in batches))
        else:
            for b in batches:
                await repo.upsert_tracks(b)
        async with engine.connect() as conn:
            rows = {
                r.entity_id: (r.observed_at, r.lat) for r in (await conn.execute(select(tracks)))
            }
            n_history = len((await conn.execute(select(observations.c.id))).all())
    finally:
        await engine.dispose()
    if concurrent:
        assert n_history == len(set(items))  # each (track, time, source) stored once
    expected: dict[str, int] = {}
    for e, t in items:
        expected[e] = max(t, expected.get(e, t))
    assert {k: v[0] for k, v in rows.items()} == {
        e: T0 + timedelta(seconds=t) for e, t in expected.items()
    }
    # The row carries the newest observation's payload, not just its time.
    assert {k: v[1] for k, v in rows.items()} == {
        e: pytest.approx(29.0 + t / 1000.0) for e, t in expected.items()
    }


@settings(max_examples=40)
@given(writes, st.integers(1, 5), st.booleans())
def test_upsert_guard_ends_at_max_observed_at(
    items: list[tuple[str, int]], n_batches: int, concurrent: bool
) -> None:
    asyncio.run(_run(items, n_batches, concurrent))
