// Dev-only in-browser stand-in for the backend (enabled with VITE_MOCK=1).
// Simulates a handful of moving aircraft and vessels, geofence enter/exit
// alerts, integrity alerts, and sources that drop and reconnect, so the UI can
// be demoed without the FastAPI server. Only reachable via a dynamic import
// guarded by `import.meta.env.DEV`, so it never ships in production builds.

import type { ApiClient } from "../api/client";
import { ApiError } from "../api/client";
import type { Backend } from "../api/backend";
import type { LiveHandlers } from "../api/live";
import type {
  Alert,
  AlertSeverity,
  Geofence,
  HistoryPoint,
  LiveMessage,
  SourceHealth,
  Track,
  TrackKind,
} from "../api/types";
import { pointInPolygon } from "../lib/geo";
import { HealthRecorder } from "../lib/health";

const TICK_MS = 1000;
const HISTORY_STEP_S = 10;
const HISTORY_POINTS = 180; // 30 minutes at 10 s
const M_PER_DEG = 111_320;
const FT_TO_M = 0.3048;
const KT_TO_MPS = 1852 / 3600;

interface SimTrack {
  kind: TrackKind;
  id: string;
  callsign: string;
  source: string;
  lat: number;
  lon: number;
  alt: number | null;
  speed: number; // m/s
  heading: number;
  turn: number; // deg/s
  /** Report every N ticks (OpenSky polls; SBS/AIS are streaming). */
  every: number;
  observedAt: number;
  history: HistoryPoint[];
  inside: Set<number>;
}

const AIRCRAFT: [string, string, string, number, number, number, number, number][] = [
  // id, callsign, source, lat, lon, alt_ft, speed_kt, heading (converted to SI below)
  ["a8c2f1", "AAL1423", "opensky", 32.6, -97.6, 35_000, 460, 135],
  ["a1b2c3", "SWA1234", "opensky", 29.9, -98.2, 25_000, 410, 40],
  ["ab9e07", "UAL588", "sbs-local", 30.2, -95.9, 15_000, 330, 290],
  ["a4f3d2", "N512TX", "sbs-local", 29.6, -95.2, 4_000, 120, 210],
  ["ae01c5", "RCH871", "opensky", 31.3, -100.4, 29_000, 440, 95],
  ["a7d6b8", "FDX902", "opensky", 33.4, -101.6, 38_000, 470, 110],
  ["ae4f11", "TOPCAT21", "sbs-local", 29.35, -98.6, 10_000, 290, 0],
  ["a3e4b0", "ENY3310", "opensky", 31.9, -106.1, 21_000, 370, 70],
  ["a90b77", "SKW4471", "opensky", 27.6, -97.9, 17_000, 350, 330],
];

const VESSELS: [string, string, number, number, number, number][] = [
  // mmsi, name, lat, lon, speed_mps, heading
  ["367000001", "MV GULF TRADER", 27.72, -96.85, 6.5, 290],
  ["367000002", "EAGLE HOUSTON", 29.05, -94.45, 7.2, 320],
  ["538001234", "NORDIC SPIRIT", 28.55, -95.4, 5.8, 60],
  ["367000004", "CAPT. JIM", 27.4, -97.05, 4.1, 10],
  ["636019876", "MAERSK KENSINGTON", 28.2, -94.2, 8.4, 250],
];

const INITIAL_GEOFENCES: Geofence[] = [
  {
    id: 1,
    name: "Port of Corpus Christi",
    kinds: ["vessel"],
    enabled: true,
    polygon: [
      [-97.25, 27.62],
      [-96.92, 27.62],
      [-96.92, 27.9],
      [-97.25, 27.9],
    ],
  },
  {
    id: 2,
    name: "Houston Ship Channel Entry",
    kinds: ["vessel"],
    enabled: true,
    polygon: [
      [-94.85, 29.08],
      [-94.5, 29.08],
      [-94.5, 29.38],
      [-94.85, 29.38],
    ],
  },
  {
    id: 3,
    name: "JBSA Restricted Area",
    kinds: ["aircraft"],
    enabled: true,
    polygon: [
      [-98.8, 29.25],
      [-98.35, 29.25],
      [-98.25, 29.55],
      [-98.7, 29.7],
    ],
  },
];

/** Rough Texas Gulf coastline: water is south-east of this line. */
function inWater(lat: number, lon: number): boolean {
  const coastLat = 27.8 + ((lon + 97.05) * 1.5) / 2.35;
  return lat < coastLat - 0.05 && lon > -97.3 && lat > 26.0;
}

function inTexasBox(lat: number, lon: number): boolean {
  return lat > 25.8 && lat < 36.6 && lon > -106.8 && lon < -93.4;
}

/** Deterministic pseudo-random in [0, 1) for synthetic health numbers. */
function noise(n: number, k: number): number {
  const x = Math.sin(n * 12.9898 + k * 78.233) * 43758.5453;
  return x - Math.floor(x);
}

/** Scripted source availability for tick `n` (matches `updateSources`). */
function upAt(name: string, n: number): boolean {
  const mod = (a: number, b: number) => ((a % b) + b) % b;
  if (name === "aisstream") return mod(n, 60) < 50;
  if (name === "sbs-local") return mod(n, 90) < 30;
  return name === "opensky";
}

/**
 * One simulated second of backend health numbers: raw message counts (an
 * OpenSky poll every 5 s carries ~250 states; SBS and AIS stream), pipeline
 * outcomes, ingest-to-broadcast lag (higher p99 on OpenSky polls), WebSocket
 * clients and DB writer queue depth.
 */
function recordHealthSecond(h: HealthRecorder, n: number, at: number, up: (name: string) => boolean) {
  const poll = up("opensky") && n % 5 === 0;
  const sbs = up("sbs-local") ? Math.round(32 + noise(n, 1) * 14) : 0;
  const ais = up("aisstream") ? Math.round(7 + noise(n, 2) * 8) : 0;
  if (poll) h.message("opensky", 1, at);
  h.message("sbs-local", sbs, at);
  h.message("aisstream", ais, at);
  const states = poll ? 230 + Math.round(noise(n, 3) * 40) : 0;
  const obs = states + sbs + ais;
  const dup = Math.round(sbs * 0.28 + states * 0.04);
  const fresh = n % 7 === 0 ? 1 + Math.round(noise(n, 4) * 2) : 0;
  h.outcome("duplicate", dup, at);
  h.outcome("new", fresh, at);
  if (n % 11 === 0) h.outcome("late", 1 + Math.round(noise(n, 5) * 3), at);
  if (n % 97 === 0) h.outcome("rejected", 1, at);
  h.outcome("updated", Math.max(0, obs - dup - fresh), at);
  for (let i = 0; i < 6; i++) h.lag(0.25 + noise(n, 10 + i) * 0.5, at);
  if (poll) for (let i = 0; i < 3; i++) h.lag(4 + noise(n, 20 + i) * 9, at);
  const ws = n % 600 < 420 ? 2 : 3;
  const queue = Math.round(noise(n, 6) * 25) + (poll ? 60 + Math.round(noise(n, 7) * 80) : 0);
  h.gauges(ws, queue, at);
}

const iso = (ms: number) => new Date(ms).toISOString();
const delay = <T>(value: T, ms = 120) =>
  new Promise<T>((resolve) => setTimeout(() => resolve(value), ms));

class Simulation {
  tracks: SimTrack[] = [];
  geofences: Geofence[] = structuredClone(INITIAL_GEOFENCES);
  alerts: Alert[] = [];
  sources: Map<string, SourceHealth>;
  private nextAlertId = 1;
  private nextGeofenceId = 100;
  private tickCount = 0;
  private listeners = new Set<(m: LiveMessage) => void>();
  readonly health: HealthRecorder;
  private timer: ReturnType<typeof setInterval> | undefined;

  constructor(private readonly now: () => number = Date.now) {
    const t = this.now();
    this.health = new HealthRecorder(this.now, 10, 600, t - (3 * 3600 + 12 * 60) * 1000);
    // Back-fill ten minutes of history so the health view is not empty at start.
    for (let n = -600; n < 0; n++) {
      recordHealthSecond(this.health, n, t + n * TICK_MS, (name) => upAt(name, n));
    }
    this.health.status("opensky", "connected", t - (2 * 3600 + 47 * 60) * 1000);
    this.health.status("aisstream", "connected", t);
    this.health.status("sbs-local", "connected", t);
    this.sources = new Map(
      (
        [
          ["opensky", "connected", 2, null],
          ["sbs-local", "connected", 0, null],
          ["aisstream", "connected", 1, null],
          ["adsb-exchange", "disabled", 0, "no API key configured"],
        ] as const
      ).map(([name, status, reconnects, err]) => [
        name,
        {
          name,
          status,
          last_message_at: status === "disabled" ? null : iso(t),
          messages_total: status === "disabled" ? 0 : 4000 + reconnects * 900,
          reconnects,
          last_error: err,
        },
      ]),
    );
    for (const [id, callsign, source, lat, lon, altFt, speedKt, heading] of AIRCRAFT) {
      const alt = altFt * FT_TO_M;
      const speed = speedKt * KT_TO_MPS;
      this.tracks.push(this.makeTrack("aircraft", id, callsign, source, lat, lon, alt, speed, heading));
    }
    for (const [mmsi, name, lat, lon, speed, heading] of VESSELS) {
      this.tracks.push(this.makeTrack("vessel", mmsi, name, "aisstream", lat, lon, null, speed, heading));
    }
    this.seedAlerts(t);
  }

  private makeTrack(
    kind: TrackKind,
    id: string,
    callsign: string,
    source: string,
    lat: number,
    lon: number,
    alt: number | null,
    speed: number,
    heading: number,
  ): SimTrack {
    const track: SimTrack = {
      kind,
      id,
      callsign,
      source,
      lat,
      lon,
      alt,
      speed,
      heading,
      turn: 0,
      every: source === "opensky" ? 5 : kind === "vessel" ? 3 : 1,
      observedAt: this.now(),
      history: [],
      inside: new Set(),
    };
    // Back-fill 30 minutes of history by flying the track backwards, then
    // reversing so the history ends at the starting position.
    const back = { ...track, heading: (heading + 180) % 360 };
    const pts: HistoryPoint[] = [];
    for (let i = 0; i < HISTORY_POINTS; i++) {
      back.heading = (back.heading + Math.sin(i / 15) * 1.2 + 360) % 360;
      this.advance(back, HISTORY_STEP_S);
      pts.push({
        lat: back.lat,
        lon: back.lon,
        altitude_m: alt,
        speed_mps: speed,
        heading_deg: (back.heading + 180) % 360,
        observed_at: iso(this.now() - (i + 1) * HISTORY_STEP_S * 1000),
      });
    }
    track.history = pts.reverse();
    for (const g of this.geofences) {
      if (pointInPolygon(lon, lat, g.polygon)) track.inside.add(g.id);
    }
    return track;
  }

  private advance(t: Pick<SimTrack, "lat" | "lon" | "heading" | "speed" | "kind">, dtS: number) {
    const rad = (t.heading * Math.PI) / 180;
    const dist = t.speed * dtS;
    const nextLat = t.lat + (dist * Math.cos(rad)) / M_PER_DEG;
    const nextLon = t.lon + (dist * Math.sin(rad)) / (M_PER_DEG * Math.cos((t.lat * Math.PI) / 180));
    const ok = t.kind === "vessel" ? inWater(nextLat, nextLon) : inTexasBox(nextLat, nextLon);
    if (!ok) {
      t.heading = (t.heading + 150 + Math.random() * 60) % 360;
      return;
    }
    t.lat = nextLat;
    t.lon = nextLon;
  }

  private seedAlerts(t: number) {
    const seed: [number, AlertSeverity, Alert["type"], string, string | null, string][] = [
      [540, "info", "geofence_enter", "vessel:367000001", null, "MV GULF TRADER entered Port of Corpus Christi"],
      [410, "warning", "integrity", "aircraft:ae4f11", "speed_implausible", "TOPCAT21 reported 0 kt while airborne at 10,000 ft"],
      [260, "info", "geofence_exit", "vessel:367000002", null, "EAGLE HOUSTON exited Houston Ship Channel Entry"],
      [95, "critical", "integrity", "aircraft:a4f3d2", "position_jump", "N512TX position jumped 38 km in 4 s"],
    ];
    for (const [ago, severity, type, key, rule, message] of seed) {
      const track = this.tracks.find((tr) => `${tr.kind}:${tr.id}` === key);
      this.alerts.unshift({
        id: this.nextAlertId++,
        type,
        severity,
        track_key: key,
        geofence_id: type === "integrity" ? null : 1,
        rule,
        message,
        lat: track?.lat ?? 29.5,
        lon: track?.lon ?? -97,
        created_at: iso(t - ago * 1000),
      });
    }
  }

  toTrack(t: SimTrack): Track {
    return {
      track_key: `${t.kind}:${t.id}`,
      kind: t.kind,
      entity_id: t.id,
      callsign: t.callsign,
      source: t.source,
      lat: t.lat,
      lon: t.lon,
      altitude_m: t.alt,
      speed_mps: t.speed,
      heading_deg: t.heading,
      observed_at: iso(t.observedAt),
      stale: false,
    };
  }

  addGeofence(body: Omit<Geofence, "id">): Geofence {
    const created: Geofence = { ...structuredClone(body), id: this.nextGeofenceId++ };
    this.geofences.push(created);
    return created;
  }

  subscribe(listener: (m: LiveMessage) => void): () => void {
    this.listeners.add(listener);
    listener({ type: "snapshot", tracks: this.tracks.map((t) => this.toTrack(t)) });
    this.timer ??= setInterval(() => this.tick(), TICK_MS);
    return () => {
      this.listeners.delete(listener);
      if (this.listeners.size === 0) {
        clearInterval(this.timer);
        this.timer = undefined;
      }
    };
  }

  private emit(message: LiveMessage) {
    for (const l of this.listeners) l(message);
  }

  private addAlert(alert: Omit<Alert, "id" | "created_at">) {
    const full: Alert = { ...alert, id: this.nextAlertId++, created_at: iso(this.now()) };
    this.alerts.unshift(full);
    this.alerts.length = Math.min(this.alerts.length, 200);
    this.emit({ type: "alert", alert: full });
  }

  private tick() {
    this.tickCount += 1;
    const n = this.tickCount;
    const nowMs = this.now();
    this.updateSources(n);
    recordHealthSecond(this.health, n, nowMs, (name) => this.sources.get(name)?.status === "connected");

    for (const t of this.tracks) {
      if (n % 20 === 0) t.turn = (Math.random() - 0.5) * (t.kind === "aircraft" ? 1.5 : 0.6);
      t.heading = (t.heading + t.turn + 360) % 360;
      this.advance(t, TICK_MS / 1000);
      const src = this.sources.get(t.source);
      if (src?.status !== "connected" || n % t.every !== 0) continue;

      t.observedAt = nowMs;
      const last = t.history.at(-1);
      if (!last || nowMs - Date.parse(last.observed_at) >= HISTORY_STEP_S * 1000) {
        t.history.push({
          lat: t.lat,
          lon: t.lon,
          altitude_m: t.alt,
          speed_mps: t.speed,
          heading_deg: t.heading,
          observed_at: iso(nowMs),
        });
        if (t.history.length > HISTORY_POINTS) t.history.shift();
      }
      src.messages_total += 1;
      src.last_message_at = iso(nowMs);
      this.emit({ type: "track", track: this.toTrack(t) });
      this.checkGeofences(t);
    }

    // Occasional integrity alert so the feed keeps moving.
    if (n % 23 === 0) {
      const aircraft = this.tracks.filter((t) => t.kind === "aircraft");
      const t = aircraft[n % aircraft.length]!;
      const critical = n % 3 === 0;
      this.addAlert({
        type: "integrity",
        severity: critical ? "critical" : "warning",
        track_key: `${t.kind}:${t.id}`,
        geofence_id: null,
        rule: critical ? "position_jump" : "altitude_rate",
        message: critical
          ? `${t.callsign} position jumped ${(12 + (n % 30)).toFixed(0)} km between reports`
          : `${t.callsign} climb rate ${(90 + (n % 40)).toFixed(0)} m/s exceeds envelope`,
        lat: t.lat,
        lon: t.lon,
      });
    }
  }

  private checkGeofences(t: SimTrack) {
    for (const g of this.geofences) {
      if (!g.enabled || !g.kinds.includes(t.kind)) continue;
      const nowInside = pointInPolygon(t.lon, t.lat, g.polygon);
      const wasInside = t.inside.has(g.id);
      if (nowInside === wasInside) continue;
      if (nowInside) t.inside.add(g.id);
      else t.inside.delete(g.id);
      this.addAlert({
        type: nowInside ? "geofence_enter" : "geofence_exit",
        severity: "info",
        track_key: `${t.kind}:${t.id}`,
        geofence_id: g.id,
        rule: null,
        message: `${t.callsign} ${nowInside ? "entered" : "exited"} ${g.name}`,
        lat: t.lat,
        lon: t.lon,
      });
    }
  }

  /** Scripted outages: aisstream drops every 60 s; sbs-local goes down for 40 s of every 90 s. */
  private updateSources(n: number) {
    const set = (name: string, status: SourceHealth["status"], error: string | null) => {
      const s = this.sources.get(name);
      if (!s || s.status === status) return;
      if (s.status !== "connected" && status === "connected") s.reconnects += 1;
      s.status = status;
      s.last_error = error;
      this.health.status(name, status);
      this.emit({ type: "source", source: { ...s } });
    };
    const ais = n % 60;
    if (ais === 50) set("aisstream", "reconnecting", "websocket closed: 1006 abnormal closure");
    if (ais === 0) set("aisstream", "connected", null);
    const sbs = n % 90;
    if (sbs === 30) set("sbs-local", "reconnecting", "connection reset by peer");
    if (sbs === 40) set("sbs-local", "down", "connect ECONNREFUSED 192.168.1.20:30003");
    if (sbs === 0) set("sbs-local", "connected", null);
    // Periodic counter refresh for the health panel.
    if (n % 2 === 0) {
      for (const s of this.sources.values()) {
        if (s.status === "connected") this.emit({ type: "source", source: { ...s } });
      }
    }
  }
}

export function createMockBackend(): Backend {
  const sim = new Simulation();

  const api: ApiClient = {
    getTracks: (kind) =>
      delay(sim.tracks.filter((t) => !kind || t.kind === kind).map((t) => sim.toTrack(t))),
    getTrackHistory: (key) => {
      const t = sim.tracks.find((tr) => `${tr.kind}:${tr.id}` === key);
      if (!t) return Promise.reject(new ApiError(404, "Not Found", { detail: "unknown track" }, key));
      return delay([...t.history]);
    },
    getGeofences: () => delay(structuredClone(sim.geofences)),
    createGeofence: (body) => delay(sim.addGeofence(body)),
    deleteGeofence: (id) => {
      sim.geofences = sim.geofences.filter((g) => g.id !== id);
      return delay(undefined);
    },
    getAlerts: (limit = 100) => delay(sim.alerts.slice(0, limit)),
    getSources: () => delay([...sim.sources.values()].map((s) => ({ ...s }))),
    getHealthSummary: () => delay(sim.health.summary([...sim.sources.values()])),
  };

  const live = (handlers: LiveHandlers) => {
    handlers.onStatus({ status: "connecting", attempt: 0, retryAt: null });
    let unsubscribe: (() => void) | undefined;
    const connectTimer = setTimeout(() => {
      handlers.onStatus({ status: "open", attempt: 0, retryAt: null });
      unsubscribe = sim.subscribe(handlers.onMessage);
    }, 300);
    return () => {
      clearTimeout(connectTimer);
      unsubscribe?.();
    };
  };

  return { api, live, label: "MOCK DATA", feedLabel: "Mock" };
}
