# CLAUDE.md — working agreement for agents in this repo

Read this file and `docs/LESSONS.md` before starting any change. Add to
`docs/LESSONS.md` whenever CI, a review, or a test catches a mistake.

## Project
SkyWatch: real-time aircraft (OpenSky, ADS-B/SBS) and ship (AIS via aisstream.io)
tracker for Texas, with geofence alerts, record/replay, and a Track Integrity
module (rules + ML anomaly detection, fault injection, measured metrics).

## Layout
- `backend/` — Python 3.11+ package `skywatch` (FastAPI, SQLAlchemy 2 async + psycopg 3, PostgreSQL)
- `frontend/` — React 19 + TypeScript + Vite + react-leaflet
- `docs/` — architecture, lessons, metrics
- `.github/workflows/ci.yml` — lint, typecheck, tests (Postgres service), docker build

## Commands
Backend (from `backend/`):
- `pip install -e ".[dev]"`
- `ruff check . && ruff format --check . && mypy skywatch && pytest`
- DB tests use `TEST_DATABASE_URL` (skipped if unset).

Frontend (from `frontend/`):
- `npm ci && npm run lint && npm run typecheck && npm test && npm run build`

## Conventions
- All source adapters yield the normalized `Observation` model; nothing downstream
  knows which source a message came from except via `observation.source`.
- Timestamps are timezone-aware UTC `datetime`s. Never use naive datetimes.
- Units: metres, metres/second, degrees. Convert at the adapter boundary
  (feet → m, knots → m/s).
- No secrets in the repo. Every network source must also be testable from a
  recorded fixture under `backend/tests/fixtures/`. CI never touches the network.
- Pure logic (dedupe, geofence, integrity rules) has no I/O so it can be unit tested
  and replayed deterministically. Pass a clock in rather than calling `now()`.
- mypy is strict; keep it green.

## PR workflow
- One milestone per PR, small and reviewable. Description: what + why, short.
- Branch `claude/project-thread-s5lld3`; squash-merge once CI is green, then
  reset the branch to the new `main`.
