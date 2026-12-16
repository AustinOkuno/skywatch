from datetime import UTC, datetime, timedelta

import pytest

from skywatch.models import EntityKind, Observation
from skywatch.pipeline import (
    Outcome,
    PipelineConfig,
    RejectReason,
    TrackPipeline,
    stale_window,
)

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def obs(
    t: float = 0.0,
    *,
    entity_id: str = "a1b2c3",
    kind: EntityKind = EntityKind.AIRCRAFT,
    source: str = "opensky",
    recv_delay: float = 1.0,
    lat: float = 29.5,
) -> Observation:
    observed = T0 + timedelta(seconds=t)
    return Observation(
        source=source,
        kind=kind,
        entity_id=entity_id,
        observed_at=observed,
        received_at=observed + timedelta(seconds=recv_delay),
        lat=lat,
        lon=-98.5,
    )


def test_new_then_updated() -> None:
    p = TrackPipeline()
    r1 = p.process(obs(0))
    r2 = p.process(obs(5, lat=29.6))
    assert (r1.outcome, r2.outcome) == (Outcome.NEW, Outcome.UPDATED)
    assert r1.accepted and r1.is_current and r1.reason is None
    assert r1.track_key == "aircraft:a1b2c3"
    current = p.get("aircraft:a1b2c3")
    assert current is not None and current.lat == 29.6
    assert p.stats.new == 1 and p.stats.updated == 1 and p.stats.received == 2


def test_exact_duplicate_dropped_even_from_other_source() -> None:
    p = TrackPipeline()
    p.process(obs(0))
    again = p.process(obs(0))
    other_src = p.process(obs(0, source="sbs", lat=29.7))
    assert again.outcome is Outcome.DUPLICATE and not again.accepted
    assert other_src.outcome is Outcome.DUPLICATE
    assert p.stats.duplicate == 2
    current = p.get("aircraft:a1b2c3")
    assert current is not None and current.lat == 29.5


def test_same_time_different_tracks_not_duplicates() -> None:
    p = TrackPipeline()
    assert p.process(obs(0, entity_id="aaa")).outcome is Outcome.NEW
    assert p.process(obs(0, entity_id="bbb")).outcome is Outcome.NEW
    assert p.process(obs(0, entity_id="aaa", kind=EntityKind.VESSEL)).outcome is Outcome.NEW


def test_redelivered_late_message_is_duplicate_not_late() -> None:
    p = TrackPipeline()
    for t in (0, 5, 10):
        p.process(obs(t))
    assert p.process(obs(5)).outcome is Outcome.DUPLICATE


def test_out_of_order_kept_as_history_but_does_not_move_track() -> None:
    p = TrackPipeline()
    p.process(obs(10, lat=30.0))
    r = p.process(obs(5, lat=10.0))
    assert r.outcome is Outcome.LATE
    assert r.accepted and not r.is_current
    current = p.get("aircraft:a1b2c3")
    assert current is not None and current.lat == 30.0
    assert p.stats.late == 1
    # a newer one still updates
    assert p.process(obs(15, lat=31.0)).outcome is Outcome.UPDATED


def test_message_beyond_horizon_rejected() -> None:
    p = TrackPipeline(PipelineConfig(horizon=timedelta(minutes=10)))
    p.process(obs(600, entity_id="newest"))
    ok = p.process(obs(1, entity_id="other"))  # 599s behind: within horizon
    old = p.process(obs(-1, entity_id="other2"))  # 601s behind
    assert ok.outcome is Outcome.NEW
    assert old.outcome is Outcome.REJECTED and old.reason is RejectReason.TOO_OLD
    assert not old.accepted
    assert p.stats.rejected_too_old == 1 and p.stats.rejected == 1


def test_future_timestamp_beyond_skew_rejected() -> None:
    p = TrackPipeline(PipelineConfig(future_skew=timedelta(seconds=30)))
    within = p.process(obs(0, recv_delay=-30))
    beyond = p.process(obs(100, entity_id="x", recv_delay=-31))
    assert within.outcome is Outcome.NEW
    assert beyond.outcome is Outcome.REJECTED and beyond.reason is RejectReason.FUTURE
    assert p.stats.rejected_future == 1
    # a rejected future message must not advance the watermark
    assert p.watermark == T0


def test_stale_expiry_per_kind() -> None:
    p = TrackPipeline()
    p.process(obs(0, entity_id="plane", source="sbs"))  # sbs: no delivery allowance
    p.process(obs(0, entity_id="123456789", kind=EntityKind.VESSEL, source="aisstream"))
    assert p.expire(T0 + timedelta(seconds=60)) == []  # exactly at the window: still live
    assert p.expire(T0 + timedelta(seconds=61)) == ["aircraft:plane"]
    assert p.get("aircraft:plane") is None
    assert p.expire(T0 + timedelta(minutes=9)) == []
    assert p.expire(T0 + timedelta(minutes=10, seconds=1)) == ["vessel:123456789"]
    assert len(p) == 0 and p.stats.expired == 2


def test_source_delay_allowance() -> None:
    """Polled/relayed sources get extra time before a track is called stale."""
    p = TrackPipeline()
    p.process(obs(0, entity_id="plane"))  # opensky: 60 s + 60 s
    p.process(obs(0, entity_id="111111111", kind=EntityKind.VESSEL, source="openwaters"))
    p.process(obs(0, entity_id="222222222", kind=EntityKind.VESSEL, source="aisstream"))
    # One missed 30 s OpenSky poll plus 15 s-old positions is not stale.
    assert p.expire(T0 + timedelta(seconds=90)) == []
    assert p.expire(T0 + timedelta(seconds=121)) == ["aircraft:plane"]
    # Open Waters' ~1 min relay delay must not expire a vessel aisstream would keep.
    assert p.expire(T0 + timedelta(minutes=10, seconds=1)) == ["vessel:222222222"]
    assert p.expire(T0 + timedelta(minutes=12)) == []
    assert p.expire(T0 + timedelta(minutes=13, seconds=1)) == ["vessel:111111111"]
    assert stale_window(EntityKind.VESSEL, "unknown") == timedelta(minutes=10)


def test_updated_track_not_expired() -> None:
    p = TrackPipeline()
    p.process(obs(0))
    p.process(obs(50))
    assert p.expire(T0 + timedelta(seconds=100)) == []


def test_late_message_after_expiry_does_not_resurrect_track() -> None:
    p = TrackPipeline()
    p.process(obs(100))
    p.expire(T0 + timedelta(seconds=221))  # opensky: 60 s window + 60 s allowance
    assert p.process(obs(50)).outcome is Outcome.LATE
    assert p.get("aircraft:a1b2c3") is None
    # but fresh data brings it back as new
    assert p.process(obs(300)).outcome is Outcome.NEW


def test_dedupe_memory_bounded_per_track() -> None:
    p = TrackPipeline(PipelineConfig(dedupe_window=4))
    for t in range(10):
        p.process(obs(t))
    assert p.process(obs(9)).outcome is Outcome.DUPLICATE
    assert p.process(obs(6)).outcome is Outcome.DUPLICATE
    # forgotten timestamp is no longer recognised as a duplicate, but is still late
    assert p.process(obs(2)).outcome is Outcome.LATE


def test_track_memory_bounded_lru() -> None:
    p = TrackPipeline(PipelineConfig(max_tracks=3))
    for i in range(5):
        p.process(obs(i, entity_id=f"e{i}"))
    assert p.remembered_tracks == 3
    assert len(p) == 3
    assert p.stats.evicted == 2
    assert p.get("aircraft:e0") is None and p.get("aircraft:e4") is not None


def test_lru_touch_keeps_active_track() -> None:
    p = TrackPipeline(PipelineConfig(max_tracks=2))
    p.process(obs(0, entity_id="a"))
    p.process(obs(1, entity_id="b"))
    p.process(obs(2, entity_id="a"))  # touch a
    p.process(obs(3, entity_id="c"))  # evicts b
    assert p.get("aircraft:a") is not None
    assert p.get("aircraft:b") is None


def test_expire_forgets_old_memory() -> None:
    p = TrackPipeline()
    for i in range(100):
        p.process(obs(0, entity_id=f"e{i}"))
    p.expire(T0 + timedelta(hours=1))
    # Stale tracks leave current state at once, but their dedupe memory is kept
    # while a straggler could still pass the horizon check (watermark is still 0).
    assert len(p) == 0 and p.remembered_tracks == 100
    p.process(obs(3600, entity_id="fresh"))  # data time moves on
    p.expire(T0 + timedelta(hours=1))
    assert p.remembered_tracks == 1 and len(p) == 1


def test_straggler_after_quiet_period_cannot_regress_track() -> None:
    """Found by hypothesis: the wall clock ran >10 min ahead of the data, expiry
    forgot the track's memory, and a 1 s-old straggler came back as NEW."""
    p = TrackPipeline()
    p.process(obs(2, entity_id="a"))
    p.expire(T0 + timedelta(seconds=2 + 601))
    assert len(p) == 0
    r = p.process(obs(1, entity_id="a"))
    assert r.outcome == Outcome.LATE and len(p) == 0


def test_stats_as_dict_and_config_validation() -> None:
    p = TrackPipeline()
    p.process(obs(0))
    d = p.stats.as_dict()
    assert d["received"] == 1 and d["new"] == 1 and d["rejected"] == 0
    with pytest.raises(ValueError):
        PipelineConfig(dedupe_window=0)
    with pytest.raises(ValueError):
        PipelineConfig(stale_windows={EntityKind.AIRCRAFT: timedelta(seconds=1)})


def test_deterministic_replay() -> None:
    stream = [obs(t, entity_id=e) for t, e in [(0, "a"), (5, "b"), (9, "a"), (5, "b"), (3, "a")]]
    runs = []
    for _ in range(2):
        p = TrackPipeline()
        runs.append([p.process(o).outcome for o in stream])
    assert runs[0] == runs[1]
    assert runs[0] == [Outcome.NEW, Outcome.NEW, Outcome.UPDATED, Outcome.DUPLICATE, Outcome.LATE]


def test_restore_seeds_current_state_without_stats() -> None:
    p = TrackPipeline()
    assert p.restore([obs(10, entity_id="a"), obs(5, entity_id="a"), obs(3, entity_id="b")]) == 2
    assert p.get("aircraft:a").observed_at == T0 + timedelta(seconds=10)  # type: ignore[union-attr]
    assert p.stats.received == 0 and p.watermark == T0 + timedelta(seconds=10)
    assert p.process(obs(10, entity_id="a")).outcome == Outcome.DUPLICATE
    assert p.process(obs(8, entity_id="a")).outcome == Outcome.LATE
    assert p.process(obs(11, entity_id="a")).outcome == Outcome.UPDATED


def test_expire_reports_evicted_tracks_once() -> None:
    p = TrackPipeline(PipelineConfig(max_tracks=1))
    p.process(obs(0, entity_id="a"))
    p.process(obs(1, entity_id="b"))  # evicts a
    p.process(obs(2, entity_id="c"))  # evicts b
    p.process(obs(3, entity_id="b"))  # b is back (evicting c): b must not be reported
    assert p.expire(T0 + timedelta(seconds=4)) == ["aircraft:a", "aircraft:c"]
    assert p.expire(T0 + timedelta(seconds=4)) == []
