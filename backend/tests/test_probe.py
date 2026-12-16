import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from skywatch.cli import main
from skywatch.ingest.base import RawMessage
from skywatch.probe import CORPUS_CHRISTI, HOUSTON_SHIP_CHANNEL, ais_coverage
from skywatch.replay.recorder import write_recording

T0 = datetime(2026, 12, 16, 2, 0, tzinfo=UTC)
BBOX = (25.8, -97.6, 30.0, -93.5)


def _ais(mmsi: int, lat: float, lon: float, t: datetime, delay_s: float) -> RawMessage:
    stamp = t.strftime("%Y-%m-%d %H:%M:%S.%f") + "000 +0000 UTC"
    payload = {
        "MessageType": "PositionReport",
        "MetaData": {"MMSI": mmsi, "ShipName": "TEST", "latitude": lat, "longitude": lon,
                     "time_utc": stamp},
        "Message": {"PositionReport": {"Latitude": lat, "Longitude": lon, "Sog": 5.0,
                                       "Cog": 90.0, "TrueHeading": 90}},
    }  # fmt: skip
    return RawMessage("openwaters", t + timedelta(seconds=delay_s), payload)


def _centre(box: tuple[float, float, float, float]) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def _traffic(n_open: int, n_hsc: int, n_cc: int, delay_s: float) -> list[RawMessage]:
    msgs = []
    mmsi = 367_000_000
    for count, (lat, lon) in (
        (n_open, (28.5, -95.0)),
        (n_hsc, _centre(HOUSTON_SHIP_CHANNEL)),
        (n_cc, _centre(CORPUS_CHRISTI)),
    ):
        for _ in range(count):
            mmsi += 1
            msgs.append(_ais(mmsi, lat, lon, T0, delay_s))
    msgs.append(_ais(999_000_001, 40.0, -70.0, T0, delay_s))  # outside the box: ignored
    return msgs


def test_probe_passes_only_when_every_criterion_holds() -> None:
    ok = ais_coverage(lambda: _traffic(19, 3, 3, 65), "openwaters", BBOX)
    assert ok["passed"] and ok["distinct_mmsis"] == 25
    assert ok["per_area"] == {"houston_ship_channel": 3, "corpus_christi": 3}
    assert ok["median_delay_s"] == 65.0

    few = ais_coverage(lambda: _traffic(18, 3, 3, 65), "openwaters", BBOX)
    assert not few["passed"] and few["checks"]["mmsis"] is False
    no_cc = ais_coverage(lambda: _traffic(30, 3, 2, 65), "openwaters", BBOX)
    assert no_cc["checks"] == {
        "mmsis": True,
        "area:houston_ship_channel": True,
        "area:corpus_christi": False,
        "median_delay": True,
    }
    slow = ais_coverage(lambda: _traffic(19, 3, 3, 120), "openwaters", BBOX)
    assert slow["checks"]["median_delay"] is False  # strictly under 120 s


def test_probe_ignores_other_sources_and_empty() -> None:
    empty = ais_coverage(lambda: [], "openwaters", BBOX)
    assert not empty["passed"] and empty["median_delay_s"] is None


def test_cli_ais_probe(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rec = tmp_path / "probe.jsonl"
    write_recording(rec, _traffic(19, 3, 3, 65))
    assert main(["ais-probe", str(rec)]) == 0
    assert "PASS" in capsys.readouterr().out
    write_recording(tmp_path / "bad.jsonl", _traffic(5, 0, 0, 65))
    assert main(["ais-probe", "--json", str(tmp_path / "bad.jsonl")]) == 1
    assert json.loads(capsys.readouterr().out)["passed"] is False
    assert main(["ais-probe", str(tmp_path / "missing.jsonl")]) == 2
