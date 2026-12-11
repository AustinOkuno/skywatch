"""Stateful ADS-B tracker shared by the raw Mode S adapters (Beast, AVR).

Both adapters deliver raw 112-bit Mode S frames; they differ only in the wire
format. :class:`AdsbDecoder` holds everything after framing: CRC check,
:mod:`skywatch.ingest.modes` decoding, and bounded, expiring per-aircraft
state (callsign, velocity, altitude, last CPR frames, last position). It emits
an :class:`Observation` whenever an airborne position resolves:

1. globally, from the newest even/odd pair received within ``pair_window_s``;
2. else locally, against the aircraft's last position if it is recent;
3. else locally, against the receiver location (``RECEIVER_LAT/LON``), which
   assumes the aircraft is within 180 NM of the antenna. A later global
   decode corrects a wrong guess because global decoding is always tried first.

With a receiver location set, positions farther than ``max_range_km`` from it
are dropped as implausible. ``observed_at`` is the receive time, as for SBS.

Subclasses implement :meth:`AdsbDecoder._frame` (payload -> frame bytes, or
``None`` for a well-formed message that carries nothing to decode) and
``stream()``. Pure: no I/O here.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from skywatch.geo import haversine_m
from skywatch.ingest import modes
from skywatch.ingest.base import RawMessage
from skywatch.models import FPM_TO_MPS, KNOTS_TO_MPS, EntityKind, Observation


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


class AdsbDecoder:
    """Frame-format-independent half of a raw Mode S source (see module doc)."""

    def __init__(
        self,
        *,
        name: str,
        receiver: tuple[float, float] | None = None,
        max_range_km: float = 600.0,
        pair_window_s: float = 10.0,
        local_ref_max_age_s: float = 60.0,
        state_ttl_s: float = 300.0,
        max_aircraft: int = 10_000,
    ) -> None:
        self.name = name
        self.receiver = receiver
        self._max_range_m = max_range_km * 1000.0
        self._pair_window = timedelta(seconds=pair_window_s)
        self._local_ref_age = timedelta(seconds=local_ref_max_age_s)
        self._ttl = timedelta(seconds=state_ttl_s)
        self._max = max_aircraft
        self._state: OrderedDict[str, _AircraftState] = OrderedDict()
        self.parse_errors = 0

    @property
    def tracked(self) -> int:
        return len(self._state)

    def _frame(self, payload: object) -> bytes | None:
        """Extract the raw frame from a payload. Raise on malformed input."""
        raise NotImplementedError

    def _expire(self, now: datetime) -> None:
        cutoff = now - self._ttl
        while self._state:
            icao, st = next(iter(self._state.items()))
            if st.updated_at >= cutoff and len(self._state) <= self._max:
                break
            del self._state[icao]

    def parse(self, msg: RawMessage) -> Iterable[Observation]:
        try:
            frame = self._frame(msg.payload)
            obs = None if frame is None else self._decode(frame, msg.received_at)
        except (TypeError, ValueError, KeyError):
            self.parse_errors += 1
            return []
        return [] if obs is None else [obs]

    def _decode(self, frame: bytes, now: datetime) -> Observation | None:
        if len(frame) != modes.LONG_FRAME_BYTES:
            raise ValueError("not a 112-bit frame")
        if modes.downlink_format(frame) not in (17, 18):
            return None  # Comm-B etc.: parity is overlaid with the address
        if not modes.crc_ok(frame):
            raise ValueError("CRC mismatch")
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
