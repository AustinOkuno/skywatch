import pytest

from skywatch.geo import (
    Polygon,
    destination_point,
    haversine_m,
    heading_delta_deg,
    initial_bearing_deg,
    point_in_polygon,
)

SAT = (29.5337, -98.4698)  # San Antonio Intl
AUS = (30.1975, -97.6664)  # Austin-Bergstrom
LAX = (33.9425, -118.4081)
JFK = (40.6397, -73.7789)


def test_haversine_known_distances() -> None:
    # SAT->AUS great-circle is ~66.5 statute miles (107 km).
    assert haversine_m(*SAT, *AUS) == pytest.approx(107_000, rel=0.01)
    # LAX->JFK published great-circle distance 2,469 mi = 3,974 km.
    assert haversine_m(*LAX, *JFK) == pytest.approx(3_974_000, rel=0.005)
    assert haversine_m(*SAT, *SAT) == 0.0
    # Symmetry and 1 degree of latitude ~ 111.2 km.
    assert haversine_m(*SAT, *AUS) == pytest.approx(haversine_m(*AUS, *SAT))
    assert haversine_m(0, 0, 1, 0) == pytest.approx(111_195, rel=1e-3)


def test_initial_bearing() -> None:
    assert initial_bearing_deg(0, 0, 0, 10) == pytest.approx(90.0)
    assert initial_bearing_deg(0, 0, 10, 0) == pytest.approx(0.0)
    assert initial_bearing_deg(0, 0, -10, 0) == pytest.approx(180.0)
    assert initial_bearing_deg(0, 0, 0, -10) == pytest.approx(270.0)
    assert initial_bearing_deg(*SAT, *AUS) == pytest.approx(46.2, abs=0.5)


def test_destination_point_roundtrip() -> None:
    lat, lon = destination_point(*SAT, 46.186, 107_002.7)
    assert lat == pytest.approx(AUS[0], abs=1e-4)
    assert lon == pytest.approx(AUS[1], abs=1e-4)
    for bearing in (0, 77, 180, 301):
        la, lo = destination_point(*SAT, bearing, 25_000)
        assert haversine_m(*SAT, la, lo) == pytest.approx(25_000, rel=1e-9)
        assert heading_delta_deg(initial_bearing_deg(*SAT, la, lo), bearing) == pytest.approx(
            0, abs=1e-6
        )


def test_destination_wraps_antimeridian() -> None:
    lat, lon = destination_point(0, 179.9, 90, 50_000)
    assert -180 <= lon < -179
    assert lat == pytest.approx(0, abs=1e-9)


def test_heading_delta() -> None:
    assert heading_delta_deg(350, 10) == pytest.approx(20)
    assert heading_delta_deg(10, 350) == pytest.approx(-20)
    assert heading_delta_deg(0, 180) == pytest.approx(180)


SQUARE = [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]
# "U" shape: notch cut from the top between x=4..6, y=4..10.
CONCAVE = [[0, 0], [10, 0], [10, 10], [6, 10], [6, 4], [4, 4], [4, 10], [0, 10]]


@pytest.mark.parametrize(
    ("lon", "lat", "inside"),
    [
        (5, 5, True),
        (-1, 5, False),
        (11, 5, False),
        (5, 10.0001, False),
        (0, 0, True),  # vertex
        (10, 10, True),  # vertex
        (5, 0, True),  # bottom edge
        (10, 5, True),  # right edge
        (0, 5, True),  # left edge
        (5, 10, True),  # top edge
    ],
)
def test_point_in_square_incl_boundary(lon: float, lat: float, inside: bool) -> None:
    assert point_in_polygon(lon, lat, SQUARE) is inside
    assert Polygon(SQUARE).contains(lon, lat) is inside


@pytest.mark.parametrize(
    ("lon", "lat", "inside"),
    [
        (2, 8, True),  # left arm
        (8, 8, True),  # right arm
        (5, 8, False),  # inside the notch
        (5, 2, True),  # base
        (5, 4, True),  # notch floor edge
        (4, 7, True),  # notch wall edge
        (5, 10, False),  # notch mouth is open
        (2, 4, True),  # ray passes through notch vertices (4,4),(6,4)
        (-1, 4, False),
    ],
)
def test_point_in_concave_polygon(lon: float, lat: float, inside: bool) -> None:
    assert point_in_polygon(lon, lat, CONCAVE) is inside
    assert Polygon(CONCAVE).contains(lon, lat) is inside


def test_polygon_closed_ring_and_bbox() -> None:
    closed = [*SQUARE, SQUARE[0]]
    p = Polygon(closed)
    assert len(p.vertices) == 4
    assert (p.bbox.min_lon, p.bbox.max_lat) == (0, 10)
    assert not p.contains(50, 50)


def test_polygon_rejects_degenerate() -> None:
    with pytest.raises(ValueError):
        Polygon([[0, 0], [1, 1]])
    assert point_in_polygon(0, 0, [[0, 0], [1, 1]]) is False
