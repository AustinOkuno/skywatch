import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

import pytest

from skywatch.models import KNOTS_TO_MPS, EntityKind
from skywatch.replay.rebase import payload_time
from skywatch.replay.recorder import encode_message, read_recording
from skywatch.sim import (
    Messiness,
    SimConfig,
    SimResult,
    haversine_m,
    simulate,
    truth_by_track,
)

FIXTURES = Path(__file__).parent / "fixtures"
SMALL = SimConfig(seed=3, duration_s=300, n_aircraft=8, n_vessels=6)


@pytest.fixture(scope="module")
def clean() -> SimResult:
    return simulate(SMALL)


def _bytes(r: SimResult) -> bytes:
    return b"".join(encode_message(m) for m in r.messages)


def test_same_seed_identical_output(clean: SimResult) -> None:
    again = simulate(SMALL)
    assert _bytes(again) == _bytes(clean)
    assert again.truth == clean.truth


def test_different_seed_differs(clean: SimResult) -> None:
    other = simulate(SimConfig(seed=4, duration_s=300, n_aircraft=8, n_vessels=6))
    assert _bytes(other) != _bytes(clean)


def test_committed_fixture_is_reproducible() -> None:
    """The fixture is `skywatch simulate --minutes 20 --seed 42 --messy`."""
    cfg = SimConfig(
        seed=42, duration_s=1200, n_aircraft=25, n_vessels=15, messiness=Messiness.messy()
    )
    expected = (FIXTURES / "texas_sample.jsonl").read_bytes()
    assert _bytes(simulate(cfg)) == expected, (
        "sim output changed: regenerate with `skywatch simulate --minutes 20 --seed 42 "
        "--aircraft 25 --vessels 15 --messy --out tests/fixtures/texas_sample.jsonl`"
    )
    assert len(expected) < 2_500_000


def test_messages_sorted_and_utc(clean: SimResult) -> None:
    times = [m.received_at for m in clean.messages]
    assert times == sorted(times)
    assert all(t.tzinfo == UTC for t in times)
    assert clean.stats["messages"] == clean.stats["clean_messages"] == len(clean.messages)


def test_opensky_payload_shape(clean: SimResult) -> None:
    polls = [m for m in clean.messages if m.source == "opensky"]
    assert polls
    gaps = [(b.payload["time"] - a.payload["time"]) for a, b in pairwise(polls)]
    assert all(9 <= g <= 16 for g in gaps)
    for m in polls:
        p = m.payload
        assert set(p) == {"time", "states"} and isinstance(p["time"], int)
        assert len(p["states"]) == SMALL.n_aircraft
        assert m.received_at >= datetime.fromtimestamp(p["time"], UTC)
        for s in p["states"]:
            assert len(s) == 18
            icao, cs, country, t_pos, last, lon, lat, baro, gnd, vel, trk, vr = s[:12]
            assert len(icao) == 6 and int(icao, 16) >= 0xA00000
            assert isinstance(cs, str) and len(cs) == 8
            assert country == "United States"
            assert isinstance(t_pos, int) and t_pos <= last <= p["time"]
            assert 25 < lat < 33 and -102 < lon < -93
            assert isinstance(gnd, bool)
            if gnd:
                assert baro is None and vr is None
            else:
                assert 0 < baro < 13000
                assert 70 <= vel <= 250
                assert abs(vr) <= 15.5
            assert 0 <= trk < 360
            assert isinstance(s[14], str) and len(s[14]) == 4  # squawk
            assert s[16] == 0 and isinstance(s[17], int)


def test_aisstream_payload_shape(clean: SimResult) -> None:
    ais = [m for m in clean.messages if m.source == "aisstream"]
    kinds = Counter(m.payload["MessageType"] for m in ais)
    assert kinds["PositionReport"] > 0 and kinds["ShipStaticData"] > 0
    for m in ais:
        p = m.payload
        meta = p["MetaData"]
        assert set(meta) >= {"MMSI", "ShipName", "latitude", "longitude", "time_utc"}
        assert len(str(meta["MMSI"])) == 9
        assert meta["time_utc"].endswith(" +0000 UTC")
        frac = meta["time_utc"].split(" ")[1].split(".")[1]
        assert len(frac) == 9
        pt = payload_time(m)
        assert pt is not None and m.received_at >= pt
        body = p["Message"][p["MessageType"]]
        assert body["UserID"] == meta["MMSI"]
        if p["MessageType"] == "PositionReport":
            assert body["Latitude"] == meta["latitude"]
            assert 25.5 < body["Latitude"] < 30.5 and -98 < body["Longitude"] < -93.5
            assert 0 <= body["Sog"] * KNOTS_TO_MPS <= 10.5
            assert body["TrueHeading"] == 511 or 0 <= body["TrueHeading"] < 360
            assert body["Timestamp"] == pt.second
        else:
            assert body["Name"].strip() == meta["ShipName"].strip()


def test_ais_report_intervals_between_2_and_30s(clean: SimResult) -> None:
    by_mmsi: dict[int, list[datetime]] = {}
    for m in clean.messages:
        if m.source == "aisstream" and m.payload["MessageType"] == "PositionReport":
            pt = payload_time(m)
            assert pt is not None
            by_mmsi.setdefault(m.payload["MetaData"]["MMSI"], []).append(pt)
    assert len(by_mmsi) == SMALL.n_vessels
    for times in by_mmsi.values():
        times.sort()
        for a, b in pairwise(times):
            assert 1.9 <= (b - a).total_seconds() <= 30.1


def test_truth_is_physically_plausible(clean: SimResult) -> None:
    tracks = truth_by_track(clean.truth)
    kinds = Counter(k.split(":")[0] for k in tracks)
    assert kinds == {"aircraft": SMALL.n_aircraft, "vessel": SMALL.n_vessels}
    for obs in tracks.values():
        for a, b in pairwise(obs):
            dt = (b.observed_at - a.observed_at).total_seconds()
            if dt <= 0:
                continue
            implied = haversine_m(a.lat, a.lon, b.lat, b.lon) / dt
            limit = max(a.speed_mps or 0, b.speed_mps or 0) + 2.0
            assert implied <= limit
        for o in obs:
            if o.kind is EntityKind.VESSEL:
                assert o.speed_mps is not None and o.speed_mps <= 10.0
            assert o.received_at >= o.observed_at


def test_aircraft_climb_descend_and_turn() -> None:
    r = simulate(SimConfig(seed=11, duration_s=900, n_aircraft=20, n_vessels=0))
    vr = [o.vertical_rate_mps for o in r.truth if o.vertical_rate_mps is not None]
    assert max(vr) > 5 and min(vr) < -5
    turned = 0
    for obs in truth_by_track(r.truth).values():
        hdgs = [o.heading_deg for o in obs if o.heading_deg is not None and not o.on_ground]
        if hdgs and max(abs((b - a + 180) % 360 - 180) for a, b in pairwise(hdgs)) > 5:
            turned += 1
    assert turned >= 5


MESSY = Messiness(duplicate_rate=0.1, late_rate=0.1, drop_rate=0.1, late_delay_s=(10.0, 60.0))


def test_messiness_proportions() -> None:
    cfg = SimConfig(seed=5, duration_s=900, n_aircraft=5, n_vessels=20, messiness=MESSY)
    r = simulate(cfg)
    n = r.stats["clean_messages"]
    assert n > 2000
    kept = n - r.stats["dropped"]
    assert r.stats["dropped"] / n == pytest.approx(0.1, abs=0.02)
    assert r.stats["late"] / kept == pytest.approx(0.1, abs=0.02)
    assert r.stats["duplicated"] / kept == pytest.approx(0.1, abs=0.02)
    assert len(r.messages) == kept + r.stats["duplicated"] - r.stats["late_after_end"]
    # Observable in the data itself:
    payloads = Counter(json.dumps(m.payload, sort_keys=True) for m in r.messages)
    seen_dups = sum(c - 1 for c in payloads.values())
    # Copies delivered after the recording's end are cut (late_after_end).
    assert r.stats["duplicated"] - r.stats["late_after_end"] <= seen_dups <= r.stats["duplicated"]
    late = [m for m in r.messages if (m.received_at - payload_time(m)).total_seconds() > 5]  # type: ignore[operator]
    assert len(late) == pytest.approx(r.stats["late"] * 1.1, rel=0.15)
    # late delivery shows up as payload-time disorder in receive order
    disorder = 0
    latest: dict[str, datetime] = {}
    for m in r.messages:
        pt = payload_time(m)
        assert pt is not None
        if m.source in latest and pt < latest[m.source] - timedelta(seconds=5):
            disorder += 1
        latest[m.source] = max(pt, latest.get(m.source, pt))
    assert disorder >= r.stats["late"] * 0.8
    # truth is unaffected by messiness
    assert r.truth == simulate(SimConfig(seed=5, duration_s=900, n_aircraft=5, n_vessels=20)).truth


def test_outages_create_gaps_then_reconnect() -> None:
    cfg = SimConfig(
        seed=9,
        duration_s=1200,
        n_aircraft=5,
        n_vessels=8,
        messiness=Messiness(outages_per_source=1),
    )
    r = simulate(cfg)
    assert {o.source for o in r.outages} == {"opensky", "aisstream"}
    for o in r.outages:
        assert 180 <= (o.end - o.start).total_seconds() <= 420
        times = [m.received_at for m in r.messages if m.source == o.source]
        assert not any(o.start <= t < o.end for t in times)
        assert any(t < o.start for t in times) and any(t >= o.end for t in times)
    assert r.stats["outage_lost"] > 0
    assert r.stats["dropped"] == r.stats["late"] == r.stats["duplicated"] == 0


def test_messy_preset_fixture_stats() -> None:
    stats_lines = list(read_recording(FIXTURES / "texas_sample.jsonl"))
    sources = Counter(m.source for m in stats_lines)
    assert sources["opensky"] > 50 and sources["aisstream"] > 1000


def test_config_validation() -> None:
    with pytest.raises(ValueError):
        SimConfig(start=datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        SimConfig(duration_s=0)
