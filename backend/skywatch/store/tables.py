"""PostgreSQL schema (SQLAlchemy Core).

Known simplification: tables are created with ``metadata.create_all`` at startup
(:func:`init_db`); there are no migrations yet. ``create_all`` never alters an
existing table, so a schema change currently needs a manual ``DROP`` (or Alembic,
once the schema settles). No PostGIS: geofence polygons are JSONB ``[lon, lat]``
lists and point-in-polygon runs in Python.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncEngine

metadata = MetaData()


def _position_columns() -> list[Column[object]]:
    return [
        Column("kind", Text, nullable=False),
        Column("entity_id", Text, nullable=False),
        Column("source", Text, nullable=False),
        Column("callsign", Text),
        Column("lat", Float, nullable=False),
        Column("lon", Float, nullable=False),
        Column("altitude_m", Float),
        Column("speed_mps", Float),
        Column("heading_deg", Float),
        Column("vertical_rate_mps", Float),
        Column("on_ground", Boolean),
        Column("observed_at", DateTime(timezone=True), nullable=False),
        Column("received_at", DateTime(timezone=True), nullable=False),
    ]


# History. The unique constraint backs up the in-memory dedupe (inserts use
# ON CONFLICT DO NOTHING); its index also serves (track_key, observed_at) range
# scans, so no separate index on that prefix is needed.
observations = Table(
    "observations",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("track_key", Text, nullable=False),
    *_position_columns(),
    UniqueConstraint("track_key", "observed_at", "source", name="uq_observations_key_time_src"),
    Index("ix_observations_observed_at", "observed_at"),  # retention prune
)

# Current state: one row per track. Writes go through an upsert whose WHERE clause
# only accepts strictly newer observed_at (see Repository.upsert_tracks).
tracks = Table(
    "tracks",
    metadata,
    Column("track_key", Text, primary_key=True),
    *_position_columns(),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("ix_tracks_kind_observed_at", "kind", "observed_at"),
)

geofences = Table(
    "geofences",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", Text, nullable=False),
    Column("polygon", JSONB, nullable=False),  # [[lon, lat], ...]
    Column("kinds", JSONB, nullable=False),  # ["aircraft", "vessel"]
    Column("enabled", Boolean, nullable=False, server_default="true"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

alerts = Table(
    "alerts",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=True),
    Column("type", Text, nullable=False),
    Column("severity", Text, nullable=False),
    Column("track_key", Text, nullable=False),
    Column("geofence_id", Integer, ForeignKey("geofences.id", ondelete="SET NULL")),
    Column("rule", Text),
    Column("message", Text, nullable=False),
    Column("lat", Float, nullable=False),
    Column("lon", Float, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("details", JSONB),
    Index("ix_alerts_created_at", "created_at"),
)


async def init_db(engine: AsyncEngine) -> None:
    """Create any missing tables (idempotent)."""
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
