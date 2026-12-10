"""Append :class:`RawMessage` objects to JSONL files and read them back.

File format: one JSON object per line::

    {"source": "opensky", "received_at": "2026-12-01T12:00:00.123456+00:00", "payload": ...}

Crash safety: each line is encoded fully in memory and handed to the OS in a
single ``write`` followed by ``flush`` (and optionally ``fsync``). A crash can
therefore only ever truncate the *last* line of a file, which
:func:`read_recording` tolerates. The recorder never appends to a file that
already exists (it picks the next free part number instead), so a truncated
tail from a previous crash is never glued onto a fresh line.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Literal

from skywatch.ingest.base import RawMessage

log = logging.getLogger(__name__)

RotateBy = Literal["hour", "none"]


def encode_message(msg: RawMessage) -> bytes:
    """Encode one message as a single newline-terminated JSONL record."""
    if msg.received_at.tzinfo is None:
        raise ValueError("RawMessage.received_at must be timezone-aware")
    record = {
        "source": msg.source,
        "received_at": msg.received_at.astimezone(UTC).isoformat(),
        "payload": msg.payload,
    }
    return (json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def decode_line(line: str | bytes) -> RawMessage:
    """Decode one JSONL record. Raises ``ValueError`` on any malformed input."""
    try:
        record = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc
    if not isinstance(record, dict):
        raise ValueError("record is not an object")
    source = record.get("source")
    received = record.get("received_at")
    if not isinstance(source, str) or not source:
        raise ValueError("missing 'source'")
    if not isinstance(received, str):
        raise ValueError("missing 'received_at'")
    if "payload" not in record:
        raise ValueError("missing 'payload'")
    ts = datetime.fromisoformat(received)
    if ts.tzinfo is None:
        raise ValueError("received_at is not timezone-aware")
    return RawMessage(source=source, received_at=ts.astimezone(UTC), payload=record["payload"])


@dataclass
class ReadStats:
    """Counters filled in by :func:`read_recording`."""

    lines: int = 0
    messages: int = 0
    corrupt: int = 0
    truncated: int = 0
    files: list[Path] = field(default_factory=list)


def _recording_files(path: Path) -> list[Path]:
    if path.is_dir():
        return sorted(p for p in path.iterdir() if p.suffix == ".jsonl" and p.is_file())
    return [path]


def read_recording(path: str | Path, stats: ReadStats | None = None) -> Iterator[RawMessage]:
    """Yield messages from a recording file (or every ``*.jsonl`` in a directory, sorted).

    A final line without a trailing newline that fails to parse is counted as
    ``truncated`` (crash mid-write) and skipped. Any other unparseable line is
    counted as ``corrupt`` and skipped. Blank lines are ignored.
    """
    st = stats if stats is not None else ReadStats()
    for file in _recording_files(Path(path)):
        st.files.append(file)
        with file.open("rb") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                st.lines += 1
                try:
                    msg = decode_line(raw)
                except ValueError as exc:
                    if not raw.endswith(b"\n"):
                        st.truncated += 1
                        log.warning("%s: truncated final line skipped", file)
                    else:
                        st.corrupt += 1
                        log.warning("%s:%d: corrupt line skipped (%s)", file, st.lines, exc)
                    continue
                st.messages += 1
                yield msg


def write_recording(path: str | Path, messages: Iterable[RawMessage]) -> int:
    """Write ``messages`` to a single JSONL file (overwriting). Returns the count."""
    n = 0
    with Path(path).open("wb") as fh:
        for msg in messages:
            fh.write(encode_message(msg))
            n += 1
    return n


class Recorder:
    """Append raw messages to rotating JSONL files under ``out_dir``.

    Files are named ``{prefix}-{YYYYmmddTHH}Z-{part:03d}.jsonl`` (or
    ``{prefix}-{part:03d}.jsonl`` with ``rotate_by="none"``). A new file starts
    when the message's ``received_at`` hour changes or the current file reaches
    ``max_bytes``. Rotation is keyed on ``received_at`` rather than the wall
    clock so it is deterministic and testable.

    Usable directly as an async callback: ``await recorder(msg)``.
    """

    def __init__(
        self,
        out_dir: str | Path,
        *,
        prefix: str = "skywatch",
        rotate_by: RotateBy = "hour",
        max_bytes: int | None = 64 * 1024 * 1024,
        fsync: bool = False,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.prefix = prefix
        self.rotate_by: RotateBy = rotate_by
        self.max_bytes = max_bytes
        self.fsync = fsync
        self.messages_written = 0
        self.files_written: list[Path] = []
        self._fh: IO[bytes] | None = None
        self._bucket: str | None = None
        self._size = 0

    # -- file management -------------------------------------------------
    def _bucket_for(self, msg: RawMessage) -> str:
        if self.rotate_by == "hour":
            return msg.received_at.astimezone(UTC).strftime("%Y%m%dT%HZ-")
        return ""

    def _open_new(self, bucket: str) -> None:
        self._close_file()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        part = 0
        while True:
            candidate = self.out_dir / f"{self.prefix}-{bucket}{part:03d}.jsonl"
            if not candidate.exists():
                break
            part += 1
        # "xb": never append to (or clobber) an existing, possibly truncated file.
        self._fh = candidate.open("xb")
        self._bucket = bucket
        self._size = 0
        self.files_written.append(candidate)

    def _close_file(self) -> None:
        if self._fh is not None:
            self._fh.flush()
            if self.fsync:
                os.fsync(self._fh.fileno())
            self._fh.close()
            self._fh = None

    @property
    def current_path(self) -> Path | None:
        return self.files_written[-1] if self._fh is not None else None

    # -- writing ---------------------------------------------------------
    def write(self, msg: RawMessage) -> None:
        data = encode_message(msg)
        bucket = self._bucket_for(msg)
        if (
            self._fh is None
            or bucket != self._bucket
            or (self.max_bytes is not None and self._size > 0 and self._size >= self.max_bytes)
        ):
            self._open_new(bucket)
        assert self._fh is not None
        self._fh.write(data)
        self._fh.flush()
        if self.fsync:
            os.fsync(self._fh.fileno())
        self._size += len(data)
        self.messages_written += 1

    async def __call__(self, msg: RawMessage) -> None:
        self.write(msg)

    def close(self) -> None:
        self._close_file()
        self._bucket = None

    def __enter__(self) -> Recorder:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
