"""Runtime configuration, read from environment variables (or a .env file).

Secrets such as API keys only ever come from the environment so that nothing
sensitive is committed and CI can run entirely on recorded fixtures.
"""

from functools import lru_cache

from pydantic import Field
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
    opensky_poll_seconds: float = Field(default=15.0, gt=0)

    aisstream_api_key: str = ""
    ais_bbox: str = "25.8,-97.6,30.0,-93.5"

    sbs_host: str = ""
    sbs_port: int = Field(default=30003, ge=1, le=65535)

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
