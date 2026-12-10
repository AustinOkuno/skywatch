from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from skywatch.models import EntityKind
from skywatch.schemas import Alert, GeofenceCreate, Track

SQUARE = [[-97.40, 27.80], [-97.30, 27.80], [-97.30, 27.85], [-97.40, 27.85]]


def test_geofence_defaults_and_closed_ring_opened() -> None:
    g = GeofenceCreate.model_validate({"name": "P", "polygon": [*SQUARE, SQUARE[0]]})
    assert len(g.polygon) == 4
    assert g.kinds == [EntityKind.AIRCRAFT, EntityKind.VESSEL] and g.enabled


@pytest.mark.parametrize(
    "body",
    [
        {"name": "P", "polygon": SQUARE[:2]},  # too few points
        {"name": "P", "polygon": [[27.8, -97.4], [27.8, -97.3], [27.85, -97.3]] + [[0, 200]]},
        {"name": "P", "polygon": [[0, 0], [0, 0], [0, 0], [0, 0]]},  # degenerate
        {"name": "", "polygon": SQUARE},
        {"name": "P", "polygon": SQUARE, "kinds": []},
        {"name": "P", "polygon": SQUARE, "id": 3},  # id not accepted on create
    ],
)
def test_geofence_create_rejects_bad_input(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        GeofenceCreate.model_validate(body)


def test_track_json_matches_api_contract() -> None:
    t = Track(
        track_key="aircraft:a1b2c3",
        kind=EntityKind.AIRCRAFT,
        entity_id="a1b2c3",
        callsign="SWA1234",
        source="opensky",
        lat=29.53,
        lon=-98.47,
        altitude_m=3048.0,
        speed_mps=128.6,
        heading_deg=271.0,
        observed_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
    )
    d = t.model_dump(mode="json")
    assert d["observed_at"] == "2026-12-01T12:00:00Z" and d["stale"] is False
    assert list(d) == [
        "track_key", "kind", "entity_id", "callsign", "source", "lat", "lon",
        "altitude_m", "speed_mps", "heading_deg", "observed_at", "stale",
    ]  # fmt: skip


def test_alert_rejects_unknown_type_and_naive_time() -> None:
    base = dict(
        id=1, severity="info", track_key="k", message="m", lat=0.0, lon=0.0,
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )  # fmt: skip
    Alert.model_validate({**base, "type": "integrity"})
    with pytest.raises(ValidationError):
        Alert.model_validate({**base, "type": "bogus"})
    with pytest.raises(ValidationError):
        Alert.model_validate({**base, "type": "integrity", "created_at": datetime(2026, 12, 1)})
