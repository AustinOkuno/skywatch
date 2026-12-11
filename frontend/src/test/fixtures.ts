import type { Alert, HealthBucket, HealthSummary, SourceHealth, Track } from "../api/types";

export function makeTrack(overrides: Partial<Track> = {}): Track {
  return {
    track_key: "aircraft:a1b2c3",
    kind: "aircraft",
    entity_id: "a1b2c3",
    callsign: "SWA1234",
    source: "opensky",
    lat: 29.53,
    lon: -98.47,
    altitude_m: 3048.0,
    speed_mps: 128.6,
    heading_deg: 271.0,
    observed_at: "2026-12-01T12:00:00Z",
    stale: false,
    ...overrides,
  };
}

export function makeAlert(overrides: Partial<Alert> = {}): Alert {
  return {
    id: 7,
    type: "geofence_enter",
    severity: "info",
    track_key: "vessel:367000001",
    geofence_id: 1,
    rule: null,
    message: "MV EXAMPLE entered Port of Corpus Christi",
    lat: 27.82,
    lon: -97.35,
    created_at: "2026-12-01T12:00:05Z",
    ...overrides,
  };
}

export function makeSource(overrides: Partial<SourceHealth> = {}): SourceHealth {
  return {
    name: "opensky",
    status: "connected",
    last_message_at: "2026-12-01T12:00:00Z",
    messages_total: 1520,
    reconnects: 2,
    last_error: null,
    ...overrides,
  };
}

export const NOW = Date.parse("2026-12-01T12:00:10Z");

export function makeHealthBucket(overrides: Partial<HealthBucket> = {}): HealthBucket {
  return {
    start: "2026-12-01T12:00:00Z",
    seconds: 10,
    messages: { opensky: 2, aisstream: 40 },
    messages_per_s: { opensky: 0.2, aisstream: 4 },
    outcomes: { new: 1, updated: 300, late: 2, duplicate: 20, rejected: 0 },
    lag_p50_ms: 0.4,
    lag_p99_ms: 6.5,
    lag_samples: 301,
    ws_clients: 2,
    writer_queue_depth: 17,
    ...overrides,
  };
}

/** Three buckets ending at NOW, one source connected, one disabled. */
export function makeHealthSummary(overrides: Partial<HealthSummary> = {}): HealthSummary {
  return {
    now: "2026-12-01T12:00:10Z",
    started_at: "2026-12-01T11:00:00Z",
    uptime_s: 3610,
    bucket_s: 10,
    window_s: 600,
    buckets: [
      makeHealthBucket({ start: "2026-12-01T11:59:40Z" }),
      makeHealthBucket({ start: "2026-12-01T11:59:50Z", ws_clients: null, writer_queue_depth: null, lag_p50_ms: null, lag_p99_ms: null, lag_samples: 0 }),
      makeHealthBucket({ start: "2026-12-01T12:00:00Z", seconds: 5 }),
    ],
    sources: [
      { ...makeSource(), parse_errors: 3, status_since: "2026-12-01T11:30:00Z", uptime_s: 1810 },
      {
        ...makeSource({ name: "aisstream", status: "disabled", last_message_at: null, messages_total: 0, reconnects: 0, last_error: "AISSTREAM_API_KEY is not set" }),
        status_since: null,
        uptime_s: null,
      },
    ],
    ready: true,
    checks: {
      database: { ok: true },
      writer: { ok: true, running: true, stalled_s: 0, queue_depth: 17 },
      sources: { ok: true, enabled: ["opensky"], not_down: ["opensky"] },
    },
    ...overrides,
  };
}
