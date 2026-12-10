"""IsolationForest anomaly detector over :mod:`skywatch.integrity.features`.

Requires the optional ``ml`` extra (``pip install -e ".[ml]"``).

Workflow: ``fit`` on features from clean traffic, ``calibrate`` the alarm
threshold on *separate* clean validation data so that at most
``target_false_alarm_rate`` of clean steps are flagged, then score streaming
observations with :class:`StreamingAnomalyDetector` (or in batch with
:func:`detect_batch`).

Persistence uses joblib (pickle). **Only load model files you produced
yourself** — unpickling an untrusted file executes arbitrary code.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import numpy.typing as npt
from sklearn.ensemble import IsolationForest

from skywatch.integrity.features import FEATURE_NAMES, FeatureExtractor, extract_all
from skywatch.integrity.rules import IntegrityEvent, Severity
from skywatch.models import Observation

FloatArray = npt.NDArray[np.float64]
_FORMAT_VERSION = 1


def _as_matrix(features: Sequence[Sequence[float]]) -> FloatArray:
    m = np.asarray(features, dtype=np.float64)
    if m.ndim != 2 or m.shape[1] != len(FEATURE_NAMES):
        raise ValueError(f"expected (n, {len(FEATURE_NAMES)}) features, got {m.shape}")
    return m


class AnomalyDetector:
    """IsolationForest score plus an out-of-range term.

    IsolationForest draws split values inside the *training* range, so a point
    far beyond it lands in the same leaf as the most extreme training point and
    gets the same, saturated score: a 70x-speed teleport looks no worse than the
    noisiest clean step. We therefore add ``range_weight * log1p(excess)``, where
    ``excess`` sums how far (in units of each feature's training spread) a point
    lies outside the training [min, max] box. Inside the box the term is 0.
    """

    def __init__(
        self,
        n_estimators: int = 200,
        max_samples: int = 256,
        seed: int = 0,
        range_weight: float = 0.25,
    ) -> None:
        self._model: Any = IsolationForest(
            n_estimators=n_estimators, max_samples=max_samples, random_state=seed
        )
        self.range_weight = range_weight
        self.threshold: float | None = None
        self.fitted = False
        self._lo: FloatArray = np.zeros(len(FEATURE_NAMES))
        self._hi: FloatArray = np.zeros(len(FEATURE_NAMES))
        self._scale: FloatArray = np.ones(len(FEATURE_NAMES))

    def fit(self, features: Sequence[Sequence[float]]) -> AnomalyDetector:
        m = _as_matrix(features)
        self._model.fit(m)
        self._lo, self._hi = m.min(axis=0), m.max(axis=0)
        q75, q25 = np.percentile(m, [75, 25], axis=0)
        # Spread per feature; floor keeps near-constant features from exploding.
        self._scale = np.maximum(np.maximum(q75 - q25, (self._hi - self._lo) / 10), 1e-2)
        self.fitted = True
        return self

    def _range_excess(self, m: FloatArray) -> FloatArray:
        over = np.maximum(m - self._hi, 0.0) + np.maximum(self._lo - m, 0.0)
        return np.asarray((over / self._scale).sum(axis=1), dtype=np.float64)

    def score(self, features: Sequence[Sequence[float]]) -> FloatArray:
        """Anomaly score per row; higher = more anomalous."""
        if not self.fitted:
            raise RuntimeError("detector is not fitted")
        m = _as_matrix(features)
        if len(m) == 0:
            return np.zeros(0)
        iso = np.asarray(-self._model.score_samples(m), dtype=np.float64)
        return iso + self.range_weight * np.log1p(self._range_excess(m))

    def calibrate(
        self, clean_validation: Sequence[Sequence[float]], target_false_alarm_rate: float = 0.001
    ) -> float:
        """Set the threshold to the (1 - rate) quantile of clean validation scores."""
        if not 0 < target_false_alarm_rate < 1:
            raise ValueError("target_false_alarm_rate must be in (0, 1)")
        scores = self.score(clean_validation)
        self.threshold = float(np.quantile(scores, 1 - target_false_alarm_rate, method="higher"))
        return self.threshold

    def is_anomalous(self, features: Sequence[Sequence[float]]) -> npt.NDArray[np.bool_]:
        if self.threshold is None:
            raise RuntimeError("detector is not calibrated")
        return self.score(features) > self.threshold

    def save(self, path: str | Path) -> None:
        joblib.dump(
            {
                "version": _FORMAT_VERSION,
                "features": list(FEATURE_NAMES),
                "model": self._model,
                "threshold": self.threshold,
                "range": (self._lo, self._hi, self._scale, self.range_weight),
            },
            path,
        )

    @classmethod
    def load(cls, path: str | Path) -> AnomalyDetector:
        """Load a model saved by :meth:`save`. Trusted files only (pickle)."""
        blob = joblib.load(path)
        if blob.get("version") != _FORMAT_VERSION or blob.get("features") != list(FEATURE_NAMES):
            raise ValueError("model file was trained with an incompatible feature set")
        det = cls()
        det._model = blob["model"]
        det.threshold = blob["threshold"]
        det._lo, det._hi, det._scale, det.range_weight = blob["range"]
        det.fitted = True
        return det


def train_detector(
    clean_train: list[Observation],
    clean_validation: list[Observation],
    target_false_alarm_rate: float = 0.001,
    seed: int = 0,
) -> AnomalyDetector:
    """Fit on ``clean_train`` and calibrate on ``clean_validation``.

    Each list must be one coherent recording per track key: concatenating two
    recordings that reuse entity IDs over the same time span merges unrelated
    tracks into garbage steps and silently inflates the threshold.
    """
    det = AnomalyDetector(seed=seed)
    det.fit([f.values for f in extract_all(clean_train)])
    det.calibrate([f.values for f in extract_all(clean_validation)], target_false_alarm_rate)
    return det


def _event(obs: Observation, score: float, threshold: float, sev: Severity) -> IntegrityEvent:
    return IntegrityEvent(
        "ml_anomaly",
        sev,
        obs.track_key,
        obs.observed_at,
        f"Anomalous motion (score {score:.3f} > {threshold:.3f})",
        {"score": round(score, 4), "threshold": round(threshold, 4)},
    )


def detect_batch(
    detector: AnomalyDetector, observations: list[Observation], severity: Severity = "warning"
) -> list[IntegrityEvent]:
    """Score a whole recording at once (much faster than per-observation calls)."""
    if detector.threshold is None:
        raise RuntimeError("detector is not calibrated")
    steps = extract_all(observations)
    if not steps:
        return []
    scores = detector.score([s.values for s in steps])
    return [
        _event(s.observation, float(sc), detector.threshold, severity)
        for s, sc in zip(steps, scores, strict=True)
        if sc > detector.threshold
    ]


class StreamingAnomalyDetector:
    def __init__(self, detector: AnomalyDetector, severity: Severity = "warning") -> None:
        if detector.threshold is None:
            raise ValueError("detector must be calibrated")
        self.detector = detector
        self.severity = severity
        self._fx = FeatureExtractor()

    def process(self, obs: Observation) -> list[IntegrityEvent]:
        step = self._fx.update(obs)
        if step is None:
            return []
        score = float(self.detector.score([step.values])[0])
        threshold = self.detector.threshold
        assert threshold is not None
        if score <= threshold:
            return []
        return [_event(obs, score, threshold, self.severity)]
