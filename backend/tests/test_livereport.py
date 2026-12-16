import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from skywatch.cli import main
from skywatch.ingest.base import RawMessage
from skywatch.livereport import live_report, render_markdown
from skywatch.replay.recorder import read_recording

FIXTURES = Path(__file__).parent / "fixtures"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _poll(t: datetime, rows: list[list[object]], age_s: float = 2.0) -> RawMessage:
    return RawMessage(
        "opensky", t + timedelta(seconds=age_s), {"time": int(t.timestamp()), "states": rows}
    )


def _row(icao: str, t: datetime, lat: float, lon: float) -> list[object]:
    ts = int(t.timestamp())
    return [icao, "TEST1   ", "US", ts, ts, lon, lat, 3000.0, False, 200.0, 90.0, 0.0,
            None, 3000.0, None, False, 0, 0]  # fmt: skip


def test_track_hours_skip_gaps_and_data_age() -> None:
    msgs = []
    # One aircraft heard every 30 s for 10 minutes, silent for 20, then 10 more minutes.
    for i in range(21):
        t = T0 + timedelta(seconds=30 * i)
        msgs.append(_poll(t, [_row("abc123", t, 29.0, -98.0 + 0.0008 * i)]))
    for i in range(21):
        t = T0 + timedelta(minutes=30, seconds=30 * i)
        msgs.append(_poll(t, [_row("abc123", t, 29.0, -97.9 + 0.0008 * i)]))
    report = live_report(lambda: msgs)
    src = report["per_source"]["opensky"]
    assert src["tracks"] == 1 and src["observations"] == 42
    assert src["track_hours"] == pytest.approx(20 / 60, abs=0.01)  # the 20-minute gap is excluded
    assert src["data_age_s"]["p50"] == 2.0
    assert report["span_hours"] == pytest.approx(40 / 60, abs=0.01)


def test_fixture_report_counts_and_markdown() -> None:
    path = FIXTURES / "texas_sample.jsonl"
    report = live_report(lambda: read_recording(path))
    assert set(report["per_source"]) == {"opensky", "aisstream"}
    assert report["pipeline"]["duplicate"] > 0  # the fixture is messy on purpose
    assert report["track_hours"] > 0
    assert report["alarms"] == len(report["alarm_list"])
    assert report["alarms_per_track_hour"] == pytest.approx(
        report["alarms"] / report["track_hours"], rel=0.01
    )
    md = render_markdown(report, "skywatch live-report texas_sample.jsonl")
    assert "| opensky |" in md and "alarms per track-hour" in md
    assert live_report(lambda: read_recording(path)) == report  # deterministic


def test_empty_recording() -> None:
    report = live_report(lambda: [])
    assert report["alarms_per_track_hour"] is None and report["span_hours"] == 0
    assert "alarms per track-hour" in render_markdown(report, "x")


def test_cli_live_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "r.json"
    rc = main(["live-report", str(FIXTURES / "texas_sample.jsonl"), "--json", str(out)])
    assert rc == 0
    assert "Data age" in capsys.readouterr().out
    assert "alarm_list" in json.loads(out.read_text())
    assert main(["live-report", str(tmp_path / "missing.jsonl")]) == 2


def test_cli_live_report_time_slice(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # --start/--end split a recording by receive time (tune on one half, test on the
    # other); the two halves add up to the whole.
    rec = str(FIXTURES / "texas_sample.jsonl")
    mid = "2026-12-01T12:10:00+00:00"
    counts = []
    for extra in ([], ["--end", mid], ["--start", mid]):
        out = tmp_path / "r.json"
        assert main(["live-report", rec, "--json", str(out), *extra]) == 0
        counts.append(json.loads(out.read_text())["messages"])
    assert 0 < counts[1] < counts[0] and counts[1] + counts[2] == counts[0]
    assert f"--start {mid}" in capsys.readouterr().out
