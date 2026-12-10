import asyncio
import random
from datetime import UTC, datetime, timedelta

import pytest

from skywatch.config import Settings
from skywatch.geo import haversine_m
from skywatch.ingest.base import RawMessage
from skywatch.ingest.beast import BeastParser, BeastSource
from skywatch.ingest.registry import build_sources, default_parsers
from skywatch.models import FEET_TO_M, FPM_TO_MPS, KNOTS_TO_MPS, Observation
from skywatch.replay.rebase import payload_time, rebase_message
from tests.beast_helpers import (
    FIXTURE,
    FLEET,
    Event,
    adsb_frame,
    beast_frame,
    build_capture,
    position_me,
)

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SAN_ANTONIO = (29.5341, -98.4698)


def capture() -> tuple[bytes, list[Event]]:
    data = FIXTURE.read_bytes()
    built, events = build_capture()
    assert data == built, "fixture is stale: run `python -m tests.beast_helpers`"
    return data, events


def raw(hexstr: str, t: datetime, signal: int = 100) -> RawMessage:
    return RawMessage(source="beast", received_at=t, payload={"hex": hexstr, "signal": signal})


def long_hex(frames: list[bytes]) -> list[str]:
    return [f.hex().upper() for f in frames]


# ------------------------------------------------------------------ framing


def test_parser_extracts_every_long_frame_and_skips_junk() -> None:
    data, events = capture()
    p = BeastParser()
    frames = p.feed(data)
    assert [f.kind for f in frames[:2]] == ["1", "2"]
    longs = [f for f in frames if f.kind == "3"]
    assert [f.data for f in longs] == [e.frame for e in events]
    # Unknown type '9' and the truncated frame each force one resync.
    assert p.resyncs == 2
    assert p.skipped_bytes > 0
    # Frame 3 had 0x1A in both timestamp and signal byte.
    assert longs[3].mlat_ticks == 0x1A1A_0000_1A00 and longs[3].signal == 0x1A
    assert any(e.icao == "ac1a42" for e in events)  # 0x1A inside the payload


@pytest.mark.parametrize("seed", range(5))
def test_parser_is_independent_of_read_boundaries(seed: int) -> None:
    data, _ = capture()
    whole = BeastParser().feed(data)
    rng = random.Random(seed)
    p = BeastParser()
    got = []
    i = 0
    while i < len(data):
        n = rng.randint(1, 9)
        got += p.feed(data[i : i + n])
        i += n
    assert got == whole


def test_parser_byte_at_a_time() -> None:
    data, _ = capture()
    p = BeastParser()
    got = [f for b in data for f in p.feed(bytes([b]))]
    assert got == BeastParser().feed(data)


def test_parser_resyncs_mid_frame_join() -> None:
    frame = beast_frame("3", bytes.fromhex("8D4840D6202CC371C32CE0576098"), ticks=0x1A, signal=9)
    # Join the stream in the middle of a frame that contains an escaped 0x1A.
    mid = beast_frame("3", bytes(14), ticks=0x1A1A1A, signal=0x1A)[5:]
    (f,) = BeastParser().feed(mid + frame)
    assert f.data.hex().upper() == "8D4840D6202CC371C32CE0576098" and f.mlat_ticks == 0x1A


# -------------------------------------------------------------------- parse


def run_capture(src: BeastSource) -> list[tuple[Event, Observation]]:
    data, events = capture()
    longs = [f for f in BeastParser().feed(data) if f.kind == "3"]
    out = []
    for ev, f in zip(events, longs, strict=True):
        msg = raw(f.data.hex().upper(), T0 + timedelta(seconds=ev.t), f.signal)
        for obs in src.parse(msg):
            out.append((ev, obs))
    return out


def test_round_trip_positions_within_5m_of_truth() -> None:
    src = BeastSource("replay")
    pairs = run_capture(src)
    _, events = capture()
    positions = [e for e in events if e.kind == "position"]
    # Without a receiver location the first frame per aircraft waits for a pair.
    assert len(pairs) == len(positions) - len(FLEET)
    assert src.parse_errors == 1  # the corrupted-CRC frame
    for ev, obs in pairs:
        assert ev.kind == "position" and obs.entity_id == ev.icao
        assert ev.lat is not None and ev.lon is not None
        assert haversine_m(ev.lat, ev.lon, obs.lat, obs.lon) < 5.0
        assert obs.altitude_m == pytest.approx(ev.alt_m)
        assert obs.source == "beast" and obs.on_ground is False
        assert obs.observed_at == obs.received_at == T0 + timedelta(seconds=ev.t)
    last = {o.entity_id: o for _, o in pairs}
    assert set(last) == {a.icao for a in FLEET}
    for ac in FLEET:
        o = last[ac.icao]
        assert o.callsign == ac.callsign
        assert o.speed_mps == pytest.approx(ac.speed_kt * KNOTS_TO_MPS, rel=0.01)
        assert o.heading_deg == pytest.approx(ac.track_deg, abs=0.5)
        assert o.vertical_rate_mps == pytest.approx(ac.vrate_fpm * FPM_TO_MPS, abs=0.4)
    assert last["adbeef"].altitude_m == 900  # TC 20 GNSS height, metres


def test_receiver_location_resolves_first_frame() -> None:
    src = BeastSource("replay", receiver=SAN_ANTONIO)
    pairs = run_capture(src)
    _, events = capture()
    assert len(pairs) == sum(e.kind == "position" for e in events)
    for ev, obs in pairs:
        assert ev.lat is not None and ev.lon is not None
        assert haversine_m(ev.lat, ev.lon, obs.lat, obs.lon) < 5.0


def test_positions_beyond_max_range_are_dropped() -> None:
    dallas = (32.90, -97.04)  # ~400 km from the fleet
    assert run_capture(BeastSource("replay", receiver=dallas, max_range_km=200)) == []
    assert run_capture(BeastSource("replay", receiver=dallas, max_range_km=600))


RIDDLE_EVEN = "8D40621D58C382D690C8AC2863A7"
RIDDLE_ODD = "8D40621D58C386435CC412692AD6"


def test_riddle_pair_through_source() -> None:
    src = BeastSource("replay")
    assert list(src.parse(raw(RIDDLE_ODD, T0))) == []
    (obs,) = src.parse(raw(RIDDLE_EVEN, T0 + timedelta(seconds=1)))
    assert (obs.lat, obs.lon) == pytest.approx((52.25720, 3.91937), abs=1e-5)
    assert obs.altitude_m == pytest.approx(38000 * FEET_TO_M)
    assert obs.entity_id == "40621d"


def test_pair_older_than_window_is_not_used() -> None:
    src = BeastSource("replay", pair_window_s=10)
    assert list(src.parse(raw(RIDDLE_ODD, T0))) == []
    assert list(src.parse(raw(RIDDLE_EVEN, T0 + timedelta(seconds=11)))) == []


def test_local_decode_from_last_position_without_pair() -> None:
    icao = "a00001"
    lat, lon = 29.4, -98.4
    src = BeastSource("replay", local_ref_max_age_s=60)
    src.parse(raw(adsb_frame(icao, position_me(lat, lon, odd=False, alt_ft=5000)).hex(), T0))
    (first,) = src.parse(
        raw(adsb_frame(icao, position_me(lat, lon, odd=True, alt_ft=5000)).hex(), T0)
    )
    # 40 s later only even frames arrive (the odd ones are lost): decode locally.
    lat2, lon2 = 29.5, -98.3
    t = T0 + timedelta(seconds=40)
    frame = adsb_frame(icao, position_me(lat2, lon2, odd=False, alt_ft=6000))
    (obs,) = src.parse(raw(frame.hex(), t))
    assert haversine_m(lat2, lon2, obs.lat, obs.lon) < 5.0
    assert first.altitude_m == pytest.approx(5000 * FEET_TO_M)
    assert obs.altitude_m == pytest.approx(6000 * FEET_TO_M)
    # Past local_ref_max_age and with no pair or receiver: nothing.
    t = T0 + timedelta(seconds=120)
    assert list(src.parse(raw(adsb_frame(icao, position_me(lat2, lon2, odd=False)).hex(), t))) == []


@pytest.mark.parametrize(
    "payload",
    [
        "8D4840D6202CC371C32CE0576098",
        {"hex": 42},
        {"signal": 3},
        {"hex": "zz"},
        {"hex": "8D4840D6202CC3"},
    ],
)
def test_bad_payloads_count_errors(payload: object) -> None:
    src = BeastSource("replay")
    msg = RawMessage(source="beast", received_at=T0, payload=payload)
    assert list(src.parse(msg)) == []
    assert src.parse_errors == 1


def test_non_adsb_long_frames_are_ignored_silently() -> None:
    src = BeastSource("replay")
    df20 = "A0001838CA3E51F0A8000047A6B3"
    assert list(src.parse(raw(df20, T0))) == []
    assert src.parse_errors == 0 and src.tracked == 0


def test_state_is_bounded_and_expires() -> None:
    src = BeastSource("replay", max_aircraft=2, state_ttl_s=10)
    for i, icao in enumerate(["aa0001", "aa0002", "aa0003"]):
        src.parse(raw(adsb_frame(icao, position_me(29.0, -98.0, odd=False)).hex(), T0))
        assert src.tracked == min(i + 1, 2)
    src.parse(raw(adsb_frame("aa0004", 0).hex(), T0 + timedelta(seconds=30)))
    assert src.tracked == 0  # TC 0 is OtherAdsb: no state, old entries expired


# ------------------------------------------------------------------- stream


async def test_stream_over_tcp_with_random_chunks() -> None:
    data, events = capture()
    rng = random.Random(7)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        i = 0
        while i < len(data):
            n = rng.randint(1, 40)
            writer.write(data[i : i + n])
            await writer.drain()
            await asyncio.sleep(0)
            i += n
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        src = BeastSource("127.0.0.1", port, read_size=13, clock=lambda: T0)
        msgs = [m async for m in src.stream()]
    assert [m.payload["hex"] for m in msgs] == long_hex([e.frame for e in events])
    assert all(m.source == "beast" and m.received_at == T0 for m in msgs)
    assert all(set(m.payload) == {"hex", "signal"} for m in msgs)
    assert src.framer.resyncs == 2


async def test_stream_idle_timeout() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(0.2)
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        src = BeastSource("127.0.0.1", port, idle_timeout_s=0.05)
        with pytest.raises(TimeoutError):
            async for _ in src.stream():
                pass


# ------------------------------------------------------- config / registry


def settings(**kw: object) -> Settings:
    base: dict[str, object] = dict(_env_file=None, skywatch_sources="beast")
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


def test_registry_disabled_without_host() -> None:
    (e,) = build_sources(settings(beast_host=""))
    assert not e.enabled and "BEAST_HOST" in (e.disabled_reason or "")


def test_registry_builds_beast_source() -> None:
    (e,) = build_sources(settings(beast_host="192.168.1.60", receiver_lat=29.5, receiver_lon=-98.5))
    assert isinstance(e.source, BeastSource)
    src = e.source
    assert (src.host, src.port, src.receiver) == ("192.168.1.60", 30005, (29.5, -98.5))


def test_registry_half_receiver_location_disables() -> None:
    (e,) = build_sources(settings(beast_host="h", receiver_lat=29.5))
    assert not e.enabled and "RECEIVER_LON" in (e.disabled_reason or "")


def test_blank_receiver_env_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECEIVER_LAT", "")
    monkeypatch.setenv("RECEIVER_LON", " ")
    assert Settings(_env_file=None).receiver_location is None


def test_default_parsers_include_beast() -> None:
    parse = default_parsers()["beast"]
    assert list(parse(raw(RIDDLE_ODD, T0))) == []
    (obs,) = parse(raw(RIDDLE_EVEN, T0 + timedelta(seconds=1)))
    assert obs.source == "beast"


def test_rebase_shifts_only_received_at() -> None:
    msg = raw(RIDDLE_EVEN, T0)
    out = rebase_message(msg, timedelta(seconds=3600))
    assert out.received_at == T0 + timedelta(hours=1)
    assert out.payload == msg.payload and out.source == "beast"
    assert payload_time(msg) is None
