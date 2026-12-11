#!/bin/sh
# Starts the real backend for the e2e "stack" project: replays the bundled
# recording (looped, rebased to wall-clock time) into a freshly reset database,
# so every run sees the same tracks and the same first geofence alerts.
# Env: SKYWATCH_PYTHON, DATABASE_URL, E2E_BACKEND_PORT (set by playwright.config.ts).
set -eu
cd "$(dirname "$0")/../../backend"
"$SKYWATCH_PYTHON" - <<'PY'
import os
from sqlalchemy import create_engine
from skywatch.store import metadata

engine = create_engine(os.environ["DATABASE_URL"])
metadata.drop_all(engine)
engine.dispose()
PY
export SKYWATCH_SOURCES=replay
export REPLAY_FILE=tests/fixtures/texas_sample.jsonl
export SEED_GEOFENCES_FILE=examples/geofences_texas.json
exec "$SKYWATCH_PYTHON" -m uvicorn skywatch.api.app:app --host 127.0.0.1 --port "$E2E_BACKEND_PORT"
