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


def test_record_reports_disabled_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AISSTREAM_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here
    rc = main(["record", "--sources", "aisstream,nope", "--out-dir", str(tmp_path)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "AISSTREAM_API_KEY is not set" in err and "unknown source 'nope'" in err


def test_load_sources_builds_real_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    from skywatch.cli import _load_sources
    from skywatch.ingest.opensky import OpenSkySource

    monkeypatch.delenv("OPENSKY_CLIENT_ID", raising=False)
    monkeypatch.delenv("OPENSKY_CLIENT_SECRET", raising=False)
    (src,) = _load_sources(["opensky"])
    assert isinstance(src, OpenSkySource)


def test_parser_has_subcommands() -> None:
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([])


# --------------------------------------------------------------------------- evaluate / whatif
EXAMPLES = Path(__file__).parent.parent / "examples"


def test_evaluate_and_whatif_arg_parsing() -> None:
    p = build_parser()
    a = p.parse_args(["evaluate"])
    assert (a.seeds, a.minutes, a.out, a.json, a.no_ml) == (
        3,
        30.0,
        Path("docs/METRICS.md"),
        None,
        False,
    )
    a = p.parse_args(["evaluate", "--seeds", "1", "--minutes", "2", "--json", "r.json"])
    assert (a.seeds, a.minutes, a.json) == (1, 2.0, Path("r.json"))
    a = p.parse_args(["whatif", "rec.jsonl", "--rules", "new.json"])
    assert (a.recording, a.rules, a.baseline, a.geofences, a.json) == (
        Path("rec.jsonl"),
        Path("new.json"),
        None,
        None,
        False,
    )
    with pytest.raises(SystemExit):
        p.parse_args(["whatif", "rec.jsonl"])  # --rules is required


def test_evaluate_writes_report_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out, js = tmp_path / "docs" / "METRICS.md", tmp_path / "m.json"
    rc = main(
        ["evaluate", "--seeds", "1", "--minutes", "3", "--aircraft", "4", "--vessels", "3",
         "--no-ml", "--out", str(out), "--json", str(js)]
    )  # fmt: skip
    assert rc == 0
    md = out.read_text()
    assert "skywatch evaluate --seeds 1 --minutes 3 --aircraft 4 --vessels 3" in md
    assert "## Methodology" in md
    data = json.loads(js.read_text())
    assert data["results"][0]["detector"] == "rules" and data["config"]["ml"] is False
    assert "wrote" in capsys.readouterr().out


def test_evaluate_rejects_bad_args(tmp_path: Path) -> None:
    assert main(["evaluate", "--seeds", "0", "--out", str(tmp_path / "x.md")]) == 2


def test_whatif_text_and_json(capsys: pytest.CaptureFixture[str]) -> None:
    rec = str(FIXTURES / "texas_sample.jsonl")
    strict = str(EXAMPLES / "rules_strict.json")
    fences = str(EXAMPLES / "geofences_texas.json")
    assert main(["whatif", rec, "--rules", strict, "--geofences", fences, "--limit", "2"]) == 0
    text = capsys.readouterr().out
    assert "kinematic_inconsistency" in text and "geofence_enter" in text
    assert "only in candidate (first 2 of" in text and "only in baseline 0" in text
    assert main(["whatif", rec, "--rules", strict, "--json", "--limit", "3"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["only_baseline_count"] == 0 and data["only_candidate_count"] > 0
    assert len(data["only_candidate"]) == 3


def test_whatif_bad_inputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rec = str(FIXTURES / "texas_sample.jsonl")
    assert main(["whatif", str(tmp_path / "nope.jsonl"), "--rules", rec]) == 2
    bad = tmp_path / "rules.json"
    bad.write_text('{"position_jump": {"aircraft_max_sped_mps": 1}}')  # typo is rejected
    assert main(["whatif", rec, "--rules", str(bad)]) == 2
    assert "invalid config" in capsys.readouterr().err


def test_evaluate_keeps_live_data_section(tmp_path: Path) -> None:
    from skywatch.cli import LIVE_MARKER, keep_live_section

    out = tmp_path / "METRICS.md"
    assert keep_live_section("# sim\n", out) == "# sim\n"
    out.write_text("# old sim\n\nstale numbers\n")
    assert keep_live_section("# sim\n", out) == "# sim\n"
    out.write_text(f"# old sim\n\n{LIVE_MARKER}\n## Live data results\nreal\n")
    assert (
        keep_live_section("# sim\n", out) == f"# sim\n\n{LIVE_MARKER}\n## Live data results\nreal\n"
    )
