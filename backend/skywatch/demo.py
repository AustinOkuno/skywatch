"""Export a recording as a compact timeline for the zero-backend web demo.

``skywatch export-demo`` runs a recording through the *real* live code path —
the adapters' ``parse()`` (:func:`~skywatch.ingest.registry.default_parsers`),
:class:`~skywatch.service.TrackingService` (pipeline, geofence and integrity
engines, housekeeping) — with an in-memory repository and a clock driven by
each message's ``received_at``. Everything the service publishes on its
:class:`~skywatch.service.Broadcaster` (the WebSocket feed) is captured with
its time relative to the start of the recording and written as JSON that the
frontend's demo backend plays back in the browser.

Optionally a few faults are injected (:mod:`skywatch.integrity.faults`) into
the parsed observations so integrity alerts show up; the JSON metadata says so.

Format (``version`` 1)::

    {"version": 1, "start": ISO, "duration_s": float, "meta": {...},
     "geofences": [Geofence...],
     "messages": [[t_s, {"type": "track", "track": {...}}], ...]}

Inside messages every timestamp is seconds since ``start`` (``observed_at``,
``created_at``, ``last_message_at``), coordinates are rounded to 5 decimals,
other floats to 1, and null / default fields are dropped to keep the file small.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from skywatch.ingest.base import RawMessage
from skywatch.ingest.registry import default_parsers
from skywatch.ingest.supervisor import SourceHealth, SourceStatus
from skywatch.integrity.faults import FaultConfig, FaultLabel, inject_faults
from skywatch.models import Observation
from skywatch.schemas import Alert, Geofence, GeofenceCreate, HistoryPoint
from skywatch.service import TrackingService
from skywatch.store.repository import AlertCreate, PruneResult, Repository, WriteResult

FORMAT_VERSION = 1
FAULT_NOTE = "injected faults for demonstration"

# A handful of clearly visible faults; the recording already contains real
# source outages, so no artificial dropouts.
DEMO_FAULTS = FaultConfig(
    position_jump_rate=0.12,
    altitude_spike_rate=0.1,
    kinematic_rate=0.1,
    duplicate_id_rate=0.05,
    spoof_clusters=1,
    source_dropouts=0,
)


class MemoryRepo:
    """Just enough of :class:`Repository` for :class:`TrackingService` offline."""

    def __init__(self, geofences: Sequence[Geofence] = ()) -> None:
        self.geofences = list(geofences)
        self.alerts: list[Alert] = []

    async def write_batch(
        self, history: Sequence[Observation], current: Sequence[Observation]
    ) -> WriteResult:
        return WriteResult(observations_inserted=len(history), tracks_upserted=len(current))

    async def list_geofences(self, *, enabled_only: bool = False) -> list[Geofence]:
        return [g for g in self.geofences if g.enabled or not enabled_only]

    async def insert_alert(self, alert: AlertCreate) -> Alert:
        assert alert.created_at is not None  # the service always passes event time
        stored = Alert(
            id=len(self.alerts) + 1,
            type=alert.type,
            severity=alert.severity,
            track_key=alert.track_key,
            geofence_id=alert.geofence_id,
            rule=alert.rule,
            message=alert.message,
            lat=alert.lat,
            lon=alert.lon,
            created_at=alert.created_at,
        )
        self.alerts.append(stored)
        return stored

    async def get_history(
        self, track_key: str, since: datetime, until: datetime | None = None
    ) -> list[HistoryPoint]:
        return []

    async def prune(self, older_than: datetime) -> PruneResult:
        return PruneResult(observations=0, alerts=0, tracks=0)


def load_demo_geofences(path: Path) -> list[Geofence]:
    """Example geofence file → API ``Geofence`` objects with ids 1..N."""
    raw = json.loads(path.read_text())
    items = raw.get("geofences") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("geofence file must be a JSON list or {'geofences': [...]}")
    out: list[Geofence] = []
    for i, item in enumerate(items, start=1):
        body = {k: v for k, v in dict(item).items() if k != "id"}
        out.append(Geofence(id=i, **GeofenceCreate.model_validate(body).model_dump()))
    return out


def parse_recording(
    messages: Iterable[RawMessage],
) -> tuple[list[Observation], list[tuple[datetime, str]]]:
    """Parse raw messages with the live adapters. Returns observations (in
    receive order) and ``(received_at, source)`` of every raw message."""
    parsers = default_parsers()
    observations: list[Observation] = []
    received: list[tuple[datetime, str]] = []
    for msg in messages:
        received.append((msg.received_at, msg.source))
        parser = parsers.get(msg.source)
        if parser is None:
            continue
        observations.extend(parser(msg))
    return observations, received


# --------------------------------------------------------------------------- compaction
_COORD_KEYS = {"lat", "lon"}
_TIME_KEYS = {"observed_at", "created_at", "last_message_at"}
_DEFAULTS: dict[str, Any] = {"stale": False, "reconnects": 0, "parse_errors": 0}


def _compact(obj: dict[str, Any], start: datetime) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in obj.items():
        if value is None or _DEFAULTS.get(key, object()) == value:
            continue
        if isinstance(value, dict):
            value = _compact(value, start)
        elif key in _TIME_KEYS and isinstance(value, str):
            ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
            value = round((ts - start).total_seconds(), 1)
        elif isinstance(value, float):
            value = round(value, 5 if key in _COORD_KEYS else 1)
        out[key] = value
    return out


# --------------------------------------------------------------------------- export
@dataclass
class DemoExport:
    data: dict[str, Any]
    labels: list[FaultLabel]

    def counts(self) -> dict[str, int]:
        c: dict[str, int] = {}
        for _, msg in self.data["messages"]:
            kind = msg["type"]
            if kind == "alert":
                kind = f"alert:{msg['alert'].get('rule') or msg['alert']['type']}"
            c[kind] = c.get(kind, 0) + 1
        return dict(sorted(c.items()))


async def _run(
    observations: Sequence[Observation],
    received: Sequence[tuple[datetime, str]],
    geofences: Sequence[Geofence],
    start: datetime,
    end: datetime,
    *,
    housekeeping_s: float,
    source_every_s: float,
) -> list[tuple[float, dict[str, Any]]]:
    now = [start]
    repo = MemoryRepo(geofences)
    # MemoryRepo implements every Repository method the service calls offline.
    svc = TrackingService(cast(Repository, repo), [], clock=lambda: now[0])
    for g in geofences:
        svc.fence_changed(g)

    captured: list[tuple[float, dict[str, Any]]] = []
    queue = svc.broadcaster.subscribe()

    async def drain() -> None:
        # Alerts are persisted then published by a background writer in the live
        # service; flush it so they land at the same replay time.
        await svc.alert_writer.flush()
        t = (now[0] - start).total_seconds()
        while not queue.empty():
            captured.append((t, queue.get_nowait()))

    # Source health as the WebSocket would push it. Replayed messages never
    # disconnect, so every source stays "connected"; counts advance over time.
    totals: dict[str, int] = {}
    last_at: dict[str, datetime] = {}

    def publish_sources() -> None:
        for name in sorted(totals):
            health = SourceHealth(
                name=name,
                status=SourceStatus.CONNECTED,
                last_message_at=last_at[name],
                messages_total=totals[name],
            )
            svc.broadcaster.publish({"type": "source", "source": health.to_dict()})

    hk_step = timedelta(seconds=housekeeping_s)
    src_step = timedelta(seconds=source_every_s)
    next_hk = start + hk_step
    next_src = start
    raw_i = 0

    def count_raw(until: datetime) -> None:
        nonlocal raw_i
        while raw_i < len(received) and received[raw_i][0] <= until:
            at, name = received[raw_i]
            totals[name] = totals.get(name, 0) + 1
            last_at[name] = at
            raw_i += 1

    for obs in observations:
        while next_hk <= obs.received_at:
            now[0] = next_hk
            await svc.housekeeping_once()
            await drain()
            next_hk += hk_step
        now[0] = obs.received_at
        count_raw(now[0])
        if obs.received_at >= next_src and totals:
            publish_sources()
            next_src = obs.received_at + src_step
        await svc.handle_observation(obs)
        await drain()
    while next_hk <= end:
        now[0] = next_hk
        await svc.housekeeping_once()
        await drain()
        next_hk += hk_step
    now[0] = end
    count_raw(end)
    publish_sources()
    await drain()
    return captured


AIS_SOURCES = frozenset({"aisstream", "openwaters", "marinecadastre"})


def mix_real_ships(
    simulated: Iterable[RawMessage], csv_path: Path, minutes: float
) -> tuple[list[RawMessage], dict[str, str], str]:
    """Real ships from a MarineCadastre clip + the simulated recording's aircraft.

    Takes the first ``minutes`` of the clip, drops every AIS message from the
    simulated recording and shifts its aircraft (whole seconds, every embedded
    timestamp) so both start together. Returns the merged messages in receive order,
    a provenance dict for the demo's metadata, and its human-readable note.
    """
    from skywatch.ingest.marinecadastre import format_time, read_csv
    from skywatch.replay.rebase import rebase_message

    ships = list(read_csv(csv_path))
    if not ships:
        raise ValueError(f"{csv_path} has no rows")
    start = ships[0].received_at
    end = start + timedelta(minutes=minutes)
    ships = [m for m in ships if m.received_at < end]
    aircraft = [m for m in simulated if m.source not in AIS_SOURCES]
    if aircraft:
        shift = timedelta(seconds=round((start - aircraft[0].received_at).total_seconds()))
        aircraft = [rebase_message(m, shift) for m in aircraft]
        aircraft = [m for m in aircraft if m.received_at < end]
    merged = sorted(ships + aircraft, key=lambda m: m.received_at)
    window = f"{format_time(start)} to {format_time(end)} UTC"
    provenance = {
        "ships": f"real: U.S. Coast Guard Nationwide AIS via NOAA MarineCadastre, {window}",
        "aircraft": "simulated (OpenSky wire format)",
        "citation": (
            "NOAA Office for Coastal Management. (2026). Nationwide Automatic "
            "Identification System 2026. Marine Cadastre. https://marinecadastre.gov."
        ),
    }
    note = (
        "Output of the real SkyWatch backend replaying recorded Texas traffic: ships are "
        f"real AIS reports (USCG NAIS via NOAA MarineCadastre, public domain, {window}); "
        "aircraft are simulated, because live OpenSky data may not be redistributed."
    )
    return merged, provenance, note


def export_demo(
    messages: Iterable[RawMessage],
    geofences: Sequence[Geofence],
    *,
    faults: FaultConfig | None = DEMO_FAULTS,
    seed: int = 7,
    housekeeping_s: float = 2.0,
    source_every_s: float = 5.0,
    recording_name: str = "",
    note: str | None = None,
    provenance: dict[str, str] | None = None,
) -> DemoExport:
    """Run ``messages`` through the live service and return the demo timeline."""
    observations, received = parse_recording(messages)
    raw_counts: dict[str, int] = {}
    for _, name in received:
        raw_counts[name] = raw_counts.get(name, 0) + 1
    if not observations:
        raise ValueError("recording produced no observations")
    labels: list[FaultLabel] = []
    if faults is not None:
        faulted = inject_faults(observations, faults, seed=seed)
        observations, labels = faulted.observations, faulted.labels
    observations = sorted(observations, key=lambda o: o.received_at)  # stable: keeps file order
    start = observations[0].received_at.replace(microsecond=0)
    end = observations[-1].received_at

    captured = asyncio.run(
        _run(
            observations,
            received,
            geofences,
            start,
            end,
            housekeeping_s=housekeeping_s,
            source_every_s=source_every_s,
        )
    )
    messages_out = [[round(t, 1), _compact(m, start)] for t, m in captured]
    meta: dict[str, Any] = {
        "generated_by": "skywatch export-demo",
        "recording": recording_name,
        "raw_messages": raw_counts,
        "observations": len(observations),
        "note": note
        or (
            "Output of the real SkyWatch backend (parsers, pipeline, geofence and "
            "integrity engines) replaying a recorded Texas feed (simulated traffic in "
            "the real OpenSky / aisstream.io wire formats)."
        ),
    }
    if provenance:
        meta["provenance"] = dict(provenance)
    if faults is not None:
        meta["faults"] = {
            "note": FAULT_NOTE,
            "seed": seed,
            "labels": [
                {
                    "type": lb.fault_type,
                    "track_key": lb.track_key,
                    "start_s": round((lb.start - start).total_seconds(), 1),
                    "end_s": round((lb.end - start).total_seconds(), 1),
                }
                for lb in labels
            ],
        }
    data: dict[str, Any] = {
        "version": FORMAT_VERSION,
        "start": start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "duration_s": round((end - start).total_seconds(), 1),
        "meta": meta,
        "geofences": [_compact(g.model_dump(mode="json"), start) for g in geofences],
        "messages": messages_out,
    }
    return DemoExport(data, labels)


def write_demo(export: DemoExport, out: Path) -> int:
    """Write compact JSON; returns the size in bytes."""
    out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(export.data, separators=(",", ":"))
    out.write_text(text + "\n")
    return len(text) + 1
