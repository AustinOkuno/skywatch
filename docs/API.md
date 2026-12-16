# SkyWatch API contract

Backend and frontend are built against this contract. All timestamps are ISO-8601
UTC strings. Units: metres, metres/second, degrees. Coordinates in JSON bodies are
`[lon, lat]` (GeoJSON order) for polygons; tracks use explicit `lat`/`lon` fields.

## REST

### `GET /api/tracks?kind=aircraft|vessel`
Current state of every live track (last seen within the stale window).
```json
[{
  "track_key": "aircraft:a1b2c3", "kind": "aircraft", "entity_id": "a1b2c3",
  "callsign": "SWA1234", "source": "opensky",
  "lat": 29.53, "lon": -98.47, "altitude_m": 3048.0, "speed_mps": 128.6,
  "heading_deg": 271.0, "observed_at": "2026-12-01T12:00:00Z", "stale": false
}]
```

### `GET /api/tracks/{track_key}/history?minutes=30`
Ordered (oldest first) points for one track. `track_key` is 3-128 characters
and `minutes` is in (0, 1440]; anything else is 422.
```json
[{"lat": 29.5, "lon": -98.4, "altitude_m": 3000.0, "speed_mps": 128.0,
  "heading_deg": 270.0, "observed_at": "2026-12-01T11:59:45Z"}]
```

### `GET /api/geofences` · `POST /api/geofences` · `DELETE /api/geofences/{id}`
```json
{"id": 1, "name": "Port of Corpus Christi", "kinds": ["vessel"], "enabled": true,
 "polygon": [[-97.40, 27.80], [-97.30, 27.80], [-97.30, 27.85], [-97.40, 27.85]]}
```
`POST` takes the same body without `id`; returns the created object (201).
Polygons have 3-1000 vertices. At most `MAX_GEOFENCES` (default 200) fences can
exist; another `POST` is 409. `DELETE` ids are in [1, 2147483647], else 422.

### `GET /api/alerts?limit=100`
Newest first.
```json
{"id": 7, "type": "geofence_enter", "severity": "info",
 "track_key": "vessel:367000001", "geofence_id": 1, "rule": null,
 "message": "MV EXAMPLE entered Port of Corpus Christi",
 "lat": 27.82, "lon": -97.35, "created_at": "2026-12-01T12:00:05Z"}
```
`type` is one of `geofence_enter`, `geofence_exit`, `integrity`.
`severity` is one of `info`, `warning`, `critical`.
For `integrity` alerts `rule` names the detector (e.g. `position_jump`).

### `GET /api/sources`
Health of each ingestion source.
```json
[{"name": "opensky", "status": "connected", "last_message_at": "2026-12-01T12:00:00Z",
  "messages_total": 1520, "parse_errors": 3, "reconnects": 2, "last_error": null}]
```
`status` is one of `connected`, `reconnecting`, `down`, `disabled`.
`parse_errors` counts malformed upstream rows/messages that were skipped. For a
`disabled` source, `last_error` holds the reason (e.g. `OPENWATERS_API_KEY is not set`).

### `GET /api/stats`
Pipeline counters (received / new / updated / late / duplicate / rejected), store
writer counters, alert writer counters (queued / persisted / failed / overflow),
live track count, alerts raised, and WebSocket client counts (connected, dropped
as too slow, rejected by the cap).

### `GET /api/receiver/coverage`
Coverage of the local ADS-B receiver (sources `sbs`, `beast`, `avr`) since the
service started. **404** `{"detail": "no receiver configured ..."}` unless
`RECEIVER_LAT` and `RECEIVER_LON` are both set. The receiver location itself is
never returned.
```json
{"sources": ["avr", "beast", "sbs"],
 "sector_deg": 10,
 "rate_window_s": 60,
 "messages_total": 18234, "positions_total": 4410, "ignored_far": 0,
 "messages_per_s": 41.2, "positions_per_s": 9.7,
 "max_range_m": 287123.4,
 "last_message_at": "2026-12-01T12:00:00+00:00",
 "sectors": [
   {"bearing_from_deg": 0, "bearing_to_deg": 10, "positions": 312,
    "max_range_m": 241000.5, "entity_id": "a1b2c3", "lat": 31.6, "lon": -98.4,
    "altitude_m": 11277.6, "at": "2026-12-01T11:58:02+00:00"},
   {"bearing_from_deg": 10, "bearing_to_deg": 20, "positions": 0,
    "max_range_m": null, "entity_id": null, "lat": null, "lon": null,
    "altitude_m": null, "at": null}
 ]}
```
- `sectors`: always `360 / sector_deg` entries, clockwise from true north. Each
  holds the farthest position heard in that bearing range and the aircraft,
  position, altitude and receive time of that record (`null`s if none yet).
- `messages_*` count every raw receiver message (identification, velocity and
  position frames); `positions_*` count decoded positions. `*_per_s` are averages
  over the last `rate_window_s` seconds of receive time.
- Positions over 600 km from the receiver are counted in `ignored_far` and never
  set a record. Statistics are in memory and reset on restart.

### `GET /api/health/summary`
Short rolling history for the in-app "System health" view: the last 10 minutes in
10 s buckets (oldest first; the last bucket is the current, partial one), per-source
status with uptime, and the `/readyz` checks.
```json
{"now": "2026-12-01T12:00:05Z", "started_at": "2026-12-01T11:00:00Z", "uptime_s": 3605.0,
 "bucket_s": 10.0, "window_s": 600.0,
 "buckets": [{
   "start": "2026-12-01T12:00:00Z", "seconds": 5.0,
   "messages": {"opensky": 40, "openwaters": 12},
   "messages_per_s": {"opensky": 8.0, "openwaters": 2.4},
   "outcomes": {"new": 3, "updated": 41, "late": 1, "duplicate": 6, "rejected": 1},
   "lag_p50_ms": 0.21, "lag_p99_ms": 3.4, "lag_samples": 44,
   "ws_clients": 2, "writer_queue_depth": 17}],
 "sources": [{"name": "opensky", "status": "connected",
   "last_message_at": "2026-12-01T12:00:04Z", "messages_total": 1520, "parse_errors": 3,
   "reconnects": 2, "last_error": null,
   "status_since": "2026-12-01T11:42:10Z", "uptime_s": 1075.0}],
 "ready": true,
 "checks": {"database": {"ok": true}, "writer": {"ok": true, "running": true,
   "stalled_s": 0.0, "queue_depth": 17}, "sources": {"ok": true, "enabled": ["opensky"],
   "not_down": ["opensky"]}}}
```
- `messages` / `outcomes` are counts within the bucket (deltas of the counters in
  `/api/sources` and `/api/stats`, sampled every ~2 s); `messages_per_s` divides by
  `seconds`. Outcomes are the pipeline's decisions; `rejected` = future + too old.
- `lag_p50_ms` / `lag_p99_ms`: ingest-to-broadcast latency inside the process, from
  the moment a source hands over a message to the WebSocket publish of each
  observation it carried (so a large OpenSky poll shows up as a higher p99). Network
  and upstream delay are not included. `null` when nothing was broadcast.
  Quantiles come from a bounded per-bucket sample; `lag_samples` is the true count.
- `ws_clients` is the last sampled value, `writer_queue_depth` the highest sampled
  value in the bucket; both are `null` for a bucket with no sample (e.g. a pause).
- `sources[]` is the `/api/sources` row plus `status_since` (when the current status
  began, `null` if it was never seen changing, e.g. `disabled`) and `uptime_s`
  (seconds connected, `null` unless `connected`).
- `ready` / `checks` are the same as `/readyz` (this endpoint always returns 200).
- History lives in memory only and starts empty on every restart.

### `GET /healthz`
Liveness: `{"status": "ok", "version": "0.1.0"}` whenever the process is up.

### `GET /readyz`
Readiness. 200 when every check passes, otherwise 503 with the same body:
```json
{"status": "ready",
 "checks": {
   "database": {"ok": true},
   "writer": {"ok": true, "running": true, "stalled_s": 0.0, "queue_depth": 0},
   "sources": {"ok": true, "enabled": ["opensky", "openwaters"], "not_down": ["opensky"]}}}
```
- `database`: `SELECT 1` within 2 s (on failure `error` holds the reason).
- `writer`: the store-writer task is running and no batch (retries included) has
  been in flight for 60 s or more.
- `sources`: at least one enabled (not `disabled`) source is not `down`.

### `GET /metrics`
Prometheus text exposition format. All metric names start with `skywatch_`; the
full list is in the README's Observability section.

### Limits
- Request bodies over `MAX_REQUEST_BODY_BYTES` (default 256 KiB) are 413, whether
  or not `Content-Length` is sent. Behind nginx the cap is `client_max_body_size 256k`.
- Out-of-range query/path parameters (above) are 422.

## WebSocket `GET /ws/live`
Server pushes JSON messages; the client sends nothing.
- At most `WS_MAX_CLIENTS` (default 200) concurrent clients; further handshakes
  are refused (HTTP 403, close code 1013) and counted in `ws_rejected_clients`.
- A client frame over `WS_MAX_MESSAGE_BYTES` (default 4096) closes the socket with
  1009 (the Docker image also runs uvicorn with `--ws-max-size 16384`). Smaller
  frames are read and ignored.
- `{"type": "snapshot", "tracks": [Track...]}` — first message after connect.
- `{"type": "track", "track": Track}` — a track was created or updated.
- `{"type": "remove", "track_key": "aircraft:a1b2c3"}` — track went stale.
- `{"type": "alert", "alert": Alert}`
- `{"type": "source", "source": SourceHealth}`

Clients should reconnect with backoff and expect a fresh `snapshot`.
