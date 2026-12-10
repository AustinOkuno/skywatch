"""Property tests: point-in-polygon vs a winding-number reference, and geofence
hysteresis (bounds + strict enter/exit alternation per (track, fence))."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import timedelta

from hypothesis import assume, given
from hypothesis import strategies as st

from skywatch.geo import Polygon, point_in_polygon
from skywatch.geofence import Geofence, GeofenceEngine
from skywatch.models import EntityKind, Observation
from tests.traffic_helpers import T0

Pt = tuple[float, float]


# --------------------------------------------------------------------------- polygons
def winding_number(x: float, y: float, poly: list[Pt]) -> int:
    """Classic Sunday winding number (independent of the ray-casting code)."""

    def is_left(a: Pt, b: Pt) -> float:
        return (b[0] - a[0]) * (y - a[1]) - (x - a[0]) * (b[1] - a[1])

    wn = 0
    for i, a in enumerate(poly):
        b = poly[(i + 1) % len(poly)]
        if a[1] <= y:
            if b[1] > y and is_left(a, b) > 0:
                wn += 1
        elif b[1] <= y and is_left(a, b) < 0:
            wn -= 1
    return wn


def seg_distance(x: float, y: float, a: Pt, b: Pt) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = max(0.0, min(1.0, ((x - a[0]) * dx + (y - a[1]) * dy) / (dx * dx + dy * dy or 1.0)))
    return math.hypot(x - (a[0] + t * dx), y - (a[1] + t * dy))


@st.composite
def simple_polygons(draw: st.DrawFn) -> list[Pt]:
    """Star-shaped (hence simple) polygons around a Texas-ish centre."""
    cx = draw(st.floats(-106, -93))
    cy = draw(st.floats(25, 37))
    n = draw(st.integers(3, 12))
    angles = sorted(draw(st.lists(st.floats(0, 2 * math.pi), min_size=n, max_size=n, unique=True)))
    assume(all(b - a > 1e-3 for a, b in zip(angles, angles[1:], strict=False)))
    assume(2 * math.pi - angles[-1] + angles[0] > 1e-3)
    radii = draw(st.lists(st.floats(0.01, 2.0), min_size=n, max_size=n))
    poly = [
        (cx + r * math.cos(a), cy + r * math.sin(a)) for a, r in zip(angles, radii, strict=True)
    ]
    if draw(st.booleans()):
        poly.reverse()  # orientation must not matter
    return poly


@given(
    simple_polygons(), st.lists(st.tuples(st.floats(-2.5, 2.5), st.floats(-2.5, 2.5)), max_size=20)
)
def test_point_in_polygon_matches_winding_number(poly: list[Pt], offsets: list[Pt]) -> None:
    cx = sum(p[0] for p in poly) / len(poly)
    cy = sum(p[1] for p in poly) / len(poly)
    shape = Polygon(poly)
    closed = Polygon([*poly, poly[0]])
    for dx, dy in offsets:
        x, y = cx + dx, cy + dy
        near_edge = min(
            seg_distance(x, y, poly[i], poly[(i + 1) % len(poly)]) for i in range(len(poly))
        )
        if near_edge < 1e-9:
            continue  # boundary handled by its own test (inclusive)
        expected = winding_number(x, y, poly) != 0
        assert point_in_polygon(x, y, poly) == expected
        assert shape.contains(x, y) == expected == closed.contains(x, y)


@given(simple_polygons(), st.floats(0, 1))
def test_vertices_and_edge_points_are_inside(poly: list[Pt], t: float) -> None:
    for i, a in enumerate(poly):
        b = poly[(i + 1) % len(poly)]
        assert point_in_polygon(a[0], a[1], poly)
        x, y = a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])
        assert point_in_polygon(x, y, poly)


# --------------------------------------------------------------------------- geofences
BOX = [(-98.6, 29.4), (-98.4, 29.4), (-98.4, 29.6), (-98.6, 29.6)]
INSIDE = (29.5, -98.5)
OUTSIDE = (29.5, -98.9)


def _obs(entity: str, t: int, inside: bool) -> Observation:
    lat, lon = INSIDE if inside else OUTSIDE
    at = T0 + timedelta(seconds=t)
    return Observation(
        source="test",
        kind=EntityKind.AIRCRAFT,
        entity_id=entity,
        observed_at=at,
        received_at=at,
        lat=lat,
        lon=lon,
    )


steps = st.lists(
    st.tuples(st.sampled_from(["a", "b"]), st.integers(-3, 10), st.booleans()),
    max_size=80,
)


@given(steps, st.integers(1, 4))
def test_geofence_hysteresis_and_alternation(
    seq: list[tuple[str, int, bool]], confirm: int
) -> None:
    fences = [Geofence(1, "box", BOX), Geofence(2, "box2", BOX)]
    eng = GeofenceEngine(fences, confirm_count=confirm)
    clock: dict[str, int] = defaultdict(int)
    last_t: dict[str, int] = {}
    # Reference state per track: confirmed side and the run of in-order sides.
    inside: dict[str, bool] = defaultdict(bool)
    run: dict[str, list[bool]] = defaultdict(list)
    events_by_pair: dict[tuple[str, object], list[str]] = defaultdict(list)

    for entity, step, now_inside in seq:
        clock[entity] += step  # negative/zero steps deliver late or duplicate times
        t = clock[entity]
        events = eng.process(_obs(entity, t, now_inside))
        in_order = entity not in last_t or t > last_t[entity]
        if not in_order:
            assert events == []  # late/duplicate observations never move fence state
            continue
        last_t[entity] = t
        run[entity].append(now_inside)

        for ev in events:
            events_by_pair[(entity, ev.fence.id)].append(ev.type)
        # Both fences are identical, so they transition together.
        assert len(events) in (0, 2)
        if events:
            new_side = events[0].type == "geofence_enter"
            # Hysteresis lower bound: the last `confirm` in-order points agree.
            assert len(run[entity]) >= confirm
            assert all(s == new_side for s in run[entity][-confirm:])
            assert new_side != inside[entity]
            inside[entity] = new_side
        # Hysteresis upper bound: `confirm` points on one side are always enough.
        tail = run[entity][-confirm:]
        if len(tail) == confirm and len(set(tail)) == 1:
            assert inside[entity] == tail[0]
        assert eng.inside(f"aircraft:{entity}") == ({1, 2} if inside[entity] else set())

    # Strict alternation per (track, fence), starting with an enter.
    for types in events_by_pair.values():
        for i, typ in enumerate(types):
            assert typ == ("geofence_enter" if i % 2 == 0 else "geofence_exit")
