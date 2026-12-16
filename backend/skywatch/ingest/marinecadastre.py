"""NOAA MarineCadastre / U.S. Coast Guard Nationwide AIS daily CSV (historical).

Data: https://hub.marinecadastre.gov/pages/vesseltraffic (daily files, about two
months behind real time, downsampled to one report per vessel per minute).
NOAA: "All content is licensed under the CC0 1.0 Universal and dedicated to the
public domain." Cite as: NOAA Office for Coastal Management. (2026). Nationwide
Automatic Identification System 2026. Marine Cadastre. https://marinecadastre.gov.

This is not a live feed: :func:`read_csv` turns a CSV (or a clip of one) into a
recording whose ``received_at`` is the report's ``base_date_time``, because the
archive does not say when a report was received. Replays of it therefore show
zero data age by construction; only live feeds measure delay.

CSV header (2025+ files)::

    mmsi,base_date_time,longitude,latitude,sog,cog,heading,vessel_name,imo,call_sign,
    vessel_type,status,length,width,draft,cargo,transceiver

Older files use ``MMSI,BaseDateTime,LAT,LON,SOG,COG,Heading,VesselName,...``; both
are accepted. Missing values are empty fields; ``heading`` 511 and ``sog`` >= 102.2
(raw AIS "not available" codes) are treated as missing too. ``sog`` is knots.
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from skywatch.ingest.base import RawMessage
from skywatch.models import KNOTS_TO_MPS, EntityKind, Observation

SOURCE = "marinecadastre"
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# Old (<= 2024) column names -> current ones.
_ALIASES = {
    "basedatetime": "base_date_time",
    "lat": "latitude",
    "lon": "longitude",
    "vesselname": "vessel_name",
    "callsign": "call_sign",
    "vesseltype": "vessel_type",
    "transceiverclass": "transceiver",
}


def _key(name: str) -> str:
    k = name.strip().lower()
    return _ALIASES.get(k, k)


def parse_time(value: str) -> datetime:
    """``base_date_time`` is UTC without a zone (``2026-09-30 18:00:04``); older
    files used ``2023-01-01T00:00:04``."""
    return datetime.strptime(value.strip().replace("T", " "), TIME_FORMAT).replace(tzinfo=UTC)


def format_time(value: datetime) -> str:
    return value.astimezone(UTC).strftime(TIME_FORMAT)


def _in_box(row: dict[str, str], bbox: tuple[float, float, float, float] | None) -> bool:
    if bbox is None:
        return True
    try:
        lat, lon = float(row["latitude"]), float(row["longitude"])
    except (KeyError, ValueError):
        return False
    return bbox[0] <= lat <= bbox[2] and bbox[1] <= lon <= bbox[3]


def read_csv(
    path: str | Path,
    *,
    bbox: tuple[float, float, float, float] | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Iterator[RawMessage]:
    """Rows of a MarineCadastre CSV as raw messages, in time order (stable).

    Rows outside ``bbox`` or ``[start, end)``, and rows without a parseable time,
    are skipped. The payload is the row itself (normalised column names, values
    verbatim), so the recording stays a faithful copy of the source.
    """
    rows: list[tuple[datetime, dict[str, str]]] = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        try:
            header = [_key(h) for h in next(reader)]
        except StopIteration:
            return
        for values in reader:
            row = dict(zip(header, values, strict=False))
            try:
                at = parse_time(row["base_date_time"])
            except (KeyError, ValueError):
                continue
            if (start is not None and at < start) or (end is not None and at >= end):
                continue
            if _in_box(row, bbox):
                rows.append((at, row))
    rows.sort(key=lambda r: r[0])
    for at, row in rows:
        yield RawMessage(source=SOURCE, received_at=at, payload=row)


def _opt(row: dict[str, Any], key: str) -> float | None:
    raw = row.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    value = float(raw)
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"non-finite {key}")
    return value


class MarineCadastreParser:
    """Turns one CSV row (a :class:`RawMessage` payload) into a vessel observation."""

    name = SOURCE

    def __init__(self) -> None:
        self.parse_errors = 0

    def parse(self, msg: RawMessage) -> Iterable[Observation]:
        try:
            obs = self._parse(msg)
        except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
            self.parse_errors += 1
            return []
        return [obs]

    def _parse(self, msg: RawMessage) -> Observation:
        row = msg.payload
        if not isinstance(row, dict):
            raise TypeError("payload must be a CSV row object")
        mmsi = str(row["mmsi"]).strip()
        if not mmsi:
            raise ValueError("missing mmsi")
        lat, lon = _opt(row, "latitude"), _opt(row, "longitude")
        if lat is None or lon is None:
            raise ValueError("missing position")
        sog = _opt(row, "sog")
        if sog is not None and sog >= 102.2:
            sog = None
        cog = _opt(row, "cog")
        if cog is not None and cog >= 360.0:
            cog = None
        heading = _opt(row, "heading")
        if heading is not None and heading >= 360.0:  # 511 = not available
            heading = None
        name = str(row.get("vessel_name") or "").strip() or None
        return Observation(
            source=SOURCE,
            kind=EntityKind.VESSEL,
            entity_id=mmsi,
            observed_at=parse_time(str(row["base_date_time"])),
            received_at=msg.received_at,
            lat=lat,
            lon=lon,
            speed_mps=None if sog is None else sog * KNOTS_TO_MPS,
            heading_deg=heading if heading is not None else cog,
            callsign=name,
        )
