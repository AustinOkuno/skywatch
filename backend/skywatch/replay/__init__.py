"""Record raw upstream messages to JSONL and replay them as a live source."""

from pathlib import Path

from skywatch.config import Settings
from skywatch.replay.rebase import rebase_message
from skywatch.replay.recorder import (
    ReadStats,
    Recorder,
    decode_line,
    encode_message,
    read_recording,
    write_recording,
)
from skywatch.replay.source import Parser, ReplaySource

__all__ = [
    "Parser",
    "ReadStats",
    "Recorder",
    "ReplaySource",
    "decode_line",
    "encode_message",
    "read_recording",
    "rebase_message",
    "build_replay_source",
    "write_recording",
]


def build_replay_source(settings: Settings) -> ReplaySource:
    """Replay ``REPLAY_FILE`` as a live feed: looped and rebased to wall-clock time.

    Called lazily by :mod:`skywatch.ingest.registry`; imports the adapters here
    (not at module import) to avoid an import cycle.
    """
    from skywatch.ingest.registry import SourceDisabled, default_parsers

    path = Path(settings.replay_file)
    if not path.exists():
        raise SourceDisabled(f"REPLAY_FILE {path} does not exist")
    return ReplaySource(
        path, default_parsers(), speed=settings.replay_speed, loop=True, rebase=True
    )
