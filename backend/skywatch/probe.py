"""AIS coverage probe: does a live AIS feed see enough Texas traffic, soon enough?

Pass criteria were fixed before the first probe ran (2026-12-16) and live here so
the verdict comes from code, not judgement:

* >= 25 distinct MMSIs with at least one position report in the subscribed box,
* >= 3 distinct MMSIs in the Houston Ship Channel box,
* >= 3 distinct MMSIs in the Corpus Christi box,
* median delay (``received_at - observed_at``) under 120 s.
"""

from __future__ import annotations

import statistics
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from skywatch.ingest.base import RawMessage
from skywatch.ingest.registry import default_parsers
from skywatch.models import EntityKind

Box = tuple[float, float, float, float]  # min_lat, min_lon, max_lat, max_lon

# Turning Basin to Morgan's Point (upper Galveston Bay).
HOUSTON_SHIP_CHANNEL: Box = (29.60, -95.30, 29.80, -94.90)
# Inner Harbor to the Port Aransas jetties.
CORPUS_CHRISTI: Box = (27.75, -97.50, 27.90, -97.05)
AREAS: Mapping[str, Box] = {
    "houston_ship_channel": HOUSTON_SHIP_CHANNEL,
    "corpus_christi": CORPUS_CHRISTI,
}


@dataclass(frozen=True)
class Criteria:
    min_mmsis: int = 25
    min_per_area: int = 3
    max_median_delay_s: float = 120.0


def _inside(box: Box, lat: float, lon: float) -> bool:
    return box[0] <= lat <= box[2] and box[1] <= lon <= box[3]


def ais_coverage(
    messages: Callable[[], Iterable[RawMessage]],
    source: str,
    bbox: Box,
    *,
    areas: Mapping[str, Box] = AREAS,
    criteria: Criteria = Criteria(),
) -> dict[str, Any]:
    """Measure one AIS source in a recording against ``criteria``."""
    parse = default_parsers()[source]
    mmsis: set[str] = set()
    per_area: dict[str, set[str]] = {name: set() for name in areas}
    delays: list[float] = []
    n_msgs = 0
    first = last = None
    for msg in messages():
        if msg.source != source:
            continue
        n_msgs += 1
        first = msg.received_at if first is None else min(first, msg.received_at)
        last = msg.received_at if last is None else max(last, msg.received_at)
        for obs in parse(msg):
            if obs.kind is not EntityKind.VESSEL or not _inside(bbox, obs.lat, obs.lon):
                continue
            mmsis.add(obs.entity_id)
            delays.append((obs.received_at - obs.observed_at).total_seconds())
            for name, box in areas.items():
                if _inside(box, obs.lat, obs.lon):
                    per_area[name].add(obs.entity_id)
    median = statistics.median(delays) if delays else None
    checks = {
        "mmsis": len(mmsis) >= criteria.min_mmsis,
        **{f"area:{n}": len(s) >= criteria.min_per_area for n, s in per_area.items()},
        "median_delay": median is not None and median < criteria.max_median_delay_s,
    }
    p95 = sorted(delays)[int(0.95 * (len(delays) - 1))] if delays else None
    return {
        "source": source,
        "messages": n_msgs,
        "minutes": round((last - first).total_seconds() / 60, 2) if first and last else 0.0,
        "position_reports": len(delays),
        "distinct_mmsis": len(mmsis),
        "per_area": {n: len(s) for n, s in per_area.items()},
        "median_delay_s": None if median is None else round(median, 1),
        "p95_delay_s": None if p95 is None else round(p95, 1),
        "criteria": {
            "min_mmsis": criteria.min_mmsis,
            "min_per_area": criteria.min_per_area,
            "max_median_delay_s": criteria.max_median_delay_s,
        },
        "checks": checks,
        "passed": all(checks.values()),
    }
