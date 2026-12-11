"""SBS-1 / BaseStation adapter (dump1090 / readsb TCP port 30003).

Each line is one CSV message. Only ``MSG`` lines are used::

    0 MSG  1 type  2 session  3 aircraft  4 hexident  5 flight  6 date_gen
    7 time_gen  8 date_log  9 time_log  10 callsign  11 altitude(ft)
    12 groundspeed(kt)  13 track  14 lat  15 lon  16 vertical_rate(ft/min)
    17 squawk  18 alert  19 emergency  20 spi  21 is_on_ground

A message carries only some fields (MSG,1 = callsign, MSG,3 = position +
altitude, MSG,4 = velocity, ...), so :class:`SbsSource` keeps bounded,
expiring per-aircraft state and emits an :class:`Observation` whenever a
position arrives, merged with the latest known callsign/altitude/velocity.

Timestamps: the ``date_gen``/``time_gen`` fields are written in the *receiver's
local time zone* with no offset, so they cannot be trusted as UTC. The line's
receive time (``RawMessage.received_at``) is used as ``observed_at`` instead;
on a local feed the difference is milliseconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from skywatch.ingest.base import RawMessage
from skywatch.ingest.common import Clock, utc_now
from skywatch.models import FEET_TO_M, FPM_TO_MPS, KNOTS_TO_MPS, EntityKind, Observation

log = logging.getLogger(__name__)

_MIN_FIELDS = 22
# A real SBS line is ~150 bytes. Longer lines are dropped (and counted) without
# buffering them: StreamReader discards up to the limit and raises ValueError.
MAX_LINE_BYTES = 1024


@dataclass(slots=True)
class _AircraftState:
    updated_at: datetime
    callsign: str | None = None
    altitude_m: float | None = None
    speed_mps: float | None = None
    heading_deg: float | None = None
    vertical_rate_mps: float | None = None
    on_ground: bool | None = None


def _num(value: str) -> float | None:
    value = value.strip()
    if not value:
        return None
    f = float(value)
    if not math.isfinite(f):  # float() accepts "nan"/"inf"; keep them out of merged state
        raise ValueError(f"non-finite number: {value!r}")
    return f


def _flag(value: str) -> bool | None:
    value = value.strip()
    if not value:
        return None
    return value != "0"  # dump1090 writes -1 for true


class SbsSource:
    """Reads SBS-1 lines from a TCP port and merges partial messages."""

    def __init__(
        self,
        host: str,
        port: int = 30003,
        *,
        state_ttl_s: float = 300.0,
        max_aircraft: int = 10_000,
        idle_timeout_s: float = 120.0,
        connect_timeout_s: float = 10.0,
        clock: Clock = utc_now,
        name: str = "sbs",
    ) -> None:
        self.name = name
        self.host = host
        self.port = port
        self._ttl = timedelta(seconds=state_ttl_s)
        self._max = max_aircraft
        self._idle_timeout = idle_timeout_s
        self._connect_timeout = connect_timeout_s
        self._clock = clock
        self._state: OrderedDict[str, _AircraftState] = OrderedDict()
        self.parse_errors = 0
        self.oversized_lines = 0

    @property
    def tracked(self) -> int:
        return len(self._state)

    # ------------------------------------------------------------------ stream

    async def stream(self) -> AsyncIterator[RawMessage]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, limit=MAX_LINE_BYTES),
            timeout=self._connect_timeout,
        )
        try:
            while True:
                # A silent socket is treated as dead so the supervisor reconnects.
                try:
                    line = await asyncio.wait_for(reader.readline(), timeout=self._idle_timeout)
                except ValueError:  # line over MAX_LINE_BYTES: already discarded
                    self.oversized_lines += 1
                    self.parse_errors += 1
                    continue
                if not line:
                    return  # EOF
                text = line.decode("ascii", "replace").strip()
                if text:
                    yield RawMessage(source=self.name, received_at=self._clock(), payload=text)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    # ------------------------------------------------------------------- parse

    def _expire(self, now: datetime) -> None:
        cutoff = now - self._ttl
        while self._state:
            hexid, st = next(iter(self._state.items()))
            if st.updated_at >= cutoff and len(self._state) <= self._max:
                break
            del self._state[hexid]

    def parse(self, msg: RawMessage) -> Iterable[Observation]:
        try:
            obs = self._parse(msg)
        except (TypeError, ValueError, IndexError):
            self.parse_errors += 1
            return []
        return [] if obs is None else [obs]

    def _parse(self, msg: RawMessage) -> Observation | None:
        line = msg.payload
        if not isinstance(line, str):
            raise TypeError("SBS payload must be a string")
        if len(line) > MAX_LINE_BYTES:  # e.g. from a recording made by another tool
            raise ValueError("line too long")
        parts = line.strip().split(",")
        if parts[0] != "MSG":
            return None  # SEL/ID/AIR/STA/CLK carry nothing we use
        if len(parts) < _MIN_FIELDS:
            raise ValueError("short MSG line")
        hexid = parts[4].strip().lower()
        if not hexid:
            raise ValueError("missing hexident")

        # Parse every field before touching state so a bad line changes nothing.
        callsign = parts[10].strip() or None
        alt_ft = _num(parts[11])
        gs_kt = _num(parts[12])
        track = _num(parts[13])
        lat = _num(parts[14])
        lon = _num(parts[15])
        vr_fpm = _num(parts[16])
        on_ground = _flag(parts[21])
        if (lat is None) != (lon is None):
            raise ValueError("half a position")

        now = msg.received_at
        self._expire(now)
        st = self._state.pop(hexid, None) or _AircraftState(updated_at=now)
        st.updated_at = now
        self._state[hexid] = st  # most recently updated goes last
        if callsign is not None:
            st.callsign = callsign
        if alt_ft is not None:
            st.altitude_m = alt_ft * FEET_TO_M
        if gs_kt is not None:
            st.speed_mps = gs_kt * KNOTS_TO_MPS
        if track is not None:
            st.heading_deg = track
        if vr_fpm is not None:
            st.vertical_rate_mps = vr_fpm * FPM_TO_MPS
        if on_ground is not None:
            st.on_ground = on_ground
        self._expire(now)

        if lat is None or lon is None:
            return None
        return Observation(
            source=self.name,
            kind=EntityKind.AIRCRAFT,
            entity_id=hexid,
            observed_at=now,
            received_at=now,
            lat=lat,
            lon=lon,
            altitude_m=st.altitude_m,
            speed_mps=st.speed_mps,
            heading_deg=st.heading_deg,
            vertical_rate_mps=st.vertical_rate_mps,
            callsign=st.callsign,
            on_ground=st.on_ground,
        )
