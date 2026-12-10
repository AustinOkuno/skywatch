"""Property tests: replay rebase round trip and payload-time shift per source."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from skywatch.ingest.base import RawMessage
from skywatch.replay.rebase import payload_time, rebase_message

times = st.datetimes(
    min_value=datetime(2001, 1, 1), max_value=datetime(2090, 1, 1), timezones=st.just(UTC)
)
shifts = st.integers(-10 * 365 * 86400, 10 * 365 * 86400).map(lambda s: timedelta(seconds=s))


@st.composite
def opensky(draw: st.DrawFn) -> RawMessage:
    t = draw(times).replace(microsecond=0)
    e = int(t.timestamp())
    states: list[list[Any]] = []
    for _ in range(draw(st.integers(0, 3))):
        tp = draw(st.one_of(st.none(), st.integers(e - 60, e)))
        states.append(["abc123", "SWA1", "US", tp, e - 1, -98.4, 29.5, 3000.0, False, 120.0])
    empty: list[list[Any]] | None = draw(st.sampled_from([None, []]))
    payload = {"time": e, "states": states or empty}
    return RawMessage("opensky", t + timedelta(seconds=1), payload)


@st.composite
def ais(draw: st.DrawFn) -> RawMessage:
    t = draw(times)
    frac = draw(st.text("0123456789", min_size=0, max_size=9))
    stamp = t.strftime("%Y-%m-%d %H:%M:%S") + (f".{frac}" if frac else "") + " +0000 UTC"
    ts = draw(st.integers(0, 63))
    payload = {
        "MessageType": "PositionReport",
        "MetaData": {"MMSI": 367000001, "time_utc": stamp},
        "Message": {"PositionReport": {"Timestamp": ts, "Latitude": 29.0}},
    }
    return RawMessage("aisstream", t, payload)


@st.composite
def sbs(draw: st.DrawFn) -> RawMessage:
    t = draw(times)
    ms = f"{t.microsecond // 1000:03d}"
    d, hms = t.strftime("%Y/%m/%d"), t.strftime("%H:%M:%S")
    end = draw(st.sampled_from(["", "\n", "\r\n"]))
    line = f"MSG,3,1,1,A1B2C3,1,{d},{hms}.{ms},{d},{hms}.{ms},,10975,,,29.5,-98.4,,,0,0,0,0{end}"
    return RawMessage("sbs", t, line)


messages = st.one_of(opensky(), ais(), sbs())


@given(messages, shifts)
def test_rebase_round_trip_is_identity(msg: RawMessage, shift: timedelta) -> None:
    there = rebase_message(msg, shift)
    back = rebase_message(there, -shift)
    assert back == msg


@given(messages, shifts)
def test_rebase_moves_payload_time_and_received_at_by_shift(
    msg: RawMessage, shift: timedelta
) -> None:
    out = rebase_message(msg, shift)
    assert out.received_at - msg.received_at == shift
    before, after = payload_time(msg), payload_time(out)
    assert before is not None and after is not None
    assert after - before == shift


@given(ais(), shifts)
def test_ais_second_of_minute_tracks_shift(msg: RawMessage, shift: timedelta) -> None:
    ts = msg.payload["Message"]["PositionReport"]["Timestamp"]
    out = rebase_message(msg, shift).payload["Message"]["PositionReport"]["Timestamp"]
    if ts >= 60:  # 60-63 are "not available" codes
        assert out == ts
    else:
        assert out == (ts + int(shift.total_seconds())) % 60
