# CLAUDE.md — working agreement for agents in this repo

Read this file and `docs/LESSONS.md` before starting any change. Add to
`docs/LESSONS.md` whenever CI, a review, or a test catches a mistake.

## Project
SkyWatch: real-time aircraft (OpenSky, ADS-B/SBS) and ship (AIS: Open Waters live,
NOAA MarineCadastre replay; aisstream.io adapter deprecated)
tracker for Texas, with geofence alerts, record/replay, and a Track Integrity
module (rules + ML anomaly detection, fault injection, measured metrics).

## Layout
- `backend/` — Python 3.11+ package `skywatch` (FastAPI, SQLAlchemy 2 async + psycopg 3, PostgreSQL)
- `frontend/` — React 19 + TypeScript + Vite + react-leaflet
- `docs/` — architecture, lessons, metrics
- `.github/workflows/ci.yml` — lint, typecheck, tests + coverage gates (Postgres service), e2e, docker build

## Commands
Backend (from `backend/`):
- `pip install -e ".[dev]"`
- `ruff check . && ruff format --check . && mypy skywatch && pytest`
- DB tests use `TEST_DATABASE_URL` (skipped if unset).

Frontend (from `frontend/`):
- `npm ci && npm run lint && npm run typecheck && npm test && npm run build`
- Coverage gates: `npm run coverage` (vitest thresholds in `vite.config.ts`);
  backend `pytest --cov=skywatch` (`fail_under` in `pyproject.toml`).
- E2E (Playwright, `e2e/`): `npm run e2e` runs the demo build, mock mode and the
  real stack (backend replaying `tests/fixtures/texas_sample.jsonl`; needs Postgres
  at `E2E_DATABASE_URL`, default db `skywatch_e2e_app`, and `backend/.venv` or
  `SKYWATCH_PYTHON`). `E2E_SKIP_STACK=1` skips the stack. Ports 8611/5611-5613.
  Browsers: preinstalled via `PLAYWRIGHT_BROWSERS_PATH` or `E2E_CHROMIUM=<path>`;
  CI runs `npx playwright install --with-deps chromium`. Always `--trace off`.
  Tiles are stubbed; `E2E_REAL_TILES=1` fetches real OpenStreetMap tiles (needs network).

## Conventions
- All source adapters yield the normalized `Observation` model; nothing downstream
  knows which source a message came from except via `observation.source`.
- Timestamps are timezone-aware UTC `datetime`s. Never use naive datetimes.
- Units: metres, metres/second, degrees. Convert at the adapter boundary
  (feet → m, knots → m/s).
- No resume or job-search material in the repo (it is public); keep it in the
  project's private files.
- No secrets in the repo. Every network source must also be testable from a
  recorded fixture under `backend/tests/fixtures/`. CI never touches the network.
- Pure logic (dedupe, geofence, integrity rules) has no I/O so it can be unit tested
  and replayed deterministically. Pass a clock in rather than calling `now()`.
- mypy is strict; keep it green.

## PR workflow
- One milestone per PR, small and reviewable. Description: what + why, short.
- Branch `claude/project-thread-s5lld3`; squash-merge once CI is green, then
  reset the branch to the new `main`.

## Parallel agent workflow
- Split work only along module boundaries already defined in a committed base
  (models, protocols, API contract). Each agent gets its own git worktree, its own
  venv, and its own Postgres database; nobody shares an editable install.
- Agents commit locally; the lead cherry-picks into one PR at a time on the PR branch.
  `docs/LESSONS.md` uses `merge=union` so parallel lesson rows never conflict.
- After integrating, run the whole app (replay source + frontend) and screenshot it,
  and have a reviewer read the end-to-end flow before calling a milestone done.
