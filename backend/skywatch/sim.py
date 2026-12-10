"""Deterministic Texas traffic simulator.

Produces :class:`~skywatch.ingest.base.RawMessage` objects in the exact upstream
payload formats (OpenSky ``/api/states/all`` responses and aisstream.io
``PositionReport`` / ``ShipStaticData`` messages) plus the clean ground-truth
:class:`~skywatch.models.Observation` list, for demos, replay fixtures and
Track Integrity evaluation.

Everything is a pure function of :class:`SimConfig`: no wall clock, no global
random state. Each component draws from its own ``random.Random`` seeded with a
string derived from ``config.seed`` so adding an entity type never perturbs the
others.

Ground truth semantics: one observation per entity per *clean* report (before
messiness is applied), with ``observed_at`` = the timestamp an adapter would
read from the payload and ``received_at`` = the clean receive time. Dropped,
duplicated, delayed or outage-lost messages do not change the truth.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from skywatch.ingest.base import RawMessage
from skywatch.models import FEET_TO_M, KNOTS_TO_MPS, EntityKind, Observation

EARTH_RADIUS_M = 6_371_000.0

DEFAULT_START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

ROLLOUT_DECEL_MPS2 = 2.5
"""Braking deceleration after touchdown (typical airliner rollout: 2-3 m/s^2)."""

# --------------------------------------------------------------------------- geo


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(x, y)) % 360.0


def destination(lat: float, lon: float, brg_deg: float, dist_m: float) -> tuple[float, float]:
    d = dist_m / EARTH_RADIUS_M
    b = math.radians(brg_deg)
    p1, l1 = math.radians(lat), math.radians(lon)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(
        math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2)
    )
    return math.degrees(p2), (math.degrees(l2) + 540.0) % 360.0 - 180.0


def _turn_toward(current: float, target: float, max_step: float) -> float:
    diff = (target - current + 540.0) % 360.0 - 180.0
    return (current + max(-max_step, min(max_step, diff))) % 360.0


def _approach(value: float, target: float, max_step: float) -> float:
    return value + max(-max_step, min(max_step, target - value))


# --------------------------------------------------------------------------- places

LatLon = tuple[float, float]

AIRPORTS: dict[str, LatLon] = {
    "KSAT": (29.5337, -98.4698),  # San Antonio
    "KAUS": (30.1945, -97.6699),  # Austin-Bergstrom
    "KIAH": (29.9902, -95.3368),  # Houston Intercontinental
    "KHOU": (29.6454, -95.2789),  # Houston Hobby
}

# Points well away from the airports used as origins/destinations for
# through-traffic (towards DFW, El Paso, Mexico, the Gulf, Louisiana).
EN_ROUTE_FIXES: dict[str, LatLon] = {
    "NORTH": (31.6, -97.2),
    "WEST": (30.4, -100.6),
    "SOUTHWEST": (28.0, -99.9),
    "GULF": (28.2, -95.6),
    "EAST": (30.3, -93.9),
}

# Water routes, ordered seaward -> berth. Coordinates trace the dredged
# channels roughly so vessels stay in water.
WATER_ROUTES: dict[str, list[LatLon]] = {
    "houston_ship_channel": [
        (29.2600, -94.6100),  # Galveston fairway, offshore
        (29.3300, -94.6900),  # Galveston jetties
        (29.3480, -94.7400),  # Bolivar Roads
        (29.4200, -94.8200),
        (29.5300, -94.9000),
        (29.6200, -94.9700),  # Morgan's Point
        (29.6800, -94.9900),  # Barbours Cut
        (29.7300, -95.0900),
        (29.7280, -95.2000),  # Turning basin approach
    ],
    "galveston_harbor": [
        (29.2600, -94.6100),
        (29.3300, -94.6900),
        (29.3480, -94.7400),
        (29.3100, -94.7900),  # Galveston wharves
    ],
    "corpus_christi": [
        (27.7700, -96.9700),  # offshore Aransas Pass fairway
        (27.8330, -97.0350),  # jetties
        (27.8380, -97.0700),
        (27.8350, -97.2000),  # Corpus Christi Ship Channel
        (27.8200, -97.3300),
        (27.8120, -97.3950),  # Inner Harbor
    ],
    "freeport": [
        (28.8500, -95.2300),  # offshore fairway
        (28.9300, -95.2900),  # jetties
        (28.9430, -95.3080),
        (28.9500, -95.3350),  # Port Freeport
    ],
}

ANCHORAGES: dict[str, LatLon] = {
    "galveston_anchorage": (29.1800, -94.5300),
    "corpus_anchorage": (27.7300, -96.9200),
    "freeport_anchorage": (28.8000, -95.1500),
}

# Offshore coastal lane, roughly parallel to the coast in >20 m of water.
OFFSHORE_LANE: list[LatLon] = [
    (27.6500, -96.9000),
    (28.1000, -96.3500),
    (28.5000, -95.6500),
    (28.8000, -95.0500),
    (29.1000, -94.4500),
]

AIRLINES = ("SWA", "AAL", "UAL", "DAL", "SKW", "ENY", "FFT", "NKS", "JBU", "ASA")

SHIP_NAMES = (
    "GULF VOYAGER",
    "LONE STAR SPIRIT",
    "BAYOU TRADER",
    "ARANSAS BELLE",
    "TEXAS PRIDE",
    "SAN JACINTO",
    "COASTAL RANGER",
    "PELICAN",
    "BRAZOS STAR",
    "GALVESTON EXPRESS",
    "CRESCENT MOON",
    "MATAGORDA",
    "SEA HAWK",
    "PADRE ISLAND",
    "NUECES RIVER",
    "MARITIME HOPE",
    "OCEAN GRACE",
    "STOLT VIGOR",
    "MAERSK HOUSTON",
    "EAGLE TACOMA",
    "BW LIONESS",
    "NORDIC ORION",
    "HOS BRIGADOON",
    "CAPT JOHN",
    "MISS KATHERINE",
)

DESTINATIONS = {
    "houston_ship_channel": "USHOU",
    "galveston_harbor": "USGLS",
    "corpus_christi": "USCRP",
    "freeport": "USFPO",
}

# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class Messiness:
    """Knobs for realistic delivery faults. Rates are per message, in [0, 1]."""

    duplicate_rate: float = 0.0
    late_rate: float = 0.0
    late_delay_s: tuple[float, float] = (5.0, 90.0)
    drop_rate: float = 0.0
    outages_per_source: int = 0
    outage_duration_s: tuple[float, float] = (180.0, 420.0)

    @classmethod
    def messy(cls) -> Messiness:
        return cls(
            duplicate_rate=0.03,
            late_rate=0.04,
            drop_rate=0.02,
            outages_per_source=1,
        )

    @property
    def enabled(self) -> bool:
        return bool(
            self.duplicate_rate or self.late_rate or self.drop_rate or self.outages_per_source
        )


@dataclass(frozen=True)
class SimConfig:
    seed: int = 42
    start: datetime = DEFAULT_START
    duration_s: float = 1800.0
    n_aircraft: int = 25
    n_vessels: int = 15
    opensky_poll_s: tuple[float, float] = (10.0, 15.0)
    messiness: Messiness = field(default_factory=Messiness)

    def __post_init__(self) -> None:
        if self.start.tzinfo is None:
            raise ValueError("SimConfig.start must be timezone-aware")
        if self.duration_s <= 0:
            raise ValueError("duration_s must be positive")


@dataclass(frozen=True)
class Outage:
    source: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class SimResult:
    """Simulator output. ``messages`` is sorted by ``received_at`` (receive order)."""

    messages: list[RawMessage]
    truth: list[Observation]
    outages: list[Outage]
    stats: dict[str, int]


# --------------------------------------------------------------------------- state


@dataclass(frozen=True, slots=True)
class _AcState:
    lat: float
    lon: float
    alt_m: float
    speed_mps: float
    track_deg: float
    vrate_mps: float
    on_ground: bool


@dataclass(frozen=True, slots=True)
class _VesselState:
    lat: float
    lon: float
    sog_mps: float
    cog_deg: float
    heading_deg: float
    nav_status: int


@dataclass
class _Aircraft:
    icao24: str
    callsign: str
    squawk: str
    category: int
    geo_offset_m: float
    route: list[LatLon]
    origin: LatLon
    dest_is_airport: bool
    cruise_alt_m: float
    cruise_speed_mps: float
    depart_at_s: int
    history: list[_AcState] = field(default_factory=list)


@dataclass
class _Vessel:
    mmsi: int
    name: str
    callsign: str
    imo: int
    ship_type: int
    dims: tuple[int, int, int, int]
    draught: float
    destination: str
    route: list[LatLon]
    cruise_mps: float
    anchored: bool
    has_gyro: bool
    history: list[_VesselState] = field(default_factory=list)


def _offset_waypoint(rng: random.Random, a: LatLon, b: LatLon) -> LatLon:
    """A waypoint near the midpoint of a-b, pushed sideways to force turns."""
    mid_brg = bearing_deg(*a, *b)
    dist = haversine_m(*a, *b)
    mid = destination(*a, mid_brg, dist * rng.uniform(0.35, 0.65))
    return destination(*mid, mid_brg + rng.choice((-90.0, 90.0)), rng.uniform(5e3, 30e3))


def _make_aircraft(rng: random.Random, idx: int, duration_s: float) -> _Aircraft:
    airports = list(AIRPORTS.values())
    fixes = list(EN_ROUTE_FIXES.values())
    roll = rng.random()
    if roll < 0.45:  # airport to airport
        origin, dest = rng.sample(airports, 2)
        dest_is_airport = True
    elif roll < 0.7:  # departure outbound
        origin, dest = rng.choice(airports), rng.choice(fixes)
        dest_is_airport = False
    elif roll < 0.9:  # arrival inbound
        origin, dest = rng.choice(fixes), rng.choice(airports)
        dest_is_airport = True
    else:  # overflight
        origin, dest = rng.sample(fixes, 2)
        dest_is_airport = False
    route = [origin, _offset_waypoint(rng, origin, dest), dest]
    icao = 0xA00000 + rng.randrange(0x0DF7C7)
    category = rng.choice((3, 4, 4, 4, 6))
    return _Aircraft(
        icao24=f"{icao + idx:06x}",
        callsign=f"{rng.choice(AIRLINES)}{rng.randrange(10, 9999)}",
        squawk=f"{rng.randrange(8)}{rng.randrange(8)}{rng.randrange(8)}{rng.randrange(8)}",
        category=category,
        geo_offset_m=rng.uniform(20.0, 160.0),
        route=route,
        origin=origin,
        dest_is_airport=dest_is_airport,
        cruise_alt_m=rng.uniform(7000.0, 11500.0),
        cruise_speed_mps=rng.uniform(200.0, 250.0),
        depart_at_s=(
            rng.randrange(0, max(1, int(duration_s * 0.3)))
            if origin in AIRPORTS.values() and rng.random() < 0.3
            else -1
        ),
    )


def _target_alt(ac: _Aircraft, dist_from_origin: float, dist_to_dest: float) -> float:
    origin_is_airport = ac.origin in AIRPORTS.values()
    climb = dist_from_origin * 0.08 if origin_is_airport else ac.cruise_alt_m
    descend = dist_to_dest * 0.055 if ac.dest_is_airport else ac.cruise_alt_m
    return max(0.0, min(ac.cruise_alt_m, climb, descend))


def _target_speed(ac: _Aircraft, alt_m: float) -> float:
    frac = min(1.0, alt_m / 9000.0)
    return 72.0 + (ac.cruise_speed_mps - 72.0) * frac


def _simulate_aircraft(ac: _Aircraft, rng: random.Random, steps: int) -> None:
    """Integrate at 1 s steps, filling ``ac.history[t]`` for t in [0, steps]."""
    origin, dest = ac.route[0], ac.route[-1]
    total = haversine_m(*origin, *dest)
    if ac.depart_at_s >= 0:
        # Starts parked at the origin, departs later.
        lat, lon = origin
        progress_m = 0.0
    else:
        progress_m = total * rng.uniform(0.05, 0.85)
        lat, lon = destination(*origin, bearing_deg(*origin, *dest), progress_m)
    wp = 1 if progress_m < haversine_m(*origin, *ac.route[1]) else 2
    track = bearing_deg(lat, lon, *ac.route[wp])
    d_from = haversine_m(*origin, lat, lon)
    d_to = haversine_m(lat, lon, *dest)
    alt = _target_alt(ac, d_from, d_to) if ac.depart_at_s < 0 else 0.0
    # Mid-flight aircraft start slightly off their profile to produce climbs/descents.
    if ac.depart_at_s < 0 and alt > 1000.0:
        alt = max(600.0, alt + rng.uniform(-1500.0, 800.0))
    speed = _target_speed(ac, alt) if ac.depart_at_s < 0 else 0.0
    vrate = 0.0
    on_ground = ac.depart_at_s >= 0
    landed = False
    accel = 1.2
    for t in range(steps + 1):
        ac.history.append(_AcState(lat, lon, alt, speed, track, vrate, on_ground))
        if landed:
            # Landing rollout: brake along the runway heading, then stay parked.
            # (An instant 75 -> 0 m/s stop is physically impossible and made the
            # kinematic rule fire on clean traffic.)
            if speed > 0.0:
                speed = max(0.0, speed - ROLLOUT_DECEL_MPS2)
                lat, lon = destination(lat, lon, track, speed)
            continue
        if on_ground and t < ac.depart_at_s:
            continue
        # Waypoint sequencing.
        tgt = ac.route[wp]
        if wp < len(ac.route) - 1 and haversine_m(lat, lon, *tgt) < 4000.0:
            wp += 1
            tgt = ac.route[wp]
        d_to = haversine_m(lat, lon, *dest)
        d_from = haversine_m(*origin, lat, lon)
        if ac.dest_is_airport and d_to < 2500.0 and alt < 250.0:
            landed, on_ground = True, True
            alt, vrate = 0.0, 0.0
            continue
        if on_ground:  # takeoff roll
            speed = min(80.0, speed + 3.0)
            if speed >= 75.0:
                on_ground = False
        track = _turn_toward(track, bearing_deg(lat, lon, *tgt), 3.0)  # standard-rate turn
        if not on_ground:
            target_alt = _target_alt(ac, d_from, d_to)
            if ac.dest_is_airport and d_to < 25000.0:
                target_alt = min(target_alt, d_to * 0.05)
            new_alt = _approach(alt, target_alt, 15.0 if target_alt > alt else 12.0)
            vrate = new_alt - alt
            alt = new_alt
            speed = _approach(speed, _target_speed(ac, alt), accel)
        lat, lon = destination(lat, lon, track, speed)


def _make_vessel(rng: random.Random, idx: int, used_names: set[str]) -> _Vessel:
    names = [n for n in SHIP_NAMES if n not in used_names] or list(SHIP_NAMES)
    name = rng.choice(names)
    used_names.add(name)
    roll = rng.random()
    anchored = False
    if roll < 0.55:
        key = rng.choice(list(WATER_ROUTES))
        route = list(WATER_ROUTES[key])
        if rng.random() < 0.5:
            route.reverse()  # outbound
        dest = DESTINATIONS[key] if route[-1] == WATER_ROUTES[key][-1] else "GULF OF MEXICO"
        kind = rng.choice(("tanker", "cargo", "tug"))
    elif roll < 0.75:
        anchored = True
        key = rng.choice(list(ANCHORAGES))
        center = ANCHORAGES[key]
        route = [destination(*center, rng.uniform(0, 360), rng.uniform(0, 3000))]
        dest = "ANCHORAGE"
        kind = rng.choice(("tanker", "cargo"))
    else:
        route = list(OFFSHORE_LANE)
        if rng.random() < 0.5:
            route.reverse()
        dest = "USCRP" if route[-1] == OFFSHORE_LANE[0] else "USHOU"
        kind = rng.choice(("cargo", "tanker", "fishing"))
    ship_type, dims, draught, cruise = {
        "tanker": (80, (rng.randint(150, 220), rng.randint(25, 45), 16, 16), 11.5, 6.0),
        "cargo": (70, (rng.randint(140, 250), rng.randint(20, 50), 16, 16), 10.0, 7.0),
        "tug": (52, (20, 10, 5, 5), 3.5, 4.5),
        "fishing": (30, (18, 8, 4, 4), 3.0, 4.0),
    }[kind]
    return _Vessel(
        mmsi=int(rng.choice(("366", "367", "368", "338"))) * 1_000_000 + rng.randrange(1_000_000),
        name=name,
        callsign=f"W{rng.choice('ABCDEFGHJKLMNPQRSTUVWXYZ')}{rng.randrange(1000, 9999)}",
        imo=9_000_000 + rng.randrange(1_000_000) if kind in ("tanker", "cargo") else 0,
        ship_type=ship_type,
        dims=dims,
        draught=draught,
        destination=dest,
        route=route,
        cruise_mps=min(10.0, cruise * rng.uniform(0.8, 1.4)),
        anchored=anchored,
        has_gyro=kind in ("tanker", "cargo") or rng.random() < 0.3,
    )


def _simulate_vessel(v: _Vessel, rng: random.Random, steps: int) -> None:
    if v.anchored:
        lat, lon = v.route[0]
        heading = rng.uniform(0, 360)
        for _ in range(steps + 1):
            # Swing at anchor: tiny drift, slowly rotating heading.
            heading = (heading + rng.uniform(-0.05, 0.05)) % 360.0
            lat, lon = destination(lat, lon, heading, rng.uniform(0.0, 0.05))
            sog = rng.uniform(0.0, 0.1)
            v.history.append(_VesselState(lat, lon, sog, heading, heading, 1))
        return
    # Start somewhere along the first half of the route.
    seg = rng.randrange(0, max(1, len(v.route) - 2))
    a, b = v.route[seg], v.route[seg + 1]
    lat, lon = destination(*a, bearing_deg(*a, *b), haversine_m(*a, *b) * rng.uniform(0, 0.8))
    wp = seg + 1
    cog = bearing_deg(lat, lon, *v.route[wp])
    sog = v.cruise_mps
    moored = False
    for _ in range(steps + 1):
        drift = rng.uniform(-3.0, 3.0) if sog > 0.5 else 0.0
        status = 5 if moored else 0
        v.history.append(_VesselState(lat, lon, sog, cog, (cog + drift) % 360.0, status))
        if moored:
            continue
        tgt = v.route[wp]
        dist = haversine_m(lat, lon, *tgt)
        if dist < max(150.0, sog * 3):
            if wp == len(v.route) - 1:
                moored, sog = True, 0.0
                continue
            wp += 1
            tgt = v.route[wp]
        # Slow down in the last 2 km of the route.
        remaining = haversine_m(lat, lon, *v.route[-1])
        want = v.cruise_mps if remaining > 2000 else max(1.0, v.cruise_mps * remaining / 2000)
        sog = _approach(sog, want * rng.uniform(0.97, 1.03), 0.05)
        cog = _turn_toward(cog, bearing_deg(lat, lon, *tgt), 1.0)
        lat, lon = destination(lat, lon, cog, sog)


def _interp_vessel(history: list[_VesselState], t: float) -> _VesselState:
    """State at fractional time ``t`` (linear lat/lon interpolation)."""
    i = int(t)
    a = history[i]
    if i + 1 >= len(history):
        return a
    b = history[i + 1]
    f = t - i
    return _VesselState(
        a.lat + (b.lat - a.lat) * f,
        a.lon + (b.lon - a.lon) * f,
        a.sog_mps,
        a.cog_deg,
        a.heading_deg,
        a.nav_status,
    )


# --------------------------------------------------------------------------- payloads


def _round_alt(alt_m: float) -> float:
    """Baro altitude is reported in 25 ft steps, converted to metres."""
    return round(round(alt_m / (25 * FEET_TO_M)) * 25 * FEET_TO_M, 2)


def _ais_time(ts: datetime, rng: random.Random) -> str:
    ns = ts.microsecond * 1000 + rng.randrange(1000)
    return ts.strftime("%Y-%m-%d %H:%M:%S") + f".{ns:09d} +0000 UTC"


def _opensky_state(ac: _Aircraft, s: _AcState, t_pos: int, last_contact: int) -> list[Any]:
    baro = None if s.on_ground else _round_alt(s.alt_m)
    geo = None if s.on_ground else round(s.alt_m + ac.geo_offset_m, 2)
    return [
        ac.icao24,
        f"{ac.callsign:<8}",  # OpenSky pads callsigns to 8 chars
        "United States",
        t_pos,
        last_contact,
        round(s.lon, 4),
        round(s.lat, 4),
        baro,
        s.on_ground,
        round(s.speed_mps, 2),
        round(s.track_deg, 2),
        None if s.on_ground else round(s.vrate_mps, 2),
        None,
        geo,
        ac.squawk,
        False,
        0,
        ac.category,
    ]


def _ais_meta(v: _Vessel, s: _VesselState, time_utc: str) -> dict[str, Any]:
    return {
        "MMSI": v.mmsi,
        "MMSI_String": v.mmsi,
        "ShipName": f"{v.name:<20}",  # AIS names are space padded to 20
        "latitude": round(s.lat, 6),
        "longitude": round(s.lon, 6),
        "time_utc": time_utc,
    }


def _ais_position(v: _Vessel, s: _VesselState, ts: datetime, rng: random.Random) -> dict[str, Any]:
    sog_kn = round(s.sog_mps / KNOTS_TO_MPS, 1)
    return {
        "MessageType": "PositionReport",
        "MetaData": _ais_meta(v, s, _ais_time(ts, rng)),
        "Message": {
            "PositionReport": {
                "Cog": round(s.cog_deg, 1) if s.sog_mps > 0.05 else 360.0,
                "CommunicationState": rng.randrange(1 << 19),
                "Latitude": round(s.lat, 6),
                "Longitude": round(s.lon, 6),
                "MessageID": 1,
                "NavigationalStatus": s.nav_status,
                "PositionAccuracy": True,
                "Raim": False,
                "RateOfTurn": 0,
                "RepeatIndicator": 0,
                "Sog": sog_kn,
                "Spare": 0,
                "SpecialManoeuvreIndicator": 0,
                "Timestamp": ts.second,
                "TrueHeading": round(s.heading_deg) % 360 if v.has_gyro else 511,
                "UserID": v.mmsi,
                "Valid": True,
            }
        },
    }


def _ais_static(v: _Vessel, s: _VesselState, ts: datetime, rng: random.Random) -> dict[str, Any]:
    eta = ts + timedelta(hours=rng.randint(2, 30))
    a, b, c, d = v.dims
    return {
        "MessageType": "ShipStaticData",
        "MetaData": _ais_meta(v, s, _ais_time(ts, rng)),
        "Message": {
            "ShipStaticData": {
                "AisVersion": 2,
                "CallSign": f"{v.callsign:<7}",
                "Destination": f"{v.destination:<20}",
                "Dimension": {"A": a, "B": b, "C": c, "D": d},
                "Dte": False,
                "Eta": {"Day": eta.day, "Hour": eta.hour, "Minute": eta.minute, "Month": eta.month},
                "FixType": 1,
                "ImoNumber": v.imo,
                "MaximumStaticDraught": v.draught,
                "MessageID": 5,
                "Name": f"{v.name:<20}",
                "RepeatIndicator": 0,
                "Spare": False,
                "Type": v.ship_type,
                "UserID": v.mmsi,
                "Valid": True,
            }
        },
    }


def _ais_interval(rng: random.Random, sog_mps: float) -> float:
    if sog_mps < 0.3:
        return rng.uniform(20.0, 30.0)
    if sog_mps < 4.0:
        return rng.uniform(8.0, 14.0)
    if sog_mps < 7.0:
        return rng.uniform(5.0, 9.0)
    return rng.uniform(2.0, 5.0)


# --------------------------------------------------------------------------- messiness


def _apply_messiness(
    msgs: list[RawMessage],
    m: Messiness,
    rng: random.Random,
    start: datetime,
    duration_s: float,
) -> tuple[list[RawMessage], list[Outage], dict[str, int]]:
    stats = {"dropped": 0, "outage_lost": 0, "late": 0, "duplicated": 0}
    outages: list[Outage] = []
    for source in sorted({msg.source for msg in msgs}):
        for _ in range(m.outages_per_source):
            length = rng.uniform(*m.outage_duration_s)
            latest = max(0.0, duration_s * 0.85 - length)
            begin = start + timedelta(seconds=rng.uniform(duration_s * 0.1, max(1.0, latest)))
            outages.append(Outage(source, begin, begin + timedelta(seconds=length)))

    def in_outage(msg: RawMessage) -> bool:
        return any(o.source == msg.source and o.start <= msg.received_at < o.end for o in outages)

    out: list[RawMessage] = []
    for msg in msgs:
        if in_outage(msg):
            stats["outage_lost"] += 1
            continue
        if rng.random() < m.drop_rate:
            stats["dropped"] += 1
            continue
        if rng.random() < m.late_rate:
            delay = rng.uniform(*m.late_delay_s)
            msg = RawMessage(msg.source, msg.received_at + timedelta(seconds=delay), msg.payload)
            stats["late"] += 1
        out.append(msg)
        if rng.random() < m.duplicate_rate:
            again = msg.received_at + timedelta(seconds=rng.uniform(0.0, 2.0))
            out.append(RawMessage(msg.source, again, msg.payload))
            stats["duplicated"] += 1
    return out, outages, stats


# --------------------------------------------------------------------------- driver


def _epoch(ts: datetime) -> int:
    return int(ts.timestamp())


def simulate(config: SimConfig | None = None) -> SimResult:
    """Run the simulator. Same config -> byte-identical output."""
    cfg = config or SimConfig()
    start = cfg.start.astimezone(UTC).replace(microsecond=0)
    steps = int(math.ceil(cfg.duration_s))
    end = start + timedelta(seconds=cfg.duration_s)

    ac_rng = random.Random(f"{cfg.seed}:aircraft")
    aircraft = [_make_aircraft(ac_rng, i, cfg.duration_s) for i in range(cfg.n_aircraft)]
    for ac in aircraft:
        _simulate_aircraft(ac, ac_rng, steps)

    v_rng = random.Random(f"{cfg.seed}:vessels")
    used: set[str] = set()
    vessels = [_make_vessel(v_rng, i, used) for i in range(cfg.n_vessels)]
    for v in vessels:
        _simulate_vessel(v, v_rng, steps)

    messages: list[RawMessage] = []
    truth: list[Observation] = []

    # OpenSky: periodic polls containing every airborne/visible aircraft.
    os_rng = random.Random(f"{cfg.seed}:opensky")
    poll_t = os_rng.uniform(0.0, cfg.opensky_poll_s[1])
    while poll_t < cfg.duration_s:
        poll_epoch = _epoch(start) + int(poll_t)
        received = start + timedelta(seconds=poll_t + os_rng.uniform(0.3, 1.5))
        states: list[list[Any]] = []
        for ac in aircraft:
            age = os_rng.randint(0, 4)
            t_pos = max(0, int(poll_t) - age)
            s = ac.history[t_pos]
            last_contact = min(int(poll_t), t_pos + os_rng.randint(0, age))
            states.append(
                _opensky_state(ac, s, _epoch(start) + t_pos, _epoch(start) + last_contact)
            )
            truth.append(
                Observation(
                    source="opensky",
                    kind=EntityKind.AIRCRAFT,
                    entity_id=ac.icao24,
                    observed_at=start + timedelta(seconds=t_pos),
                    received_at=received,
                    lat=s.lat,
                    lon=s.lon,
                    altitude_m=None if s.on_ground else s.alt_m,
                    speed_mps=s.speed_mps,
                    heading_deg=s.track_deg,
                    vertical_rate_mps=None if s.on_ground else s.vrate_mps,
                    callsign=ac.callsign,
                    on_ground=s.on_ground,
                )
            )
        messages.append(RawMessage("opensky", received, {"time": poll_epoch, "states": states}))
        poll_t += os_rng.uniform(*cfg.opensky_poll_s)

    # aisstream: per-vessel position reports + periodic static data.
    ais_rng = random.Random(f"{cfg.seed}:aisstream")
    for v in vessels:
        t = ais_rng.uniform(0.0, 10.0)
        next_static = ais_rng.uniform(0.0, 360.0)
        while t < cfg.duration_s:
            vs = _interp_vessel(v.history, t)
            ts = start + timedelta(seconds=round(t, 6))
            received = ts + timedelta(seconds=ais_rng.uniform(0.2, 2.0))
            payload = _ais_position(v, vs, ts, ais_rng)
            messages.append(RawMessage("aisstream", received, payload))
            truth.append(
                Observation(
                    source="aisstream",
                    kind=EntityKind.VESSEL,
                    entity_id=str(v.mmsi),
                    observed_at=ts,
                    received_at=received,
                    lat=vs.lat,
                    lon=vs.lon,
                    speed_mps=vs.sog_mps,
                    heading_deg=vs.heading_deg if v.has_gyro else vs.cog_deg,
                    callsign=v.name,
                )
            )
            if t >= next_static:
                sts = ts + timedelta(seconds=ais_rng.uniform(0.5, 1.5))
                messages.append(
                    RawMessage(
                        "aisstream",
                        sts + timedelta(seconds=ais_rng.uniform(0.2, 2.0)),
                        _ais_static(v, vs, sts, ais_rng),
                    )
                )
                next_static = t + 360.0
            t += _ais_interval(ais_rng, vs.sog_mps)

    messages = [m for m in messages if m.received_at < end + timedelta(seconds=5)]
    messages.sort(key=lambda m: (m.received_at, m.source))
    clean_count = len(messages)

    outages: list[Outage] = []
    stats: dict[str, int] = {}
    if cfg.messiness.enabled:
        mess_rng = random.Random(f"{cfg.seed}:messiness")
        messages, outages, stats = _apply_messiness(
            messages, cfg.messiness, mess_rng, start, cfg.duration_s
        )
        # A recording stops for every source at once: late deliveries pushed past
        # the end are lost (otherwise one source "keeps talking" after the other
        # went quiet, which looks exactly like a silent receiver).
        cutoff = end + timedelta(seconds=5)
        stats["late_after_end"] = sum(1 for m in messages if m.received_at >= cutoff)
        messages = [m for m in messages if m.received_at < cutoff]
        messages.sort(key=lambda m: (m.received_at, m.source))
    stats = {"clean_messages": clean_count, "messages": len(messages), **stats}
    truth.sort(key=lambda o: (o.observed_at, o.source, o.entity_id))
    return SimResult(messages=messages, truth=truth, outages=outages, stats=stats)


def truth_by_track(truth: Sequence[Observation]) -> dict[str, list[Observation]]:
    """Group ground-truth observations by ``track_key`` (each list time-ordered)."""
    out: dict[str, list[Observation]] = {}
    for o in truth:
        out.setdefault(o.track_key, []).append(o)
    return out
