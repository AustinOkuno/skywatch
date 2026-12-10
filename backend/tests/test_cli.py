import json
from pathlib import Path

import pytest

from skywatch.cli import build_parser, main, recording_info
from skywatch.replay.recorder import read_recording

FIXTURES = Path(__file__).parent / "fixtures"


def test_simulate_writes_recording_and_truth(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "sim.jsonl"
    truth = tmp_path / "truth.jsonl"
    rc = main(
        ["simulate", "--minutes", "2", "--seed", "1", "--aircraft", "3", "--vessels", "2",
         "--messy", "--out", str(out), "--truth", str(truth)]
    )  # fmt: skip
    assert rc == 0
    msgs = list(read_recording(out))
    assert msgs and {m.source for m in msgs} <= {"opensky", "aisstream"}
    first = json.loads(truth.read_text().splitlines()[0])
    assert {"source", "entity_id", "observed_at", "lat", "lon"} <= set(first)
    assert "wrote" in capsys.readouterr().out


def test_replay_info_small_fixture(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["replay-info", str(FIXTURES / "replay" / "small.jsonl")]) == 0
    text = capsys.readouterr().out
    assert "messages: 10" in text and "truncated: 1" in text and "corrupt lines: 1" in text


def test_replay_info_json_reports_gaps(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["replay-info", "--json", str(FIXTURES / "texas_sample.jsonl")]) == 0
    info = json.loads(capsys.readouterr().out)
    assert set(info["per_source"]) == {"opensky", "aisstream"}
    assert all(s["gaps"] for s in info["per_source"].values())  # messy fixture has outages
    assert info["duplicate_payloads"] > 0 and info["late"] > 0


def test_replay_info_missing_file(tmp_path: Path) -> None:
    assert main(["replay-info", str(tmp_path / "nope.jsonl")]) == 2


def test_recording_info_directory(tmp_path: Path) -> None:
    (tmp_path / "a.jsonl").write_bytes((FIXTURES / "replay" / "small.jsonl").read_bytes())
    info = recording_info(tmp_path)
    assert info["messages"] == 10 and len(info["files"]) == 1


def test_record_without_registry_fails_clearly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "skywatch.ingest.registry", None)  # force ImportError
    rc = main(["record", "--sources", "opensky", "--out-dir", str(tmp_path)])
    assert rc == 2
    assert "skywatch.ingest.registry" in capsys.readouterr().err


def test_parser_has_subcommands() -> None:
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([])
