from collections import Counter
from datetime import timedelta

import pytest

from skywatch.integrity import IntegrityEvent
from skywatch.integrity.evaluate import evaluate, render_markdown, run_combined, run_rules
from skywatch.integrity.faults import (
    FAULT_TYPES,
    FaultConfig,
    FaultedData,
    FaultLabel,
    inject_faults,
)
from skywatch.models import EntityKind, Observation
from tests.traffic_helpers import T0, clean_traffic, make_obs


@pytest.fixture(scope="module")
def clean() -> list[Observation]:
    return clean_traffic(n_aircraft=20, n_vessels=10, duration_s=1800, seed=21)


# ------------------------------------------------------------------ fault injection
def test_injection_is_deterministic(clean: list[Observation]) -> None:
    a = inject_faults(clean, seed=5)
    b = inject_faults(clean, seed=5)
    c = inject_faults(clean, seed=6)
    assert a.observations == b.observations
    assert a.labels == b.labels
    assert a.labels != c.labels


def test_injection_covers_every_fault_type(clean: list[Observation]) -> None:
    cfg = FaultConfig(
        position_jump_rate=0.5, altitude_spike_rate=0.5, kinematic_rate=0.5, duplicate_id_rate=0.3
    )
    data = inject_faults(clean, cfg, seed=3)
    kinds = Counter(lb.fault_type for lb in data.labels)
    assert set(kinds) == set(FAULT_TYPES)
    assert kinds["spoof_cluster"] == cfg.spoof_cluster_size
    assert kinds["source_dropout"] == 1


def test_labels_point_at_real_faulted_observations(clean: list[Observation]) -> None:
    data = inject_faults(clean, FaultConfig(source_dropouts=0), seed=4)
    by_key = {(o.track_key, o.observed_at): o for o in data.observations}
    clean_by_key = {(o.track_key, o.observed_at): o for o in clean}
    for (key, at), ftype in data.faulted_points.items():
        faulted = by_key[(key, at)]
        orig = clean_by_key.get((key, at))
        if ftype in ("duplicate_id", "spoof_cluster"):
            assert orig is None  # injected extra messages
        else:
            assert orig is not None and orig != faulted
            if ftype == "altitude_spike":
                assert abs((faulted.altitude_m or 0) - (orig.altitude_m or 0)) >= 1500
    n_modified = sum(
        1 for v in data.faulted_points.values() if v not in ("duplicate_id", "spoof_cluster")
    )
    added = len(data.observations) - len(clean)
    assert added == len(data.faulted_points) - n_modified


def test_zero_rates_leave_data_clean(clean: list[Observation]) -> None:
    cfg = FaultConfig(
        position_jump_rate=0,
        altitude_spike_rate=0,
        kinematic_rate=0,
        duplicate_id_rate=0,
        spoof_clusters=0,
        source_dropouts=0,
    )
    data = inject_faults(clean, cfg, seed=1)
    assert data.labels == []
    assert sorted(data.observations, key=lambda o: (o.track_key, o.observed_at)) == sorted(
        clean, key=lambda o: (o.track_key, o.observed_at)
    )


def test_source_dropout_removes_window(clean: list[Observation]) -> None:
    data = inject_faults(clean, FaultConfig(spoof_clusters=0), seed=2)
    (drop,) = [lb for lb in data.labels if lb.fault_type == "source_dropout"]
    src = drop.track_key.removeprefix("source:")
    assert not any(
        o.source == src and drop.start <= o.received_at < drop.end for o in data.observations
    )
    assert any(o.source == src and o.received_at >= drop.end for o in data.observations)


# ------------------------------------------------------------------ metrics math
def ev(key: str, t: float, rule: str = "r") -> IntegrityEvent:
    return IntegrityEvent(rule, "warning", key, T0 + timedelta(seconds=t), "m")


def test_metrics_on_hand_built_example() -> None:
    # Two tracks of 1 hour each, 10 obs each; one is faulted at t=100.
    obs = [make_obs(t=360.0 * i, entity_id="a1") for i in range(11)]
    obs += [make_obs(t=360.0 * i, entity_id="b1", kind=EntityKind.VESSEL) for i in range(11)]
    labels = [
        FaultLabel(
            "position_jump", "aircraft:a1", T0 + timedelta(seconds=360), T0 + timedelta(seconds=360)
        ),
        FaultLabel(
            "kinematic", "vessel:b1", T0 + timedelta(seconds=720), T0 + timedelta(seconds=720)
        ),
        FaultLabel(
            "source_dropout",
            "source:test",
            T0 + timedelta(seconds=1000),
            T0 + timedelta(seconds=1300),
        ),
    ]
    faulted = {
        ("aircraft:a1", T0 + timedelta(seconds=360)): "position_jump",
        ("vessel:b1", T0 + timedelta(seconds=720)): "kinematic",
    }
    data = FaultedData(obs, labels, faulted)  # type: ignore[arg-type]
    events = [
        ev("aircraft:a1", 365, "position_jump"),  # TP, latency 5
        ev("aircraft:a1", 380, "ml"),  # TP (within 30 s tolerance), same fault
        ev("aircraft:a1", 2000, "ml"),  # FP
        ev("vessel:b1", 360, "ml"),  # FP: too early
        ev("source:test", 1060, "silent_receiver"),  # TP, latency 60
    ]
    r = evaluate(events, data, "x", tolerance_s=30)
    assert r.n_events == 5
    assert r.true_events == 3
    assert r.false_events == 2
    assert r.precision == pytest.approx(3 / 5)
    assert r.recall == pytest.approx(2 / 3)
    assert r.f1 == pytest.approx(2 * 0.6 * (2 / 3) / (0.6 + 2 / 3))
    assert r.n_clean_observations == 20
    assert r.false_alarms_per_1k_clean_obs == pytest.approx(100.0)
    assert r.track_hours == pytest.approx(2.0)
    assert r.false_alarms_per_track_hour == pytest.approx(1.0)
    assert r.per_fault["position_jump"].recall == 1.0
    assert r.per_fault["position_jump"].latency_mean_s == pytest.approx(5.0)
    assert r.per_fault["kinematic"].detected == 0
    assert r.per_fault["kinematic"].latency_mean_s is None
    assert r.per_fault["source_dropout"].latency_max_s == pytest.approx(60.0)
    assert r.latency_mean_s == pytest.approx(32.5)
    assert r.per_rule["ml"].events == 3 and r.per_rule["ml"].true_events == 1
    assert r.per_rule["ml"].precision == pytest.approx(1 / 3)
    md = render_markdown([r])
    assert "| x | 5 | 0.600 | 0.667 |" in md
    assert "| kinematic | 1 | 0.00 (– s) |" in md


def test_metrics_with_no_events_or_labels() -> None:
    data = FaultedData([make_obs()], [], {})
    r = evaluate([], data)
    assert (r.precision, r.recall, r.false_alarms_per_track_hour) == (1.0, 1.0, 0.0)


# ------------------------------------------------------------------ end to end
def test_rules_end_to_end_on_faulted_data(clean: list[Observation]) -> None:
    cfg = FaultConfig(
        position_jump_rate=0.4, altitude_spike_rate=0.4, kinematic_rate=0.4, duplicate_id_rate=0.3
    )
    data = inject_faults(clean, cfg, seed=9)
    events = run_rules(data.observations)
    r = evaluate(events, data, "rules")
    assert r.precision >= 0.95
    assert r.recall >= 0.9
    for ft in (
        "position_jump",
        "duplicate_id",
        "spoof_cluster",
        "altitude_spike",
        "source_dropout",
    ):
        assert r.per_fault[ft].recall == 1.0, ft
    assert r.false_alarms_per_1k_clean_obs < 1.0
    both = run_combined(data.observations, [run_rules, run_rules])
    assert len(both) == 2 * len(events)
