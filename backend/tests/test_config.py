import pytest

from skywatch.config import Settings


def test_sources_parsed_from_comma_list() -> None:
    s = Settings(skywatch_sources="opensky, aisstream,,replay")
    assert s.sources == ["opensky", "aisstream", "replay"]


def test_bbox_parsing() -> None:
    s = Settings(opensky_bbox="1,2,3,4")
    assert s.opensky_bbox_tuple == (1.0, 2.0, 3.0, 4.0)


def test_bad_bbox_rejected() -> None:
    s = Settings(opensky_bbox="1,2,3")
    with pytest.raises(ValueError):
        _ = s.opensky_bbox_tuple
