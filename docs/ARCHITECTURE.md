# SkyWatch architecture

This document covers how data moves through SkyWatch, the decisions behind
that, and what happens when things go wrong. For the HTTP/WebSocket contract
see [API.md](API.md). For measured detector performance see [METRICS.md](METRICS.md).

## Components at a glance

| Component | File | Role | I/O? |
|---|---|---|---|
| Source adapters | `skywatch/ingest/{opensky,aisstream,sbs,beast,avr}.py` (+ `modes.py` decoder, `adsb.py` shared ADS-B state), `skywatch/replay/source.py` | `stream()` raw messages from upstream; `parse()` them into `Observation`s | yes (`stream`), no (`parse`) |
| `SourceSupervisor` | `skywatch/ingest/supervisor.py` | Keeps one source running: reconnect with backoff, health status | yes |
| Registry | `skywatch/ingest/registry.py` | Builds sources from settings; missing config → `disabled` entry | no |
| `Recorder` | `skywatch/replay/recorder.py` | Appends raw messages to rotating JSONL | yes (files) |
| `TrackPipeline` | `skywatch/pipeline.py` | Classifies each observation: new / updated / late / duplicate / rejected; expires stale tracks | **no** |
| `GeofenceEngine` | `skywatch/geofence.py` | Enter/exit events with hysteresis | **no** |
| `IntegrityEngine` | `skywatch/integrity/rules.py` | Streaming integrity rules | **no** |
| `StoreWriter` | `skywatch/store/writer.py` | Bounded queue → batched, retried Postgres writes | yes |
| `Repository` | `skywatch/store/repository.py` | SQL: inserts, guarded upserts, queries, retention | yes |
| `Broadcaster` | `skywatch/service.py` | Fan-out to WebSocket clients via bounded per-client queues | no |
| `TrackingService` | `skywatch/service.py` | Wires all of the above; housekeeping loop | yes |
| API | `skywatch/api/app.py` | FastAPI REST + `/ws/live` | yes |

The components marked **no** under I/O never call `now()` and never touch the
network or database. They take time from the observations or from an explicit
`now` argument. That is why the same code runs live, in tests, in the
benchmark and in what-if replay, and gives identical results for identical
input.

## Data model

### `RawMessage` (`ingest/base.py`)

```python
RawMessage(source: str, received_at: datetime, payload: Any)  # payload = exactly what upstream sent
```

One OpenSky poll response, one aisstream JSON message, one SBS CSV line, or one
Beast long frame (`{"hex", "signal"}`), or one AVR line (`"*8D...;"`).
This is what the recorder writes, so a recording can be re-parsed later by
newer adapter code.

### `Observation` (`models.py`)

The only type downstream code sees. It is immutable (frozen pydantic model)
and validated on construction:

| Field | Notes |
|---|---|
| `source` | `opensky`, `aisstream`, `sbs`, `beast`, `avr` |
| `kind` | `aircraft` or `vessel` |
| `entity_id` | ICAO24 hex (aircraft) or MMSI (vessel); stripped and lower-cased |
| `observed_at` | When the position was measured. Must be tz-aware; normalised to UTC |
| `received_at` | When SkyWatch received the message (UTC) |
| `lat`, `lon` | Range-checked (±90, ±180) |
| `altitude_m`, `speed_mps` (≥ 0), `heading_deg` (wrapped to [0, 360)), `vertical_rate_mps` | SI units; feet and knots converted in the adapter |
| `callsign` | Flight callsign or ship name; blank → `None` |
| `on_ground` | Aircraft only |

`track_key = f"{kind}:{entity_id}"` (e.g. `aircraft:a1b2c3`) identifies a track
across sources. The same aircraft seen by OpenSky and by a local SBS receiver is
one track.

### Adapter specifics

- **OpenSky**: polls `/api/states/all` with a bounding box. Each poll is one raw
  message. `observed_at` = `time_position`, falling back to `last_contact`.
  Altitude = barometric, falling back to geometric. States without a position
  are skipped silently. OAuth2 client-credentials token is cached until
  expiry and refreshed once on `401`. `429` honours `X-Rate-Limit-Retry-After-Seconds`.
  Credit budget (OpenSky REST docs, checked 2026-12-16): one call costs 1-4 credits
  by bbox area (`credit_cost`; the default 4° x 4.5° box costs 1), and a registered
  client gets 4,000 `/states` credits a day (anonymous 400). The default poll is
  30 s (2,880 credits/day); a shorter `OPENSKY_POLL_SECONDS` is raised to the quota
  floor (21.6 s registered, 216 s anonymous; set `OPENSKY_DAILY_CREDITS` for a
  feeder or licensed account). When `X-Rate-Limit-Remaining` drops to
  `OPENSKY_CREDIT_RESERVE` (200) it polls every 5 minutes instead of running dry.
- **aisstream.io** (deprecated: it closed sign-ups and shuts down on 31 Dec 2026):
  WebSocket; sends the subscription (API key + bounding box) on connect.
  `PositionReport`-type messages produce observations. Kept because Open Waters
  speaks the same protocol through this adapter.
- **Open Waters AIS** (`openwaters`): the same adapter pointed at
  `wss://ais.openwaters.io/v0/stream`, which speaks aisstream's frozen wire protocol
  ([aiscast](https://github.com/openwatersio/aiscast) `server/stream.go`). Free personal
  token, non-commercial use, data keeps each upstream source's licence; the map shows
  the required "Open Waters AIS" credit whenever its vessels are on screen. Its US
  positions come mostly via AISHub, about a minute behind, so:
  - stale windows get a per-source allowance (`pipeline.DEFAULT_SOURCE_DELAYS`:
    openwaters +3 min, opensky +60 s for its 30 s polls), applied identically in the
    pipeline, the REST/SQL freshness check and the UI's dimming;
  - `silent_receiver` also requires silence longer than 3 typical *delivery* gaps
    (gaps >= 1 s), so a source that delivers in batches is judged by its batch cadence,
    not by the near-zero gap between rows of one batch.
  `skywatch ais-probe RECORDING` checks a recording against the fixed Texas coverage
  criteria in `skywatch/probe.py`.
  `ShipStaticData` only updates a bounded MMSI → name cache. Sentinel values
  (lat 91 / lon 181, SOG 102.3, COG 360, heading 511) become "unavailable".
  `observed_at` comes from `MetaData.time_utc`, falling back to receive time.
- **SBS-1** (dump1090/readsb TCP 30003): CSV `MSG` lines carry partial data
  (callsign, position, velocity in different message types). The adapter keeps
  bounded, TTL-expiring per-aircraft state and emits an observation when a
  position arrives. `observed_at` = line receive time, because SBS timestamps are
  receiver-local with no time zone.
- **Beast** (dump1090/readsb TCP 30005): binary frames, `0x1A`-escaped. An
  incremental framer (`BeastParser`) extracts frames; `skywatch/ingest/modes.py`
  checks CRC-24 and decodes DF17/18 identification, airborne position (CPR) and
  velocity. Positions resolve from an even/odd pair (≤ 10 s), else locally
  against the last position or the receiver location. Details: `docs/RTL_SDR.md`.
- **AVR** (dump1090/readsb TCP 30002): the same raw frames as hex text lines
  (`*<hex>;` or `@<12-hex MLAT><hex>;`). Shares the Beast decoder state
  (`ingest/adsb.AdsbDecoder`); the recorded payload is the line itself.
- **Replay**: reads a JSONL recording and delegates `parse()` to the real
  adapters' parsers. In the server it loops and rebases every timestamp
  (including those inside payloads) by a whole number of seconds, so the
  recording looks live.

## Message lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant Up as Upstream (OpenSky / AIS / SBS / replay)
    participant Sup as SourceSupervisor
    participant Svc as TrackingService
    participant Rec as Recorder
    participant Pipe as TrackPipeline
    participant W as StoreWriter
    participant DB as PostgreSQL
    participant Eng as Geofence + Integrity engines
    participant BC as Broadcaster
    participant UI as Browser (/ws/live)

    Up->>Sup: raw message
    Sup->>Sup: source.parse(raw) → observations (errors counted, never raised)
    Sup->>Svc: await handle_batch(IngestBatch(raw, observations))
    opt RECORD_DIR set
        Svc->>Rec: write(raw) (one line, flushed)
    end
    loop each observation
        Svc->>Pipe: process(obs)
        alt duplicate or rejected
            Pipe-->>Svc: dropped (counted in stats)
        else late
            Pipe-->>Svc: LATE
            Svc->>W: offer(obs, update_current=False)
            Note over Svc: history only: no map update, no alerts
        else new / updated
            Pipe-->>Svc: NEW / UPDATED
            Svc->>W: offer(obs, update_current=True)
            Svc->>BC: publish {"type":"track"}
            Svc->>Eng: process(obs)
            Eng-->>Svc: geofence / integrity events
            Svc->>DB: AlertWriter.offer (background: insert_alert, then publish {"type":"alert"};<br/>on failure/timeout/full queue publish with a negative id)
        end
    end
    BC-->>UI: JSON messages via per-client queue
    W->>DB: batch (≤500 items or 250 ms): INSERT history ON CONFLICT DO NOTHING + guarded UPSERT tracks
```

Housekeeping runs every 2 s on its own task:

1. `pipeline.expire(now)` removes tracks past their stale window (aircraft 60 s,
   vessels 10 min). For each one: geofence and integrity state are dropped and
   `{"type": "remove"}` is broadcast.
2. `integrity.tick(now)` runs the `silent_receiver` rule.
3. Every 10 minutes, `repo.prune(now - RETENTION_HOURS)` deletes old history,
   alerts and track rows.

## Pipeline decision order

`TrackPipeline.process` (`pipeline.py`) applies these checks in order. The
first match decides:

| # | Check | Outcome | Stored? | Moves track / alerts? |
|---|---|---|---|---|
| 1 | `observed_at − received_at > 30 s` (`future_skew`) | `REJECTED (future)` | no | no |
| 2 | `observed_at < watermark − 10 min` (`horizon`); watermark = newest accepted `observed_at` | `REJECTED (too_old)` | no | no |
| 3 | Same `track_key` and `observed_at` seen recently (last 64 per track), from any source | `DUPLICATE` | no | no |
| 4 | `observed_at <` latest seen for this track (even if the track has since expired) | `LATE` | history only | no |
| 5 | Otherwise | `NEW` / `UPDATED` | history + current | yes |

Notes:

- Duplicate is checked before late, so a message redelivered after newer
  ones counts as a duplicate, not as late (`test_redelivered_late_message_is_duplicate_not_late`).
- Memory is bounded: 64 timestamps per track, 50,000 tracks (LRU), and
  per-track memory older than the horizon is forgotten during `expire`.
- Late observations never reach the geofence or integrity engines. Both
  engines assume in-order input; the geofence engine also drops non-increasing
  timestamps defensively.

## Database schema

SQLAlchemy Core, created with `metadata.create_all` at startup (`store/tables.py`).

```
observations                          -- history, one row per accepted observation
  id            bigserial PK
  track_key     text not null
  kind, entity_id, source, callsign, lat, lon, altitude_m, speed_mps,
  heading_deg, vertical_rate_mps, on_ground, observed_at (timestamptz), received_at (timestamptz)
  UNIQUE (track_key, observed_at, source)      -- uq_observations_key_time_src; also serves range scans
  INDEX  (observed_at)                         -- retention prune

tracks                                -- current state, one row per track
  track_key     text PK
  (same position columns)
  updated_at    timestamptz default now()
  INDEX (kind, observed_at)

geofences
  id serial PK, name text, polygon jsonb ([[lon, lat], ...]), kinds jsonb, enabled bool, created_at

alerts
  id bigserial PK, type text, severity text, track_key text,
  geofence_id int FK → geofences ON DELETE SET NULL, rule text, message text,
  lat, lon, created_at timestamptz, details jsonb
  INDEX (created_at)
```

Write path (`Repository.write_batch`, one transaction per batch):

- **History:** `INSERT ... ON CONFLICT ON CONSTRAINT uq_observations_key_time_src DO NOTHING RETURNING id`.
  Counting the `RETURNING` rows gives the real number of inserts; `rowcount` is
  unreliable for this under psycopg 3.
- **Current state:** the batch is first collapsed to the newest observation per
  track (one `INSERT .. ON CONFLICT DO UPDATE` statement may not touch a row
  twice), then
  `ON CONFLICT (track_key) DO UPDATE ... WHERE tracks.observed_at < excluded.observed_at`.
  The callsign is `COALESCE`d so AIS position reports without a name keep the
  last known one.
- Both operations are idempotent, so a failed batch can be retried as a whole.

The in-memory dedupe treats the same `(track, observed_at)` from two sources as
one report. The SQL constraint includes `source`, so if memory has forgotten a
timestamp, a cross-source repeat can still produce a second history row.
`get_history` uses `DISTINCT ON (observed_at)` so the API returns one point per
timestamp either way.

## Concurrency model

Everything runs in **one process on one asyncio event loop** (uvicorn).

| Task | Created by | Does |
|---|---|---|
| `source:<name>` (one per enabled source) | `TrackingService.start` | `SourceSupervisor.run()`: reads the stream and **awaits** `handle_batch` for each message, so processing is inline and one source can't read ahead of its own processing |
| `store-writer` | `StoreWriter.start` | Drains the write queue in batches |
| `housekeeping` | `TrackingService.start` | Expiry, `silent_receiver`, retention prune every 2 s |
| one per WebSocket connection | FastAPI | Sends the snapshot, then forwards from its broadcaster queue |

Because the pipeline and engines are synchronous and contain no `await`, each
observation is processed atomically with respect to other tasks. No locks are
needed for shared in-memory state.

Queues and limits:

| Queue | Bound | When full |
|---|---|---|
| `StoreWriter` queue | 50,000 items | `offer()` drops the item and counts `dropped_queue_full` (ingestion never blocks on the DB) |
| Per-WebSocket-client queue | 1,000 messages | Client is dropped and closed with code 1013 "client too slow"; it reconnects and gets a fresh snapshot |
| Pipeline track memory | 50,000 tracks, 64 timestamps each | LRU eviction (counted) |
| Integrity per-track state | 100,000 tracks | LRU eviction |
| SBS / Beast partial state, AIS name cache | bounded, TTL / LRU | eviction |

The supervisor → service hop has no queue: `handle_batch` is awaited directly.
The one `await` on that path that can be slow is `insert_alert`, which only
happens when an alert fires.

## Failure modes

| Failure | What happens | Visible as |
|---|---|---|
| **Source down / unreachable** | Supervisor catches the error, waits with equal-jitter exponential backoff (1 s base, 60 s cap) and reconnects. The failure count resets after 60 s of healthy connection. After 5 consecutive failures the status is `down`, and reconnect attempts continue. Its tracks expire after the stale window and disappear from the map. If other sources are still delivering, `silent_receiver` raises an integrity alert once the silence exceeds 10x the learned cadence (min 60 s) | `/api/sources` status, `reconnects`, `last_error`; `{"type":"source"}` WS message on status change; integrity alert; `skywatch_source_status`/`skywatch_source_last_message_age_seconds`; `/readyz` 503 once every enabled source is `down` |
| **Source misconfigured** (missing key, bad bbox) | Registry returns it as `disabled` with the reason; the rest start normally | `disabled` + reason in Sources panel |
| **DB down at runtime** | Writer retries each batch up to 5 times (0.5 s, 1 s, 2 s, 4 s, 8 s), then drops it and counts `dropped_failed`; meanwhile the queue absorbs up to 50k items, then drops. Alert inserts run on a background task (5 s timeout); on failure alerts are still broadcast with a negative placeholder id and counted in `alert_writer.failed`. `/api/tracks` and the WebSocket keep working (served from memory). History, alerts and geofence REST endpoints return 500. Prune failures are logged | `/readyz` 503 (`database` check); `/api/stats` `writer` and `alert_writer` counters and `skywatch_writer_*` metrics; server logs |
| **DB down at startup** | `init_db` fails and the app does not start (no retry loop). In Docker Compose the backend waits for the Postgres healthcheck | container exits / restarts |
| **Slow WebSocket client** | Its bounded queue fills; it is dropped and closed (1013). Other clients and ingestion are unaffected. The frontend reconnects with backoff and resyncs from `snapshot` | `ws_dropped_clients` in `/api/stats` |
| **Malformed message** | Adapter `parse()` skips the bad row/message and increments `parse_errors`. If `parse()` itself raises (a bug), the supervisor catches it, counts it and keeps the source running. Out-of-range values fail `Observation` validation and are counted the same way. In recordings, corrupt lines are skipped and counted; a truncated final line is tolerated | `parse_errors` per source; `replay-info` corrupt/truncated counts |
| **Clock skew / bad timestamps** | `observed_at` > 30 s ahead of receive time → rejected. More than 10 min behind the newest accepted time → rejected. Older than the track's latest → late (history only). SBS ignores the receiver's local-time fields entirely. AIS falls back to receive time when `time_utc` is unparseable | `rejected_future`, `rejected_too_old`, `late` in `/api/stats` |
| **Crash while recording** | Each line is one `write` + `flush` (optional `fsync`). After a restart the recorder opens a new part file (`"xb"` mode), never appending to a possibly-truncated one | `replay-info` truncated count |
| **Store writer wedged** (a batch write hangs, or the writer task died) | Ingestion keeps working from memory; the queue fills and then drops | `/readyz` 503 (`writer` check: not running, or one batch in flight ≥ 60 s); `skywatch_writer_stalled_seconds`, `skywatch_writer_queue_depth` |
| **Exception in housekeeping** | Logged; the loop continues on the next interval | server logs |

## Known limitations and trade-offs

- **Current state lives in memory, warmed from the database.** `/api/tracks`
  and the WebSocket snapshot come from `TrackPipeline`, not the `tracks` table.
  On start the service restores non-stale rows of the `tracks` table into the
  pipeline and the geofence engine (each track confirmed on the side of each
  fence it is on), emitting no alerts, so a restart neither empties the map nor
  re-fires enter alerts. Hysteresis progress (a pending crossing) and
  integrity-rule state are not persisted: they rebuild from the next messages.
- **Single process.** Pipeline, engines and broadcaster state are per process,
  so running two backend replicas would double-ingest and split WebSocket
  clients. Scaling out would need a shared bus (e.g. Redis/NATS) and a
  partitioned pipeline.
- **No migrations.** `create_all` creates missing tables but never alters
  existing ones. After a schema change, drop the affected tables (dev) until
  Alembic is added.
- **No PostGIS.** Polygons are JSONB and point-in-polygon runs in Python for
  every enabled fence on every current observation. That is fine for tens of
  fences, not thousands.
- **No auth.** Anyone who can reach the API can create or delete geofences.
- **ML is offline only.** The live service runs the rule engine. The
  IsolationForest detector is used by `skywatch evaluate` and in analysis.
- **Alerts are broadcast after they are saved.** `AlertWriter` inserts each
  alert on a background task and then broadcasts it, so the WebSocket and
  `/api/alerts` agree on ids. Ingestion never waits for the database; a slow
  database delays the alert itself (up to the 5 s insert timeout, then it goes
  out unsaved with a negative id).
- **Wall-clock dependence in a few places.** Stale expiry and the
  `/history?minutes=` window use the server clock, so live data needs a correct
  server clock. Replay at `REPLAY_SPEED` ≠ 1 makes the rebased timestamps drift
  from the wall clock (by design, to keep implied speeds correct), which interacts
  with expiry and history windows.
- **Retention by `DELETE`.** Pruning deletes rows older than `RETENTION_HOURS`.
  Time-partitioned tables would be cheaper at high volume.
- **Mostly simulated validation.** Precision and recall come from the simulator,
  since real traffic has no ground truth. The OpenSky and Open Waters adapters were
  run live once (2 h 15 m and a 10-minute probe) and the rules were reviewed alarm by
  alarm on that data ([METRICS](METRICS.md#live-data-results-real-traffic)); there is no
  multi-day run yet.
