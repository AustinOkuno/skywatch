from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from skywatch.ingest.base import RawMessage
from skywatch.replay.recorder import (
    ReadStats,
    Recorder,
    decode_line,
    encode_message,
    read_recording,
    write_recording,
)

FIXTURES = Path(__file__).parent / "fixtures"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def msg(i: int, source: str = "opensky", at: datetime | None = None) -> RawMessage:
    return RawMessage(
        source=source,
        received_at=at or T0 + timedelta(seconds=i),
        payload={"time": 1_796_126_400 + i, "states": [["abc123", "SWA1   ", i]]},
    )


def test_encode_decode_round_trip() -> None:
    m = RawMessage("sbs", T0 + timedelta(microseconds=123456), "MSG,3,1,1,ABC123,1")
    assert decode_line(encode_message(m)) == m


def test_encode_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError):
        encode_message(RawMessage("x", datetime(2026, 1, 1), {}))


def test_decode_normalises_offset_to_utc() -> None:
    line = '{"source":"x","received_at":"2026-12-01T07:00:00-05:00","payload":1}'
    m = decode_line(line)
    assert m.received_at == T0 and m.received_at.tzinfo == UTC


@pytest.mark.parametrize(
    "line",
    [
        "not json",
        "[1,2]",
        '{"received_at":"2026-12-01T12:00:00+00:00","payload":1}',
        '{"source":"x","payload":1}',
        '{"source":"x","received_at":"2026-12-01T12:00:00+00:00"}',
        '{"source":"x","received_at":"2026-12-01T12:00:00","payload":1}',
        '{"source":"x","received_at":"yesterday","payload":1}',
    ],
)
def test_decode_rejects_malformed(line: str) -> None:
    with pytest.raises(ValueError):
        decode_line(line)


async def test_recorder_round_trip_as_async_callback(tmp_path: Path) -> None:
    msgs = [msg(i) for i in range(5)]
    with Recorder(tmp_path) as rec:
        for m in msgs:
            await rec(m)
        # flushed after every line: readable before close
        assert list(read_recording(tmp_path)) == msgs
    assert rec.messages_written == 5
    assert len(rec.files_written) == 1


def test_rotation_by_hour(tmp_path: Path) -> None:
    times = [T0, T0 + timedelta(minutes=59), T0 + timedelta(hours=1), T0 + timedelta(hours=2)]
    with Recorder(tmp_path, prefix="rec") as rec:
        for i, t in enumerate(times):
            rec.write(msg(i, at=t))
    names = [p.name for p in rec.files_written]
    assert names == [
        "rec-20261201T12Z-000.jsonl",
        "rec-20261201T13Z-000.jsonl",
        "rec-20261201T14Z-000.jsonl",
    ]
    assert [m.received_at for m in read_recording(tmp_path)] == times


def test_rotation_by_size(tmp_path: Path) -> None:
    line_len = len(encode_message(msg(0)))
    with Recorder(tmp_path, rotate_by="none", max_bytes=line_len * 3) as rec:
        for i in range(10):
            rec.write(msg(i))
    assert len(rec.files_written) == 4  # 3 + 3 + 3 + 1
    assert all(p.stat().st_size <= line_len * 3 for p in rec.files_written)
    assert [m.received_at for m in read_recording(tmp_path)] == [
        msg(i).received_at for i in range(10)
    ]


def test_restart_never_appends_to_truncated_file(tmp_path: Path) -> None:
    with Recorder(tmp_path, prefix="r") as rec:
        rec.write(msg(0))
    first = rec.files_written[0]
    with first.open("ab") as fh:  # simulate a crash mid-write
        fh.write(encode_message(msg(1))[:20])
    with Recorder(tmp_path, prefix="r") as rec2:
        rec2.write(msg(2))
    assert rec2.files_written[0] != first
    stats = ReadStats()
    got = list(read_recording(tmp_path, stats))
    assert [m.received_at for m in got] == [msg(0).received_at, msg(2).received_at]
    assert stats.truncated == 1 and stats.corrupt == 0


def test_read_small_fixture_tolerates_truncated_and_corrupt() -> None:
    stats = ReadStats()
    got = list(read_recording(FIXTURES / "replay" / "small.jsonl", stats))
    assert stats.messages == len(got) == 10
    assert stats.corrupt == 1
    assert stats.truncated == 1
    assert {m.source for m in got} == {"opensky", "aisstream", "sbs"}
    assert all(m.received_at.tzinfo == UTC for m in got)


def test_complete_final_line_without_newline_is_accepted(tmp_path: Path) -> None:
    p = tmp_path / "x.jsonl"
    p.write_bytes(encode_message(msg(0)) + encode_message(msg(1)).rstrip(b"\n"))
    stats = ReadStats()
    assert len(list(read_recording(p, stats))) == 2
    assert stats.truncated == 0


def test_write_recording(tmp_path: Path) -> None:
    p = tmp_path / "out.jsonl"
    assert write_recording(p, [msg(0), msg(1)]) == 2
    assert list(read_recording(p)) == [msg(0), msg(1)]
