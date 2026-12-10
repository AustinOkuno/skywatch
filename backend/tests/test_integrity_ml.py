from pathlib import Path

import pytest

pytest.importorskip("sklearn")

from skywatch.geo import destination_point  # noqa: E402
from skywatch.integrity.evaluate import evaluate  # noqa: E402
from skywatch.integrity.faults import FaultConfig, inject_faults  # noqa: E402
from skywatch.integrity.features import FEATURE_NAMES, FeatureExtractor, extract_all  # noqa: E402
from skywatch.integrity.ml import (  # noqa: E402
    AnomalyDetector,
    StreamingAnomalyDetector,
    detect_batch,
    train_detector,
)
from skywatch.models import Observation  # noqa: E402
from tests.traffic_helpers import clean_traffic, make_obs  # noqa: E402


def fleet(base_seed: int, runs: int = 4) -> list[Observation]:
    """Several independent runs; distinct id_offset so track keys never collide."""
    out: list[Observation] = []
    for j in range(runs):
        out += clean_traffic(seed=base_seed + j, duration_s=900, id_offset=1000 * j)
    return out


@pytest.fixture(scope="module")
def detector() -> AnomalyDetector:
    # Several small fleets for train and validation: the 0.1 % tail quantile is
    # estimated from few points, and one fleet's speed mix differs from the next.
    return train_detector(fleet(200), fleet(210), target_false_alarm_rate=0.001, seed=0)


def test_features_shape_and_first_point() -> None:
    fx = FeatureExtractor()
    a = make_obs(t=0, speed_mps=200.0, heading_deg=90.0, altitude_m=9000.0)
    assert fx.update(a) is None
    lat, lon = destination_point(a.lat, a.lon, 90, 1000)
    step = fx.update(make_obs(lat, lon, 5, speed_mps=200.0, heading_deg=90.0, altitude_m=9000.0))
    assert step is not None
    assert len(step.values) == len(FEATURE_NAMES)
    d = step.as_dict()
    assert d["is_aircraft"] == 1.0
    assert d["log_speed_ratio"] == pytest.approx(0.0, abs=0.01)
    assert d["log_alt_rate"] == 0.0
    # Late point and long gap are not scored.
    assert fx.update(make_obs(t=1)) is None
    assert fx.update(make_obs(lat, lon, 500, speed_mps=200.0)) is None


def test_clean_false_alarm_rate_is_low(detector: AnomalyDetector) -> None:
    test = clean_traffic(seed=31, duration_s=1200)
    events = detect_batch(detector, test)
    steps = len(extract_all(test))
    # Calibrated for 0.1 % on validation fleets; unseen fleets measured 0.1-0.4 %
    # across seeds (distribution shift). Bound with margin so the test is not flaky.
    assert len(events) / steps < 0.006


def test_catches_gross_faults(detector: AnomalyDetector) -> None:
    clean = clean_traffic(seed=32, duration_s=1200)
    cfg = FaultConfig(
        position_jump_rate=0.5,
        altitude_spike_rate=0.5,
        kinematic_rate=0,
        duplicate_id_rate=0,
        spoof_clusters=0,
        source_dropouts=0,
    )
    data = inject_faults(clean, cfg, seed=1)
    r = evaluate(detect_batch(detector, data.observations), data, "ml")
    assert r.per_fault["position_jump"].recall == 1.0
    assert r.per_fault["altitude_spike"].recall >= 0.8
    assert r.precision >= 0.5
    assert r.false_alarms_per_1k_clean_obs < 6.0


def test_streaming_matches_batch(detector: AnomalyDetector) -> None:
    obs = clean_traffic(n_aircraft=3, n_vessels=1, seed=33, duration_s=300)
    bad: list[Observation] = list(obs)
    i = len(bad) // 2
    lat, lon = destination_point(bad[i].lat, bad[i].lon, 0, 60_000)
    bad[i] = bad[i].model_copy(update={"lat": lat, "lon": lon})
    stream = StreamingAnomalyDetector(detector)
    streamed = [e for o in sorted(bad, key=lambda o: o.observed_at) for e in stream.process(o)]
    batch = detect_batch(detector, bad)
    assert [(e.track_key, e.observed_at) for e in streamed] == [
        (e.track_key, e.observed_at) for e in sorted(batch, key=lambda e: e.observed_at)
    ]
    assert any(e.observed_at == bad[i].observed_at for e in streamed)


def test_save_load_roundtrip(detector: AnomalyDetector, tmp_path: Path) -> None:
    path = tmp_path / "model.joblib"
    detector.save(path)
    loaded = AnomalyDetector.load(path)
    feats = [
        s.values
        for s in extract_all(clean_traffic(n_aircraft=2, n_vessels=1, seed=34, duration_s=120))
    ]
    assert loaded.threshold == detector.threshold
    assert list(loaded.score(feats)) == pytest.approx(list(detector.score(feats)))


def test_unfitted_and_uncalibrated_errors() -> None:
    det = AnomalyDetector()
    with pytest.raises(RuntimeError):
        det.score([[0.0] * len(FEATURE_NAMES)])
    with pytest.raises(ValueError):
        det.fit([[0.0, 1.0]])
    det.fit([[float(i % 7)] * len(FEATURE_NAMES) for i in range(50)])
    with pytest.raises(RuntimeError):
        det.is_anomalous([[0.0] * len(FEATURE_NAMES)])
    with pytest.raises(ValueError):
        StreamingAnomalyDetector(det)
    with pytest.raises(ValueError):
        det.calibrate([[0.0] * len(FEATURE_NAMES)], target_false_alarm_rate=0)
