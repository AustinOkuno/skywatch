"""API response/request models. Field names and shapes mirror ``docs/API.md``."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from skywatch.models import EntityKind

AlertType = Literal["geofence_enter", "geofence_exit", "integrity"]
Severity = Literal["info", "warning", "critical"]
SourceStatus = Literal["connected", "reconnecting", "down", "disabled"]
MAX_FENCE_VERTICES = 1000


def _utc(v: datetime) -> datetime:
    if v.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return v.astimezone(UTC)


class Track(BaseModel):
    track_key: str
    kind: EntityKind
    entity_id: str
    callsign: str | None = None
    source: str
    lat: float
    lon: float
    altitude_m: float | None = None
    speed_mps: float | None = None
    heading_deg: float | None = None
    observed_at: datetime
    stale: bool = False

    _v_observed = field_validator("observed_at")(_utc)


class HistoryPoint(BaseModel):
    lat: float
    lon: float
    altitude_m: float | None = None
    speed_mps: float | None = None
    heading_deg: float | None = None
    observed_at: datetime

    _v_observed = field_validator("observed_at")(_utc)


class GeofenceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    kinds: list[EntityKind] = Field(default_factory=lambda: list(EntityKind), min_length=1)
    enabled: bool = True
    polygon: list[tuple[float, float]] = Field(
        min_length=3,
        # Every enabled fence is tested against every current observation in
        # Python: cap the cost one API call can add to the ingest path.
        max_length=MAX_FENCE_VERTICES,
        description="Ring of [lon, lat] points (GeoJSON order)",
    )

    @field_validator("polygon")
    @classmethod
    def _check_polygon(cls, v: list[tuple[float, float]]) -> list[tuple[float, float]]:
        for lon, lat in v:
            if not (-180 <= lon <= 180 and -90 <= lat <= 90):
                raise ValueError(f"point out of range: [{lon}, {lat}] (expected [lon, lat])")
        if len(v) > 3 and v[0] == v[-1]:
            v = v[:-1]  # accept explicitly closed rings; store them open
        if len(set(v)) < 3:
            raise ValueError("polygon needs at least 3 distinct points")
        return v

    @field_validator("kinds")
    @classmethod
    def _dedupe_kinds(cls, v: list[EntityKind]) -> list[EntityKind]:
        return list(dict.fromkeys(v))


class Geofence(GeofenceCreate):
    id: int


class Alert(BaseModel):
    id: int
    type: AlertType
    severity: Severity
    track_key: str
    geofence_id: int | None = None
    rule: str | None = None
    message: str
    lat: float
    lon: float
    created_at: datetime

    _v_created = field_validator("created_at")(_utc)


class SourceHealth(BaseModel):
    name: str
    status: SourceStatus
    last_message_at: datetime | None = None
    messages_total: int = 0
    parse_errors: int = 0
    reconnects: int = 0
    last_error: str | None = None
