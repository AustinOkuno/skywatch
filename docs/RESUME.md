# SkyWatch on a resume

Draft bullets and interview prep. Every number here comes from
[METRICS.md](METRICS.md) or from the test suite as of this commit. Re-check them
if you re-run `skywatch evaluate` or add tests. The data is simulated, so say
so. Interviewers respect honest scoping much more than inflated claims.

## Resume entry

**SkyWatch: Real-time air & maritime tracking with track-integrity monitoring**
*Python, FastAPI, asyncio, PostgreSQL, SQLAlchemy, scikit-learn, React, TypeScript, Leaflet, Docker, GitHub Actions*
github.com/AustinOkuno/skywatch

Pick 4–5 depending on the role:

- Built a real-time tracking service in Python/asyncio and FastAPI that ingests
  aircraft (OpenSky REST, ADS-B SBS-1) and ship (AIS WebSocket) feeds,
  normalises them into one model, and streams live tracks and geofence alerts
  to a React/Leaflet map over WebSockets.
- Designed an ingestion pipeline that handles duplicate, late, out-of-order and
  future-timestamped messages, with each guarantee enforced both in memory and
  in PostgreSQL (`ON CONFLICT` upserts guarded on timestamp). On a messy
  simulated feed it filtered 1,988 duplicates and 2,179 late messages with zero
  false integrity alarms.
- Developed a track-integrity engine (6 physics and feed-health rules + an
  IsolationForest anomaly model) that detects teleports, cloned transponders,
  spoofed formations and silent receivers. The rules reached 100% recall at 1.0
  precision on 270 injected faults across ~200 simulated track-hours; the ML
  model alone reached 83% recall at 0.95 false alarms per 1,000 clean observations.
- Built a reproducible evaluation harness: a seeded traffic simulator that
  emits real OpenSky/AIS wire formats, fault injection with ground-truth labels,
  and separate train/calibration/test seeds. Also added a "what-if" replay tool
  that diffs alerts between rule configs before deployment.
- Made the service fault tolerant: supervised sources with jittered
  exponential backoff and health reporting, a batched and retried DB writer with
  bounded queues, crash-safe record/replay of raw upstream messages, and slow
  WebSocket clients disconnected instead of stalling ingestion.
- Profiled and optimized the pipeline with a custom benchmark harness: rewrote
  PostgreSQL batch writes as `INSERT ... SELECT unnest(arrays)` (5x faster,
  2.8k → 14k rows/s) and added cooperative yielding inside large feed batches,
  cutting p99 WebSocket delivery latency from 32 ms to 5 ms. One core sustains
  ~13k observations/s with ~2 MiB of steady-state memory.
- Wrote a from-scratch ADS-B (Mode S) decoder for RTL-SDR receiver feeds
  (Beast binary and AVR raw hex): CRC-24 parity, CPR global/local position
  decoding and velocity, verified against published reference messages and
  pyModeS. Added per-bearing receiver range statistics ("how far can my
  antenna see") without ever exposing the antenna location.
- Wrote 686 automated tests (596 pytest, 79 Vitest, 11 Playwright end-to-end),
  including Hypothesis property-based tests that found and fixed 3 real
  ordering/concurrency bugs (a stale-position regression, a Postgres upsert
  deadlock, a memory-cap leak). CI runs linting, strict mypy, coverage gates
  (backend 96%), browser tests against the real Postgres-backed stack, CodeQL
  and dependency audits, and boots the full Docker Compose stack.
- Ran a security audit with a written threat model (19 findings): capped
  request, WebSocket and feed message sizes (including gzip bombs), ran
  containers as non-root, added a Content-Security-Policy, and gave CI
  workflows least-privilege tokens.
- Added production observability: Prometheus metrics, readiness probes, a
  provisioned Grafana dashboard and an in-app health view (rolling message
  rates, ingest-to-broadcast lag p50/p99, source uptime); shipped a zero-install browser demo on GitHub
  Pages that replays real backend output.

Shorter variants if space is tight:

- Built a real-time aircraft/ship tracker (FastAPI, asyncio, PostgreSQL, React)
  with geofence alerts and record/replay of raw feed data.
- Detected 100% of 270 injected track faults with 0 false alarms across ~200
  simulated track-hours, using physics-based integrity rules benchmarked
  against an IsolationForest baseline.

Wording to keep honest:

- Say "simulated" or "on simulated traffic" next to every detection number.
- The live OpenSky/aisstream adapters are tested against documented formats and
  fixtures, not yet against live sessions. Don't say "processes live air
  traffic" until you've run `skywatch record` against the real feeds. Once you
  have (or once the RTL-SDR receiver is feeding the SBS source), update the bullets.
- The ML model is used offline for benchmarking. The live service runs the rules.

## How to talk about it in interviews

**30-second pitch.** "SkyWatch tracks aircraft and ships around Texas in real
time. The interesting part is that feeds are messy: duplicates, late
packets, outages, and sometimes data that's physically impossible. So I built a
pipeline that handles each of those explicitly, plus an integrity module that
flags spoofing-style anomalies. I measured it with a simulator and fault
injection instead of just eyeballing it, and I kept a log of every mistake that
measurement caught."

### 1. "How do you handle duplicate and out-of-order messages?"

- Every observation has `observed_at` (when measured) and `received_at` (when we
  got it). The order of checks matters: future → too old → duplicate → late → new/updated.
  → `backend/skywatch/pipeline.py` (`TrackPipeline.process`)
- Duplicate = same track and same `observed_at`, from any source; dropped.
  Late = older than the track's newest point; stored as history but it doesn't
  move the map or trigger alerts.
- The database enforces the same rules independently: a unique constraint with
  `ON CONFLICT DO NOTHING` for history, and an upsert with
  `WHERE tracks.observed_at < excluded.observed_at` so retries or concurrent
  writers can't move a track backwards.
  → `backend/skywatch/store/repository.py` (`_upsert_tracks`), `store/tables.py`
- Why both: the in-memory check is fast and keeps late data out of the
  alert engines. The SQL check is the source of truth if the process restarts
  or a batch is retried.
- Tests: `tests/test_pipeline.py`, `tests/test_store.py::test_concurrent_writers_cannot_regress_track`.

### 2. "What happens if the database or a data source goes down?"

- Sources: each runs under a supervisor with exponential backoff plus jitter,
  capped at 60 s, with the failure count reset after a healthy minute. Health
  (`connected`/`reconnecting`/`down`/`disabled`) is pushed to the UI.
  → `backend/skywatch/ingest/supervisor.py`
- Database: ingestion never waits on the DB. Writes go into a bounded queue,
  get batched (500 items / 250 ms), and are retried with backoff, then dropped
  and counted. Alerts still reach the map if the insert fails.
  → `backend/skywatch/store/writer.py`, `service.py` (`_raise`)
- Slow browser: each WebSocket client has a 1000-message queue; if it fills,
  that client is disconnected and resyncs from a snapshot. One slow laptop can't
  stall the system. → `service.py` (`Broadcaster`)
- Tradeoff to mention: dropping is a choice. For this app fresh positions
  matter more than complete history.

### 3. "How does the anomaly detection work, and how do you know it works?"

- Rules: physical limits. Can the aircraft reach this point at 350 m/s? Does
  reported speed match distance over time? Is altitude plausible? Multiple IDs
  flying in perfect formation suggests spoofing; one ID in two places suggests
  a cloned transponder (tracked as competing position "branches").
  → `backend/skywatch/integrity/rules.py`
- ML: IsolationForest on per-step features (implied speed, acceleration, turn
  rate...) plus an out-of-range term, because IsolationForest saturates on extreme
  values. Threshold calibrated on separate data for a 0.1% false-alarm target.
  → `integrity/features.py`, `integrity/ml.py`
- Measurement: simulator → inject labelled faults → run detectors → match alerts
  to labels. Precision/recall, false alarms per 1k observations and per
  track-hour, detection latency. Separate seeds for train, calibration and test.
  → `integrity/faults.py`, `integrity/benchmark.py`, `docs/METRICS.md`
- Be upfront: rules got 100% on simulated data, but I debugged them against that
  simulator, so it's an upper bound. Real data would have coverage holes and
  legal-but-odd manoeuvres. Also, ML event-level precision (0.96) looked better
  than alarm-level (0.77) because one fault produces about 7 ML events, so I report
  both.

### 4. "How did you test code that depends on live feeds and time?"

- Every source can be replayed from a recorded fixture; CI never touches the network.
  Adapters are tested against fixtures, a mocked httpx transport (OpenSky) and local WebSocket/TCP servers (AIS, SBS).
  → `backend/tests/fixtures/`, `tests/test_ingest_*.py`
- Core logic is pure: no I/O, no `datetime.now()`. Time is passed in, so tests
  and replays are deterministic. → `pipeline.py`, `geofence.py`, `integrity/rules.py`
- Supervisor tests inject `sleep`, `rand` and `monotonic` so backoff is tested
  without waiting. → `tests/test_ingest_supervisor.py`
- The simulator is seeded per component, and a test checks the committed fixture
  is byte-identical to a fresh run. → `skywatch/sim.py`, `tests/test_sim.py`
- End-to-end: the Texas fixture replayed through parsers → pipeline → engines →
  real Postgres in CI. → `tests/test_e2e_replay.py`

### 5. "What was the hardest bug, or what would you do differently?"

Pick one from `docs/LESSONS.md`. Good ones:

- **The detector was right, the simulator was wrong.** Rules flagged landing
  aircraft going from 75 m/s to 0 in one step. That wasn't a false alarm: the
  simulator had no braking phase. Lesson: when a detector fires on clean
  data, check the data generator before loosening the rule.
- **Average vs. instantaneous speed.** After a 32 s gap, distance/time is an
  average speed, so a takeoff roll looked inconsistent. Using the mean
  everywhere then hid real faults on slow aircraft. The fix differed for ground
  and air, and I verified it on both the fault benchmark and messy replay.
- **psycopg `rowcount` returned -1** for multi-row upserts. Switched to `RETURNING`.

What I'd do differently / next: Alembic migrations from day one; warm
in-memory state from the `tracks` table on restart; PostGIS for geofences; run
the ML model live; and validate on real ADS-B from an RTL-SDR receiver (the SBS
adapter is already built for it).
