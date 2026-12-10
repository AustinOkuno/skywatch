"""Pure Mode S / ADS-B (1090 MHz Extended Squitter) decoder.

Written from scratch after Junzi Sun, *The 1090 Megahertz Riddle: A Guide to
Decoding Mode S and ADS-B Signals* (2nd ed., TU Delft OPEN Publishing, 2021,
https://mode-s.org/1090mhz/). Section references below point at that book.

Scope (everything here is I/O-free and deterministic):

- CRC-24 parity check with generator ``0xFFF409`` (Riddle ch. "Error control").
- DF17 (ADS-B) and DF18 with CF=0 (ADS-B from non-transponder devices with a
  24-bit ICAO address). Other DF18 control fields (TIS-B, ADS-R, anonymous
  addresses) are ignored so a non-ICAO address never becomes an entity id.
- Aircraft identification, TC 1-4.
- Airborne position, TC 9-18 (barometric altitude) and TC 20-22 (GNSS height,
  metres). Barometric altitude is decoded only for the Q-bit = 1 encoding
  (25 ft steps). Q = 0 means Gillham-coded 100 ft steps, which ADS-B only uses
  above 50,175 ft; it is not implemented and yields ``altitude_m=None``.
- CPR position decoding: globally unambiguous decoding from an even/odd pair
  (discarded when the two latitudes fall in different NL zones) and locally
  unambiguous decoding against a reference position (receiver location or the
  aircraft's last known position, valid within 180 NM of the truth).
- Airborne velocity, TC 19 subtypes 1-2 (ground speed, track, vertical rate).
  Subtypes 3-4 (airspeed + heading) are ignored.

Surface positions (TC 5-8) and single-bit error correction are not decoded.
Units follow the Riddle (feet, knots, ft/min) except altitude, which is
returned in metres for both baro and GNSS so callers never mix the two.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from skywatch.models import FEET_TO_M

LONG_FRAME_BYTES = 14
SHORT_FRAME_BYTES = 7

# --------------------------------------------------------------------- CRC-24

CRC24_GENERATOR = 0xFFF409  # x^24 + ... (the 25th, leading bit is implicit)


def _crc_table() -> tuple[int, ...]:
    table = []
    for byte in range(256):
        crc = byte << 16
        for _ in range(8):
            crc = ((crc << 1) ^ CRC24_GENERATOR) if crc & 0x800000 else (crc << 1)
        table.append(crc & 0xFFFFFF)
    return tuple(table)


_CRC_TABLE = _crc_table()


def crc24(data: bytes) -> int:
    """CRC-24 remainder of ``data`` (all bits) under the Mode S generator."""
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFF) ^ _CRC_TABLE[((crc >> 16) ^ byte) & 0xFF]
    return crc


def parity(frame: bytes) -> int:
    """The 24-bit parity Mode S appends to ``frame`` minus its last 3 bytes."""
    return crc24(frame[:-3])


def crc_ok(frame: bytes) -> bool:
    """True when the last 24 bits equal the CRC of the rest (DF11/17/18)."""
    return len(frame) in (SHORT_FRAME_BYTES, LONG_FRAME_BYTES) and parity(frame) == int.from_bytes(
        frame[-3:], "big"
    )


# ------------------------------------------------------------------- fields


def downlink_format(frame: bytes) -> int:
    return frame[0] >> 3


def icao_address(frame: bytes) -> str:
    """Lower-case hex ICAO address (bits 9-32) of a DF11/17/18 frame."""
    return frame[1:4].hex()


def _me(frame: bytes) -> int:
    """The 56-bit ME field (bits 33-88) as an integer."""
    return int.from_bytes(frame[4:11], "big")


def _bits(me: int, start: int, length: int) -> int:
    """ME bits ``start .. start+length-1``, numbered 1..56 from the MSB like the Riddle."""
    return (me >> (56 - start - length + 1)) & ((1 << length) - 1)


def typecode(frame: bytes) -> int:
    return _bits(_me(frame), 1, 5)


# --------------------------------------------------------------- messages


@dataclass(frozen=True, slots=True)
class Identification:
    icao: str
    typecode: int
    category: int
    callsign: str | None


@dataclass(frozen=True, slots=True)
class AirbornePosition:
    icao: str
    typecode: int
    odd: bool  # CPR format F: False = even, True = odd
    cpr_lat: int  # 17-bit
    cpr_lon: int  # 17-bit
    altitude_m: float | None
    gnss_altitude: bool  # True for TC 20-22 (GNSS height), False for baro


@dataclass(frozen=True, slots=True)
class AirborneVelocity:
    icao: str
    subtype: int
    ground_speed_kt: float | None
    track_deg: float | None
    vertical_rate_fpm: float | None
    vertical_rate_gnss: bool


@dataclass(frozen=True, slots=True)
class OtherAdsb:
    """A valid DF17/18 message of a type this decoder does not use."""

    icao: str
    typecode: int


AdsbMessage = Identification | AirbornePosition | AirborneVelocity | OtherAdsb

# Riddle, "Aircraft identification": 6-bit character set.
_CHARSET = "#ABCDEFGHIJKLMNOPQRSTUVWXYZ##### ###############0123456789######"


def _identification(icao: str, tc: int, me: int) -> Identification:
    chars = "".join(_CHARSET[_bits(me, 9 + 6 * i, 6)] for i in range(8))
    callsign = chars.replace("#", "").strip() or None
    return Identification(icao=icao, typecode=tc, category=_bits(me, 6, 3), callsign=callsign)


def baro_altitude_ft(alt12: int) -> int | None:
    """Decode a 12-bit airborne altitude code (Q-bit = bit 8). None if unknown.

    Q = 1: remove the Q-bit, the remaining 11-bit number N gives ``25 N - 1000`` ft.
    Q = 0 (Gillham, 100 ft) is not implemented, see module docstring.
    """
    if alt12 == 0:
        return None
    if not alt12 & 0x010:  # Q-bit
        return None
    n = ((alt12 & 0xFE0) >> 1) | (alt12 & 0x00F)
    return 25 * n - 1000


def _position(icao: str, tc: int, me: int) -> AirbornePosition:
    alt12 = _bits(me, 9, 12)
    gnss = 20 <= tc <= 22
    altitude_m: float | None
    if gnss:
        altitude_m = float(alt12) if alt12 else None  # GNSS height is in metres
    else:
        ft = baro_altitude_ft(alt12)
        altitude_m = None if ft is None else ft * FEET_TO_M
    return AirbornePosition(
        icao=icao,
        typecode=tc,
        odd=bool(_bits(me, 22, 1)),
        cpr_lat=_bits(me, 23, 17),
        cpr_lon=_bits(me, 40, 17),
        altitude_m=altitude_m,
        gnss_altitude=gnss,
    )


def _velocity(icao: str, tc: int, me: int) -> AirborneVelocity | OtherAdsb:
    subtype = _bits(me, 6, 3)
    if subtype not in (1, 2):
        return OtherAdsb(icao=icao, typecode=tc)
    scale = 4 if subtype == 2 else 1  # supersonic
    v_ew_raw = _bits(me, 15, 10)
    v_ns_raw = _bits(me, 26, 10)
    speed: float | None = None
    track: float | None = None
    if v_ew_raw and v_ns_raw:  # 0 = not available
        v_ew = (v_ew_raw - 1) * scale * (-1 if _bits(me, 14, 1) else 1)  # +east
        v_ns = (v_ns_raw - 1) * scale * (-1 if _bits(me, 25, 1) else 1)  # +north
        speed = math.hypot(v_ew, v_ns)
        track = math.degrees(math.atan2(v_ew, v_ns)) % 360.0
    vr_raw = _bits(me, 38, 9)
    vrate = None if vr_raw == 0 else (vr_raw - 1) * 64.0 * (-1 if _bits(me, 37, 1) else 1)
    return AirborneVelocity(
        icao=icao,
        subtype=subtype,
        ground_speed_kt=speed,
        track_deg=track,
        vertical_rate_fpm=vrate,
        vertical_rate_gnss=not _bits(me, 36, 1),  # 0 = GNSS, 1 = baro
    )


def decode_adsb(frame: bytes) -> AdsbMessage | None:
    """Decode a 112-bit DF17/DF18(CF=0) frame whose CRC has already been checked.

    Returns ``None`` for anything that is not ADS-B with an ICAO address.
    """
    if len(frame) != LONG_FRAME_BYTES:
        return None
    df = downlink_format(frame)
    if df == 18:
        if frame[0] & 0x07 != 0:  # CF field: only 0 carries a 24-bit ICAO address
            return None
    elif df != 17:
        return None
    icao = icao_address(frame)
    me = _me(frame)
    tc = _bits(me, 1, 5)
    if 1 <= tc <= 4:
        return _identification(icao, tc, me)
    if 9 <= tc <= 18 or 20 <= tc <= 22:
        return _position(icao, tc, me)
    if tc == 19:
        return _velocity(icao, tc, me)
    return OtherAdsb(icao=icao, typecode=tc)


# ----------------------------------------------------------------------- CPR

_NZ = 15  # latitude zones per hemisphere quadrant
_CPR_SCALE = float(1 << 17)


def cpr_nl(lat: float) -> int:
    """Number of longitude zones at ``lat`` (Riddle eq. for NL, NZ = 15)."""
    lat = abs(lat)
    if lat == 0:
        return 59
    if lat == 87:
        return 2
    if lat > 87:
        return 1
    a = 1 - math.cos(math.pi / (2 * _NZ))
    b = math.cos(math.radians(lat)) ** 2
    return int(math.floor(2 * math.pi / math.acos(1 - a / b)))


def _wrap_lon(lon: float) -> float:
    return lon - 360.0 if lon >= 180.0 else lon


def cpr_global(
    even: tuple[int, int], odd: tuple[int, int], *, odd_is_newer: bool
) -> tuple[float, float] | None:
    """Globally unambiguous airborne position from an even/odd CPR pair.

    ``even``/``odd`` are ``(cpr_lat, cpr_lon)``. The result is the position of
    the *newer* frame. Returns ``None`` when the two latitudes fall in different
    NL zones (the aircraft crossed a zone boundary between frames). The caller
    must make sure the frames are close in time (the Riddle uses 10 s).
    """
    lat_e = even[0] / _CPR_SCALE
    lat_o = odd[0] / _CPR_SCALE
    lon_e = even[1] / _CPR_SCALE
    lon_o = odd[1] / _CPR_SCALE

    d_lat_e = 360.0 / 60
    d_lat_o = 360.0 / 59
    j = math.floor(59 * lat_e - 60 * lat_o + 0.5)
    rlat_e = d_lat_e * (j % 60 + lat_e)
    rlat_o = d_lat_o * (j % 59 + lat_o)
    if rlat_e >= 270:
        rlat_e -= 360
    if rlat_o >= 270:
        rlat_o -= 360
    if not (-90 <= rlat_e <= 90 and -90 <= rlat_o <= 90):
        return None
    if cpr_nl(rlat_e) != cpr_nl(rlat_o):
        return None

    lat = rlat_o if odd_is_newer else rlat_e
    nl = cpr_nl(lat)
    m = math.floor(lon_e * (nl - 1) - lon_o * nl + 0.5)
    if odd_is_newer:
        n = max(nl - 1, 1)
        lon = (360.0 / n) * (m % n + lon_o)
    else:
        n = max(nl, 1)
        lon = (360.0 / n) * (m % n + lon_e)
    return lat, _wrap_lon(lon)


def cpr_local(
    cpr_lat: int, cpr_lon: int, *, odd: bool, ref_lat: float, ref_lon: float
) -> tuple[float, float]:
    """Locally unambiguous airborne position relative to a reference.

    Correct only if the true position is within 180 NM of the reference
    (half an airborne latitude zone).
    """
    i = 1 if odd else 0
    lat_c = cpr_lat / _CPR_SCALE
    lon_c = cpr_lon / _CPR_SCALE
    d_lat = 360.0 / (60 - i)
    j = math.floor(ref_lat / d_lat) + math.floor((ref_lat % d_lat) / d_lat - lat_c + 0.5)
    lat = d_lat * (j + lat_c)
    d_lon = 360.0 / max(cpr_nl(lat) - i, 1)
    m = math.floor(ref_lon / d_lon) + math.floor((ref_lon % d_lon) / d_lon - lon_c + 0.5)
    lon = d_lon * (m + lon_c)
    return lat, (lon + 180.0) % 360.0 - 180.0
