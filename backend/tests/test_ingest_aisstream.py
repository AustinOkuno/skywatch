import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve

from skywatch.ingest.aisstream import AisStreamError, AisStreamSource, parse_ais_time
from skywatch.ingest.base import RawMessage
from skywatch.models import KNOTS_TO_MPS, EntityKind

FIXTURE = Path(__file__).parent / "fixtures" / "ingest" / "aisstream_messages.jsonl"
RECV = datetime(2026, 12, 1, 12, 0, 5, tzinfo=UTC)
BBOX = (25.8, -97.6, 30.0, -93.5)


def raw(payload: Any) -> RawMessage:
    return RawMessage(source="aisstream", received_at=RECV, payload=payload)


def fixture_msgs() -> list[RawMessage]:
    return [raw(json.loads(line)) for line in FIXTURE.read_text().splitlines() if line.strip()]


def test_parse_fixture_sequence() -> None:
    src = AisStreamSource("key", BBOX)
    results = [list(src.parse(m)) for m in fixture_msgs()]
    assert [len(r) for r in results] == [0, 1, 1, 0, 0, 0]
    assert src.parse_errors == 1  # only the "bad" latitude row

    a = results[1][0]
    assert a.kind is EntityKind.VESSEL
    assert a.entity_id == "367000001"
    assert a.track_key == "vessel:367000001"
    assert a.callsign == "MV EXAMPLE"  # remembered from ShipStaticData, '@' stripped
    assert a.speed_mps == pytest.approx(10.0 * KNOTS_TO_MPS)
    assert a.heading_deg == 181.5  # TrueHeading 511 -> Cog
    assert a.observed_at == datetime(2026, 12, 1, 12, 0, 0, 123456, tzinfo=UTC)
    assert a.received_at == RECV
    assert (a.lat, a.lon) == (27.82, -97.35)

    b = results[2][0]
    assert b.callsign == "SEA BREEZE"  # MetaData.ShipName fallback
    assert b.speed_mps is None  # Sog 102.3 = unavailable
    assert b.heading_deg == 90.0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "2026-12-01 12:00:00.123456789 +0000 UTC",
            datetime(2026, 12, 1, 12, 0, 0, 123456, tzinfo=UTC),
        ),
        ("2026-12-01 12:00:00 +0000 UTC", datetime(2026, 12, 1, 12, tzinfo=UTC)),
        ("2026-12-01T12:00:00.5Z", datetime(2026, 12, 1, 12, 0, 0, 500000, tzinfo=UTC)),
        ("2026-12-01 06:00:00.1 -0600 CST", datetime(2026, 12, 1, 12, 0, 0, 100000, tzinfo=UTC)),
        ("2026-12-01 17:30:00 +05:30", datetime(2026, 12, 1, 12, tzinfo=UTC)),
        ("2026-12-01 12:00:00", datetime(2026, 12, 1, 12, tzinfo=UTC)),
        ("2026-13-01 12:00:00 +0000 UTC", None),
        ("garbage", None),
        ("", None),
        (None, None),
        (1796126400, None),
    ],
)
def test_parse_ais_time(text: object, expected: datetime | None) -> None:
    got = parse_ais_time(text)
    assert got == expected
    if got is not None:
        assert got.tzinfo is not None


def test_bad_time_falls_back_to_received_at() -> None:
    src = AisStreamSource("key", BBOX)
    msg = fixture_msgs()[1]
    payload = json.loads(json.dumps(msg.payload))
    payload["MetaData"]["time_utc"] = "yesterday-ish"
    (obs,) = src.parse(raw(payload))
    assert obs.observed_at == RECV


def test_valid_heading_is_used_and_missing_body_counts_error() -> None:
    src = AisStreamSource("key", BBOX)
    payload = json.loads(json.dumps(fixture_msgs()[1].payload))
    payload["Message"]["PositionReport"]["TrueHeading"] = 175
    (obs,) = src.parse(raw(payload))
    assert obs.heading_deg == 175.0
    assert list(src.parse(raw("not json"))) == []
    assert list(src.parse(raw({"MessageType": "PositionReport"}))) == []
    assert src.parse_errors == 2


def test_name_cache_is_bounded() -> None:
    src = AisStreamSource("key", BBOX, max_names=2)
    for mmsi in ("1", "2", "3"):
        src.parse(
            raw(
                {
                    "MessageType": "ShipStaticData",
                    "MetaData": {"MMSI": int(mmsi)},
                    "Message": {"ShipStaticData": {"Name": f"SHIP {mmsi}"}},
                }
            )
        )
    assert src.known_name("1") is None
    assert src.known_name("3") == "SHIP 3"


async def test_stream_sends_subscription_and_yields_messages() -> None:
    received: list[Any] = []
    lines = FIXTURE.read_text().splitlines()

    async def handler(ws: ServerConnection) -> None:
        sub = await asyncio.wait_for(ws.recv(), timeout=3)
        received.append(json.loads(sub))
        await ws.send(lines[0].encode())  # aisstream sends binary frames
        await ws.send(lines[1])
        await ws.send("{not json")

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        src = AisStreamSource(
            "k3y",
            BBOX,
            url=f"ws://127.0.0.1:{port}",
            proxy=None,
            message_types=["PositionReport"],
            clock=lambda: RECV,
        )
        msgs = [m async for m in src.stream()]

    assert received == [
        {
            "APIKey": "k3y",
            "BoundingBoxes": [[[25.8, -97.6], [30.0, -93.5]]],
            "FilterMessageTypes": ["PositionReport"],
        }
    ]
    assert len(msgs) == 3
    assert msgs[0].payload["MessageType"] == "ShipStaticData"
    assert msgs[1].received_at == RECV
    assert msgs[2].payload == "{not json"


async def test_stream_raises_on_server_error() -> None:
    async def handler(ws: ServerConnection) -> None:
        await ws.recv()
        await ws.send(json.dumps({"error": "Api Key Is Not Valid"}))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        src = AisStreamSource("bad", BBOX, url=f"ws://127.0.0.1:{port}", proxy=None)
        with pytest.raises(AisStreamError, match="Api Key"):
            async for _ in src.stream():
                pass


async def test_stream_closes_on_oversized_frame() -> None:
    from websockets.exceptions import ConnectionClosedError

    from skywatch.ingest.aisstream import MAX_FRAME_BYTES

    async def handler(ws: ServerConnection) -> None:
        await ws.recv()
        await ws.send("x" * (MAX_FRAME_BYTES + 1))
        await asyncio.sleep(1)

    async with serve(handler, "127.0.0.1", 0, max_size=None) as server:
        port = server.sockets[0].getsockname()[1]
        src = AisStreamSource("k", BBOX, url=f"ws://127.0.0.1:{port}", proxy=None)
        with pytest.raises(ConnectionClosedError) as exc:
            async for _ in src.stream():
                pass
    assert exc.value.sent is not None and exc.value.sent.code == 1009


def test_overlong_ship_name_is_a_parse_error() -> None:
    src = AisStreamSource("k", BBOX)
    msg = {
        "MessageType": "PositionReport",
        "MetaData": {
            "MMSI": 367000001,
            "ShipName": "N" * 500,
            "latitude": 27.8,
            "longitude": -97.3,
            "time_utc": "2026-12-01 12:00:00 +0000 UTC",
        },
        "Message": {
            "PositionReport": {
                "Latitude": 27.8,
                "Longitude": -97.3,
                "Sog": 1.0,
                "Cog": 10.0,
                "TrueHeading": 10,
            }
        },
    }
    assert list(src.parse(raw(msg))) == []
    assert src.parse_errors == 1


def test_openwaters_subscription_confirmation_is_not_a_parse_error() -> None:
    """Real first frame from Open Waters (2026-12-16 probe): a control message with
    no MetaData, which was counted as a parse error ("missing MMSI")."""
    line = (FIXTURE.parent / "openwaters_control.jsonl").read_text().strip()
    src = AisStreamSource("", (25.8, -97.6, 30.0, -93.5), name="openwaters")
    msg = RawMessage("openwaters", datetime(2026, 12, 16, 1, 23, tzinfo=UTC), json.loads(line))
    assert list(src.parse(msg)) == []
    assert src.parse_errors == 0
    # A position report that really lacks its MMSI is still an error.
    bad = RawMessage("openwaters", msg.received_at, {"MessageType": "PositionReport"})
    assert list(src.parse(bad)) == [] and src.parse_errors == 1
