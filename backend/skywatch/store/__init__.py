"""Persistence: PostgreSQL schema, repository, and the batching writer."""

from skywatch.store.repository import (
    AlertCreate,
    PruneResult,
    Repository,
    WriteResult,
    latest_per_track,
    make_engine,
)
from skywatch.store.tables import alerts, geofences, init_db, metadata, observations, tracks
from skywatch.store.writer import BatchSink, StoreWriter, WriteItem, WriterStats

__all__ = [
    "AlertCreate",
    "BatchSink",
    "PruneResult",
    "Repository",
    "StoreWriter",
    "WriteItem",
    "WriteResult",
    "WriterStats",
    "alerts",
    "geofences",
    "init_db",
    "latest_per_track",
    "make_engine",
    "metadata",
    "observations",
    "tracks",
]
