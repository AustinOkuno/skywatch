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
Polygons have 3-1000 vertices.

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
`disabled` source, `last_error` holds the reason (e.g. `AISSTREAM_API_KEY is not set`).

### `GET /api/stats`
Pipeline counters (received / new / updated / late / duplicate / rejected), store
writer counters, alert writer counters (queued / persisted / failed / overflow),
live track count, alerts raised, and WebSocket client count.

### `GET /healthz`
Liveness: `{"status": "ok", "version": "0.1.0"}` whenever the process is up.

### `GET /readyz`
Readiness. 200 when every check passes, otherwise 503 with the same body:
```json
{"status": "ready",
 "checks": {
   "database": {"ok": true},
   "writer": {"ok": true, "running": true, "stalled_s": 0.0, "queue_depth": 0},
   "sources": {"ok": true, "enabled": ["opensky", "aisstream"], "not_down": ["opensky"]}}}
```
- `database`: `SELECT 1` within 2 s (on failure `error` holds the reason).
- `writer`: the store-writer task is running and no batch (retries included) has
  been in flight for 60 s or more.
- `sources`: at least one enabled (not `disabled`) source is not `down`.

### `GET /metrics`
Prometheus text exposition format. All metric names start with `skywatch_`; the
full list is in the README's Observability section.

## WebSocket `GET /ws/live`
Server pushes JSON messages; the client sends nothing.
- `{"type": "snapshot", "tracks": [Track...]}` — first message after connect.
- `{"type": "track", "track": Track}` — a track was created or updated.
- `{"type": "remove", "track_key": "aircraft:a1b2c3"}` — track went stale.
- `{"type": "alert", "alert": Alert}`
- `{"type": "source", "source": SourceHealth}`

Clients should reconnect with backoff and expect a fresh `snapshot`.
