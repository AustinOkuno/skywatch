import pytest

from skywatch.geofence import Geofence, GeofenceEngine
from skywatch.models import EntityKind, Observation
from tests.traffic_helpers import make_obs

# Port box around (lon -97.35, lat 27.825)
PORT = [[-97.40, 27.80], [-97.30, 27.80], [-97.30, 27.85], [-97.40, 27.85]]
IN = (27.825, -97.35)
OUT = (27.70, -97.35)
EDGE_IN = (27.8001, -97.35)  # just inside the south edge
EDGE_OUT = (27.7999, -97.35)  # just outside


def fence(**kw: object) -> Geofence:
    base: dict[str, object] = dict(id=1, name="Port", polygon=PORT)
    base.update(kw)
    return Geofence(**base)


def vessel(lat: float, lon: float, t: float, eid: str = "367000001") -> Observation:
    return make_obs(lat, lon, t, entity_id=eid, kind=EntityKind.VESSEL)


def run(
    engine: GeofenceEngine, points: list[tuple[float, float]], eid: str = "367000001"
) -> list[str]:
    out: list[str] = []
    for i, (lat, lon) in enumerate(points):
        for ev in engine.process(
            make_obs(lat, lon, 10.0 * i, entity_id=eid, kind=EntityKind.VESSEL)
        ):
            out.append(ev.type)
    return out


def test_enter_and_exit_need_two_confirmations() -> None:
    eng = GeofenceEngine([fence()])
    obs_seq = [OUT, OUT, IN, IN, IN, OUT, OUT]
    events: list[tuple[int, str]] = []
    for i, (lat, lon) in enumerate(obs_seq):
        o = make_obs(lat, lon, 10.0 * i, entity_id="367000001", kind=EntityKind.VESSEL)
        events += [(i, e.type) for e in eng.process(o)]
    assert events == [(3, "geofence_enter"), (6, "geofence_exit")]


def test_jitter_on_boundary_does_not_spam() -> None:
    eng = GeofenceEngine([fence()])
    jitter = [EDGE_OUT, EDGE_IN] * 10
    assert run(eng, jitter) == []


def test_first_sighting_inside_counts_as_enter_after_confirmation() -> None:
    eng = GeofenceEngine([fence()])
    assert run(eng, [IN]) == []
    eng2 = GeofenceEngine([fence()])
    assert run(eng2, [IN, IN]) == ["geofence_enter"]
    assert eng2.inside("vessel:367000001") == {1}


def test_confirm_count_one_is_immediate() -> None:
    eng = GeofenceEngine([fence()], confirm_count=1)
    assert run(eng, [OUT, IN, OUT]) == ["geofence_enter", "geofence_exit"]
    with pytest.raises(ValueError):
        GeofenceEngine(confirm_count=0)


def test_event_carries_fence_and_observation() -> None:
    eng = GeofenceEngine([fence()])
    eng.process(make_obs(*IN, 0, kind=EntityKind.VESSEL, entity_id="1"))
    o = make_obs(*IN, 10, kind=EntityKind.VESSEL, entity_id="1")
    (ev,) = eng.process(o)
    assert ev.fence.name == "Port"
    assert ev.observation is o
    assert ev.track_key == "vessel:1"
    assert ev.at == o.observed_at


def test_kind_filter_and_disabled() -> None:
    eng = GeofenceEngine([fence(kinds=frozenset({EntityKind.VESSEL}))])
    for t in (0, 10):
        assert eng.process(make_obs(*IN, t, kind=EntityKind.AIRCRAFT)) == []
    eng2 = GeofenceEngine([fence(enabled=False)])
    assert run(eng2, [IN, IN, IN]) == []


def test_late_observations_ignored() -> None:
    eng = GeofenceEngine([fence()])
    eng.process(make_obs(*IN, 10, kind=EntityKind.VESSEL, entity_id="1"))
    # Older and equal timestamps must not count toward confirmation.
    assert eng.process(make_obs(*IN, 5, kind=EntityKind.VESSEL, entity_id="1")) == []
    assert eng.process(make_obs(*IN, 10, kind=EntityKind.VESSEL, entity_id="1")) == []
    assert eng.inside("vessel:1") == set()
    assert len(eng.process(make_obs(*IN, 20, kind=EntityKind.VESSEL, entity_id="1"))) == 1


def test_forget_track_silent_or_lost() -> None:
    eng = GeofenceEngine([fence()])
    run(eng, [IN, IN])
    at = make_obs(t=100).observed_at
    assert eng.forget_track("vessel:367000001", at) == []
    assert eng.inside("vessel:367000001") == set()
    # After forgetting, re-entry must be confirmed again.
    eng2 = GeofenceEngine([fence()])
    run(eng2, [IN, IN])
    (ev,) = eng2.forget_track("vessel:367000001", at, emit_lost=True)
    assert (ev.type, ev.reason, ev.observation) == ("geofence_exit", "lost", None)
    assert eng2.forget_track("unknown", at, emit_lost=True) == []


def test_update_and_remove_fence_at_runtime() -> None:
    eng = GeofenceEngine([fence()])
    assert run(eng, [IN, IN]) == ["geofence_enter"]
    # Replacing the polygon keeps state: no duplicate enter while still inside.
    bigger = [[-97.5, 27.7], [-97.2, 27.7], [-97.2, 27.9], [-97.5, 27.9]]
    eng.upsert_fence(fence(polygon=bigger))
    events = [e.type for i in (2, 3) for e in eng.process(vessel(*IN, 10.0 * i))]
    assert events == []
    # Shrink the fence away from the vessel: exit after confirmation.
    far = [[-90.0, 20.0], [-89.0, 20.0], [-89.0, 21.0]]
    eng.upsert_fence(fence(polygon=far))
    events = [e.type for i in (4, 5) for e in eng.process(vessel(*IN, 10.0 * i))]
    assert events == ["geofence_exit"]
    eng.remove_fence(1)
    assert eng.fences == {}
    assert run(eng, [IN, IN]) == []


def test_disable_drops_state() -> None:
    eng = GeofenceEngine([fence()])
    run(eng, [IN, IN])
    eng.upsert_fence(fence(enabled=False))
    assert eng.inside("vessel:367000001") == set()


def test_multiple_tracks_independent() -> None:
    eng = GeofenceEngine(
        [fence(), fence(id="b", name="B", polygon=[[-98, 27], [-97.36, 27], [-97.36, 28]])]
    )
    a = run(eng, [IN, IN], eid="1")
    b = run(eng, [OUT, OUT], eid="2")
    assert a == ["geofence_enter"]
    assert b == []
    assert eng.inside("vessel:1") == {1}


def test_restore_sets_side_without_events() -> None:
    from datetime import UTC, datetime

    from skywatch.geofence import Geofence, GeofenceEngine
    from skywatch.models import EntityKind, Observation

    at = datetime(2026, 12, 1, tzinfo=UTC)
    box = [(-98.6, 29.4), (-98.4, 29.4), (-98.4, 29.6), (-98.6, 29.6)]
    eng = GeofenceEngine([Geofence(1, "box", box)])
    o = Observation(
        source="t",
        kind=EntityKind.VESSEL,
        entity_id="x",
        observed_at=at,
        received_at=at,
        lat=29.5,
        lon=-98.5,
    )
    eng.restore(o)
    assert eng.inside("vessel:x") == {1}
    eng.restore(o.model_copy(update={"lon": -99.0}))  # not newer: ignored
    assert eng.inside("vessel:x") == {1} and eng.track_count == 1
