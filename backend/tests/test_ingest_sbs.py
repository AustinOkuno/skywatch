import asyncio
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from skywatch.ingest.base import RawMessage
from skywatch.ingest.sbs import SbsSource
from skywatch.models import FEET_TO_M, FPM_TO_MPS, KNOTS_TO_MPS, Observation

FIXTURE = Path(__file__).parent / "fixtures" / "ingest" / "sbs_session.txt"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def lines() -> list[str]:
    return [line for line in FIXTURE.read_text().splitlines() if line.strip()]


def raw(line: str, t: datetime) -> RawMessage:
    return RawMessage(source="sbs", received_at=t, payload=line)


def test_merges_partial_messages() -> None:
    src = SbsSource("localhost")
    out: list[Observation] = []
    for i, line in enumerate(lines()):
        out.extend(src.parse(raw(line, T0 + timedelta(milliseconds=100 * i))))
    assert [o.entity_id for o in out] == ["a1b2c3", "b2c3d4", "a1b2c3"]
    assert src.parse_errors == 2  # 'abc' altitude, truncated line

    first = out[0]
    assert first.callsign == "SWA1234"  # from MSG,1
    assert first.speed_mps == pytest.approx(250 * KNOTS_TO_MPS)  # from MSG,4
    assert first.heading_deg == 90.5
    assert first.vertical_rate_mps == pytest.approx(-640 * FPM_TO_MPS)
    assert first.altitude_m == pytest.approx(10000 * FEET_TO_M)
    assert (first.lat, first.lon) == (29.5, -98.4)
    assert first.on_ground is False
    assert first.observed_at == T0 + timedelta(milliseconds=200)
    assert first.observed_at.tzinfo is not None

    ground = out[1]
    assert ground.on_ground is True  # dump1090 writes -1
    assert ground.callsign is None
    assert ground.speed_mps is None

    later = out[2]
    assert later.altitude_m == pytest.approx(10100 * FEET_TO_M)  # MSG,5 update
    assert later.callsign == "SWA1234"
    assert (later.lat, later.lon) == (29.51, -98.41)


VEL = "MSG,4,1,1,{hex},1,,,,,,,300,10,,,0,,,,,0"
POS = "MSG,3,1,1,{hex},1,,,,,,5000,,,29.0,-98.0,,,0,0,0,0"


def test_state_expires_after_ttl() -> None:
    src = SbsSource("localhost", state_ttl_s=10)
    src.parse(raw(VEL.format(hex="ABC123"), T0))
    (obs,) = src.parse(raw(POS.format(hex="ABC123"), T0 + timedelta(seconds=5)))
    assert obs.speed_mps is not None
    (obs,) = src.parse(raw(POS.format(hex="ABC123"), T0 + timedelta(seconds=16)))
    assert obs.speed_mps is None  # velocity expired with the old entry
    src.parse(raw(POS.format(hex="DEF456"), T0 + timedelta(seconds=40)))
    assert src.tracked == 1


def test_state_is_bounded() -> None:
    src = SbsSource("localhost", max_aircraft=2)
    for i, hexid in enumerate(["AAAAAA", "BBBBBB", "CCCCCC"]):
        src.parse(raw(VEL.format(hex=hexid), T0 + timedelta(seconds=i)))
    assert src.tracked == 2
    (obs,) = src.parse(raw(POS.format(hex="AAAAAA"), T0 + timedelta(seconds=3)))
    assert obs.speed_mps is None  # oldest entry was evicted


def test_non_string_payload_counts_error() -> None:
    src = SbsSource("localhost")
    assert list(src.parse(raw(42, T0))) == []  # type: ignore[arg-type]
    assert list(src.parse(raw("MSG,3,1,1,,1,,,,,,5000,,,29.0,-98.0,,,0,0,0,0", T0))) == []
    assert list(src.parse(raw("MSG,3,1,1,AB12CD,1,,,,,,,,,29.0,,,,0,0,0,0", T0))) == []
    assert src.parse_errors == 3


async def test_stream_reads_lines_from_tcp() -> None:
    payload = ("\r\n".join(lines()) + "\r\n\r\n").encode()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(payload)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        src = SbsSource("127.0.0.1", port, clock=lambda: T0)
        msgs = [m async for m in src.stream()]
    assert [m.payload for m in msgs] == lines()
    assert all(m.received_at == T0 and m.source == "sbs" for m in msgs)


async def test_stream_idle_timeout() -> None:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(0.2)
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        src = SbsSource("127.0.0.1", port, idle_timeout_s=0.05)
        with pytest.raises(TimeoutError):
            async for _ in src.stream():
                pass


def test_nan_field_counts_as_parse_error_and_keeps_state_clean() -> None:
    """float() accepts "nan": it used to become a NaN altitude in the merged
    state and then a bare NaN (invalid JSON) on the WebSocket."""
    src = SbsSource("x")
    bad = "MSG,3,1,1,ABC123,1,,,,,,nan,,,29.5,-98.4,,,0,0,0,0"
    assert list(src.parse(raw(bad, T0))) == [] and src.parse_errors == 1
    (obs,) = src.parse(raw(POS.format(hex="ABC123"), T0 + timedelta(seconds=1)))
    assert obs.altitude_m is not None and math.isfinite(obs.altitude_m)


async def test_stream_skips_oversized_lines_without_buffering_them() -> None:
    good = lines()[0]
    payload = ("x" * 50_000 + "\n" + good + "\n").encode()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(payload)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        src = SbsSource("127.0.0.1", port, clock=lambda: T0)
        msgs = [m async for m in src.stream()]
    assert [m.payload for m in msgs] == [good]
    assert src.oversized_lines >= 1


def test_overlong_line_and_callsign_are_parse_errors() -> None:
    src = SbsSource("x")
    long_line = "MSG,3,1,1,ABC123,1,,,,," + "A" * 2000 + ",1000,,,29.5,-98.5,,,,,,0"
    assert list(src.parse(raw(long_line, T0))) == []
    huge_callsign = "MSG,3,1,1,ABC123,1,,,,," + "A" * 100 + ",1000,,,29.5,-98.5,,,,,,0"
    assert list(src.parse(raw(huge_callsign, T0))) == []
    assert src.parse_errors == 2
