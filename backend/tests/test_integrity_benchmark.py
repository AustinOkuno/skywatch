import importlib.util
from datetime import timedelta

import pytest

from skywatch.integrity import IntegrityEvent
from skywatch.integrity.benchmark import (
    BenchmarkConfig,
    BenchmarkResult,
    evaluate_alarms,
    group_alarms,
    render_report,
    run_benchmark,
)
from skywatch.integrity.faults import FaultedData, FaultLabel
from tests.traffic_helpers import T0, make_obs

HAS_SKLEARN = importlib.util.find_spec("sklearn") is not None


def ev(key: str, t: float, rule: str = "r") -> IntegrityEvent:
    return IntegrityEvent(rule, "warning", key, T0 + timedelta(seconds=t), "m")


def test_group_alarms_chains_by_rule_and_track() -> None:
    events = [
        ev("a", 0), ev("a", 50), ev("a", 100),  # one chain: gaps of 50 s
        ev("a", 200),  # gap 100 s: new alarm
        ev("a", 10, "other"),  # other rule: own alarm
        ev("b", 0),  # other track: own alarm
    ]  # fmt: skip
    alarms = group_alarms(events, window_s=60)
    assert [(a.rule, a.track_key, len(a.events)) for a in alarms] == [
        ("r", "a", 3),
        ("r", "b", 1),
        ("other", "a", 1),
        ("r", "a", 1),
    ]
    assert alarms[0].end - alarms[0].start == timedelta(seconds=100)


def test_alarm_metrics_count_storms_once() -> None:
    obs = [make_obs(t=60.0 * i, entity_id="a1") for i in range(61)]
    label = FaultLabel(
        "duplicate_id", "aircraft:a1", T0 + timedelta(seconds=600), T0 + timedelta(seconds=780)
    )
    data = FaultedData(obs, [label], {})
    storm = [ev("aircraft:a1", 600 + 5 * i) for i in range(30)]  # 30 true events
    noise = [ev("aircraft:a1", 3000 + 5 * i) for i in range(10)]  # one false alarm
    m = evaluate_alarms(group_alarms(storm + noise, 60), data, "x")
    assert (m.n_alarms, m.true_alarms) == (2, 1)
    assert m.precision == pytest.approx(0.5)
    assert m.events_per_alarm == pytest.approx(20.0)
    assert m.false_alarms_per_track_hour == pytest.approx(1.0)


@pytest.fixture(scope="module")
def smoke() -> BenchmarkResult:
    cfg = BenchmarkConfig(n_seeds=1, minutes=10, n_aircraft=12, n_vessels=8, ml=HAS_SKLEARN)
    return run_benchmark(cfg)


def test_benchmark_smoke_sane_ranges(smoke: BenchmarkResult) -> None:
    rules = smoke.results[0]
    assert rules.detector == "rules"
    assert rules.precision >= 0.9 and rules.recall >= 0.9
    assert rules.false_alarms_per_1k_clean_obs < 1.0
    assert smoke.volume["test_observations"] > 500
    assert sum(smoke.volume["faults"].values()) >= 5
    if HAS_SKLEARN:
        assert [r.detector for r in smoke.results] == ["rules", "ml", "rules+ml"]
        combined = smoke.results[2]
        assert combined.recall >= rules.recall
        assert smoke.alarms[1].n_alarms <= smoke.results[1].n_events
    clean, messy = smoke.messy
    assert clean.duplicates_dropped == clean.late_dropped == 0
    assert messy.duplicates_dropped > 0 and messy.late_dropped > 0
    # The point of the messy run: delivery problems alone cause no rule false alarms.
    assert clean.rule_false_events == 0
    assert messy.rule_false_events == 0
    assert messy.outages_detected == messy.outages > 0


def test_benchmark_report_and_json(smoke: BenchmarkResult) -> None:
    md = render_report(smoke, "skywatch evaluate --seeds 1 --minutes 10")
    for heading in ("## Detection on injected faults", "## Messy delivery", "## Methodology"):
        assert heading in md
    assert "| rules |" in md and "Caveats" in md
    d = smoke.to_dict()
    assert d["config"]["n_seeds"] == 1
    assert d["results"][0]["detector"] == "rules"
    assert d["messy"][1]["delivery"] == "messy delivery"


def test_benchmark_is_deterministic() -> None:
    cfg = BenchmarkConfig(n_seeds=1, minutes=4, n_aircraft=5, n_vessels=3, ml=False)
    a, b = run_benchmark(cfg), run_benchmark(cfg)
    assert render_report(a) == render_report(b)


def test_benchmark_config_validates() -> None:
    with pytest.raises(ValueError):
        BenchmarkConfig(n_seeds=0)
    cfg = BenchmarkConfig(n_seeds=2)
    assert cfg.seeds("train") == [1000, 1001]
    assert set(cfg.seeds("test")).isdisjoint(cfg.seeds("train") + cfg.seeds("val"))
