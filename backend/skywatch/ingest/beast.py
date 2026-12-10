"""Beast binary adapter (dump1090 / readsb TCP port 30005).

The Beast format carries raw Mode S frames, so SkyWatch decodes ADS-B itself
(:mod:`skywatch.ingest.modes`) instead of trusting the receiver's decoder as
the SBS adapter does. Each frame on the wire is::

    0x1A  type  mlat_timestamp(6 bytes)  signal(1 byte)  payload

with ``type`` ``'1'`` (Mode A/C, 2-byte payload), ``'2'`` (Mode S short,
7 bytes) or ``'3'`` (Mode S long, 14 bytes). Any ``0x1A`` byte inside the
timestamp, signal or payload is sent twice (``0x1A 0x1A``); a single ``0x1A``
always starts a new frame, which is how the parser resynchronises after
garbage or a cut-off frame.

``stream()`` yields one :class:`RawMessage` per long frame with payload
``{"hex": "<28 hex digits>", "signal": 0-255}`` (JSON-compatible, so it can be
recorded). The 12 MHz MLAT counter is not a wall clock and is not kept.

``parse()`` drops frames with a bad CRC (counted in ``parse_errors``), keeps
bounded, expiring per-aircraft state (callsign, velocity, altitude, last CPR
frames, last position) and emits an :class:`Observation` whenever an airborne
position resolves:

1. globally, from the newest even/odd pair received within ``pair_window_s``;
2. else locally, against the aircraft's last position if it is recent;
3. else locally, against the receiver location (``RECEIVER_LAT/LON``), which
   assumes the aircraft is within 180 NM of the antenna. A later global
   decode corrects a wrong guess because global decoding is always tried first.

With a receiver location set, positions farther than ``max_range_km`` from it
are dropped as implausible. ``observed_at`` is the receive time, as for SBS.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from skywatch.geo import haversine_m
from skywatch.ingest import modes
from skywatch.ingest.base import RawMessage
from skywatch.ingest.common import Clock, utc_now
from skywatch.models import FPM_TO_MPS, KNOTS_TO_MPS, EntityKind, Observation

log = logging.getLogger(__name__)

ESC = 0x1A
_HEADER_BYTES = 7  # 6-byte MLAT timestamp + 1-byte signal
_PAYLOAD_BYTES = {ord("1"): 2, ord("2"): 7, ord("3"): 14}


@dataclass(frozen=True, slots=True)
class BeastFrame:
    kind: str  # "1" Mode A/C, "2" Mode S short, "3" Mode S long
    mlat_ticks: int
    signal: int
    data: bytes


class BeastParser:
    """Incremental Beast decoder: ``feed(bytes)`` returns the complete frames.

    Pure (no I/O). Handles frames split across reads, ``0x1A`` escaping, and
    resynchronises on garbage, unknown frame types and truncated frames.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self.frames = 0
        self.resyncs = 0  # truncated frames / unknown types skipped
        self.skipped_bytes = 0

    def feed(self, data: bytes) -> list[BeastFrame]:
        self._buf += data
        out: list[BeastFrame] = []
        while (frame := self._next()) is not None:
            out.append(frame)
        return out

    def _drop(self, n: int) -> None:
        self.skipped_bytes += n
        del self._buf[:n]

    def _next(self) -> BeastFrame | None:
        buf = self._buf
        while True:
            start = buf.find(ESC)
            if start < 0:
                self._drop(len(buf))
                return None
            if start:
                self._drop(start)
            if len(buf) < 2:
                return None
            kind = buf[1]
            if kind == ESC:  # an escaped data byte: we joined mid-frame
                self._drop(2)
                continue
            size = _PAYLOAD_BYTES.get(kind)
            if size is None:
                self.resyncs += 1
                self._drop(1)
                continue
            need = _HEADER_BYTES + size
            body = bytearray()
            i = 2
            while len(body) < need:
                if i >= len(buf):
                    return None  # wait for more bytes
                b = buf[i]
                if b == ESC:
                    if i + 1 >= len(buf):
                        return None
                    if buf[i + 1] != ESC:
                        break  # unescaped 0x1A: a new frame starts; this one was cut
                    i += 1
                body.append(b)
                i += 1
            else:
                del buf[:i]
                self.frames += 1
                return BeastFrame(
                    kind=chr(kind),
                    mlat_ticks=int.from_bytes(body[:6], "big"),
                    signal=body[6],
                    data=bytes(body[_HEADER_BYTES:]),
                )
            self.resyncs += 1
            self._drop(i)


@dataclass(slots=True)
class _CprFrame:
    lat: int
    lon: int
    at: datetime


@dataclass(slots=True)
class _AircraftState:
    updated_at: datetime
    callsign: str | None = None
    altitude_m: float | None = None
    speed_mps: float | None = None
    heading_deg: float | None = None
    vertical_rate_mps: float | None = None
    even: _CprFrame | None = None
    odd: _CprFrame | None = None
    position: tuple[float, float] | None = None
    position_at: datetime | None = None


class BeastSource:
    """Reads Beast frames from a TCP port and decodes ADS-B into observations."""

    def __init__(
        self,
        host: str,
        port: int = 30005,
        *,
        receiver: tuple[float, float] | None = None,
        max_range_km: float = 600.0,
        pair_window_s: float = 10.0,
        local_ref_max_age_s: float = 60.0,
        state_ttl_s: float = 300.0,
        max_aircraft: int = 10_000,
        idle_timeout_s: float = 120.0,
        connect_timeout_s: float = 10.0,
        read_size: int = 4096,
        clock: Clock = utc_now,
        name: str = "beast",
    ) -> None:
        self.name = name
        self.host = host
        self.port = port
        self.receiver = receiver
        self._max_range_m = max_range_km * 1000.0
        self._pair_window = timedelta(seconds=pair_window_s)
        self._local_ref_age = timedelta(seconds=local_ref_max_age_s)
        self._ttl = timedelta(seconds=state_ttl_s)
        self._max = max_aircraft
        self._idle_timeout = idle_timeout_s
        self._connect_timeout = connect_timeout_s
        self._read_size = read_size
        self._clock = clock
        self._state: OrderedDict[str, _AircraftState] = OrderedDict()
        self.parse_errors = 0
        self.framer = BeastParser()

    @property
    def tracked(self) -> int:
        return len(self._state)

    # ------------------------------------------------------------------ stream

    async def stream(self) -> AsyncIterator[RawMessage]:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=self._connect_timeout
        )
        self.framer = BeastParser()  # never glue a partial frame onto a new connection
        try:
            while True:
                # A silent socket is treated as dead so the supervisor reconnects.
                chunk = await asyncio.wait_for(
                    reader.read(self._read_size), timeout=self._idle_timeout
                )
                if not chunk:
                    return  # EOF
                for frame in self.framer.feed(chunk):
                    if frame.kind == "3":
                        yield RawMessage(
                            source=self.name,
                            received_at=self._clock(),
                            payload={"hex": frame.data.hex().upper(), "signal": frame.signal},
                        )
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    # ------------------------------------------------------------------- parse

    def _expire(self, now: datetime) -> None:
        cutoff = now - self._ttl
        while self._state:
            icao, st = next(iter(self._state.items()))
            if st.updated_at >= cutoff and len(self._state) <= self._max:
                break
            del self._state[icao]

    def parse(self, msg: RawMessage) -> Iterable[Observation]:
        try:
            obs = self._parse(msg)
        except (TypeError, ValueError, KeyError):
            self.parse_errors += 1
            return []
        return [] if obs is None else [obs]

    def _parse(self, msg: RawMessage) -> Observation | None:
        payload = msg.payload
        if not isinstance(payload, dict) or not isinstance(payload["hex"], str):
            raise TypeError("beast payload must be {'hex': str, ...}")
        frame = bytes.fromhex(payload["hex"])
        if len(frame) != modes.LONG_FRAME_BYTES:
            raise ValueError("not a 112-bit frame")
        if modes.downlink_format(frame) not in (17, 18):
            return None  # Comm-B etc.: parity is overlaid with the address
        if not modes.crc_ok(frame):
            raise ValueError("CRC mismatch")
        now = msg.received_at
        self._expire(now)
        decoded = modes.decode_adsb(frame)
        if decoded is None or isinstance(decoded, modes.OtherAdsb):
            return None

        st = self._state.pop(decoded.icao, None) or _AircraftState(updated_at=now)
        st.updated_at = now
        self._state[decoded.icao] = st  # most recently updated goes last
        self._expire(now)

        if isinstance(decoded, modes.Identification):
            if decoded.callsign is not None:
                st.callsign = decoded.callsign
            return None
        if isinstance(decoded, modes.AirborneVelocity):
            if decoded.ground_speed_kt is not None:
                st.speed_mps = decoded.ground_speed_kt * KNOTS_TO_MPS
            if decoded.track_deg is not None:
                st.heading_deg = decoded.track_deg
            if decoded.vertical_rate_fpm is not None:
                st.vertical_rate_mps = decoded.vertical_rate_fpm * FPM_TO_MPS
            return None

        if decoded.altitude_m is not None:
            st.altitude_m = decoded.altitude_m
        pos = self._resolve(st, decoded, now)
        if pos is None:
            return None
        st.position, st.position_at = pos, now
        return Observation(
            source=self.name,
            kind=EntityKind.AIRCRAFT,
            entity_id=decoded.icao,
            observed_at=now,
            received_at=now,
            lat=pos[0],
            lon=pos[1],
            altitude_m=st.altitude_m,
            speed_mps=st.speed_mps,
            heading_deg=st.heading_deg,
            vertical_rate_mps=st.vertical_rate_mps,
            callsign=st.callsign,
            on_ground=False,
        )

    def _plausible(self, pos: tuple[float, float] | None) -> tuple[float, float] | None:
        if pos is None or self.receiver is None:
            return pos
        if haversine_m(*self.receiver, *pos) > self._max_range_m:
            return None
        return pos

    def _resolve(
        self, st: _AircraftState, m: modes.AirbornePosition, now: datetime
    ) -> tuple[float, float] | None:
        cur = _CprFrame(m.cpr_lat, m.cpr_lon, now)
        other = st.even if m.odd else st.odd
        if m.odd:
            st.odd = cur
        else:
            st.even = cur

        pos: tuple[float, float] | None = None
        if other is not None and timedelta(0) <= now - other.at <= self._pair_window:
            even, odd = (other, cur) if m.odd else (cur, other)
            pos = self._plausible(
                modes.cpr_global((even.lat, even.lon), (odd.lat, odd.lon), odd_is_newer=m.odd)
            )
        ref: tuple[float, float] | None = None
        if (
            pos is None
            and st.position is not None
            and st.position_at is not None
            and now - st.position_at <= self._local_ref_age
        ):
            ref = st.position
        elif pos is None:
            ref = self.receiver
        if ref is not None:
            pos = self._plausible(
                modes.cpr_local(m.cpr_lat, m.cpr_lon, odd=m.odd, ref_lat=ref[0], ref_lon=ref[1])
            )
        return pos
