"""Runtime configuration, read from environment variables (or a .env file).

Secrets such as API keys only ever come from the environment so that nothing
sensitive is committed and CI can run entirely on recorded fixtures.
"""

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _bbox(value: str) -> tuple[float, float, float, float]:
    parts = [float(p) for p in value.split(",")]
    if len(parts) != 4:
        raise ValueError("bbox must be min_lat,min_lon,max_lat,max_lon")
    return parts[0], parts[1], parts[2], parts[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://skywatch:skywatch@localhost:5432/skywatch"

    opensky_client_id: str = ""
    opensky_client_secret: str = ""
    opensky_bbox: str = "27.0,-100.5,31.0,-96.0"
    # 30 s fits a registered client's 4,000 credits/day for a <= 25 sq deg bbox;
    # shorter intervals are raised to the quota floor (ingest/opensky.py).
    opensky_poll_seconds: float = Field(default=30.0, gt=0)
    # Daily /states credits; 0 = by tier (4,000 with credentials, 400 anonymous).
    opensky_daily_credits: int = Field(default=0, ge=0)
    # Below this balance (X-Rate-Limit-Remaining), poll every 5 minutes.
    opensky_credit_reserve: int = Field(default=200, ge=0)

    aisstream_api_key: str = ""
    ais_bbox: str = "25.8,-97.6,30.0,-93.5"
    # Open Waters AIS (aiscast): aisstream-compatible /v0/stream, free personal token
    # for non-commercial use (https://openwaters.io/ais/token/). Subscribes to AIS_BBOX.
    openwaters_api_key: str = ""
    openwaters_url: str = "wss://ais.openwaters.io/v0/stream"

    sbs_host: str = ""
    sbs_port: int = Field(default=30003, ge=1, le=65535)

    # dump1090 / readsb Beast binary output (raw Mode S frames, decoded by SkyWatch)
    beast_host: str = ""
    beast_port: int = 30005
    # dump1090 / readsb AVR raw hex output (same frames as Beast, as text lines)
    avr_host: str = ""
    avr_port: int = Field(default=30002, ge=1, le=65535)
    # Receiver antenna location, used for local CPR decoding and range checks.
    # Set only in the environment / .env: never commit home coordinates.
    receiver_lat: float | None = Field(default=None, ge=-90, le=90)
    receiver_lon: float | None = Field(default=None, ge=-180, le=180)

    skywatch_sources: str = Field(default="replay")
    replay_file: str = "tests/fixtures/texas_sample.jsonl"
    replay_speed: float = Field(default=1.0, ge=0)
    record_dir: str = ""

    # Housekeeping
    retention_hours: float = Field(default=24.0, gt=0)
    rules_file: str = ""
    # Created on startup when the database has no geofences yet (demo-friendly).
    seed_geofences_file: str = "examples/geofences_texas.json"
    cors_origins: str = "http://localhost:5173"

    # Abuse bounds for the public API (docs/API.md, docs/SECURITY.md).
    ws_max_clients: int = Field(default=200, ge=1)
    # Clients never need to send anything on /ws/live; a larger frame closes it (1009).
    ws_max_message_bytes: int = Field(default=4096, ge=1)
    max_request_body_bytes: int = Field(default=256 * 1024, ge=1024)
    # Every enabled fence is tested against every observation: cap how many exist.
    max_geofences: int = Field(default=200, ge=1)

    @field_validator("receiver_lat", "receiver_lon", mode="before")
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    @property
    def receiver_location(self) -> tuple[float, float] | None:
        """``(lat, lon)`` of the receiver, ``None`` if unset. Raises if half set."""
        if self.receiver_lat is None and self.receiver_lon is None:
            return None
        if self.receiver_lat is None or self.receiver_lon is None:
            raise ValueError("set both RECEIVER_LAT and RECEIVER_LON (or neither)")
        return self.receiver_lat, self.receiver_lon

    @property
    def sources(self) -> list[str]:
        return [s.strip() for s in self.skywatch_sources.split(",") if s.strip()]

    @property
    def opensky_bbox_tuple(self) -> tuple[float, float, float, float]:
        return _bbox(self.opensky_bbox)

    @property
    def ais_bbox_tuple(self) -> tuple[float, float, float, float]:
        return _bbox(self.ais_bbox)


@lru_cache
def get_settings() -> Settings:
    return Settings()
