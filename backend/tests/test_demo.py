"""``skywatch export-demo``: the recorded fixture through the live service into
the web demo's timeline JSON."""

import json
from pathlib import Path
from typing import Any

import pytest

from skywatch.cli import main
from skywatch.demo import FAULT_NOTE, export_demo, load_demo_geofences
from skywatch.replay.recorder import read_recording

FIXTURE = Path(__file__).parent / "fixtures" / "texas_sample.jsonl"
FENCES = Path(__file__).parents[1] / "examples" / "geofences_texas.json"
CLIP = Path(__file__).parent / "fixtures" / "marinecadastre" / "ais-2026-09-30T18Z-texas.csv"
COMMITTED = Path(__file__).parents[2] / "frontend" / "public" / "demo" / "demo.json"


@pytest.fixture(scope="module")
def demo() -> dict[str, Any]:
    return export_demo(
        read_recording(FIXTURE), load_demo_geofences(FENCES), recording_name=FIXTURE.name
    ).data


def _walk(value: Any) -> list[Any]:
    if isinstance(value, dict):
        return [x for v in value.values() for x in _walk(v)]
    if isinstance(value, list):
        return [x for v in value for x in _walk(v)]
    return [value]


def test_timeline_has_every_live_message_type(demo: dict[str, Any]) -> None:
    msgs = demo["messages"]
    assert {m["type"] for _, m in msgs} == {"track", "remove", "alert", "source"}
    times = [t for t, _ in msgs]
    assert times == sorted(times) and times[0] >= 0 and times[-1] <= demo["duration_s"] + 0.1
    alert_types = {m["alert"]["type"] for _, m in msgs if m["type"] == "alert"}
    assert alert_types == {"geofence_enter", "geofence_exit", "integrity"}
    ids = [m["alert"]["id"] for _, m in msgs if m["type"] == "alert"]
    assert len(ids) == len(set(ids))
    assert len({m["track"]["track_key"] for _, m in msgs if m["type"] == "track"}) > 40


def test_timeline_is_compact(demo: dict[str, Any]) -> None:
    assert None not in _walk(demo["messages"])
    tracks = [m["track"] for _, m in demo["messages"] if m["type"] == "track"]
    assert all(round(t["lat"], 5) == t["lat"] and "stale" not in t for t in tracks)
    assert isinstance(tracks[0]["observed_at"], float)  # relative seconds, not ISO
    assert len(json.dumps(demo, separators=(",", ":"))) < 1_500_000
    assert [g["id"] for g in demo["geofences"]] == list(range(1, len(demo["geofences"]) + 1))


def test_injected_faults_are_labelled_and_alerted(demo: dict[str, Any]) -> None:
    faults = demo["meta"]["faults"]
    assert faults["note"] == FAULT_NOTE and faults["labels"]
    rules = {m["alert"].get("rule") for _, m in demo["messages"] if m["type"] == "alert"}
    assert {"position_jump", "spoofing_cluster"} <= rules


def test_without_faults_no_track_level_integrity_alerts() -> None:
    data = export_demo(read_recording(FIXTURE), load_demo_geofences(FENCES), faults=None).data
    assert "faults" not in data["meta"]
    track_level = [
        m["alert"]["message"]
        for _, m in data["messages"]
        if m["type"] == "alert"
        and m["alert"]["type"] == "integrity"
        and not m["alert"]["track_key"].startswith("source:")
    ]
    assert track_level == []


def test_cli_export_demo_writes_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "demo" / "demo.json"
    rc = main(
        ["export-demo", "--recording", str(FIXTURE), "--geofences", str(FENCES),
         "--marinecadastre", str(CLIP), "--out", str(out)]
    )  # fmt: skip
    assert rc == 0
    data = json.loads(out.read_text())
    assert data["version"] == 1 and data["meta"]["recording"] == f"{CLIP.name} + {FIXTURE.name}"
    prov = data["meta"]["provenance"]
    assert prov["ships"].startswith("real: U.S. Coast Guard") and "simulated" in prov["aircraft"]
    assert prov["citation"] == (
        "NOAA Office for Coastal Management. (2026). Nationwide Automatic "
        "Identification System 2026. Marine Cadastre. https://marinecadastre.gov."
    )
    assert data["start"] == "2026-09-30T18:00:01Z" and data["duration_s"] <= 20 * 60
    sources = {m[1]["track"]["source"] for m in data["messages"] if m[1].get("type") == "track"}
    assert sources == {"marinecadastre", "opensky"}  # no simulated ships left
    assert "injected faults" in capsys.readouterr().out
    if COMMITTED.exists():  # the committed demo must be a fresh export (regenerate if this fails)
        assert json.loads(COMMITTED.read_text()) == data


def test_cli_export_demo_missing_file(tmp_path: Path) -> None:
    rc = main(["export-demo", "--recording", str(tmp_path / "nope.jsonl"), "--out", "x.json"])
    assert rc == 2
