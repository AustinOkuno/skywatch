import type { Alert, SourceHealth, Track } from "../api/types";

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
