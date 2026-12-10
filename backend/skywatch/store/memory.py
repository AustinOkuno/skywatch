"""In-memory stand-in for :class:`skywatch.store.repository.Repository`.

Used by tests and by ``skywatch bench`` to measure the service without a
database. Same async interface as the Postgres repository; same "only move a
track forward" rule for current state. ``keep_history=False`` discards history
rows and alerts (counted only), so long runs measure the service's own memory
rather than ever-growing lists.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from skywatch.models import Observation
from skywatch.schemas import Alert, Geofence, GeofenceCreate, HistoryPoint
from skywatch.store.repository import AlertCreate, PruneResult, WriteResult


class MemoryRepository:
    def __init__(self, *, keep_history: bool = True) -> None:
        self.keep_history = keep_history
        self.history: list[Observation] = []
        self.history_written = 0
        self.current: dict[str, Observation] = {}
        self.fences: dict[int, Geofence] = {}
        self.alerts: list[Alert] = []
        self.alerts_written = 0
        self.fail_alerts = False
        self.pruned: list[datetime] = []
        self.ping_error: Exception | None = None

    async def ping(self, *, within_s: float = 2.0) -> None:
        if self.ping_error is not None:
            raise self.ping_error

    async def write_batch(
        self, history: Sequence[Observation], current: Sequence[Observation]
    ) -> WriteResult:
        self.history_written += len(history)
        if self.keep_history:
            self.history.extend(history)
        for o in current:
            prev = self.current.get(o.track_key)
            if prev is None or prev.observed_at < o.observed_at:
                self.current[o.track_key] = o
        return WriteResult(observations_inserted=len(history), tracks_upserted=len(current))

    async def load_current(self, now: datetime) -> list[Observation]:
        """Non-stale current tracks, oldest first (mirrors ``Repository.load_current``)."""
        windows = {"aircraft": 60, "vessel": 600}
        return sorted(
            (
                o
                for o in self.current.values()
                if (now - o.observed_at).total_seconds() <= windows[o.kind.value]
            ),
            key=lambda o: o.observed_at,
        )

    async def get_history(
        self, track_key: str, since: datetime, until: datetime | None = None
    ) -> list[HistoryPoint]:
        pts = sorted(
            (
                o
                for o in self.history
                if o.track_key == track_key
                and o.observed_at >= since
                and (until is None or o.observed_at <= until)
            ),
            key=lambda o: o.observed_at,
        )
        return [
            HistoryPoint(
                lat=o.lat,
                lon=o.lon,
                altitude_m=o.altitude_m,
                speed_mps=o.speed_mps,
                heading_deg=o.heading_deg,
                observed_at=o.observed_at,
            )
            for o in pts
        ]

    async def create_geofence(self, body: GeofenceCreate) -> Geofence:
        fid = max(self.fences, default=0) + 1
        g = Geofence(id=fid, **body.model_dump())
        self.fences[fid] = g
        return g

    async def list_geofences(self, *, enabled_only: bool = False) -> list[Geofence]:
        return [g for g in self.fences.values() if g.enabled or not enabled_only]

    async def delete_geofence(self, geofence_id: int) -> bool:
        return self.fences.pop(geofence_id, None) is not None

    async def insert_alert(self, alert: AlertCreate) -> Alert:
        if self.fail_alerts:
            raise ConnectionError("db down")
        self.alerts_written += 1
        a = Alert(
            id=self.alerts_written,
            type=alert.type,
            severity=alert.severity,
            track_key=alert.track_key,
            geofence_id=alert.geofence_id,
            rule=alert.rule,
            message=alert.message,
            lat=alert.lat,
            lon=alert.lon,
            created_at=alert.created_at or datetime.now(UTC),
        )
        if self.keep_history:
            self.alerts.append(a)
        return a

    async def list_alerts(self, limit: int = 100) -> list[Alert]:
        return sorted(self.alerts, key=lambda a: a.created_at, reverse=True)[:limit]

    async def prune(self, older_than: datetime) -> PruneResult:
        self.pruned.append(older_than)
        return PruneResult(observations=0, alerts=0, tracks=0)
