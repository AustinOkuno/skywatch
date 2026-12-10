"""Shared fixtures. DB fixtures skip cleanly when TEST_DATABASE_URL is unset."""

import os
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from skywatch.store import init_db, metadata

_schema_reset = False


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    # NullPool: pytest-asyncio gives each test its own event loop, and pooled
    # connections must not outlive the loop that created them.
    eng = create_async_engine(url, poolclass=NullPool)
    global _schema_reset
    if not _schema_reset:
        # create_all never alters existing tables: rebuild once per session so
        # schema changes between runs are picked up.
        async with eng.begin() as conn:
            await conn.run_sync(metadata.drop_all)
        _schema_reset = True
    await init_db(eng)
    names = ", ".join(t.name for t in metadata.sorted_tables)
    async with eng.begin() as conn:
        await conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    try:
        yield eng
    finally:
        await eng.dispose()
