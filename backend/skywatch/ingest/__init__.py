"""Source adapters, their supervisor, and the settings-driven registry."""

from skywatch.ingest.aisstream import AisStreamSource
from skywatch.ingest.base import RawMessage, Source
from skywatch.ingest.opensky import OpenSkySource
from skywatch.ingest.registry import SourceEntry, build_sources
from skywatch.ingest.sbs import SbsSource
from skywatch.ingest.supervisor import (
    IngestBatch,
    SourceHealth,
    SourceStatus,
    SourceSupervisor,
    queue_sink,
)

__all__ = [
    "AisStreamSource",
    "IngestBatch",
    "OpenSkySource",
    "RawMessage",
    "SbsSource",
    "Source",
    "SourceEntry",
    "SourceHealth",
    "SourceStatus",
    "SourceSupervisor",
    "build_sources",
    "queue_sink",
]
