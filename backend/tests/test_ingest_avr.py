import asyncio
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from skywatch.config import Settings
from skywatch.geo import haversine_m
from skywatch.ingest.avr import AvrSource, parse_avr_line
from skywatch.ingest.base import RawMessage
from skywatch.ingest.beast import BeastSource
from skywatch.ingest.registry import build_sources, default_parsers
from skywatch.models import FEET_TO_M, Observation
from skywatch.replay.rebase import payload_time, rebase_message
from skywatch.replay.recorder import write_recording
from skywatch.replay.source import ReplaySource
from tests.avr_helpers import FIXTURE, JUNK, RIDDLE_IDENT, SHORT_DF11, Line, build_capture
from tests.beast_helpers import FLEET

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SAN_ANTONIO = (29.5341, -98.4698)  # public reference point, not a real receiver
RIDDLE_EVEN = "8D40621D58C382D690C8AC2863A7"
RIDDLE_ODD = "8D40621D58C386435CC412692AD6"


def capture() -> tuple[bytes, list[Line]]:
    data = FIXTURE.read_bytes()
    built, lines = build_capture()
    assert data == built, "fixture is stale: run `python -m tests.avr_helpers`"
    return data, lines


def raw(line: str, t: datetime = T0) -> RawMessage:
    return RawMessage(source="avr", received_at=t, payload=line)


# ------------------------------------------------------------------ lines


def test_parse_plain_line() -> None:
    f = parse_avr_line(f"*{RIDDLE_IDENT};")
    assert f.data.hex().upper() == RIDDLE_IDENT and f.mlat_ticks is None


def test_parse_mlat_line_and_whitespace() -> None:
    f = parse_avr_line(f"  @0000003A5B1C{RIDDLE_IDENT};\r\n")
    assert f.data == bytes.fromhex(RIDDLE_IDENT) and f.mlat_ticks == 0x3A5B1C


def test_parse_short_and_lowercase() -> None:
    assert parse_avr_line(f"*{SHORT_DF11.lower()};").data == bytes.fromhex(SHORT_DF11)


@pytest.mark.parametrize(
    "line",
    [*JUNK, "", "*;", "@;", f"* {RIDDLE_IDENT};", f"*{RIDDLE_IDENT};;", f"*{RIDDLE_IDENT}00;"],
)
def test_parse_rejects_malformed(line: str) -> None:
    with pytest.raises(ValueError):
        parse_avr_line(line)


def test_fullwidth_digits_are_not_hex() -> None:
    # str.isdigit() / \d would accept these; the frame regex must not.
    with pytest.raises(ValueError):
        parse_avr_line("*" + "８" * 28 + ";")


# ------------------------------------------------------------------ parse


def run_capture(src: AvrSource) -> list[tuple[Line, Observation]]:
    _, lines = capture()
    out = []
    for ln in lines:
        for obs in src.parse(raw(ln.text, T0 + timedelta(seconds=ln.t))):
            out.append((ln, obs))
    return out


def test_round_trip_positions_within_5m_of_truth() -> None:
    src = AvrSource("replay")
    pairs = run_capture(src)
    _, lines = capture()
    positions = [ln for ln in lines if ln.event is not None and ln.event.kind == "position"]
    assert len(pairs) == len(positions) - len(FLEET)  # first frame waits for a pair
    # JUNK lines (all of them, 6) and the corrupted-CRC frame.
    assert src.parse_errors == len(JUNK) + 1
    for ln, obs in pairs:
        ev = ln.event
        assert ev is not None and ev.lat is not None and ev.lon is not None
        assert obs.entity_id == ev.icao and obs.source == "avr"
        assert haversine_m(ev.lat, ev.lon, obs.lat, obs.lon) < 5.0
        assert obs.altitude_m == pytest.approx(ev.alt_m)
    last = {o.entity_id: o for _, o in pairs}
    assert {k: o.callsign for k, o in last.items()} == {a.icao: a.callsign for a in FLEET}


def test_same_observations_as_beast_for_same_frames() -> None:
    _, lines = capture()
    avr = AvrSource("replay", receiver=SAN_ANTONIO)
    beast = BeastSource("replay", receiver=SAN_ANTONIO)
    for ln in lines:
        if ln.event is None:
            continue
        t = T0 + timedelta(seconds=ln.t)
        got_avr = list(avr.parse(raw(ln.text, t)))
        payload = {"hex": ln.event.frame.hex(), "signal": 1}
        got_beast = list(beast.parse(RawMessage("beast", t, payload)))
        assert [o.model_copy(update={"source": "beast"}) for o in got_avr] == got_beast


def test_riddle_pair_with_mlat_prefix() -> None:
    src = AvrSource("replay")
    assert list(src.parse(raw(f"@000000000001{RIDDLE_ODD};"))) == []
    (obs,) = src.parse(raw(f"*{RIDDLE_EVEN};", T0 + timedelta(seconds=1)))
    assert (obs.lat, obs.lon) == pytest.approx((52.25720, 3.91937), abs=1e-5)
    assert obs.altitude_m == pytest.approx(38000 * FEET_TO_M)


def test_short_frames_and_comm_b_are_not_errors() -> None:
    src = AvrSource("replay")
    assert list(src.parse(raw(f"*{SHORT_DF11};"))) == []
    assert list(src.parse(raw("*A0001838CA3E51F0A8000047A6B3;"))) == []  # DF20
    assert src.parse_errors == 0 and src.tracked == 0


@pytest.mark.parametrize("payload", [None, 42, {"hex": RIDDLE_IDENT}, ["*"], "MSG,3,,"])
def test_bad_payloads_count_errors(payload: object) -> None:
    src = AvrSource("replay")
    assert list(src.parse(RawMessage("avr", T0, payload))) == []
    assert src.parse_errors == 1


@given(st.text(max_size=80))
def test_garbage_text_never_raises(line: str) -> None:
    src = AvrSource("replay", receiver=SAN_ANTONIO)
    assert list(src.parse(raw(line))) == []


_hexdigits = st.text(alphabet="0123456789abcdefABCDEF", min_size=0, max_size=40)


@given(
    prefix=st.sampled_from(["*", "@", "@000000000000", ""]),
    body=_hexdigits,
    end=st.sampled_from([";", "", ";\r\n", ";;"]),
)
def test_near_valid_lines_never_raise(prefix: str, body: str, end: str) -> None:
    src = AvrSource("replay", receiver=SAN_ANTONIO)
    out = list(src.parse(raw(prefix + body + end)))
    for obs in out:  # a random frame can pass CRC (1 in 2^24): must still be sane
        assert -90 <= obs.lat <= 90 and -180 <= obs.lon <= 180


@given(st.lists(st.binary(min_size=14, max_size=14), max_size=20))
def test_random_long_frames_never_raise(frames: list[bytes]) -> None:
    src = AvrSource("replay", receiver=SAN_ANTONIO)
    for i, f in enumerate(frames):
        src.parse(raw(f"*{f.hex()};", T0 + timedelta(seconds=i)))
    assert src.parse_errors <= len(frames)


# ------------------------------------------------------------------ stream


async def serve(data: bytes, chunk_seed: int) -> tuple[asyncio.Server, int]:
    rng = random.Random(chunk_seed)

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
    return server, server.sockets[0].getsockname()[1]


async def test_stream_over_tcp_skips_short_frames() -> None:
    data, lines = capture()
    server, port = await serve(data, 3)
    async with server:
        src = AvrSource("127.0.0.1", port, clock=lambda: T0)
        msgs = [m async for m in src.stream()]
    short = [ln for ln in lines if SHORT_DF11 in ln.text]
    assert src.short_frames == len(short)
    assert [m.payload for m in msgs] == [ln.text for ln in lines if ln not in short]
    assert all(m.source == "avr" and m.received_at == T0 for m in msgs)


async def test_stream_survives_oversize_line() -> None:
    data = b"*" + b"A" * 5000 + b";\n" + f"*{RIDDLE_IDENT};\n".encode()
    server, port = await serve(data, 1)
    async with server:
        src = AvrSource("127.0.0.1", port)
        msgs = [m async for m in src.stream()]
    assert src.oversize_lines >= 1
    assert msgs[-1].payload == f"*{RIDDLE_IDENT};"


async def test_stream_idle_timeout() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(0.2)
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        src = AvrSource("127.0.0.1", port, idle_timeout_s=0.05)
        with pytest.raises(TimeoutError):
            async for _ in src.stream():
                pass


# ------------------------------------------------------- config / registry


def settings(**kw: object) -> Settings:
    base: dict[str, object] = dict(_env_file=None, skywatch_sources="avr")
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


def test_registry_disabled_without_host() -> None:
    (e,) = build_sources(settings(avr_host=""))
    assert not e.enabled and "AVR_HOST" in (e.disabled_reason or "")


def test_registry_builds_avr_source() -> None:
    (e,) = build_sources(settings(avr_host="10.0.0.9", receiver_lat=29.5, receiver_lon=-98.5))
    assert isinstance(e.source, AvrSource)
    assert (e.source.host, e.source.port, e.source.receiver) == ("10.0.0.9", 30002, (29.5, -98.5))
    assert e.source.name == "avr"


def test_default_parsers_include_avr() -> None:
    parse = default_parsers()["avr"]
    assert list(parse(raw(f"*{RIDDLE_ODD};"))) == []
    (obs,) = parse(raw(f"*{RIDDLE_EVEN};", T0 + timedelta(seconds=1)))
    assert obs.source == "avr"


def test_rebase_shifts_only_received_at() -> None:
    msg = raw(f"@000000000001{RIDDLE_EVEN};")
    out = rebase_message(msg, timedelta(seconds=60))
    assert out.received_at == T0 + timedelta(seconds=60) and out.payload == msg.payload
    assert payload_time(msg) is None


async def test_record_then_replay_gives_same_observations(tmp_path: Path) -> None:
    _, lines = capture()
    msgs = [raw(ln.text, T0 + timedelta(seconds=ln.t)) for ln in lines]
    path = tmp_path / "avr.jsonl"
    write_recording(path, msgs)
    replay = ReplaySource(path, default_parsers(), speed=0)
    replayed = [o async for m in replay.stream() for o in replay.parse(m)]
    live = AvrSource("replay")
    expected = [o for m in msgs for o in live.parse(m)]
    assert replayed == expected and len(expected) > 20
