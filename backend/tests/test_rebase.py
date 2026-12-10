import copy
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from skywatch.ingest.base import RawMessage
from skywatch.replay.rebase import payload_time, rebase_message, shift_ais_time

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
E0 = int(T0.timestamp())
SHIFT = timedelta(days=9, hours=3, seconds=17)
S = int(SHIFT.total_seconds())


def opensky() -> RawMessage:
    payload: dict[str, Any] = {
        "time": E0 + 10,
        "states": [
            ["abc123", "SWA1    ", "United States", E0 + 8, E0 + 9, -98.4, 29.5, 3000.0,
             False, 120.0, 90.0, 0.0, None, 3050.0, "1200", False, 0, 4],
            ["def456", "", "United States", None, E0 + 5, None, None, None,
             True, 0.0, 0.0, None, None, None, None, False, 0, 0],
        ],
    }  # fmt: skip
    return RawMessage("opensky", T0 + timedelta(seconds=11), payload)


def ais() -> RawMessage:
    payload = {
        "MessageType": "PositionReport",
        "MetaData": {"MMSI": 367000001, "ShipName": "X", "latitude": 29.0, "longitude": -94.0,
                     "time_utc": "2026-12-01 12:00:58.123456789 +0000 UTC"},
        "Message": {"PositionReport": {"Latitude": 29.0, "Longitude": -94.0, "Sog": 10.0,
                                       "Cog": 90.0, "TrueHeading": 511, "Timestamp": 58,
                                       "UserID": 367000001}},
    }  # fmt: skip
    return RawMessage("aisstream", T0 + timedelta(seconds=59), payload)


def sbs(line_end: str = "") -> RawMessage:
    line = (
        "MSG,3,1,1,A1B2C3,1,2026/12/01,23:59:59.123,2026/12/01,23:59:59.150,"
        ",10975,,,29.5,-98.4,,,0,0,0,0" + line_end
    )
    return RawMessage("sbs", T0, line)


def test_opensky_rebase_shifts_all_epoch_fields() -> None:
    m = opensky()
    before = copy.deepcopy(m.payload)
    out = rebase_message(m, SHIFT)
    assert m.payload == before  # input untouched
    assert out.received_at == m.received_at + SHIFT
    assert out.payload["time"] == E0 + 10 + S
    s0, s1 = out.payload["states"]
    assert (s0[3], s0[4]) == (E0 + 8 + S, E0 + 9 + S)
    assert (s1[3], s1[4]) == (None, E0 + 5 + S)
    assert isinstance(s0[3], int)
    assert s0[5:] == before["states"][0][5:]
    # consistent: payload time minus received_at unchanged
    assert payload_time(out) - out.received_at == payload_time(m) - m.received_at  # type: ignore[operator]


def test_opensky_rebase_with_null_states() -> None:
    m = RawMessage("opensky", T0, {"time": E0, "states": None})
    assert rebase_message(m, SHIFT).payload == {"time": E0 + S, "states": None}


def test_aisstream_rebase_time_utc_and_timestamp() -> None:
    m = ais()
    out = rebase_message(m, SHIFT)
    meta = out.payload["MetaData"]
    assert meta["time_utc"] == "2026-12-10 15:01:15.123456789 +0000 UTC"
    assert out.payload["Message"]["PositionReport"]["Timestamp"] == (58 + S) % 60 == 15
    assert payload_time(out) == payload_time(m) + SHIFT  # type: ignore[operator]
    assert m.payload["MetaData"]["time_utc"].startswith("2026-12-01")


def test_aisstream_timestamp_not_available_codes_untouched() -> None:
    m = ais()
    m.payload["Message"]["PositionReport"]["Timestamp"] = 60
    assert rebase_message(m, SHIFT).payload["Message"]["PositionReport"]["Timestamp"] == 60


def test_shift_ais_time_without_fraction() -> None:
    assert shift_ais_time("2026-12-31 23:59:59 +0000 UTC", 2) == "2027-01-01 00:00:01 +0000 UTC"


@pytest.mark.parametrize("line_end", ["", "\r\n"])
def test_sbs_rebase_both_timestamp_pairs(line_end: str) -> None:
    out = rebase_message(sbs(line_end), timedelta(seconds=1))
    fields = out.payload.rstrip("\r\n").split(",")
    assert fields[6:10] == ["2026/12/02", "00:00:00.123", "2026/12/02", "00:00:00.150"]
    assert out.payload.endswith(line_end)
    assert fields[:6] == sbs().payload.split(",")[:6]


def test_unknown_source_only_shifts_received_at() -> None:
    m = RawMessage("other", T0, {"time": 5})
    out = rebase_message(m, SHIFT)
    assert out.payload == {"time": 5} and out.received_at == T0 + SHIFT


@pytest.mark.parametrize(
    "m",
    [
        RawMessage("opensky", T0, "garbage"),
        RawMessage("aisstream", T0, {"MetaData": {"time_utc": "yesterday"}}),
        RawMessage("sbs", T0, {"not": "a string"}),
        RawMessage("sbs", T0, "MSG,3,1,1,X,1,bad,date,x,y,"),
    ],
)
def test_malformed_payload_never_raises(m: RawMessage) -> None:
    out = rebase_message(m, SHIFT)
    assert out.payload == m.payload
    assert out.received_at == T0 + SHIFT


def test_fractional_shift_rejected() -> None:
    with pytest.raises(ValueError):
        rebase_message(opensky(), timedelta(seconds=1.5))


def test_payload_time_per_source() -> None:
    assert payload_time(opensky()) == T0 + timedelta(seconds=10)
    assert payload_time(ais()) == T0 + timedelta(seconds=58, microseconds=123456)
    assert payload_time(sbs()) == datetime(2026, 12, 1, 23, 59, 59, 123000, tzinfo=UTC)
    assert payload_time(RawMessage("x", T0, {})) is None
