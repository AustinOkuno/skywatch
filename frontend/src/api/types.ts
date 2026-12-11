// Types mirroring docs/API.md (the backend contract). All timestamps are
// ISO-8601 UTC strings; units are metres, metres/second and degrees.
// Optional measurements are nullable because the backend's Observation model
// allows them to be missing (e.g. vessels have no altitude).

export type TrackKind = "aircraft" | "vessel";

export interface Track {
  /** `${kind}:${entity_id}`, e.g. "aircraft:a1b2c3". */
  track_key: string;
  kind: TrackKind;
  entity_id: string;
  callsign: string | null;
  source: string;
  lat: number;
  lon: number;
  altitude_m: number | null;
  speed_mps: number | null;
  heading_deg: number | null;
  observed_at: string;
  stale: boolean;
}

export interface HistoryPoint {
  lat: number;
  lon: number;
  altitude_m: number | null;
  speed_mps: number | null;
  heading_deg: number | null;
  observed_at: string;
}

/** GeoJSON order: [lon, lat]. */
export type LonLat = [number, number];

export interface Geofence {
  id: number;
  name: string;
  kinds: TrackKind[];
  enabled: boolean;
  polygon: LonLat[];
}

export type NewGeofence = Omit<Geofence, "id">;

export type AlertType = "geofence_enter" | "geofence_exit" | "integrity";
export type AlertSeverity = "info" | "warning" | "critical";

export interface Alert {
  id: number;
  type: AlertType;
  severity: AlertSeverity;
  track_key: string;
  geofence_id: number | null;
  /** Detector name for `integrity` alerts, e.g. "position_jump". */
  rule: string | null;
  message: string;
  lat: number;
  lon: number;
  created_at: string;
}

export type SourceStatus = "connected" | "reconnecting" | "down" | "disabled";

export interface SourceHealth {
  name: string;
  status: SourceStatus;
  last_message_at: string | null;
  messages_total: number;
  reconnects: number;
  last_error: string | null;
}

/** Messages pushed by the server on `/ws/live`. */
export type LiveMessage =
  | { type: "snapshot"; tracks: Track[] }
  | { type: "track"; track: Track }
  | { type: "remove"; track_key: string }
  | { type: "alert"; alert: Alert }
  | { type: "source"; source: SourceHealth };

/** Pipeline decisions counted in each health bucket. */
export type PipelineOutcome = "new" | "updated" | "late" | "duplicate" | "rejected";

/** One time bucket of `GET /api/health/summary` (counts are within the bucket). */
export interface HealthBucket {
  start: string;
  /** Seconds covered (bucket_s, or less for the current partial bucket). */
  seconds: number;
  messages: Record<string, number>;
  messages_per_s: Record<string, number>;
  outcomes: Record<PipelineOutcome, number>;
  lag_p50_ms: number | null;
  lag_p99_ms: number | null;
  lag_samples: number;
  ws_clients: number | null;
  writer_queue_depth: number | null;
}

export interface HealthSource extends SourceHealth {
  parse_errors?: number;
  status_since: string | null;
  uptime_s: number | null;
}

export interface HealthCheck {
  ok: boolean;
  [detail: string]: unknown;
}

export interface HealthSummary {
  now: string;
  started_at: string;
  uptime_s: number;
  bucket_s: number;
  window_s: number;
  /** Oldest first; the last one is the current, partial bucket. */
  buckets: HealthBucket[];
  sources: HealthSource[];
  ready: boolean;
  checks: Record<string, HealthCheck>;
}
