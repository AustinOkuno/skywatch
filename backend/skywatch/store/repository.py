"""Async data access for observations, tracks, geofences and alerts."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Row,
    Select,
    Table,
    and_,
    bindparam,
    case,
    cast,
    delete,
    false,
    func,
    literal_column,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from skywatch.models import EntityKind, Observation
from skywatch.pipeline import DEFAULT_SOURCE_DELAYS, DEFAULT_STALE_WINDOWS
from skywatch.schemas import (
    Alert,
    AlertType,
    Geofence,
    GeofenceCreate,
    HistoryPoint,
    Severity,
    Track,
)
from skywatch.store.tables import alerts, geofences, observations, tracks

# Mutable state columns written on track upsert (everything except the key).
_TRACK_STATE_COLS = (
    "kind",
    "entity_id",
    "source",
    "lat",
    "lon",
    "altitude_m",
    "speed_mps",
    "heading_deg",
    "vertical_rate_mps",
    "on_ground",
    "observed_at",
    "received_at",
)


def make_engine(url: str, **kwargs: Any) -> AsyncEngine:
    """Create an async engine (``postgresql+psycopg://...``)."""
    kwargs.setdefault("pool_pre_ping", True)
    return create_async_engine(url, **kwargs)


def observation_row(obs: Observation) -> dict[str, Any]:
    return {
        "track_key": obs.track_key,
        "kind": obs.kind.value,
        "entity_id": obs.entity_id,
        "source": obs.source,
        "callsign": obs.callsign,
        "lat": obs.lat,
        "lon": obs.lon,
        "altitude_m": obs.altitude_m,
        "speed_mps": obs.speed_mps,
        "heading_deg": obs.heading_deg,
        "vertical_rate_mps": obs.vertical_rate_mps,
        "on_ground": obs.on_ground,
        "observed_at": obs.observed_at,
        "received_at": obs.received_at,
    }


def latest_per_track(items: Iterable[Observation]) -> list[Observation]:
    """Keep only the newest observation per track_key (ties: last one wins).

    A single ``INSERT .. ON CONFLICT DO UPDATE`` may not touch the same row twice,
    so a batch must contain each track_key at most once.
    """
    best: dict[str, Observation] = {}
    for o in items:
        cur = best.get(o.track_key)
        if cur is None or o.observed_at >= cur.observed_at:
            best[o.track_key] = o
    return list(best.values())


# Batched writes send one array per column and unnest them server-side
# (``INSERT .. SELECT * FROM unnest(...)``). Compared with a multi-row VALUES list
# this keeps the SQL text constant, so it is compiled once by SQLAlchemy and
# prepared/cached by psycopg instead of being rebuilt for every batch size.
_UNNEST_COLS = (
    "track_key",
    "kind",
    "entity_id",
    "source",
    "callsign",
    "lat",
    "lon",
    "altitude_m",
    "speed_mps",
    "heading_deg",
    "vertical_rate_mps",
    "on_ground",
    "observed_at",
    "received_at",
)


def observation_columns(items: Sequence[Observation]) -> dict[str, list[Any]]:
    """Column-oriented parameters for the unnest statements (same values as
    :func:`observation_row`)."""
    cols: dict[str, list[Any]] = {c: [] for c in _UNNEST_COLS}
    for o in items:
        for c, v in observation_row(o).items():
            cols[c].append(v)
    return cols


def _unnest_select(table: Table) -> Select[Any]:
    arrays = [cast(bindparam(c), ARRAY(table.c[c].type)) for c in _UNNEST_COLS]
    return select(literal_column("*")).select_from(func.unnest(*arrays).alias("u"))


_INSERT_OBSERVATIONS = (
    pg_insert(observations)
    .from_select(list(_UNNEST_COLS), _unnest_select(observations))
    .on_conflict_do_nothing(constraint="uq_observations_key_time_src")
    .returning(observations.c.id)
)


def _build_upsert_tracks() -> Any:
    ins = pg_insert(tracks).from_select(list(_UNNEST_COLS), _unnest_select(tracks))
    set_: dict[str, Any] = {c: ins.excluded[c] for c in _TRACK_STATE_COLS}
    # Position-only AIS reports carry no name: keep the last known callsign.
    set_["callsign"] = func.coalesce(ins.excluded.callsign, tracks.c.callsign)
    set_["updated_at"] = func.now()
    return ins.on_conflict_do_update(
        index_elements=[tracks.c.track_key],
        set_=set_,
        # The guard lives in SQL so concurrent/late writers can never regress a track.
        where=tracks.c.observed_at < ins.excluded.observed_at,
    ).returning(tracks.c.track_key)


_UPSERT_TRACKS = _build_upsert_tracks()


@dataclass(frozen=True, slots=True)
class AlertCreate:
    type: AlertType
    severity: Severity
    track_key: str
    message: str
    lat: float
    lon: float
    geofence_id: int | None = None
    rule: str | None = None
    details: Mapping[str, Any] | None = None
    created_at: datetime | None = None  # None → database now()


@dataclass(frozen=True, slots=True)
class PruneResult:
    observations: int
    alerts: int
    tracks: int


@dataclass(frozen=True, slots=True)
class WriteResult:
    observations_inserted: int
    tracks_upserted: int


def _track_from_row(row: Row[Any], stale: bool = False) -> Track:
    return Track(
        track_key=row.track_key,
        kind=EntityKind(row.kind),
        entity_id=row.entity_id,
        callsign=row.callsign,
        source=row.source,
        lat=row.lat,
        lon=row.lon,
        altitude_m=row.altitude_m,
        speed_mps=row.speed_mps,
        heading_deg=row.heading_deg,
        observed_at=row.observed_at,
        stale=stale,
    )


def _geofence_from_row(row: Row[Any]) -> Geofence:
    return Geofence(
        id=row.id,
        name=row.name,
        kinds=[EntityKind(k) for k in row.kinds],
        enabled=row.enabled,
        polygon=[(p[0], p[1]) for p in row.polygon],
    )


def _alert_from_row(row: Row[Any]) -> Alert:
    return Alert(
        id=row.id,
        type=row.type,
        severity=row.severity,
        track_key=row.track_key,
        geofence_id=row.geofence_id,
        rule=row.rule,
        message=row.message,
        lat=row.lat,
        lon=row.lon,
        created_at=row.created_at,
    )


@dataclass(slots=True)
class Repository:
    engine: AsyncEngine
    stale_windows: Mapping[EntityKind, timedelta] = field(
        default_factory=lambda: dict(DEFAULT_STALE_WINDOWS)
    )
    source_delays: Mapping[str, timedelta] = field(
        default_factory=lambda: dict(DEFAULT_SOURCE_DELAYS)
    )

    def _fresh(self, now: datetime, kinds: Sequence[EntityKind]) -> ColumnElement[bool]:
        """SQL twin of :func:`skywatch.pipeline.stale_window` (kind window + source delay)."""
        delay: ColumnElement[timedelta] | timedelta = (
            case(
                *((tracks.c.source == s, d) for s, d in self.source_delays.items()),
                else_=timedelta(0),
            )
            if self.source_delays
            else timedelta(0)
        )
        return or_(
            false(),
            *(
                and_(
                    tracks.c.kind == k.value,
                    tracks.c.observed_at + delay >= now - self.stale_windows[k],
                )
                for k in kinds
            ),
        )

    async def ping(self, *, within_s: float = 2.0) -> None:
        """``SELECT 1`` within ``within_s`` seconds; raises if the DB is unreachable."""
        async with asyncio.timeout(within_s), self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    # -- observations / tracks ----------------------------------------------
    @staticmethod
    async def _insert_observations(conn: AsyncConnection, items: Sequence[Observation]) -> int:
        if not items:
            return 0
        # Sorted so concurrent writers take unique-index locks in one global order
        # and cannot deadlock each other (found by tests/test_properties_store.py).
        items = sorted(items, key=lambda o: (o.track_key, o.observed_at, o.source))
        # One statement, one array per column (see _UNNEST_COLS): constant SQL text,
        # so neither SQLAlchemy nor psycopg re-compiles it per batch size.
        # RETURNING yields only actually-inserted rows (duplicates are skipped).
        result = await conn.execute(_INSERT_OBSERVATIONS, observation_columns(items))
        return len(result.all())

    @staticmethod
    async def _upsert_tracks(conn: AsyncConnection, items: Sequence[Observation]) -> int:
        # Sorted by key: two concurrent multi-row upserts that lock the same rows
        # in different orders deadlock (found by tests/test_properties_store.py).
        latest = sorted(latest_per_track(items), key=lambda o: o.track_key)
        if not latest:
            return 0
        # rowcount is unreliable (-1) for multi-row INSERT .. ON CONFLICT under
        # psycopg; RETURNING yields exactly the rows inserted or updated.
        result = await conn.execute(_UPSERT_TRACKS, observation_columns(latest))
        return len(result.all())

    async def insert_observations(self, items: Sequence[Observation]) -> int:
        """Insert history rows; duplicates are ignored. Returns rows inserted."""
        async with self.engine.begin() as conn:
            return await self._insert_observations(conn, items)

    async def upsert_tracks(self, items: Sequence[Observation]) -> int:
        """Upsert current state; a row only changes if the incoming observed_at is
        strictly newer than the stored one. Returns rows inserted or updated."""
        async with self.engine.begin() as conn:
            return await self._upsert_tracks(conn, items)

    async def write_batch(
        self, history: Sequence[Observation], current: Sequence[Observation]
    ) -> WriteResult:
        """Insert history and upsert current state in one transaction (idempotent,
        so a failed batch can simply be retried)."""
        async with self.engine.begin() as conn:
            n_obs = await self._insert_observations(conn, history)
            n_trk = await self._upsert_tracks(conn, current)
        return WriteResult(n_obs, n_trk)

    async def get_tracks(
        self, now: datetime, kind: EntityKind | None = None, *, include_stale: bool = False
    ) -> list[Track]:
        """Current tracks. Stale ones (older than their kind's window) are excluded
        unless ``include_stale``, in which case they are flagged ``stale=True``."""
        kinds = [kind] if kind is not None else list(EntityKind)
        fresh = self._fresh(now, kinds)
        stmt = select(tracks, fresh.label("fresh")).where(
            tracks.c.kind.in_([k.value for k in kinds])
        )
        if not include_stale:
            stmt = stmt.where(fresh)
        stmt = stmt.order_by(tracks.c.track_key)
        async with self.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [_track_from_row(r, stale=not r.fresh) for r in rows]

    async def load_current(self, now: datetime) -> list[Observation]:
        """Non-stale current-state rows as observations, for warming the live
        pipeline after a restart."""
        stmt = (
            select(tracks).where(self._fresh(now, list(EntityKind))).order_by(tracks.c.observed_at)
        )
        async with self.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [
            Observation(
                source=r.source,
                kind=EntityKind(r.kind),
                entity_id=r.entity_id,
                observed_at=r.observed_at,
                received_at=r.received_at,
                lat=r.lat,
                lon=r.lon,
                altitude_m=r.altitude_m,
                speed_mps=r.speed_mps,
                heading_deg=r.heading_deg,
                vertical_rate_mps=r.vertical_rate_mps,
                callsign=r.callsign,
                on_ground=r.on_ground,
            )
            for r in rows
        ]

    async def get_history(
        self, track_key: str, since: datetime, until: datetime | None = None
    ) -> list[HistoryPoint]:
        """Points for one track, oldest first; one point per observed_at even if
        several sources reported it."""
        stmt = (
            select(observations)
            .ext(distinct_on(observations.c.observed_at))
            .where(observations.c.track_key == track_key, observations.c.observed_at >= since)
            .order_by(observations.c.observed_at, observations.c.received_at)
        )
        if until is not None:
            stmt = stmt.where(observations.c.observed_at <= until)
        async with self.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [
            HistoryPoint(
                lat=r.lat,
                lon=r.lon,
                altitude_m=r.altitude_m,
                speed_mps=r.speed_mps,
                heading_deg=r.heading_deg,
                observed_at=r.observed_at,
            )
            for r in rows
        ]

    # -- geofences -----------------------------------------------------------
    async def create_geofence(self, body: GeofenceCreate) -> Geofence:
        stmt = (
            geofences.insert()
            .values(
                name=body.name,
                polygon=[list(p) for p in body.polygon],
                kinds=[k.value for k in body.kinds],
                enabled=body.enabled,
            )
            .returning(geofences)
        )
        async with self.engine.begin() as conn:
            row = (await conn.execute(stmt)).one()
        return _geofence_from_row(row)

    async def list_geofences(self, *, enabled_only: bool = False) -> list[Geofence]:
        stmt = select(geofences).order_by(geofences.c.id)
        if enabled_only:
            stmt = stmt.where(geofences.c.enabled.is_(True))
        async with self.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [_geofence_from_row(r) for r in rows]

    async def get_geofence(self, geofence_id: int) -> Geofence | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(select(geofences).where(geofences.c.id == geofence_id))
            ).one_or_none()
        return None if row is None else _geofence_from_row(row)

    async def set_geofence_enabled(self, geofence_id: int, enabled: bool) -> Geofence | None:
        stmt = (
            update(geofences)
            .where(geofences.c.id == geofence_id)
            .values(enabled=enabled)
            .returning(geofences)
        )
        async with self.engine.begin() as conn:
            row = (await conn.execute(stmt)).one_or_none()
        return None if row is None else _geofence_from_row(row)

    async def delete_geofence(self, geofence_id: int) -> bool:
        async with self.engine.begin() as conn:
            result = await conn.execute(delete(geofences).where(geofences.c.id == geofence_id))
        return bool(result.rowcount)

    # -- alerts --------------------------------------------------------------
    async def insert_alert(self, alert: AlertCreate) -> Alert:
        values: dict[str, Any] = {
            "type": alert.type,
            "severity": alert.severity,
            "track_key": alert.track_key,
            "geofence_id": alert.geofence_id,
            "rule": alert.rule,
            "message": alert.message,
            "lat": alert.lat,
            "lon": alert.lon,
            "details": dict(alert.details) if alert.details is not None else None,
        }
        if alert.created_at is not None:
            values["created_at"] = alert.created_at
        async with self.engine.begin() as conn:
            row = (await conn.execute(alerts.insert().values(values).returning(alerts))).one()
        return _alert_from_row(row)

    async def list_alerts(self, limit: int = 100) -> list[Alert]:
        """Newest first."""
        stmt = select(alerts).order_by(alerts.c.created_at.desc(), alerts.c.id.desc()).limit(limit)
        async with self.engine.connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [_alert_from_row(r) for r in rows]

    # -- retention -----------------------------------------------------------
    async def prune(self, older_than: datetime) -> PruneResult:
        """Delete history, alerts and current-state rows older than ``older_than``."""
        async with self.engine.begin() as conn:
            n_obs = await conn.execute(
                delete(observations).where(observations.c.observed_at < older_than)
            )
            n_alr = await conn.execute(delete(alerts).where(alerts.c.created_at < older_than))
            n_trk = await conn.execute(delete(tracks).where(tracks.c.observed_at < older_than))
        return PruneResult(int(n_obs.rowcount), int(n_alr.rowcount), int(n_trk.rowcount))
