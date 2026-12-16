# SkyWatch

[![CI](https://github.com/AustinOkuno/skywatch/actions/workflows/ci.yml/badge.svg)](https://github.com/AustinOkuno/skywatch/actions/workflows/ci.yml)
[![Security](https://github.com/AustinOkuno/skywatch/actions/workflows/security.yml/badge.svg)](https://github.com/AustinOkuno/skywatch/actions/workflows/security.yml)
[![Backend coverage](https://img.shields.io/badge/backend%20coverage-97%25-brightgreen)](.github/workflows/ci.yml)

**Live demo: https://austinokuno.github.io/skywatch/** —
runs entirely in the browser, no backend or API keys.

**Validated live** on real Texas traffic ([details](docs/METRICS.md#live-data-results-real-traffic)):
397 aircraft tracked from OpenSky over 2 h 15 m, and 655 vessels in a 10-minute Open Waters
AIS probe (median delay 80 s). Tuning the kinematic rule on one half of that recording cut
false alarms on the held-out half from 2 to 0 while keeping recall on all 270 simulated
faults, and real USCG vessel traffic raised 0 false alarms in 455.6 track-hours. A 1-hour
run of the full service on both live feeds broadcast each observation in 0.19 ms p50 /
0.45 ms p95 (ingest to WebSocket, excluding feed delay), with 0 false alarms in 302.8
track-hours.

![SkyWatch web demo at 16x: aircraft and vessels moving across Texas while geofence and integrity alerts arrive](docs/screenshots/demo.gif)

*The live web demo at 16x speed, captured from the deployed page. It replays real
backend output: the bundled 20-minute recording run through SkyWatch's parsers, pipeline,
geofence and integrity engines (`skywatch export-demo`), with a few faults injected for
demonstration so integrity alerts appear.*

SkyWatch is a real-time air and maritime tracker for Texas. It ingests aircraft
positions (OpenSky Network REST, or a local dump1090/readsb SBS-1 feed) and ship
positions (AIS: [Open Waters AIS](https://openwaters.io/ais/) live, NOAA MarineCadastre
recordings for replay; the aisstream.io adapter is deprecated, since that service closed
sign-ups and shuts down on 31 Dec 2026), normalises them into one model, cleans up the
duplicates, late messages and outages that real feeds produce, stores history
in PostgreSQL, and streams live tracks and alerts to a React map over a WebSocket.
On top of that sits a **Track Integrity** module: physics-based rules plus an
IsolationForest model that flag teleports, cloned transponders, spoofed
formations, impossible kinematics and silent receivers. It is measured against
seeded fault injection, and you can replay any recording against new rule
thresholds before deploying them.

> **About the data.** Three kinds of data, kept apart everywhere:
>
> - **Live, recorded on 15-16 Dec 2026** by SkyWatch on a laptop in Texas
>   (raw recordings stay out of git, per the providers' terms):
>   - **OpenSky ADS-B:** 2 h 15 m, 7:19-9:34 PM CST on 15 Dec (01:19-03:34 UTC),
>     Texas bbox, 30 s polls: 263 polls with no gaps and 0 corrupt or duplicate
>     payloads, 397 distinct aircraft (peak 118 per poll, median 85), 264 API credits.
>   - **Open Waters AIS:** a 10-minute coverage probe (01:23-01:33 UTC) with a pass bar
>     set beforehand: 655 vessels (308 near the Houston Ship Channel, 50 near Corpus
>     Christi), median delay 80 s (p95 241 s). Passed.
>   - **Full service, both feeds, 1 hour** (16 Dec, 07:43-08:44 UTC, PostgreSQL):
>     both sources connected throughout with 0 errors, 716 vessels and 29 aircraft
>     (2 AM), ingest-to-broadcast lag p50 0.19 ms / p95 0.45 ms (excluding the feeds'
>     own delay), 1 alarm in 302.8 track-hours (a real altitude glitch).
>   - The integrity rules were run on all of it: see
>     [Live data results](docs/METRICS.md#live-data-results-real-traffic) for alarms
>     per track-hour and a hand review of every alarm.
> - **Real, public-domain:** a one-hour clip of U.S. Coast Guard AIS from NOAA
>   MarineCadastre (30 Sep 2026), used for the web demo's ships and as a test fixture:
>   1 alarm in 455.6 vessel track-hours, reviewed as a true detection.
> - **Simulated:** the Track Integrity benchmark (270 injected faults), the
>   performance numbers and the web demo's aircraft come from a deterministic
>   simulator (`skywatch simulate`) that writes the exact OpenSky and AIS wire formats.
>
> Not validated live: aisstream.io (it stopped new sign-ups and shuts down on
> 31 Dec 2026; no key was available), the SBS/Beast receiver inputs, and a
> multi-day run.

**Live, 16 Dec 2026** (the 1-hour run above, OpenSky + Open Waters, real OpenStreetMap tiles):

| Texas overview, both feeds (08:44 UTC) | Houston Ship Channel, a vessel selected |
|---|---|
| ![Live map: 13 aircraft and 669 vessels across Texas, both sources connected](docs/screenshots/live/live-overview.png) | ![Live map zoomed on the Houston Ship Channel with vessel GREEN DIAMOND selected](docs/screenshots/live/live-vessel-houston.png) |
| **An aircraft selected** | **System health view** |
| ![Live map with an aircraft selected and its details panel](docs/screenshots/live/live-aircraft.png) | ![System health view during the live run](docs/screenshots/live/live-health.png) |

<details><summary>Basemap before and after the switch to OpenStreetMap</summary>

| Before: CARTO tiles without a key (live mode, 16 Dec 07:04 UTC) | After: the deployed demo on OpenStreetMap tiles |
|---|---|
| ![CARTO tiles showing an API KEY REQUIRED watermark](docs/screenshots/live/demo-before-carto.png) | ![Deployed demo with OpenStreetMap tiles and a Replay badge](docs/screenshots/live/demo-after-osm.png) |

</details>

![SkyWatch demo with an aircraft selected: track details, source health, geofences and integrity alerts](docs/screenshots/demo.png)

*The demo with an aircraft selected: details, source health, the example geofences and
the alert feed (geofence entries/exits plus integrity alerts on the injected faults).*

## Features

- **Many sources, one model.** OpenSky (OAuth2 client credentials or
  anonymous, honours `429` retry-after), Open Waters AIS WebSocket (live ships),
  SBS-1 / Beast / AVR TCP (dump1090/readsb, for an RTL-SDR receiver), NOAA
  MarineCadastre CSV import, and a replay source that plays a recording back as if
  it were live. The aisstream.io WebSocket adapter remains but is deprecated (the
  service shuts down on 31 Dec 2026); Open Waters speaks the same wire protocol. Every adapter emits the same `Observation`
  (UTC timestamps, metres, m/s, degrees).
- **Messy-data pipeline.** Duplicates (including the same report from two
  sources), late and out-of-order messages, future timestamps, stale tracks and
  malformed rows are each handled explicitly and counted (`GET /api/stats`).
- **Record and replay.** Every raw upstream message can be written to rotating,
  crash-safe JSONL and replayed later at any speed, with timestamps shifted to "now".
- **Geofences.** Draw polygons on the map. Enter/exit alerts need two
  consecutive confirmations, so GPS jitter on a fence line doesn't flood the
  alert list.
- **Track Integrity.** Six streaming rules, an IsolationForest detector, seeded
  fault injection, a reproducible benchmark (`skywatch evaluate`) and a what-if
  replay (`skywatch whatif`) that diffs alerts between two rule configs.
- **Live ops map.** React 19 + Leaflet: aircraft and vessel layers, callsign
  search, track details with history trail, alert feed, per-source health,
  geofence editor, and a System health view (10-minute sparklines, no Grafana needed). Reconnects with backoff and resyncs from a snapshot.
- **Resilience.** Source supervisor with jittered exponential backoff and health
  status. Batched DB writer with retry. Bounded queues everywhere. The map keeps
  updating while the database is down.

## Architecture

```mermaid
flowchart LR
    subgraph Sources
        OS[OpenSky REST poll]
        AIS[Open Waters AIS WebSocket<br/>live ships]
        SBS[dump1090 SBS-1 TCP]
        MC[NOAA MarineCadastre CSV<br/>recorded USCG AIS]
        RP[Replay JSONL]
    end

    MC -- import-marinecadastre --> RP

    OS & AIS & SBS & RP --> SUP[SourceSupervisor<br/>backoff + health]
    SUP -- raw messages --> REC[(Recorder<br/>rotating JSONL)]
    SUP -- observations --> PIPE[TrackPipeline<br/>dedupe / late / reject]
    PIPE -- accepted, incl. late --> SW[StoreWriter<br/>batched, retried]
    SW --> PG[(PostgreSQL)]
    PIPE -- current only --> GEO[GeofenceEngine]
    PIPE -- current only --> INT[IntegrityEngine]
    GEO & INT --> ALR[Alerts]
    ALR --> PG
    PIPE -- track updates --> BC[Broadcaster<br/>bounded per-client queues]
    ALR --> BC
    BC --> WS["WebSocket /ws/live"] --> UI[React + Leaflet map]
    PG --> API["REST API /api/*"] --> UI
```

Key design decisions:

- **Record raw messages, not parsed rows.** The recorder stores exactly what
  upstream sent (`RawMessage`), so a recording can be re-parsed with newer adapter
  code and replayed through the same pipeline and engines as live data. The
  benchmark and the what-if tool both work this way.
- **Late vs. duplicate is decided in memory and enforced again in SQL.** The
  pipeline drops repeats of `(track, observed_at)` and keeps late points as
  history without moving the track. Postgres repeats both checks: a unique
  constraint with `ON CONFLICT DO NOTHING` for history, and an upsert guarded by
  `WHERE tracks.observed_at < excluded.observed_at` so a retried or concurrent
  write can never move a track backwards.
- **Bounded queues, explicit overflow policy.** The DB writer queue (50k)
  drops and counts when full, so a dead database can't exhaust memory. Each
  WebSocket client has its own 1000-message queue, and a client that falls
  behind is disconnected (close code 1013) and resyncs from a snapshot instead
  of slowing ingestion.
- **Supervised sources.** Each source runs under a supervisor with equal-jitter
  exponential backoff (1 s to 60 s). The failure count resets after 60 s of
  healthy connection. Status goes `connected` → `reconnecting` → `down` after 5
  failures. A source with missing credentials shows as `disabled` with the reason
  instead of crashing startup.
- **Pure engines, injected clocks.** The pipeline, geofence engine and integrity
  rules do no I/O and never read the wall clock: time comes from the
  observations or from a `now` argument. Tests, the benchmark and what-if replay
  are therefore deterministic (same input, same alerts).
- **SBS source for future hardware.** The SBS-1 adapter speaks dump1090/readsb's
  port 30003 format, so a home RTL-SDR receiver can be added by setting
  `SBS_HOST`. It merges partial `MSG` types per aircraft and uses receive time,
  because SBS timestamps are receiver-local with no time zone. The Beast adapter
  (port 30005) takes raw Mode S frames instead and decodes ADS-B itself
  (CRC-24, CPR, velocity), see [docs/RTL_SDR.md](docs/RTL_SDR.md).

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) · API contract:
[docs/API.md](docs/API.md) · Security: [docs/SECURITY.md](docs/SECURITY.md) ·
Lessons log: [docs/LESSONS.md](docs/LESSONS.md)

## Handling messy data

| Problem | How it is handled | Where it is tested |
|---|---|---|
| Same report delivered twice, or by two sources | Pipeline keeps the last 64 `observed_at` values per track and drops repeats; the DB unique constraint `(track_key, observed_at, source)` backs this up | `test_pipeline.py::test_exact_duplicate_dropped_even_from_other_source`, `test_store.py::test_insert_on_conflict_dedupe` |
| Late / out-of-order message | Stored as history and never moves the current position, the map or the alert engines. A straggler can't bring back an expired track | `test_pipeline.py::test_out_of_order_kept_as_history_but_does_not_move_track`, `test_service.py::test_late_and_duplicate_messages_do_not_move_track` |
| Concurrent or retried writes | Track upsert only applies when strictly newer (guard in SQL); batches collapse to one row per track first | `test_store.py::test_concurrent_writers_cannot_regress_track`, `test_track_upsert_batch_with_repeated_keys` |
| Timestamp in the future (bad clock) | Rejected if more than 30 s ahead of receive time | `test_pipeline.py::test_future_timestamp_beyond_skew_rejected` |
| Very old message | Rejected if more than 10 min behind the newest accepted timestamp | `test_pipeline.py::test_message_beyond_horizon_rejected` |
| Malformed rows / garbage payloads | Parsers never raise; bad rows are skipped and counted in `parse_errors` (shown per source in the UI) | `test_ingest_opensky.py::test_parse_empty_and_garbage`, `test_ingest_aisstream.py`, `test_ingest_supervisor.py::test_parse_and_sink_errors_do_not_kill_source` |
| AIS "not available" sentinels (lat 91, lon 181, SOG 102.3, COG 360, heading 511) | Position dropped or field set to `None`; heading falls back to course | `test_ingest_aisstream.py` |
| SBS timestamps in receiver-local time | Ignored; line receive time (UTC) is used | `test_ingest_sbs.py` |
| SBS sends callsign, position and velocity in separate messages | Bounded, expiring per-aircraft state merges them | `test_ingest_sbs.py::test_merges_partial_messages`, `test_state_expires_after_ttl` |
| Beast stream garbage, split reads, `0x1A` escapes, bad CRC | Incremental framer resyncs on the next unescaped `0x1A`; frames failing CRC-24 are counted in `parse_errors` | `test_ingest_beast.py` |
| AVR (port 30002) junk lines, wrong lengths, oversize lines | Strict line regex; malformed lines counted in `parse_errors`, short frames skipped, oversize lines dropped without disconnecting | `test_ingest_avr.py` (incl. hypothesis fuzz) |
| Source outage / disconnect | Supervisor reconnects with backoff; `silent_receiver` integrity rule fires when one source goes quiet while others deliver | `test_ingest_supervisor.py`, `test_integrity_rules.py` |
| Crash while recording | One `write` per line, new file per restart (`"xb"` mode); reader tolerates a truncated final line and counts corrupt lines | `test_recorder.py::test_restart_never_appends_to_truncated_file`, `test_read_small_fixture_tolerates_truncated_and_corrupt` |
| Database down | Writer retries with backoff, then drops and counts the batch; alerts still reach the map | `test_writer.py`, `test_service.py::test_alert_still_broadcast_when_db_is_down` |
| GPS jitter on a geofence edge | Two consecutive observations must agree before enter/exit fires | `test_geofence.py::test_jitter_on_boundary_does_not_spam` |
| Feed strings in map HTML (XSS) | Callsigns and ship names are escaped before going into Leaflet `divIcon` HTML | `frontend/src/map/icons.test.ts` |

## Track Integrity

**Rules** (`backend/skywatch/integrity/rules.py`, every threshold configurable as JSON):

| Rule | Flags | Severity |
|---|---|---|
| `position_jump` | A point that can't be reached from the track's last position at the max speed for its kind (350 m/s aircraft, 30 m/s vessel) | warning |
| `duplicate_id` | Two objects reporting under one ID. Each track keeps up to 3 position hypotheses ("branches"); points alternating between two live branches mean a cloned transponder | critical |
| `kinematic_inconsistency` | Reported speed disagrees with distance/time, or impossible acceleration / turn rate. Where the track turns more than 30° between samples, only distance/time *above* the reported speed counts: a curved path is longer than its chord ([tested on real traffic](docs/METRICS.md#kinematic-rule-fix-tested-on-held-out-real-data)) | warning |
| `altitude_implausible` | Altitude outside −500 to 20,000 m, or vertical rate above 50 m/s | warning |
| `spoofing_cluster` | 3 or more IDs at the same position, speed and heading (neighbours dead-reckoned to the same instant) | critical |
| `silent_receiver` | A source silent for 10x its learned cadence (min 60 s) while other sources keep delivering | warning |

**ML.** An IsolationForest (`integrity/ml.py`) scores per-step features:
implied speed, speed ratio, acceleration, turn rate and altitude rate, mostly
log-scaled (`integrity/features.py`). It also adds an out-of-range term,
because IsolationForest saturates on points far outside its training range. It
is trained on fault-free *messy* replays, calibrated on separate seeds for a
0.1% clean-step false-alarm target, and evaluated on a third set of seeds. The
ML detector runs offline (benchmark and analysis). The live service runs the
rules only.

**Fault injection** (`integrity/faults.py`) adds labelled, seeded faults to
clean simulated traffic: teleports, altitude spikes, wrong reported speed,
cloned transponders, a 4-ID spoof cluster, and a 5-minute source dropout.

**Headline metrics**, from [docs/METRICS.md](docs/METRICS.md)
(`skywatch evaluate --seeds 10 --minutes 30`, 10 test seeds, 199.5 simulated
track-hours, 69,908 observations, 270 injected faults):

| Detector | Recall | Alarm precision | False alarms / 1k clean obs | False alarms / track-hour |
|---|---:|---:|---:|---:|
| rules | 1.000 | 1.000 | 0.00 | 0.00 |
| ml (IsolationForest) | 0.830 | 0.765 | 0.95 | 0.33 |
| rules + ml | 1.000 | 0.901 | 0.95 | 0.33 |

On messy delivery with no injected faults (1,988 duplicates and 2,179 late
messages dropped or kept as history, 20 simulated outages), the rules raised 0
false alarms and detected all 20 outages.

> **Caveat.** This is simulated data, and the rules were debugged against this
> simulator, so the perfect rule score is an upper bound, not a field result.
> Real feeds have coverage holes, MLAT positions and odd-but-legal manoeuvres
> the simulator doesn't produce. The injected faults are mostly gross
> (km-scale jumps, x0.1 or x3 speeds); slow-drift spoofing is not measured.

**What-if mode.** Replay a recording through the real parsers, pipeline and
engines twice (built-in rules vs. a candidate config) and diff the alerts
before you change production thresholds:

```console
$ cd backend
$ skywatch whatif tests/fixtures/texas_sample.jsonl --rules examples/rules_strict.json
replayed 1792 messages -> 3630 observations, 3405 to engines (duplicates 133, late 92, rejected 0)

rule                        baseline  candidate   delta
kinematic_inconsistency            0         14     +14
silent_receiver                    2          2      +0
total                              2         16     +14

common 2, only in candidate 14, only in baseline 0

only in candidate (first 14 of 14):
  2026-12-01T12:00:40+00:00  kinematic_inconsistency  aircraft:a28abb        Kinematics inconsistent: reported 66 m/s vs implied 24 m/s
  2026-12-01T12:01:27+00:00  kinematic_inconsistency  aircraft:a270de        Kinematics inconsistent: acceleration 3.0 m/s^2
  ...
```

Here the strict config's 2 m/s² aircraft acceleration limit would add 14
alerts, mostly normal takeoff and landing rolls. That is the kind of change
you want to catch before it reaches production.

## Quick start

Requires Docker with Compose v2.

```bash
docker compose up --build
# open http://localhost:8080
```

No API keys needed: by default the backend replays the bundled simulated
recording (`backend/tests/fixtures/texas_sample.jsonl`, 20 minutes, looped and
shifted to the current time). Four example geofences (Port of Corpus Christi,
Houston Ship Channel, San Antonio Intl, Galveston anchorage) are created on
first start. The API is also exposed directly on http://localhost:8000
(loopback only; e.g. `/api/tracks`, `/api/stats`, `/healthz`, `/readyz`, `/metrics`).

**Live feeds.** Copy `.env.example` to `.env` and set:

```bash
SKYWATCH_SOURCES=opensky,openwaters    # any of: opensky, aisstream, openwaters, sbs, beast, avr, replay
OPENSKY_CLIENT_ID=...                  # optional; anonymous OpenSky gets 400 credits/day (vs 4,000)
OPENSKY_CLIENT_SECRET=...
OPENWATERS_API_KEY=...                 # free personal token: https://openwaters.io/ais/token/
AISSTREAM_API_KEY=...                  # aisstream.io: sign-ups closed, service announced to end 2026-12-31
SBS_HOST=192.168.1.50                  # optional dump1090/readsb receiver (port 30003)
BEAST_HOST=192.168.1.50                # or its raw Beast output (port 30005), see docs/RTL_SDR.md
AVR_HOST=192.168.1.50                  # or its AVR raw hex output (port 30002)
RECORD_DIR=/app/recordings             # optional: record every raw message (the image runs as uid 10001; this dir is writable)
```

A source with missing settings shows as `disabled` with the reason in the
Sources panel instead of stopping the server.

### Local development

Backend (Python 3.11+, needs a PostgreSQL 16 instance; `docker compose up db`
works but does not publish port 5432, so add `ports: ["5432:5432"]` or use a
local Postgres):

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,ml]"
export DATABASE_URL=postgresql+psycopg://skywatch:skywatch@localhost:5432/skywatch
uvicorn skywatch.api.app:app --reload          # http://localhost:8000
```

Frontend (Node 22):

```bash
cd frontend
npm ci
npm run dev                  # http://localhost:5173, proxies /api and /ws to :8000
VITE_MOCK=1 npm run dev      # no backend needed: in-browser mock data
npm run dev:demo             # no backend needed: replays public/demo/demo.json
```

### Web demo (GitHub Pages)

The public demo is the normal frontend with a demo backend that plays
`frontend/public/demo/demo.json` in the browser (speed 1x/4x/16x, loops; `?speed=16`
in the URL sets the start speed). That file is real backend output. **Its ships are
recorded real traffic**: 20 minutes of U.S. Coast Guard AIS reports (30 Sep 2026,
18:00-18:20 UTC, Texas coast, ~1,300 vessels) from NOAA MarineCadastre, committed as a
public-domain clip in `backend/tests/fixtures/marinecadastre/`. **Its aircraft are
simulated** in OpenSky's wire format, because live OpenSky data may not be
redistributed. Regenerate with:

```bash
cd backend
skywatch export-demo --recording tests/fixtures/texas_sample.jsonl \
  --marinecadastre tests/fixtures/marinecadastre/ais-2026-09-30T18Z-texas.csv \
  --geofences examples/geofences_texas.json --out ../frontend/public/demo/demo.json
```

It feeds the recording through the adapters' parsers and `TrackingService` (in-memory
store, clock driven by each message's receive time, housekeeping every 2 s) and saves
every message the WebSocket would push (tracks, removals, alerts, source health),
plus a few injected faults labelled as such in its metadata (`--no-faults` to skip).
A backend test fails if the committed file is not a fresh export. Geofences drawn in
the demo are local to the page and don't raise alerts.

`npm run build:demo` builds it for `/skywatch/`; `.github/workflows/pages.yml`
deploys it on every push to `main`. **GitHub Pages must be enabled once:**
Settings → Pages → Source: *GitHub Actions*. Normal builds (`npm run build`, Docker)
contain neither the demo code nor `demo.json`.

## Observability

The backend exposes Prometheus metrics at `GET /metrics` (all prefixed
`skywatch_`) and two probes:

- `GET /healthz` — liveness: the process answers. Used by the Docker
  `HEALTHCHECK` and Compose healthcheck (the frontend waits for it).
- `GET /readyz` — readiness: 200 when the database answers `SELECT 1` within
  2 s, the store writer is running and not stuck on one batch for 60 s, and at
  least one enabled source is not `down`; otherwise 503. The JSON body says which
  check failed.

### In-app system health

No Grafana needed for a quick check: the **System health** toggle in the top bar
(or `/#health`) shows the last 10 minutes in 10 s buckets — messages/s per source,
pipeline outcomes, ingest-to-broadcast lag p50/p99, WebSocket clients and DB
writer queue depth — plus the `/readyz` checks and each source's status, uptime
and reconnects. It polls `GET /api/health/summary` every 5 s (see
[docs/API.md](docs/API.md)); the history is held in memory and starts empty on
restart. It also works in mock (`VITE_MOCK=1`) and demo builds, which synthesise
the summary in the browser (the demo has no lag or DB numbers).

![System health view in mock mode: readiness checks, sparklines for ingest rate, pipeline outcomes, lag, WebSocket clients and writer queue, and the source table](docs/screenshots/health.png)

Optional Prometheus + Grafana stack:

```bash
docker compose --profile observability up --build
# Grafana    http://localhost:3000  (SkyWatch dashboard is the home page)
# Prometheus http://localhost:9090
```

Grafana allows anonymous read-only viewing; the admin password is
`GRAFANA_ADMIN_PASSWORD` (default `admin`). This setup is meant for local use
only. The provisioned dashboard (`ops/grafana/dashboards/skywatch.json`) shows
ingest rate per source, pipeline outcomes, live tracks by kind, source status and
last-message age, writer queue/errors/drops, DB batch latency, alert rate by
type/rule, per-observation processing latency (p50/p95/p99) and WebSocket clients.

| Metric | Type | Labels |
|---|---|---|
| `skywatch_source_messages_total`, `_parse_errors_total`, `_reconnects_total` | counter | `source` |
| `skywatch_source_status` (1 = current status) | gauge | `source`, `status` |
| `skywatch_source_last_message_age_seconds` | gauge | `source` |
| `skywatch_pipeline_received_total` | counter | |
| `skywatch_pipeline_outcomes_total` | counter | `outcome` (new, updated, late, duplicate, rejected_future, rejected_too_old) |
| `skywatch_tracks_expired_total`, `skywatch_tracks_evicted_total` | counter | |
| `skywatch_live_tracks` | gauge | `kind` |
| `skywatch_writer_queue_depth`, `skywatch_writer_stalled_seconds` | gauge | |
| `skywatch_writer_enqueued_total`, `_rows_written_total`, `_batches_total`, `_errors_total`, `_retries_total` | counter | |
| `skywatch_writer_dropped_total` | counter | `reason` (queue_full, failed) |
| `skywatch_db_batch_write_seconds` | histogram | `outcome` (ok, error) |
| `skywatch_alerts_total` | counter | `type`, `rule` (empty for geofence alerts) |
| `skywatch_observation_processing_seconds` | histogram | |
| `skywatch_ws_clients` | gauge | |
| `skywatch_ws_dropped_clients_total` | counter | |
| `skywatch_ws_rejected_clients_total` | counter | |
| `skywatch_receiver_max_range_meters` (only with `RECEIVER_LAT/LON`) | gauge | `sector` (start bearing, 0-350) |
| `skywatch_receiver_range_max_meters` | gauge | |
| `skywatch_receiver_rate_per_second` (60 s window) | gauge | `kind` (message, position) |
| `skywatch_receiver_events_total` | counter | `kind` (message, position, ignored_far) |

Most values are read from the service's existing counters when Prometheus
scrapes (a custom collector), so `/metrics` and `/api/stats` always agree. Each
app instance has its own registry.

## CLI reference

Installed as `skywatch` by `pip install -e backend` (or run `python -m skywatch.cli`).
Run from `backend/` so the default relative paths resolve.

| Command | What it does |
|---|---|
| `skywatch simulate --out FILE [--minutes 30] [--seed 42] [--aircraft 25] [--vessels 15] [--messy] [--truth TRUTH.jsonl]` | Generate a deterministic Texas traffic recording in real OpenSky/aisstream wire formats. `--messy` adds duplicates, late delivery, drops and source outages. |
| `skywatch record --sources opensky,openwaters --out-dir DIR [--rotate hour\|none] [--max-mb 64] [--fsync]` | Record live upstream messages to rotating JSONL for later replay. |
| `skywatch live-report RECORDING [--json OUT]` | Summarise a real recording: per-source tracks and track-hours, data age on arrival (p50/p95/p99), pipeline duplicates and late messages, and integrity alarms per track-hour (no ground truth, so `--json` lists every alarm for review). |
| `skywatch ais-probe RECORDING [--source openwaters] [--json]` | Check an AIS recording against the fixed Texas coverage bar (>= 25 MMSIs, >= 3 in the Houston Ship Channel and Corpus Christi boxes, median delay < 120 s); exit code 0 = pass. |
| `skywatch import-marinecadastre CSV --out REC.jsonl [--bbox ...] [--start ...] [--end ...]` | Turn a NOAA MarineCadastre (USCG Nationwide AIS) daily CSV or clip into a replayable recording (source `marinecadastre`). Historical, public-domain data; `received_at` = report time, so replays show zero data age. |
| `skywatch replay-info PATH [--gap 60] [--late 5] [--json]` | Summarise a recording: message counts per source and type, time span, gaps, late messages, duplicates, corrupt/truncated lines. |
| `skywatch evaluate [--seeds 3] [--minutes 30] [--rules FILE] [--no-ml] [--no-messy] [--out docs/METRICS.md] [--json FILE]` | Run the Track Integrity benchmark (train/validation/test seeds, fault injection, messy-delivery run) and write the markdown report. `docs/METRICS.md` was produced with `--seeds 10`. |
| `skywatch export-demo --recording FILE --out demo.json [--geofences FENCES.json] [--no-faults] [--seed 7]` | Replay a recording through the live service and write the timeline the web demo plays. |
| `skywatch whatif RECORDING --rules CANDIDATE.json [--baseline BASE.json] [--geofences FENCES.json] [--limit 20] [--json]` | Replay a recording against two rule configs and diff the alerts. |
| `skywatch bench [--aircraft 300] [--vessels 200] [--minutes 10] [--seed 7] [--db URL] [--out docs/PERFORMANCE.md] [--json FILE]` | Measure parse and service throughput, per-observation and fan-out latency, PostgreSQL write throughput (with `--db`) and memory over a simulated hour. `docs/PERFORMANCE.md` was produced with `--db`. |

Example rule configs: `backend/examples/rules_default.json`, `backend/examples/rules_strict.json`.

## Testing & CI

- **Backend:** 596 pytest tests (including Hypothesis property-based tests): unit tests for every adapter (against recorded
  fixtures, a mocked HTTP transport, and local WebSocket/TCP servers), pipeline, geofence,
  integrity rules, ML, fault injection, benchmark, what-if, recorder/rebase,
  writer, service, API, Beast/AVR decoders, receiver coverage, health history, deploy config and the demo export. 17 of them need PostgreSQL (`TEST_DATABASE_URL`) and
  skip without it, including an end-to-end test that replays the Texas fixture
  through parsers → pipeline → engines → Postgres.
- **Frontend:** 79 Vitest + Testing Library tests (API client, live WebSocket
  state, components, map icons and escaping, formatting, demo playback engine, health view).
- **End to end:** 11 Playwright tests (`npm run e2e`) against the demo build, mock mode and
  the real stack (FastAPI replaying the Texas fixture into Postgres).
- **CI** (`.github/workflows/ci.yml`, on every PR and push to `main`):
  - backend: `ruff check`, `ruff format --check`, strict `mypy`, `pytest --cov` (94% gate) against a Postgres 16 service container
  - frontend: `npm run lint`, `npm run typecheck`, `npm test` (coverage thresholds), `npm run build`, `npm run build:demo`
  - e2e: Playwright against the Postgres-backed replay stack
  - `docker compose build`

  CI never touches the network beyond package installs.

```bash
cd backend  && ruff check . && ruff format --check . && mypy skywatch && pytest
cd frontend && npm run lint && npm run typecheck && npm test && npm run build
```

## Project layout

```
skywatch/
├── backend/
│   ├── skywatch/
│   │   ├── models.py          # Observation: the one normalised model
│   │   ├── pipeline.py        # dedupe / late / reject / stale (pure)
│   │   ├── geofence.py        # enter/exit with hysteresis (pure)
│   │   ├── service.py         # wires sources → pipeline → store/alerts → WebSocket
│   │   ├── api/app.py         # FastAPI REST + /ws/live + /healthz, /readyz, /metrics
│   │   ├── observability.py   # Prometheus collector/histograms, readiness checks
│   │   ├── health.py          # 10-minute rolling health history (pure ring buffer)
│   │   ├── ingest/            # opensky, aisstream/openwaters, sbs, beast, avr, marinecadastre; supervisor
│   │   ├── store/             # SQLAlchemy Core tables, repository, batched writer
│   │   ├── replay/            # recorder, replay source, timestamp rebase
│   │   ├── integrity/         # rules, features, ml, faults, evaluate, benchmark, whatif
│   │   ├── sim.py             # deterministic Texas traffic simulator
│   │   ├── cli.py             # skywatch CLI
│   │   └── config.py          # settings from env / .env
│   ├── examples/              # geofences + rule configs
│   └── tests/                 # pytest suite + recorded fixtures
├── frontend/src/
│   ├── api/                   # REST client, WebSocket live-state store, shared types
│   ├── map/                   # Leaflet map, icons, Texas reference layer
│   ├── components/            # panels: filters, sources, geofences, alerts, track details
│   ├── hooks/                 # useGeofences, useTrackHistory, useNow
│   └── mock/                  # VITE_MOCK=1 in-browser backend
├── ops/                       # Prometheus config, Grafana provisioning + dashboard
├── docs/                      # ARCHITECTURE, API, METRICS, LESSONS, screenshots
├── docker-compose.yml         # db + backend + frontend; `observability` profile: Prometheus + Grafana
└── .github/workflows/ci.yml
```

## Roadmap

- **Home-lab ADS-B:** RTL-SDR + readsb on a Raspberry Pi feeding the existing
  SBS source, then a real recording to re-run the integrity benchmark on
  non-simulated data.
- **Longer live validation:** a multi-day OpenSky + Open Waters run (the first
  live run is in [METRICS](docs/METRICS.md#live-data-results-real-traffic)).
- **Alembic migrations** instead of `create_all` at startup.
- **PostGIS** for geofence and history queries instead of Python point-in-polygon.
- **Auth** on geofence create/delete and the WebSocket.
- **Run the ML detector live** (currently offline only), with model versioning.
- Warm the in-memory current state from the `tracks` table on restart.

## Data credits

- **Ships in the web demo and `backend/tests/fixtures/marinecadastre/`:** NOAA Office
  for Coastal Management. (2026). Nationwide Automatic Identification System 2026.
  Marine Cadastre. https://marinecadastre.gov. Data credit: U.S. Coast Guard Navigation
  Center, NOAA Office for Coastal Management. U.S. Government material, not subject to
  copyright in the United States (NOAA: CC0 1.0); intended for coastal and ocean
  planning, not for navigation, regulation or enforcement. The clip is an unmodified
  subset (rows inside the Texas box, one hour).
- **Live AIS** (`openwaters` source): [Open Waters AIS](https://openwaters.io/ais/);
  each upstream source keeps its own licence. No Open Waters data is stored in this repo.
- **Basemap:** © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors
  (ODbL), standard tiles from tile.openstreetmap.org under the
  [OSMF tile usage policy](https://operations.osmfoundation.org/policies/tiles/), darkened
  with a CSS filter.
- **Live aircraft** (`opensky` source): [The OpenSky Network](https://opensky-network.org),
  used under its terms of use for non-commercial research and education. No OpenSky data
  is stored in this repo.

## License

[MIT](LICENSE) © 2026 Austin Okuno
