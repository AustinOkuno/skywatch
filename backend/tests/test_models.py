from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from skywatch.models import EntityKind, Observation

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def obs(**kw: object) -> Observation:
    base: dict[str, object] = dict(
        source="test",
        kind=EntityKind.AIRCRAFT,
        entity_id="A1B2C3",
        observed_at=T0,
        received_at=T0 + timedelta(seconds=2),
        lat=29.5,
        lon=-98.5,
    )
    base.update(kw)
    return Observation(**base)  # type: ignore[arg-type]


def test_entity_id_normalized_and_track_key() -> None:
    o = obs(entity_id="  A1B2C3 ")
    assert o.entity_id == "a1b2c3"
    assert o.track_key == "aircraft:a1b2c3"


def test_naive_timestamp_rejected() -> None:
    with pytest.raises(ValidationError):
        obs(observed_at=datetime(2026, 12, 1, 12, 0))


def test_timestamps_converted_to_utc() -> None:
    cst = timezone(timedelta(hours=-6))
    o = obs(observed_at=datetime(2026, 12, 1, 6, 0, tzinfo=cst))
    assert o.observed_at == T0
    assert o.latency_s == 2.0


def test_out_of_range_lat_rejected() -> None:
    with pytest.raises(ValidationError):
        obs(lat=91)


def test_heading_wrapped_and_blank_callsign_cleared() -> None:
    o = obs(heading_deg=370.0, callsign="   ")
    assert o.heading_deg == 10.0
    assert o.callsign is None


@pytest.mark.parametrize("field", ["altitude_m", "speed_mps", "heading_deg", "vertical_rate_mps"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_rejected(field: str, value: float) -> None:
    """NaN would reach the WebSocket as bare ``NaN`` (invalid JSON for browsers)."""
    from tests.traffic_helpers import make_obs

    with pytest.raises(ValidationError):
        make_obs(**{field: value})
