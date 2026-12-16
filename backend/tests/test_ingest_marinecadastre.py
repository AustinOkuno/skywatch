"""MarineCadastre (USCG NAIS) CSV import. Sample rows are real public-domain records
from ais-2026-09-30 (NOAA Office for Coastal Management, Marine Cadastre)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from skywatch.cli import main
from skywatch.ingest.base import RawMessage
from skywatch.ingest.marinecadastre import MarineCadastreParser, read_csv
from skywatch.models import KNOTS_TO_MPS, EntityKind
from skywatch.replay.rebase import payload_time, rebase_message
from skywatch.replay.recorder import read_recording

SAMPLE = Path(__file__).parent / "fixtures" / "ingest" / "marinecadastre_sample.csv"
TEXAS = (25.8, -97.6, 30.0, -93.5)


def test_read_csv_sorts_filters_and_keeps_rows_verbatim() -> None:
    msgs = list(read_csv(SAMPLE, bbox=TEXAS))
    assert [m.payload["mmsi"] for m in msgs] == [
        "368351530", "367601420", "538010118", "367468730", "367671160"
    ]  # fmt: skip
    assert msgs[0].received_at == datetime(2026, 9, 30, 0, 0, 4, tzinfo=UTC)
    assert msgs[2].payload["imo"] == "IMO9940978" and msgs[0].payload["imo"] == ""
    window = list(read_csv(SAMPLE, start=datetime(2026, 9, 30, 1, tzinfo=UTC),
                           end=datetime(2026, 9, 30, 3, tzinfo=UTC)))  # fmt: skip
    assert [m.payload["mmsi"] for m in window] == ["367601420", "538010118"]
    assert len(list(read_csv(SAMPLE))) == 6  # unparseable time row skipped


def test_parse_units_and_missing_values() -> None:
    p = MarineCadastreParser()
    by_mmsi = {o.entity_id: o for m in read_csv(SAMPLE) for o in p.parse(m)}
    tsubaki = by_mmsi["538010118"]
    assert tsubaki.kind is EntityKind.VESSEL and tsubaki.source == "marinecadastre"
    assert tsubaki.speed_mps == pytest.approx(11.7 * KNOTS_TO_MPS)
    assert tsubaki.heading_deg == 325 and tsubaki.callsign == "TSUBAKI"
    assert by_mmsi["367601420"].heading_deg == 73.9  # empty heading -> cog
    assert by_mmsi["999999999"].heading_deg == 10.0  # 511 = not available -> cog
    assert p.parse_errors == 0


def test_parse_errors_are_counted_not_raised() -> None:
    p = MarineCadastreParser()
    at = datetime(2026, 9, 30, tzinfo=UTC)
    assert list(p.parse(RawMessage("marinecadastre", at, "nope"))) == []
    row = {"mmsi": "1", "base_date_time": "2026-09-30 00:00:00", "latitude": "", "longitude": ""}
    assert list(p.parse(RawMessage("marinecadastre", at, row))) == []
    assert list(p.parse(RawMessage("marinecadastre", at, {**row, "latitude": "nan",
                                                          "longitude": "1"}))) == []  # fmt: skip
    assert p.parse_errors == 3


def test_old_column_names_are_accepted(tmp_path: Path) -> None:
    old = tmp_path / "old.csv"
    old.write_text("MMSI,BaseDateTime,LAT,LON,SOG,COG,Heading,VesselName\n"
                   "367000001,2023-01-01T00:00:04,29.7,-95.0,5.0,90.0,511,OLD STYLE\n")  # fmt: skip
    [msg] = list(read_csv(old))
    [obs] = list(MarineCadastreParser().parse(msg))
    assert obs.observed_at == datetime(2023, 1, 1, 0, 0, 4, tzinfo=UTC)
    assert obs.heading_deg == 90.0 and obs.callsign == "OLD STYLE"


def test_rebase_moves_payload_time_with_received_at() -> None:
    msg = next(read_csv(SAMPLE))
    out = rebase_message(msg, timedelta(days=77, seconds=3))
    assert payload_time(out) - payload_time(msg) == timedelta(days=77, seconds=3)  # type: ignore[operator]
    assert out.received_at - msg.received_at == timedelta(days=77, seconds=3)
    assert msg.payload["base_date_time"] == "2026-09-30 00:00:04"  # input not mutated


def test_cli_import(tmp_path: Path) -> None:
    out = tmp_path / "rec.jsonl"
    assert main(["import-marinecadastre", str(SAMPLE), "--out", str(out),
                 "--bbox", "25.8,-97.6,30.0,-93.5"]) == 0  # fmt: skip
    assert [m.source for m in read_recording(out)] == ["marinecadastre"] * 5
    assert main(["import-marinecadastre", str(tmp_path / "missing.csv"), "--out", "x"]) == 2
