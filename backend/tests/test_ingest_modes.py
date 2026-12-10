"""Mode S / ADS-B decoder, checked against the worked examples in Junzi Sun's
*The 1090 Megahertz Riddle* (values cross-checked with pyModeS 3.7 offline)."""

import pytest

from skywatch.geo import haversine_m
from skywatch.ingest import modes
from skywatch.ingest.modes import (
    AirbornePosition,
    AirborneVelocity,
    Identification,
    OtherAdsb,
)
from skywatch.models import FEET_TO_M

IDENT = "8D4840D6202CC371C32CE0576098"
POS_EVEN = "8D40621D58C382D690C8AC2863A7"
POS_ODD = "8D40621D58C386435CC412692AD6"
VELOCITY = "8D485020994409940838175B284F"


def frame(h: str) -> bytes:
    return bytes.fromhex(h)


@pytest.mark.parametrize("h", [IDENT, POS_EVEN, POS_ODD, VELOCITY])
def test_crc_accepts_riddle_frames(h: str) -> None:
    assert modes.crc_ok(frame(h))
    assert modes.parity(frame(h)) == int(h[-6:], 16)


@pytest.mark.parametrize("bit", range(112))
def test_crc_rejects_any_single_bit_flip(bit: int) -> None:
    b = bytearray(frame(IDENT))
    b[bit // 8] ^= 0x80 >> (bit % 8)
    assert not modes.crc_ok(bytes(b))


def test_crc_rejects_wrong_length() -> None:
    assert not modes.crc_ok(frame(IDENT)[:10])


def test_identification() -> None:
    msg = modes.decode_adsb(frame(IDENT))
    assert msg == Identification(icao="4840d6", typecode=4, category=0, callsign="KLM1023")


def test_airborne_position_fields() -> None:
    even = modes.decode_adsb(frame(POS_EVEN))
    odd = modes.decode_adsb(frame(POS_ODD))
    assert isinstance(even, AirbornePosition) and isinstance(odd, AirbornePosition)
    assert (even.icao, even.typecode, even.odd) == ("40621d", 11, False)
    assert (even.cpr_lat, even.cpr_lon) == (93000, 51372)
    assert (odd.odd, odd.cpr_lat, odd.cpr_lon) == (True, 74158, 50194)
    assert even.altitude_m == pytest.approx(38000 * FEET_TO_M)
    assert not even.gnss_altitude


def test_cpr_global_riddle_example_even_newer() -> None:
    # The Riddle's example takes the even frame as the most recent one.
    pos = modes.cpr_global((93000, 51372), (74158, 50194), odd_is_newer=False)
    assert pos == pytest.approx((52.25720, 3.91937), abs=1e-5)


def test_cpr_global_odd_newer_gives_odd_frame_position() -> None:
    pos = modes.cpr_global((93000, 51372), (74158, 50194), odd_is_newer=True)
    assert pos == pytest.approx((52.26578, 3.93891), abs=1e-5)


def test_cpr_local_matches_global() -> None:
    pos = modes.cpr_local(93000, 51372, odd=False, ref_lat=52.258, ref_lon=3.918)
    assert pos == pytest.approx((52.25720, 3.91937), abs=1e-5)
    # A reference 100 km away (well within 180 NM) still resolves the same zone.
    pos = modes.cpr_local(93000, 51372, odd=False, ref_lat=51.4, ref_lon=3.2)
    assert pos == pytest.approx((52.25720, 3.91937), abs=1e-5)


def test_cpr_global_rejects_nl_mismatch() -> None:
    # Even frame 20 m below the NL 59/58 boundary (10.4704713 deg), odd
    # frame from just above it: the pair must be discarded.
    even = _encode(10.4703, 0.5, odd=False)
    odd = _encode(10.4707, 0.5, odd=True)
    assert modes.cpr_global(even, odd, odd_is_newer=True) is None


def _encode(lat: float, lon: float, *, odd: bool) -> tuple[int, int]:
    from tests.beast_helpers import cpr_encode

    return cpr_encode(lat, lon, odd=odd)


@pytest.mark.parametrize(
    ("lat", "nl"),
    [
        (0.0, 59),
        (10.47, 59),
        (10.48, 58),
        (14.82, 58),
        (14.83, 57),
        (-29.5, 52),
        (29.91, 52),
        (29.92, 51),
        (86.53, 3),
        (86.54, 2),
        (87.0, 2),
        (87.1, 1),
        (-89.9, 1),
    ],
)
def test_nl_matches_published_transition_latitudes(lat: float, nl: int) -> None:
    assert modes.cpr_nl(lat) == nl


def test_velocity() -> None:
    msg = modes.decode_adsb(frame(VELOCITY))
    assert isinstance(msg, AirborneVelocity)
    assert msg.icao == "485020" and msg.subtype == 1
    assert msg.ground_speed_kt == pytest.approx(159.20, abs=0.01)
    assert msg.track_deg == pytest.approx(182.88, abs=0.01)
    assert msg.vertical_rate_fpm == -832
    assert msg.vertical_rate_gnss


def test_baro_altitude_q_bit() -> None:
    assert modes.baro_altitude_ft(0) is None
    assert modes.baro_altitude_ft(0xC38) == 38000  # the Riddle example's ALT field
    assert modes.baro_altitude_ft(0xC38 & ~0x010) is None  # Q=0 (Gillham) not decoded


def test_non_adsb_frames_are_ignored() -> None:
    b = bytearray(frame(IDENT))
    b[0] = (20 << 3) | (b[0] & 7)  # DF20 Comm-B
    assert modes.decode_adsb(bytes(b)) is None
    b[0] = (18 << 3) | 1  # DF18 CF=1: non-ICAO address
    assert modes.decode_adsb(bytes(b)) is None
    b[0] = 18 << 3  # DF18 CF=0: ADS-B with ICAO address
    assert isinstance(modes.decode_adsb(bytes(b)), Identification)
    assert modes.decode_adsb(frame(IDENT)[:7]) is None


def test_other_typecode() -> None:
    from tests.beast_helpers import adsb_frame

    msg = modes.decode_adsb(adsb_frame("abcdef", 29 << 51))  # TC 29: target state
    assert msg == OtherAdsb(icao="abcdef", typecode=29)


def test_local_decode_error_is_within_cpr_resolution() -> None:
    lat, lon = 29.5341, -98.4698  # San Antonio
    for odd in (False, True):
        c = _encode(lat, lon, odd=odd)
        got = modes.cpr_local(*c, odd=odd, ref_lat=29.0, ref_lon=-98.0)
        assert haversine_m(lat, lon, *got) < 5.0


def test_cpr_global_accepts_pair_on_same_side_of_boundary() -> None:
    even = _encode(10.4600, 0.5, odd=False)
    odd = _encode(10.4602, 0.5, odd=True)
    pos = modes.cpr_global(even, odd, odd_is_newer=True)
    assert pos is not None
    assert haversine_m(10.4602, 0.5, *pos) < 5.0
