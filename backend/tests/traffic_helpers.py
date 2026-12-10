"""Tiny seeded clean-traffic generator for integrity tests ONLY.

Straight-ish aircraft legs over Texas and slow vessels in the Gulf. The richer
``skywatch.sim`` replaces this for real evaluation.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

from skywatch.geo import destination_point
from skywatch.models import EntityKind, Observation

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def make_obs(
    lat: float = 29.5,
    lon: float = -98.5,
    t: float = 0.0,
    *,
    entity_id: str = "abc123",
    kind: EntityKind = EntityKind.AIRCRAFT,
    source: str = "test",
    **kw: object,
) -> Observation:
    at = T0 + timedelta(seconds=t)
    return Observation(
        source=source,
        kind=kind,
        entity_id=entity_id,
        observed_at=at,
        received_at=at + timedelta(seconds=1),
        lat=lat,
        lon=lon,
        **kw,  # type: ignore[arg-type]
    )


def clean_traffic(
    n_aircraft: int = 20,
    n_vessels: int = 10,
    duration_s: float = 1800.0,
    seed: int = 1,
    id_offset: int = 0,
) -> list[Observation]:
    """``id_offset`` keeps IDs distinct when concatenating several runs; otherwise
    tracks from different runs merge into one and produce garbage steps."""
    rng = random.Random(seed)
    out: list[Observation] = []
    for i in range(n_aircraft):
        lat, lon = rng.uniform(27.0, 33.0), rng.uniform(-103.0, -95.0)
        speed = rng.uniform(120.0, 240.0)
        heading = rng.uniform(0, 360)
        alt = rng.uniform(3000.0, 11000.0)
        vrate = rng.choice((0.0, 0.0, 8.0, -8.0))
        turn = 0.0
        source = "opensky" if i % 2 else "sbs"
        start = rng.uniform(0, 60)
        t = start
        while t < duration_s:
            if rng.random() < 0.02:  # occasionally start/stop a standard-rate turn
                turn = rng.choice((0.0, 3.0, -3.0))
            dt = 5.0 + rng.uniform(-0.5, 0.5)
            heading = (heading + turn * dt + rng.gauss(0, 0.3)) % 360
            speed = min(260.0, max(100.0, speed + rng.gauss(0, 0.5)))
            alt = min(12000.0, max(1000.0, alt + vrate * dt))
            lat, lon = destination_point(lat, lon, heading, speed * dt)
            nlat, nlon = destination_point(lat, lon, rng.uniform(0, 360), abs(rng.gauss(0, 10)))
            at = T0 + timedelta(seconds=t)
            out.append(
                Observation(
                    source=source,
                    kind=EntityKind.AIRCRAFT,
                    entity_id=f"a{i + id_offset:05x}",
                    observed_at=at,
                    received_at=at + timedelta(seconds=rng.uniform(0.5, 2.0)),
                    lat=nlat,
                    lon=nlon,
                    altitude_m=alt + rng.gauss(0, 8),
                    speed_mps=speed + rng.gauss(0, 1),
                    heading_deg=heading,
                    vertical_rate_mps=vrate,
                    callsign=f"TST{i}",
                )
            )
            t += dt
    for i in range(n_vessels):
        lat, lon = rng.uniform(27.2, 29.2), rng.uniform(-97.0, -94.0)
        speed = rng.uniform(2.5, 10.0)
        heading = rng.uniform(0, 360)
        t = rng.uniform(0, 60)
        while t < duration_s:
            dt = 10.0 + rng.uniform(-1, 1)
            heading = (heading + rng.gauss(0, 0.5)) % 360
            speed = min(12.0, max(2.0, speed + rng.gauss(0, 0.05)))
            lat, lon = destination_point(lat, lon, heading, speed * dt)
            nlat, nlon = destination_point(lat, lon, rng.uniform(0, 360), abs(rng.gauss(0, 3)))
            at = T0 + timedelta(seconds=t)
            out.append(
                Observation(
                    source="aisstream",
                    kind=EntityKind.VESSEL,
                    entity_id=str(367_000_000 + i + id_offset),
                    observed_at=at,
                    received_at=at + timedelta(seconds=rng.uniform(0.5, 3.0)),
                    lat=nlat,
                    lon=nlon,
                    speed_mps=max(0.0, speed + rng.gauss(0, 0.1)),
                    heading_deg=heading,
                    callsign=f"MV TEST {i}",
                )
            )
            t += dt
    out.sort(key=lambda o: o.received_at)
    return out
