from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from skywatch.geo import destination_point
from skywatch.ingest.base import RawMessage
from skywatch.integrity.rules import RulesConfig
from skywatch.integrity.whatif import (
    Alert,
    diff_alerts,
    load_geofences,
    load_rules,
    replay_through_engines,
    run_whatif,
)
from skywatch.models import KNOTS_TO_MPS
from skywatch.replay.recorder import read_recording

FIXTURES = Path(__file__).parent / "fixtures"
EXAMPLES = Path(__file__).parent.parent / "examples"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def ais(t: float, lat: float, lon: float, sog_mps: float, mmsi: int = 367000001) -> RawMessage:
    at = T0 + timedelta(seconds=t)
    payload: dict[str, Any] = {
        "MessageType": "PositionReport",
        "MetaData": {"MMSI": mmsi, "time_utc": at.strftime("%Y-%m-%d %H:%M:%S.%f +0000 UTC")},
        "Message": {
            "PositionReport": {
                "Latitude": lat,
                "Longitude": lon,
                "Sog": round(sog_mps / KNOTS_TO_MPS, 1),
                "Cog": 90.0,
                "TrueHeading": 90,
                "Valid": True,
            }
        },
    }
    return RawMessage("aisstream", at + timedelta(seconds=1), payload)


def tiny_recording() -> list[RawMessage]:
    """One vessel at 8 m/s east, 10 s cadence. t=50: 1 km teleport; t=100: reported
    speed 5 m/s (subtle, below default tolerances). Plus a duplicate delivery."""
    msgs = []
    lat, lon = 28.0, -95.0
    for i in range(16):
        t = 10.0 * i
        plat, plon = (lat, lon)
        sog = 8.0
        if t == 50:
            plat, plon = destination_point(lat, lon, 0.0, 1000.0)
        if t == 100:
            sog = 5.0
        msgs.append(ais(t, plat, plon, sog))
        if t == 30:
            msgs.append(msgs[-1])  # duplicate delivery: must be dropped by the pipeline
        lat, lon = destination_point(lat, lon, 90.0, 80.0)
    return msgs


CANDIDATE = RulesConfig.model_validate(
    {
        "position_jump": {"enabled": False},
        "kinematic_inconsistency": {
            "vessel_speed_abs_tol_mps": 1.0,
            "speed_rel_tol": 0.1,
            "vessel_max_accel_mps2": 0.1,
        },
    }
)


def test_diff_on_hand_built_recording() -> None:
    result = run_whatif(tiny_recording(), CANDIDATE)
    t_jump, t_slow = T0 + timedelta(seconds=50), T0 + timedelta(seconds=100)
    assert [(a.rule, a.track_key, a.at) for a in result.only_baseline] == [
        ("position_jump", "vessel:367000001", t_jump)
    ]
    assert [(a.rule, a.at) for a in result.only_candidate] == [("kinematic_inconsistency", t_slow)]
    assert result.common == 0
    assert result.rule_table() == [
        ("kinematic_inconsistency", 0, 1),
        ("position_jump", 1, 0),
    ]
    assert result.baseline.pipeline["duplicate"] == 1
    assert result.baseline.messages == 17 and result.baseline.to_engines == 16
    d = result.to_dict(limit=5)
    assert d["only_baseline"][0]["at"] == t_jump.isoformat()
    assert d["only_baseline"][0]["lat"] == pytest.approx(28.009, abs=1e-3)
    assert d["per_rule"][1] == {
        "rule": "position_jump",
        "baseline": 1,
        "candidate": 0,
        "delta": -1,
    }


def test_same_config_has_no_diff() -> None:
    result = run_whatif(tiny_recording(), RulesConfig(), RulesConfig())
    assert result.only_baseline == result.only_candidate == []
    assert result.common == len(result.baseline.alerts) == 1


def test_diff_is_a_multiset() -> None:
    def alert(t: float, rule: str = "r") -> Alert:
        return Alert("integrity", rule, "warning", "k", T0 + timedelta(seconds=t), "m")

    base = [alert(1), alert(1), alert(2)]
    cand = [alert(1), alert(3), alert(2, "other")]
    only_b, only_c, common = diff_alerts(base, cand)
    assert [(a.rule, a.at.second) for a in only_b] == [("r", 1), ("r", 2)]
    assert [(a.rule, a.at.second) for a in only_c] == [("other", 2), ("r", 3)]
    assert common == 1


def test_stricter_config_is_superset_on_fixture() -> None:
    strict = load_rules(EXAMPLES / "rules_strict.json")
    default = load_rules(EXAMPLES / "rules_default.json")
    assert default == RulesConfig()
    result = run_whatif(lambda: read_recording(FIXTURES / "texas_sample.jsonl"), strict, default)
    assert result.only_baseline == []
    assert len(result.only_candidate) > 0
    assert result.common == len(result.baseline.alerts)
    b, c = result.baseline.per_rule(), result.candidate.per_rule()
    assert all(c[r] >= n for r, n in b.items())


def test_replay_is_deterministic_and_drops_messiness() -> None:
    def source() -> Any:
        return read_recording(FIXTURES / "texas_sample.jsonl")

    a = replay_through_engines(source)
    b = replay_through_engines(source)
    assert a == b
    assert a.parse_errors == 0
    assert a.pipeline["duplicate"] > 0 and a.pipeline["late"] > 0
    assert a.to_engines == a.pipeline["new"] + a.pipeline["updated"]
    # Messy delivery of fault-free data raises no track-level false alarms; the two
    # silent_receiver alerts are the fixture's real source outages.
    assert Counter(x.rule for x in a.alerts) == Counter({"silent_receiver": 2})


def test_geofences_from_example_file() -> None:
    fences = load_geofences(EXAMPLES / "geofences_texas.json")
    names = {f.name for f in fences}
    assert {"Port of Corpus Christi", "Houston Ship Channel", "Galveston anchorage"} <= names
    sat = next(f for f in fences if f.id == "sat-airport")
    assert sat.contains(29.5337, -98.4698)  # KSAT
    hsc = next(f for f in fences if f.id == "houston-ship-channel")
    assert hsc.contains(29.68, -94.99) and hsc.contains(29.728, -95.20)
    run = replay_through_engines(
        lambda: read_recording(FIXTURES / "texas_sample.jsonl"), fences=fences
    )
    geo = [a for a in run.alerts if a.kind == "geofence"]
    by_fence = {f.name: f for f in fences}
    assert geo
    for a in geo:  # every alert respects its fence's kinds filter
        kinds = by_fence[str(a.details["fence"])].kinds
        assert any(a.track_key.startswith(f"{k.value}:") for k in kinds)
    assert {a.details["fence_id"] for a in geo} >= {"sat-airport", "houston-ship-channel"}


def test_load_geofences_rejects_bad_input(tmp_path: Path) -> None:
    bad = tmp_path / "f.json"
    bad.write_text('{"nope": 1}')
    with pytest.raises(ValueError):
        load_geofences(bad)
    bad.write_text('[{"name": "x", "polygon": [[29.5, -98.4], [29.6, -98.4], [29.6, -98.5]]}]')
    with pytest.raises(ValueError):  # [lat, lon] order: latitude -98 is out of range
        load_geofences(bad)
