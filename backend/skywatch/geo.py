"""Spherical-earth geometry helpers (pure, no I/O).

Conventions: angles in degrees, distances in metres. Polygons are sequences of
``(lon, lat)`` pairs (GeoJSON order) and may be open or closed (first == last).
Polygon tests are planar in lon/lat, which is accurate for geofence-sized areas
that do not straddle the antimeridian.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

EARTH_RADIUS_M = 6_371_008.8  # IUGG mean radius

LonLat = Sequence[float]


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres between two lat/lon points."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial great-circle bearing from point 1 to point 2, in [0, 360)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360.0


def destination_point(
    lat: float, lon: float, bearing_deg: float, distance_m: float
) -> tuple[float, float]:
    """Point reached travelling ``distance_m`` from (lat, lon) on ``bearing_deg``.

    Returns ``(lat, lon)`` with lon normalised to [-180, 180).
    """
    d = distance_m / EARTH_RADIUS_M
    b = math.radians(bearing_deg)
    p1, l1 = math.radians(lat), math.radians(lon)
    sin_p2 = math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b)
    p2 = math.asin(max(-1.0, min(1.0, sin_p2)))
    l2 = l1 + math.atan2(
        math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * sin_p2
    )
    lon2 = (math.degrees(l2) + 540.0) % 360.0 - 180.0
    return math.degrees(p2), lon2


def heading_delta_deg(a: float, b: float) -> float:
    """Smallest signed difference ``b - a`` between two headings, in (-180, 180]."""
    d = (b - a) % 360.0
    return d - 360.0 if d > 180.0 else d


@dataclass(frozen=True, slots=True)
class BBox:
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float

    def contains(self, lon: float, lat: float) -> bool:
        return self.min_lon <= lon <= self.max_lon and self.min_lat <= lat <= self.max_lat


class Polygon:
    """A simple polygon with a precomputed bounding box for fast rejection.

    Points exactly on an edge or vertex count as **inside** (boundary-inclusive),
    so the result is stable for jitter-free points sitting on a fence line.
    """

    __slots__ = ("bbox", "vertices")

    def __init__(self, coords: Sequence[LonLat]) -> None:
        verts = [(float(c[0]), float(c[1])) for c in coords]
        if len(verts) >= 2 and verts[0] == verts[-1]:
            verts.pop()
        if len(verts) < 3:
            raise ValueError("polygon needs at least 3 distinct vertices")
        self.vertices: tuple[tuple[float, float], ...] = tuple(verts)
        lons = [v[0] for v in verts]
        lats = [v[1] for v in verts]
        self.bbox = BBox(min(lons), min(lats), max(lons), max(lats))

    def contains(self, lon: float, lat: float) -> bool:
        if not self.bbox.contains(lon, lat):
            return False
        return point_in_polygon(lon, lat, self.vertices)


def _on_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> bool:
    cross = (bx - ax) * (py - ay) - (by - ay) * (px - ax)
    scale = max(abs(bx - ax), abs(by - ay), 1e-12)
    if abs(cross) > 1e-12 * scale:
        return False
    return min(ax, bx) - 1e-12 <= px <= max(ax, bx) + 1e-12 and (
        min(ay, by) - 1e-12 <= py <= max(ay, by) + 1e-12
    )


def point_in_polygon(lon: float, lat: float, polygon: Sequence[LonLat]) -> bool:
    """Ray-casting point-in-polygon; boundary points count as inside.

    ``polygon`` is a sequence of ``(lon, lat)`` vertices, open or closed.
    """
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = float(polygon[i][0]), float(polygon[i][1])
        xj, yj = float(polygon[j][0]), float(polygon[j][1])
        if _on_segment(lon, lat, xi, yi, xj, yj):
            return True
        # Half-open rule (yi > lat) != (yj > lat) counts each vertex crossing once.
        if (yi > lat) != (yj > lat):
            x_cross = xi + (lat - yi) * (xj - xi) / (yj - yi)
            if lon < x_cross:
                inside = not inside
        j = i
    return inside
