"""aisstream.io WebSocket adapter.

Docs: https://aisstream.io/documentation

After connecting, the client must send a subscription message within 3 seconds
or the server closes the socket. Every message received afterwards is yielded as
one :class:`RawMessage` (payload = the decoded JSON object).

Message shape::

    {"MessageType": "PositionReport",
     "MetaData": {"MMSI": 367000001, "ShipName": "EXAMPLE ", "latitude": 27.8,
                  "longitude": -97.3, "time_utc": "2026-12-01 12:00:00.123456789 +0000 UTC"},
     "Message": {"PositionReport": {"Latitude": 27.8, "Longitude": -97.3, "Sog": 12.3,
                                    "Cog": 181.2, "TrueHeading": 180, ...}}}

AIS sentinels handled here: lat 91 / lon 181 = position unavailable, Sog 102.3 =
speed unavailable, Cog 360 = course unavailable, TrueHeading 511 = heading
unavailable (falls back to Cog).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable, Sequence
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Literal

from websockets.asyncio.client import connect

from skywatch.ingest.base import RawMessage
from skywatch.ingest.common import Clock, opt_float, utc_now
from skywatch.models import KNOTS_TO_MPS, EntityKind, Observation

log = logging.getLogger(__name__)

AISSTREAM_URL = "wss://stream.aisstream.io/v0/stream"
# Open Waters AIS serves the same frozen aisstream protocol at /v0/stream
# (https://github.com/openwatersio/aiscast, server/stream.go; host from its openapi.json).
OPENWATERS_URL = "wss://ais.openwaters.io/v0/stream"
# Source names whose raw payloads use the aisstream wire format.
AISSTREAM_FORMAT_SOURCES = frozenset({"aisstream", "openwaters"})
SUBSCRIBE_DEADLINE_S = 3.0
# aisstream messages are ~1-2 kB of JSON. websockets' default cap is 1 MiB;
# anything near that is not AIS, so close the connection (1009) and reconnect.
MAX_FRAME_BYTES = 64 * 1024

POSITION_TYPES = frozenset(
    {"PositionReport", "StandardClassBPositionReport", "ExtendedClassBPositionReport"}
)
STATIC_TYPES = frozenset({"ShipStaticData", "StaticDataReport"})
DEFAULT_MESSAGE_TYPES: tuple[str, ...] = (
    "PositionReport",
    "StandardClassBPositionReport",
    "ExtendedClassBPositionReport",
    "ShipStaticData",
    "StaticDataReport",
)

SOG_UNAVAILABLE = 102.3
COG_UNAVAILABLE = 360.0
HEADING_UNAVAILABLE = 511

_TIME_RE = re.compile(
    r"^\s*(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d+))?\s*(Z|[+-]\d{2}:?\d{2})?"
)


class AisStreamError(RuntimeError):
    """The server reported an error (e.g. bad API key) instead of data."""


def parse_ais_time(value: object) -> datetime | None:
    """Parse aisstream's ``time_utc`` (Go ``time.Time.String()`` format).

    Accepts e.g. ``"2026-12-01 12:00:00.123456789 +0000 UTC"``,
    ``"2026-12-01T12:00:00Z"`` and ``"2026-12-01 12:00:00 +0530"``. Fractional
    seconds beyond microseconds are truncated. A missing offset means UTC.
    Returns ``None`` if the string cannot be parsed.
    """
    if not isinstance(value, str):
        return None
    m = _TIME_RE.match(value)
    if m is None:
        return None
    year, month, day, hour, minute, second, frac, tz = m.groups()
    micros = int((frac or "0")[:6].ljust(6, "0"))
    tzinfo: timezone = UTC
    if tz and tz != "Z":
        digits = tz[1:].replace(":", "")
        offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
        tzinfo = timezone(-offset if tz[0] == "-" else offset)
    try:
        dt = datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second), micros, tzinfo
        )
    except ValueError:
        return None
    return dt.astimezone(UTC)


def _clean_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    # AIS 6-bit text pads with '@' and spaces.
    name = value.replace("@", " ").strip()
    return name or None


class AisStreamSource:
    """Streams AIS messages from aisstream.io for one bounding box.

    ``bbox`` is ``(min_lat, min_lon, max_lat, max_lon)`` as produced by
    :attr:`skywatch.config.Settings.ais_bbox_tuple`.
    """

    def __init__(
        self,
        api_key: str,
        bbox: tuple[float, float, float, float],
        *,
        url: str = AISSTREAM_URL,
        message_types: Sequence[str] = DEFAULT_MESSAGE_TYPES,
        max_names: int = 50_000,
        open_timeout_s: float = 10.0,
        proxy: str | Literal[True] | None = True,
        clock: Clock = utc_now,
        name: str = "aisstream",
    ) -> None:
        self.name = name
        self.bbox = bbox
        self._api_key = api_key
        self._url = url
        self._message_types = list(message_types)
        self._max_names = max_names
        self._open_timeout = open_timeout_s
        self._proxy = proxy
        self._clock = clock
        self._names: OrderedDict[str, str] = OrderedDict()
        self.parse_errors = 0

    def subscription(self) -> dict[str, Any]:
        min_lat, min_lon, max_lat, max_lon = self.bbox
        return {
            "APIKey": self._api_key,
            "BoundingBoxes": [[[min_lat, min_lon], [max_lat, max_lon]]],
            "FilterMessageTypes": self._message_types,
        }

    # ------------------------------------------------------------------ stream

    async def stream(self) -> AsyncIterator[RawMessage]:
        async with connect(
            self._url,
            open_timeout=self._open_timeout,
            proxy=self._proxy,
            max_size=MAX_FRAME_BYTES,
        ) as ws:
            await asyncio.wait_for(
                ws.send(json.dumps(self.subscription())), timeout=SUBSCRIBE_DEADLINE_S
            )
            async for frame in ws:
                text = frame.decode("utf-8", "replace") if isinstance(frame, bytes) else frame
                payload: Any
                try:
                    payload = json.loads(text)
                except ValueError:
                    payload = text  # recorded as-is; parse() counts it as an error
                if (
                    isinstance(payload, dict)
                    and "error" in payload
                    and "MessageType" not in payload
                ):
                    raise AisStreamError(str(payload["error"])[:200])
                yield RawMessage(source=self.name, received_at=self._clock(), payload=payload)

    # ------------------------------------------------------------------- parse

    def known_name(self, mmsi: str) -> str | None:
        return self._names.get(mmsi)

    def _remember(self, mmsi: str, name: str) -> None:
        self._names[mmsi] = name
        self._names.move_to_end(mmsi)
        while len(self._names) > self._max_names:
            self._names.popitem(last=False)

    def parse(self, msg: RawMessage) -> Iterable[Observation]:
        try:
            obs = self._parse(msg)
        except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
            self.parse_errors += 1
            return []
        return [] if obs is None else [obs]

    def _parse(self, msg: RawMessage) -> Observation | None:
        payload = msg.payload
        if not isinstance(payload, dict):
            raise TypeError("payload must be an object")
        mtype = payload.get("MessageType")
        meta = payload.get("MetaData") or {}
        body_wrapper = payload.get("Message") or {}
        if not isinstance(mtype, str) or not isinstance(meta, dict):
            raise TypeError("missing MessageType/MetaData")
        if mtype not in POSITION_TYPES and mtype not in STATIC_TYPES:
            # Control frames (Open Waters sends {"MessageType": "SubscriptionConfirmation"}
            # with no MetaData) and subscribed-but-unused types are not errors.
            return None
        body = body_wrapper.get(mtype) if isinstance(body_wrapper, dict) else None
        if not isinstance(body, dict):
            body = {}

        mmsi_raw = meta.get("MMSI", body.get("UserID"))
        if isinstance(mmsi_raw, bool) or not isinstance(mmsi_raw, int | str):
            raise TypeError("missing MMSI")
        mmsi = str(mmsi_raw).strip()
        if not mmsi:
            raise ValueError("missing MMSI")

        if mtype in STATIC_TYPES:
            name = _clean_name(body.get("Name"))
            if name is None and isinstance(body.get("ReportA"), dict):
                report_a = body["ReportA"]
                if report_a.get("Valid", True):
                    name = _clean_name(report_a.get("Name"))
            if name is not None:
                self._remember(mmsi, name)
            return None
        if body.get("Valid") is False:
            return None

        lat = opt_float(body.get("Latitude", meta.get("latitude")))
        lon = opt_float(body.get("Longitude", meta.get("longitude")))
        if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
            return None  # 91 / 181 = position not available

        sog = opt_float(body.get("Sog"))
        speed = None if sog is None or sog >= SOG_UNAVAILABLE else sog * KNOTS_TO_MPS
        cog = opt_float(body.get("Cog"))
        if cog is not None and (cog >= COG_UNAVAILABLE or cog < 0):
            cog = None
        heading = opt_float(body.get("TrueHeading"))
        if heading is None or heading == HEADING_UNAVAILABLE or not 0 <= heading < 360:
            heading = cog

        if mtype == "ExtendedClassBPositionReport":
            name = _clean_name(body.get("Name"))
            if name is not None:
                self._remember(mmsi, name)
        callsign = self._names.get(mmsi) or _clean_name(meta.get("ShipName"))

        observed_at = parse_ais_time(meta.get("time_utc")) or msg.received_at
        return Observation(
            source=self.name,
            kind=EntityKind.VESSEL,
            entity_id=mmsi,
            observed_at=observed_at,
            received_at=msg.received_at,
            lat=lat,
            lon=lon,
            speed_mps=speed,
            heading_deg=heading,
            callsign=callsign,
        )
