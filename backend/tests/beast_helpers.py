"""Test-only ADS-B *encoder* and Beast framer used to synthesize fixtures.

Deliberately separate from :mod:`skywatch.ingest.modes` (it encodes, the
module under test decodes) so a round trip checks both. The CRC is computed
bit by bit here (polynomial long division) instead of with the table-driven
code in ``modes``. Frames produced here were cross-checked offline with
pyModeS 3.7 (callsign, altitude, CPR pair positions, velocity).

``build_capture()`` regenerates ``tests/fixtures/ingest/beast_capture.bin``
byte for byte; ``test_ingest_beast`` asserts that the committed file matches.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from skywatch.geo import destination_point

FIXTURE = Path(__file__).parent / "fixtures" / "ingest" / "beast_capture.bin"

ESC = 0x1A
_CHARSET = "#ABCDEFGHIJKLMNOPQRSTUVWXYZ##### ###############0123456789######"


def crc24_bitwise(data: bytes) -> int:
    poly = 0x1FFF409  # 25-bit generator incl. the leading 1
    reg = int.from_bytes(data, "big") << 24
    nbits = len(data) * 8 + 24
    for i in range(nbits - 1, 23, -1):
        if reg >> i & 1:
            reg ^= poly << (i - 24)
    return reg & 0xFFFFFF


def adsb_frame(icao: str, me: int, *, df: int = 17, ca: int = 5) -> bytes:
    """Build a 112-bit DF17/18 frame with a correct CRC from a 56-bit ME field."""
    body = bytes([(df << 3) | ca]) + bytes.fromhex(icao) + me.to_bytes(7, "big")
    return body + crc24_bitwise(body).to_bytes(3, "big")


def _nl(lat: float) -> int:
    lat = abs(lat)
    if lat == 0:
        return 59
    if lat == 87:
        return 2
    if lat > 87:
        return 1
    a = 1 - math.cos(math.pi / 30)
    return int(2 * math.pi / math.acos(1 - a / math.cos(math.radians(lat)) ** 2))


def cpr_encode(lat: float, lon: float, *, odd: bool) -> tuple[int, int]:
    """Airborne CPR encoding (17 bits), as in DO-260B / the Riddle appendix."""
    i = 1 if odd else 0
    d_lat = 360.0 / (60 - i)
    yz = math.floor(2**17 * (lat % d_lat) / d_lat + 0.5)
    rlat = d_lat * (yz / 2**17 + math.floor(lat / d_lat))
    nl = _nl(rlat)
    d_lon = 360.0 / max(nl - i, 1)
    xz = math.floor(2**17 * (lon % d_lon) / d_lon + 0.5)
    return yz & 0x1FFFF, xz & 0x1FFFF


def ident_me(callsign: str, *, tc: int = 4, category: int = 3) -> int:
    me = (tc << 3 | category) << 48
    for k, ch in enumerate(callsign.ljust(8)[:8]):
        me |= _CHARSET.index(ch) << (42 - 6 * k)
    return me


def position_me(lat: float, lon: float, *, odd: bool, alt_ft: int = 0, gnss_m: int = 0) -> int:
    if gnss_m:
        tc, alt12 = 20, gnss_m
    else:
        n = (alt_ft + 1000) // 25
        tc, alt12 = 11, ((n >> 4) << 5) | 0x010 | (n & 0xF)
    yz, xz = cpr_encode(lat, lon, odd=odd)
    return tc << 51 | alt12 << 36 | int(odd) << 34 | yz << 17 | xz


def velocity_me(speed_kt: float, track_deg: float, vrate_fpm: float) -> int:
    v_ew = round(speed_kt * math.sin(math.radians(track_deg)))
    v_ns = round(speed_kt * math.cos(math.radians(track_deg)))
    vr = round(abs(vrate_fpm) / 64)
    me = 19 << 51 | 1 << 48  # TC 19, subtype 1
    me |= int(v_ew < 0) << 42 | (abs(v_ew) + 1) << 32
    me |= int(v_ns < 0) << 31 | (abs(v_ns) + 1) << 21
    me |= int(vrate_fpm < 0) << 19 | (vr + 1) << 10  # VrSrc 0 = GNSS
    return me


def beast_escape(data: bytes) -> bytes:
    return data.replace(b"\x1a", b"\x1a\x1a")


def beast_frame(kind: str, data: bytes, *, ticks: int, signal: int) -> bytes:
    body = ticks.to_bytes(6, "big") + bytes([signal]) + data
    return bytes([ESC]) + kind.encode() + beast_escape(body)


# ------------------------------------------------------------------ capture


@dataclass(frozen=True)
class Event:
    """One long frame in the capture, with when it 'arrived' and the truth."""

    t: float  # seconds after the capture start
    frame: bytes
    icao: str
    kind: str  # ident | position | velocity | corrupt
    lat: float | None = None
    lon: float | None = None
    alt_m: float | None = None


@dataclass(frozen=True)
class Aircraft:
    icao: str
    callsign: str
    lat: float
    lon: float
    speed_kt: float
    track_deg: float
    vrate_fpm: float
    alt_ft: int = 0
    gnss_m: int = 0


FLEET = (
    Aircraft("a1b2c3", "SWA1234", 29.60, -98.30, 250, 225, -960, alt_ft=12000),
    # 0x1A inside the ICAO address: every frame for it needs Beast escaping.
    Aircraft("ac1a42", "AAL2087", 29.45, -98.60, 440, 45, 0, alt_ft=35000),
    Aircraft("adbeef", "N123AB", 29.30, -98.50, 120, 90, 512, gnss_m=900),
)

STEPS = 12
STEP_S = 0.5


def _events() -> list[Event]:
    events: list[Event] = []
    for a_idx, ac in enumerate(FLEET):
        for k in range(STEPS):
            t = k * STEP_S + a_idx * 0.1
            dist = ac.speed_kt * 0.514444 * t
            lat, lon = destination_point(ac.lat, ac.lon, ac.track_deg, dist)
            if k % 4 == 0:
                ident = adsb_frame(ac.icao, ident_me(ac.callsign))
                events.append(Event(t, ident, ac.icao, "ident"))
            if k % 3 == 1:
                me = velocity_me(ac.speed_kt, ac.track_deg, ac.vrate_fpm)
                events.append(Event(t + 0.01, adsb_frame(ac.icao, me), ac.icao, "velocity"))
            me = position_me(lat, lon, odd=k % 2 == 1, alt_ft=ac.alt_ft, gnss_m=ac.gnss_m)
            alt_m = ac.gnss_m if ac.gnss_m else ac.alt_ft * 0.3048
            events.append(
                Event(t + 0.02, adsb_frame(ac.icao, me), ac.icao, "position", lat, lon, alt_m)
            )
    events.sort(key=lambda e: e.t)
    # One frame with a flipped bit in the ME field: CRC must reject it.
    good = events[5].frame
    bad = good[:6] + bytes([good[6] ^ 0x04]) + good[7:]
    events.insert(6, Event(events[5].t + 0.001, bad, events[5].icao, "corrupt"))
    return events


def build_capture() -> tuple[bytes, list[Event]]:
    """Beast byte stream plus, in stream order, the long frames it contains."""
    events = _events()
    out = bytearray(b"\x00\xffgarbage before sync\r\n")
    out += beast_frame("1", b"\x12\x34", ticks=1, signal=40)  # Mode A/C
    out += beast_frame("2", bytes.fromhex("5d4840d6abcdef"), ticks=2, signal=50)  # DF11
    out += b"\x1a9\x01\x02\x03"  # unknown frame type: resync
    for n, ev in enumerate(events):
        ticks = int(ev.t * 12_000_000) + 1000
        signal = 0x80 + n % 64
        if n == 3:
            ticks, signal = 0x1A1A_0000_1A00, 0x1A  # escapes in timestamp and signal
        if n == 8:
            out += b"\x1a3\x00\x00\x00\x01\x02"  # truncated frame, cut by the next one
        if n == 12:
            out += b"\x55\xaa\x00\x01noise"  # junk between frames
        out += beast_frame("3", ev.frame, ticks=ticks, signal=signal)
    return bytes(out), events


if __name__ == "__main__":  # regenerate: python -m tests.beast_helpers
    data, _ = build_capture()
    FIXTURE.write_bytes(data)
    print(f"wrote {len(data)} bytes to {FIXTURE}")
