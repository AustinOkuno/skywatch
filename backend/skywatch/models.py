"""Normalized domain model shared by every source, the store, and the API.

Each upstream feed (OpenSky REST, aisstream.io WebSocket, dump1090 SBS-1, replay
files) is converted at the adapter boundary into :class:`Observation`. Downstream
code (dedupe, storage, geofencing, integrity checks) only ever sees this type.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

KNOTS_TO_MPS = 0.514444
FEET_TO_M = 0.3048
FPM_TO_MPS = FEET_TO_M / 60.0
MAX_ID_LEN = 64
MAX_CALLSIGN_LEN = 64


class EntityKind(StrEnum):
    AIRCRAFT = "aircraft"
    VESSEL = "vessel"


class Observation(BaseModel):
    """One position report about one entity from one source."""

    # NaN/inf (e.g. an SBS "nan" field) would serialise as bare ``NaN`` in the
    # WebSocket JSON, which browsers' JSON.parse rejects: refuse them here.
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    source: str = Field(description="Adapter that produced it, e.g. 'opensky', 'aisstream', 'sbs'")
    kind: EntityKind
    # Length caps keep hostile feed strings out of state, the DB and the map
    # (an ICAO24 is 6 hex digits, an MMSI 9 digits, a callsign 8, a ship name 20).
    entity_id: str = Field(
        max_length=MAX_ID_LEN, description="ICAO24 hex for aircraft, MMSI for vessels"
    )
    observed_at: datetime = Field(description="When the position was measured (UTC)")
    received_at: datetime = Field(description="When SkyWatch received the message (UTC)")
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    altitude_m: float | None = None
    speed_mps: float | None = Field(default=None, ge=0)
    heading_deg: float | None = None
    vertical_rate_mps: float | None = None
    callsign: str | None = Field(
        default=None, max_length=MAX_CALLSIGN_LEN, description="Flight callsign or ship name"
    )
    on_ground: bool | None = None

    @field_validator("observed_at", "received_at")
    @classmethod
    def _require_utc(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        return v.astimezone(UTC)

    @field_validator("entity_id")
    @classmethod
    def _normalize_id(cls, v: str) -> str:
        v = v.strip().lower()
        if not v:
            raise ValueError("entity_id must be non-empty")
        return v

    @field_validator("callsign")
    @classmethod
    def _strip_callsign(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("heading_deg")
    @classmethod
    def _wrap_heading(cls, v: float | None) -> float | None:
        return None if v is None else v % 360.0

    @property
    def track_key(self) -> str:
        """Globally unique track identifier, e.g. ``aircraft:a1b2c3``."""
        return f"{self.kind.value}:{self.entity_id}"

    @property
    def latency_s(self) -> float:
        return (self.received_at - self.observed_at).total_seconds()
