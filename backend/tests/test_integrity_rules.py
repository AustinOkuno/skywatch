from collections import Counter
from datetime import timedelta

import pytest
from pydantic import ValidationError

from skywatch.geo import destination_point
from skywatch.integrity import IntegrityEngine, IntegrityEvent, RulesConfig
from skywatch.integrity.evaluate import run_rules
from skywatch.models import EntityKind, Observation
from tests.traffic_helpers import T0, clean_traffic, make_obs

START = (29.5, -98.5)


def straight(
    n: int = 20,
    *,
    speed: float = 200.0,
    heading: float = 90.0,
    dt: float = 5.0,
    eid: str = "abc123",
    kind: EntityKind = EntityKind.AIRCRAFT,
    alt: float | None = 9000.0,
    start: tuple[float, float] = START,
    t0: float = 0.0,
    source: str = "test",
) -> list[Observation]:
    out = []
    lat, lon = start
    for i in range(n):
        out.append(
            make_obs(
                lat,
                lon,
                t0 + i * dt,
                entity_id=eid,
                kind=kind,
                source=source,
                speed_mps=speed,
                heading_deg=heading,
                altitude_m=alt,
            )
        )
        lat, lon = destination_point(lat, lon, heading, speed * dt)
    return out


def run(obs: list[Observation], config: RulesConfig | None = None) -> list[IntegrityEvent]:
    eng = IntegrityEngine(config)
    return [e for o in obs for e in eng.process(o)]


def rules(events: list[IntegrityEvent]) -> Counter[str]:
    return Counter(e.rule for e in events)


def test_clean_straight_tracks_are_silent() -> None:
    assert run(straight()) == []
    assert run(straight(kind=EntityKind.VESSEL, speed=8, dt=10, alt=None, eid="1")) == []


def test_clean_generated_traffic_is_silent() -> None:
    assert run_rules(clean_traffic(n_aircraft=15, n_vessels=8, duration_s=900, seed=11)) == []


# ------------------------------------------------------------------ position_jump
def test_position_jump_single_teleport_fires_once() -> None:
    obs = straight()
    lat, lon = destination_point(obs[10].lat, obs[10].lon, 0, 50_000)
    obs[10] = obs[10].model_copy(update={"lat": lat, "lon": lon})
    events = run(obs)
    assert rules(events) == Counter({"position_jump": 1})
    (ev,) = events
    assert ev.observed_at == obs[10].observed_at
    assert ev.track_key == "aircraft:abc123"
    assert isinstance(ev.details["implied_speed_mps"], float)
    assert ev.details["implied_speed_mps"] > 350


def test_position_jump_vessel_threshold() -> None:
    obs = straight(kind=EntityKind.VESSEL, speed=8, dt=10, alt=None, eid="2")
    lat, lon = destination_point(obs[5].lat, obs[5].lon, 180, 2_000)  # 200 m/s for a ship
    obs[5] = obs[5].model_copy(update={"lat": lat, "lon": lon})
    assert rules(run(obs)) == Counter({"position_jump": 1})


def test_position_jump_slack_absorbs_tiny_dt_noise() -> None:
    # 300 m apart 0.1 s later: 3000 m/s naively, but within noise slack.
    a = make_obs(*START, 0.0)
    lat, lon = destination_point(*START, 90, 300)
    b = make_obs(lat, lon, 0.1)
    assert run([a, b]) == []


def test_persistent_relocation_is_one_jump_no_duplicate() -> None:
    first = straight(n=10)
    lat, lon = destination_point(first[-1].lat, first[-1].lon, 0, 80_000)
    second = straight(n=20, start=(lat, lon), t0=50.0)
    assert rules(run(first + second)) == Counter({"position_jump": 1})


# ------------------------------------------------------------------ duplicate_id
def test_duplicate_id_interleaved_clone() -> None:
    real = straight(n=30)
    clone = [
        o.model_copy(
            update={
                "lat": destination_point(o.lat, o.lon, 200, 60_000)[0],
                "lon": destination_point(o.lat, o.lon, 200, 60_000)[1],
                "observed_at": o.observed_at + timedelta(seconds=2.5),
            }
        )
        for o in real[10:]
    ]
    stream = sorted(real + clone, key=lambda o: o.observed_at)
    c = rules(run(stream))
    assert c["duplicate_id"] == 1  # cooldown suppresses repeats
    assert c["position_jump"] == 1  # only the first clone message
    assert c["kinematic_inconsistency"] == 0


def test_duplicate_id_cooldown_override() -> None:
    real = straight(n=40)
    clone = [
        o.model_copy(
            update={
                "lon": o.lon + 0.8,
                "observed_at": o.observed_at + timedelta(seconds=2.5),
            }
        )
        for o in real[5:]
    ]
    stream = sorted(real + clone, key=lambda o: o.observed_at)
    cfg = RulesConfig.model_validate({"duplicate_id": {"cooldown_s": 30}})
    assert rules(run(stream, cfg))["duplicate_id"] >= 4


# ------------------------------------------------------------------ kinematic
@pytest.mark.parametrize("factor", [0.0, 0.2, 3.0])
def test_kinematic_wrong_reported_speed(factor: float) -> None:
    obs = straight()
    obs[8] = obs[8].model_copy(update={"speed_mps": 200.0 * factor})
    events = run(obs)
    assert rules(events) == Counter({"kinematic_inconsistency": 1})
    assert events[0].observed_at == obs[8].observed_at


def test_kinematic_real_speed_step_adopted_after_one_alarm() -> None:
    # Reported speed jumps 200 -> 260 instantly and stays there (implied lags).
    obs = straight(n=30)
    obs = [o.model_copy(update={"speed_mps": 260.0}) if i >= 15 else o for i, o in enumerate(obs)]
    assert rules(run(obs))["kinematic_inconsistency"] <= 1


def _takeoff_roll(gap_s: float) -> list[Observation]:
    """Parked (last report t=20), brakes released at t=30, a 3 m/s^2 takeoff roll,
    next report only at t=20+gap_s (polling gap / dropped messages)."""
    out = [
        make_obs(*START, t, speed_mps=0.0, heading_deg=90.0, on_ground=True) for t in (0, 10, 20)
    ]
    for t in (20 + gap_s, 20 + gap_s + 7):
        roll = t - 30
        lat, lon = destination_point(*START, 90.0, 0.5 * 3.0 * roll**2)
        out.append(make_obs(lat, lon, t, speed_mps=3.0 * roll, heading_deg=90.0, on_ground=True))
    return out


def test_kinematic_takeoff_roll_across_polling_gap_is_silent() -> None:
    # Reported 66 m/s after a 32 s gap whose average speed was 23 m/s (the recorded
    # fixture case). Not a fault: speed changed plausibly within the gap.
    assert run(_takeoff_roll(32.0)) == []


def test_kinematic_slow_airborne_speed_fault_still_caught() -> None:
    # x0.1 on an 80 m/s climb-out: the change (7 m/s^2 over 11 s) passes the accel
    # check, so only the implied-speed check (end speed, not mean) catches it.
    obs = straight(speed=80.0, dt=11.0, alt=600.0)
    obs[8] = obs[8].model_copy(update={"speed_mps": 8.0})
    assert rules(run(obs)) == Counter({"kinematic_inconsistency": 1})


def test_kinematic_impossible_turn() -> None:
    obs = straight()
    obs[10] = obs[10].model_copy(update={"heading_deg": 270.0})
    events = run(obs)
    assert rules(events)["kinematic_inconsistency"] >= 1
    assert any("turn rate" in e.message for e in events)


def test_kinematic_turn_ignored_when_slow() -> None:
    obs = straight(kind=EntityKind.VESSEL, speed=1.0, dt=10, alt=None, eid="3")
    obs[5] = obs[5].model_copy(update={"heading_deg": 200.0})
    assert run(obs) == []


def orbit(
    n: int = 12, *, speed: float = 150.0, turn_dps: float = 8.0, dt: float = 30.0
) -> list[Observation]:
    """A constant-rate turn (e.g. a trainer orbiting) sampled every ``dt`` s, as OpenSky
    polling delivers it. The path is flown in 1 s steps, so samples sit on the arc."""
    out = []
    lat, lon, heading = *START, 0.0
    for i in range(n):
        out.append(
            make_obs(lat, lon, i * dt, speed_mps=speed, heading_deg=heading, altitude_m=1900.0)
        )
        for _ in range(int(dt)):
            lat, lon = destination_point(lat, lon, heading, speed)
            heading = (heading + turn_dps) % 360
    return out


def test_kinematic_tight_orbit_between_polls_is_silent() -> None:
    # 240 deg of turn per 30 s poll: the chord is ~41 % of the arc flown, so distance/dt
    # (62 m/s) is far below the true 150 m/s. The pattern behind the real-traffic false
    # alarms (docs/METRICS.md, "Live data results"); the old two-sided check fired on it.
    obs = orbit()
    two_sided = RulesConfig.model_validate({"kinematic_inconsistency": {"maneuver_turn_deg": 180}})
    assert rules(run(obs, two_sided))["kinematic_inconsistency"] >= 1
    assert run(obs) == []


def test_kinematic_position_jump_during_turn_still_caught() -> None:
    # Implied > reported is impossible however the aircraft turns (chord <= arc).
    # 10 km off the orbit: ~330 m/s implied, under position_jump's 350 m/s limit.
    obs = orbit()
    lat, lon = destination_point(obs[6].lat, obs[6].lon, 45.0, 10_000.0)
    obs[6] = obs[6].model_copy(update={"lat": lat, "lon": lon})
    events = run(obs)
    assert any(e.rule == "kinematic_inconsistency" and "implied" in e.message for e in events)


def test_kinematic_wrong_speed_during_turn_still_caught() -> None:
    # x3 reported speed in a turn, at ADS-B cadence (5 s): the implied-speed check is
    # one-sided there, the acceleration check against the trusted speed still fires.
    # (At 30 s polling the same fault is missed: 300 m/s over 30 s is under the
    # acceleration limit. The cost of the fix, measured in docs/METRICS.md.)
    obs = orbit(n=40, dt=5.0)
    obs[20] = obs[20].model_copy(update={"speed_mps": 450.0})
    events = run(obs)
    assert [e.rule for e in events] == ["kinematic_inconsistency"]
    assert "acceleration" in events[0].message


# ------------------------------------------------------------------ altitude
def test_altitude_spike_fires_once_not_on_recovery() -> None:
    obs = straight()
    obs[7] = obs[7].model_copy(update={"altitude_m": 12500.0})
    events = run(obs)
    assert rules(events) == Counter({"altitude_implausible": 1})
    assert events[0].observed_at == obs[7].observed_at


def test_altitude_real_step_adopted() -> None:
    # A genuine level change reported after a coverage gap is accepted after
    # one alarm at most, not alarmed on every following point.
    obs = straight(n=30)
    obs = [
        o.model_copy(update={"altitude_m": 11000.0}) if i >= 15 else o for i, o in enumerate(obs)
    ]
    assert rules(run(obs))["altitude_implausible"] == 1


def test_altitude_out_of_bounds_is_critical() -> None:
    events = run(straight(n=2, alt=25_000.0))
    assert [e.severity for e in events if e.rule == "altitude_implausible"] == [
        "critical",
        "critical",
    ]
    assert run(straight(n=3, alt=-100.0)) == []


def test_climb_within_limits_is_silent() -> None:
    obs = straight(n=20)
    obs = [o.model_copy(update={"altitude_m": 3000.0 + 20.0 * 5 * i}) for i, o in enumerate(obs)]
    assert run(obs) == []


# ------------------------------------------------------------------ spoofing_cluster
def cluster(n_ids: int, n_steps: int = 6) -> list[Observation]:
    out: list[Observation] = []
    for k in range(n_ids):
        out += straight(n=n_steps, eid=f"f0000{k}", start=(30.0, -97.0))
    return sorted(out, key=lambda o: o.observed_at)


def test_spoofing_cluster_fires_for_each_fake_id() -> None:
    events = run(cluster(4))
    spoof = [e for e in events if e.rule == "spoofing_cluster"]
    assert {e.track_key for e in spoof} == {f"aircraft:f0000{k}" for k in range(4)}
    assert all(e.severity == "critical" for e in spoof)
    assert len(spoof) == 4  # cooldown: once per id


def test_two_close_aircraft_are_not_a_cluster() -> None:
    assert run(cluster(2)) == []


def test_parked_or_slow_objects_do_not_cluster() -> None:
    moored = []
    for k in range(5):
        moored += straight(
            n=5, eid=str(100 + k), kind=EntityKind.VESSEL, speed=0.0, dt=10, alt=None
        )
    assert run(sorted(moored, key=lambda o: o.observed_at)) == []


def test_spoofing_cluster_min_ids_override() -> None:
    cfg = RulesConfig.model_validate({"spoofing_cluster": {"min_ids": 2}})
    assert rules(run(cluster(2), cfg))["spoofing_cluster"] == 2


# ------------------------------------------------------------------ silent_receiver
def two_sources(n: int = 100) -> list[Observation]:
    a = straight(n=n, dt=2, eid="aaa001", source="opensky")
    b = straight(n=n, dt=2, eid="bbb001", source="sbs", start=(31, -99), t0=1)
    return sorted(a + b, key=lambda o: o.received_at)


def test_silent_receiver_fires_once_per_outage() -> None:
    eng = IntegrityEngine()
    events: list[IntegrityEvent] = []
    for o in two_sources():
        if o.source == "sbs" and o.observed_at > T0 + timedelta(seconds=60):
            continue  # sbs goes silent
        events += eng.tick(o.received_at)
        events += eng.process(o)
    silent = [e for e in events if e.rule == "silent_receiver"]
    assert [e.track_key for e in silent] == ["source:sbs"]
    # learned cadence 2 s -> threshold max(60, 10*2) = 60 s after last message
    last_sbs = T0 + timedelta(seconds=59 + 1)  # observed + 1 s latency
    assert silent[0].observed_at - last_sbs >= timedelta(seconds=60)
    assert silent[0].observed_at - last_sbs < timedelta(seconds=63)


def test_silent_receiver_rearms_after_recovery() -> None:
    eng = IntegrityEngine(
        RulesConfig.model_validate(
            {"silent_receiver": {"expected_interval_s": {"sbs": 2, "opensky": 2}}}
        )
    )
    for o in two_sources(10):
        eng.process(o)
    base = T0 + timedelta(seconds=30)
    eng.process(make_obs(t=29, source="opensky", entity_id="ccc"))
    assert [e.track_key for e in eng.tick(base + timedelta(seconds=10))] == []
    eng.process(make_obs(t=95, source="opensky", entity_id="ccc"))
    assert [e.track_key for e in eng.tick(base + timedelta(seconds=67))] == ["source:sbs"]
    assert eng.tick(base + timedelta(seconds=68)) == []  # once per outage
    eng.process(make_obs(t=100, source="sbs", entity_id="ddd"))
    eng.process(make_obs(t=200, source="opensky", entity_id="ccc"))
    assert [e.track_key for e in eng.tick(T0 + timedelta(seconds=200))] == ["source:sbs"]


def test_all_sources_silent_is_not_a_receiver_fault() -> None:
    eng = IntegrityEngine()
    for o in two_sources():
        eng.process(o)
    assert eng.tick(T0 + timedelta(hours=1)) == []
    cfg = RulesConfig.model_validate({"silent_receiver": {"require_active_peer": False}})
    eng2 = IntegrityEngine(cfg)
    for o in two_sources():
        eng2.process(o)
    assert len(eng2.tick(T0 + timedelta(hours=1))) == 2


def test_silent_receiver_needs_learned_cadence() -> None:
    eng = IntegrityEngine()
    for o in two_sources(5):  # fewer than min_messages per source
        eng.process(o)
    assert eng.tick(T0 + timedelta(hours=1)) == []


# ------------------------------------------------------------------ config & state
def test_config_from_json_and_disable() -> None:
    cfg = RulesConfig.model_validate_json('{"position_jump": {"enabled": false}}')
    obs = straight()
    obs[10] = obs[10].model_copy(update={"lat": obs[10].lat + 1})
    assert run(obs, cfg) == []
    # Partial override keeps other defaults.
    assert cfg.position_jump.vessel_max_speed_mps == 30.0
    assert cfg.duplicate_id == RulesConfig().duplicate_id


def test_config_threshold_override_changes_outcome() -> None:
    obs = straight(speed=300.0)  # fast but legal under defaults
    assert run(obs) == []
    strict = RulesConfig.model_validate(
        {"position_jump": {"aircraft_max_speed_mps": 150, "aircraft_slack_m": 0}}
    )
    assert rules(run(obs, strict))["position_jump"] >= 1


def test_config_rejects_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        RulesConfig.model_validate({"position_jmp": {}})
    with pytest.raises(ValidationError):
        RulesConfig.model_validate({"position_jump": {"max_speed": 1}})


def test_late_and_duplicate_messages_ignored() -> None:
    obs = straight(n=5)
    eng = IntegrityEngine()
    for o in obs:
        eng.process(o)
    far = obs[1].model_copy(update={"lat": 10.0})
    assert eng.process(far) == []  # older than last seen
    assert eng.process(obs[-1]) == []  # exact duplicate


def test_state_is_bounded_and_prunable() -> None:
    eng = IntegrityEngine(RulesConfig(max_tracks=5))
    for k in range(20):
        eng.process(make_obs(t=k, entity_id=f"id{k}", speed_mps=100.0, heading_deg=0.0))
    assert eng.track_count == 5
    eng.prune(T0 + timedelta(hours=1), max_age_s=60)
    assert eng.track_count == 0


def _batched_feeds(minutes: int, ow_outage: tuple[float, float] | None = None) -> list[Observation]:
    """aisstream streams every 0.5 s; opensky delivers 20 rows per 30 s poll; openwaters
    relays 15 rows about once a minute (gaps 45-100 s), each row ~60 s old on arrival."""
    out: list[Observation] = []
    for i in range(minutes * 120):
        out.append(make_obs(t=i * 0.5, source="aisstream", entity_id=f"v{i % 7}"))
    for k in range(minutes * 2):
        for r in range(20):
            out.append(make_obs(t=k * 30.0, source="opensky", entity_id=f"a{r}"))
    t, k = 0.0, 0
    while t < minutes * 60:
        if ow_outage is None or not ow_outage[0] <= t < ow_outage[1]:
            for r in range(15):
                o = make_obs(t=t - 60, source="openwaters", entity_id=f"w{r}")
                out.append(o.model_copy(update={"received_at": T0 + timedelta(seconds=t)}))
        t += (45, 100, 60, 75)[k % 4]
        k += 1
    return sorted(out, key=lambda o: o.received_at)


def _silent(obs: list[Observation], cfg: RulesConfig | None = None) -> list[IntegrityEvent]:
    eng = IntegrityEngine(cfg)
    events: list[IntegrityEvent] = []
    last_tick = None
    for o in obs:
        if last_tick is None or o.received_at - last_tick >= timedelta(seconds=1):
            events += eng.tick(o.received_at)
            last_tick = o.received_at
        events += eng.process(o)
    return [e for e in events if e.rule == "silent_receiver"]


def test_batched_and_delayed_sources_do_not_alarm() -> None:
    assert _silent(_batched_feeds(30)) == []
    # Without the delivery-gap term the per-row EWMA (~0 s) leaves only the 60 s
    # floor, and every 100 s Open Waters batch gap would alarm.
    old = RulesConfig.model_validate({"silent_receiver": {"batch_silence_factor": 0.01}})
    assert {e.track_key for e in _silent(_batched_feeds(30), old)} == {"source:openwaters"}


def test_batched_source_outage_still_alarms() -> None:
    silent = _silent(_batched_feeds(30, ow_outage=(600, 1200)))
    assert [e.track_key for e in silent] == ["source:openwaters"]
    gap = silent[0].details["silence_s"]
    assert isinstance(gap, float) and 200 < gap < 420  # ~3 typical delivery gaps
