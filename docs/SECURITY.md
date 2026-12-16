# Security

SkyWatch is a single-tenant tracker meant to run on a trusted host or LAN. This
page is the threat model, the results of the 2026-12-11 audit, and how to report
issues.

## Threat model

**Assets**
- Availability of the ingest path and the live map (the main product).
- Integrity of stored tracks, alerts and geofences (PostgreSQL).
- Secrets: `OPENSKY_CLIENT_SECRET`, `OPENWATERS_API_KEY` (and the deprecated
  `AISSTREAM_API_KEY`), the database password,
  and the receiver location (`RECEIVER_LAT/LON`, often a home address). These
  only come from the environment / `.env` (git-ignored), never the repo.
- Browsers of people viewing the map (XSS would run in their session).

**Untrusted inputs**
| Input | Who controls it | Main risks |
|-------|-----------------|------------|
| OpenSky REST (`states/all`) | Remote service / network path | Huge or compressed-bomb bodies, malformed rows, hostile strings |
| Open Waters AIS WebSocket (aisstream.io wire protocol; the aisstream.io service itself is deprecated) | Remote service; AIS itself is unauthenticated radio | Huge frames, free-text ship names (XSS), spoofed positions |
| SBS (30003) / Beast (30005) TCP | Anyone on the LAN who can reach or impersonate the receiver | Endless lines, garbage frames, spoofed aircraft |
| Replay / recording files | Local operator | Treated as trusted, but go through the same parsers |
| Browser clients (REST + `/ws/live`) | Anyone who can reach the port | Oversized bodies, parameter abuse, connection floods, write access to geofences |

**Trust boundaries.** Every feed is parsed at the adapter boundary into
`Observation` (finite numbers, ranged lat/lon, length-capped strings); parse
errors are counted, never raised. Spoofed but well-formed positions cannot be
told apart by parsing; the Track Integrity rules/ML flag implausible ones.
nginx (`:8080`) is the only public entry point; the backend, Prometheus and
Grafana are published on 127.0.0.1 only, and Postgres is not published.

**Out of scope / accepted.** There is no user authentication: anyone who can
reach the UI can add and delete geofences. Run it on a trusted network, or put
an authenticating reverse proxy in front of nginx for anything shared.

## Findings (audit 2026-12-11)

| # | Severity | Area | Finding | Status | Fix |
|---|----------|------|---------|--------|-----|
| 1 | Medium | API | No authentication on `POST/DELETE /api/geofences` | Accepted | Documented above; count and body caps (#4, #5) bound the damage; backend port loopback-only (#11) |
| 2 | Medium | Docker | Backend image ran as root | Fixed | `USER 10001`; HEALTHCHECK unchanged (no root needed); writable `/app/recordings` for `RECORD_DIR` |
| 3 | Medium | nginx | No CSP or security headers | Fixed | CSP (`script-src 'self'`, tiles `https://tile.openstreetmap.org`, `connect-src 'self'` for `/api` + `/ws`, `frame-ancestors 'none'`), `nosniff`, `Referrer-Policy`, `X-Frame-Options`, `Permissions-Policy`, `server_tokens off` |
| 4 | Medium | API | Uvicorn has no request-body limit | Fixed | `BodySizeLimit` middleware: 413 over 256 KiB, with or without `Content-Length`; nginx `client_max_body_size 256k` |
| 5 | Medium | API | Unlimited geofence count; each fence is tested against every observation | Fixed | `MAX_GEOFENCES` (200), 409 beyond |
| 6 | Medium | WebSocket | Unlimited concurrent `/ws/live` clients | Fixed | `WS_MAX_CLIENTS` (200): handshake refused (403/1013), `ws_rejected_clients` metric |
| 7 | Low | WebSocket | Inbound frames never read (uvicorn default max 16 MiB) | Fixed | Server reads and discards; frame > 4 KiB closes with 1009; image runs `--ws-max-size 16384` |
| 8 | Medium | Ingest | Oversized feed messages: a >64 KiB SBS line killed the connection (reconnect loop); aisstream frames up to 1 MiB; OpenSky body unbounded (gzip bomb) | Fixed | SBS reader limit 1 KiB, long lines skipped and counted; aisstream `max_size` 64 KiB; OpenSky streamed with a 16 MiB decoded cap |
| 9 | Low | Ingest | `entity_id`/`callsign` length unbounded into memory, DB and map | Fixed | `Observation` caps both at 64 chars (parse error beyond) |
| 10 | Low | API | `DELETE /api/geofences/{id}` with id > 2^31-1 was a DB error (500) | Fixed | Path bound `[1, 2147483647]`, 422 otherwise |
| 11 | Medium | Compose | Backend (`/metrics`), Prometheus and Grafana (admin/admin, anonymous viewer) published on all interfaces | Fixed | Bound to `127.0.0.1` |
| 12 | Low | Compose | Hard-coded Postgres password | Mitigated | Overridable via `POSTGRES_PASSWORD`; db port never published |
| 13 | Medium | CI | `ci.yml` had default token permissions; Pages build job had `pages`/`id-token: write`; checkout persisted the token | Fixed | Top-level `contents: read` everywhere, write scopes only on the deploy job, `persist-credentials: false` |
| 14 | Low | CI | Actions pinned by major tag, not commit SHA | Open | Dependabot keeps them current; pin to SHAs in a follow-up |
| 15 | Low | Frontend | divIcon HTML interpolated `kind` and heading unchecked (labels were already escaped) | Fixed | Whitelisted kind, finite heading; test with hostile values |
| 16 | Info | API | CORS | OK | Explicit origin list, `allow_credentials=False` (tested even with `*`), only GET/POST/DELETE |
| 17 | Info | WebSocket | No `Origin` check on `/ws/live` (cross-site WebSocket) | Accepted | No cookies/auth, read-only public data |
| 18 | Low | Docker | nginx master process runs as root (workers drop to `nginx`) | Accepted | Standard image; switch to `nginx-unprivileged` if needed |
| 19 | Low | nginx | CSP needs `style-src 'unsafe-inline'` (Leaflet positioning, divIcon `style=`) | Accepted | Scripts stay `'self'` only |

Regression tests: `tests/test_api.py` (limits, ws cap, CORS),
`tests/test_ingest_{sbs,aisstream,opensky}.py` (oversized input),
`tests/test_deploy_config.py` (Dockerfile user, nginx headers/CSP vs. the tile
URL in `MapView.tsx`, workflow permissions, loopback ports),
`frontend/src/map/icons.test.ts` (HTML injection). CI also runs `pip-audit`,
`npm audit` and CodeQL weekly (`.github/workflows/security.yml`).

## Reporting a vulnerability

Please report privately through GitHub's **Security → Report a vulnerability**
(private advisory) on this repository rather than a public issue. Include the
affected version or commit, steps to reproduce and the impact. Expect an
acknowledgement within a week. Never include real API keys or receiver
coordinates in a report.
