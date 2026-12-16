// Zero-backend demo (enabled with VITE_DEMO=1, `npm run build:demo`): plays a
// timeline recorded from the real backend (`skywatch export-demo`) in the
// browser and answers the REST API from the replayed state. Only reachable via
// a dynamic import guarded by the env flag, so it is not in normal builds.

import { ApiError, type ApiClient } from "../api/client";
import type { Backend } from "../api/backend";
import { initialLiveState, liveReducer, type LiveHandlers, type LiveState } from "../api/live";
import type { Geofence, HistoryPoint, LiveMessage } from "../api/types";
import { HealthRecorder } from "../lib/health";
import {
  advance,
  initialCursor,
  isTimeline,
  position,
  startClock,
  wallAt,
  withSpeed,
  type Cursor,
  type DemoTimeline,
  type PlaybackClock,
  type Speed,
} from "./playback";

const TICK_MS = 250;
const MAX_HISTORY = 2000;

export interface DemoStatus {
  speed: Speed;
  loop: number;
  /** Seconds into the recording. */
  offsetS: number;
  durationS: number;
  /** ISO start of the recording (UTC). */
  start: string;
}

export interface DemoPlayer {
  status(): DemoStatus;
  setSpeed(speed: Speed): void;
  subscribe(fn: () => void): () => void;
  timeline: DemoTimeline;
}

/** Replays a timeline against a wall clock; state answers the REST calls. */
export class DemoSession implements DemoPlayer {
  state: LiveState = initialLiveState;
  history = new Map<string, HistoryPoint[]>();
  geofences: Geofence[];
  /** Health history built from the replayed messages (no lag or DB numbers). */
  readonly health: HealthRecorder;
  private seen = new Set<string>();
  private clock: PlaybackClock;
  private cursor: Cursor = initialCursor;
  private listeners = new Set<(m: LiveMessage) => void>();
  private statusListeners = new Set<() => void>();
  private timer: ReturnType<typeof setInterval> | undefined;
  private nextGeofenceId: number;

  constructor(
    readonly timeline: DemoTimeline,
    speed: Speed = 4,
    private readonly now: () => number = Date.now,
  ) {
    this.clock = startClock(now(), speed);
    this.health = new HealthRecorder(now);
    this.geofences = structuredClone(timeline.geofences);
    this.nextGeofenceId = Math.max(0, ...this.geofences.map((g) => g.id)) + 1;
  }

  start() {
    this.tick();
    this.timer ??= setInterval(() => this.tick(), TICK_MS);
  }

  stop() {
    clearInterval(this.timer);
    this.timer = undefined;
  }

  /** Deliver everything due up to the current wall time. */
  tick() {
    const wall = this.now();
    const clock = this.clock;
    const toIso = (v: number) => new Date(wallAt(clock, v)).toISOString();
    const prevLoop = this.cursor.loop;
    const { cursor, messages } = advance(this.timeline, this.cursor, this.virtualNow(wall), toIso);
    this.cursor = cursor;
    if (cursor.loop !== prevLoop) this.history.clear();
    for (const m of messages) this.apply(m);
    this.health.gauges(this.listeners.size, null, wall);
    for (const fn of this.statusListeners) fn();
  }

  private virtualNow(wall: number) {
    return this.clock.virtualS + ((wall - this.clock.wallMs) / 1000) * this.clock.speed;
  }

  private apply(m: LiveMessage) {
    this.state = liveReducer(this.state, m);
    if (m.type === "source") this.health.status(m.source.name, m.source.status);
    if (m.type === "track") {
      const t = m.track;
      this.health.message(t.source);
      this.health.outcome(this.seen.has(t.track_key) ? "updated" : "new");
      this.seen.add(t.track_key);
      const pts = this.history.get(t.track_key) ?? [];
      pts.push({
        lat: t.lat,
        lon: t.lon,
        altitude_m: t.altitude_m,
        speed_mps: t.speed_mps,
        heading_deg: t.heading_deg,
        observed_at: t.observed_at,
      });
      if (pts.length > MAX_HISTORY) pts.shift();
      this.history.set(t.track_key, pts);
    } else if (m.type === "remove") {
      this.history.delete(m.track_key);
      this.seen.delete(m.track_key);
    }
    for (const fn of this.listeners) fn(m);
  }

  subscribeLive(fn: (m: LiveMessage) => void): () => void {
    this.listeners.add(fn);
    fn({ type: "snapshot", tracks: Object.values(this.state.tracks) });
    return () => this.listeners.delete(fn);
  }

  subscribe(fn: () => void): () => void {
    this.statusListeners.add(fn);
    return () => this.statusListeners.delete(fn);
  }

  status(): DemoStatus {
    const { loop, offsetS } = position(this.timeline, this.virtualNow(this.now()));
    return {
      speed: this.clock.speed as Speed,
      loop,
      offsetS,
      durationS: this.timeline.duration_s,
      start: this.timeline.start,
    };
  }

  setSpeed(speed: Speed) {
    this.clock = withSpeed(this.clock, this.now(), speed);
    for (const fn of this.statusListeners) fn();
  }

  addGeofence(body: Omit<Geofence, "id">): Geofence {
    const g = { ...structuredClone(body), id: this.nextGeofenceId++ };
    this.geofences.push(g);
    return g;
  }
}

export function demoApi(session: DemoSession): ApiClient {
  const ok = <T>(value: T) => Promise.resolve(structuredClone(value));
  return {
    getTracks: (kind) =>
      ok(Object.values(session.state.tracks).filter((t) => !kind || t.kind === kind)),
    getTrackHistory: (key) => {
      const pts = session.history.get(key);
      if (!pts) return Promise.reject(new ApiError(404, "Not Found", { detail: "unknown track" }, key));
      return ok(pts);
    },
    getGeofences: () => ok(session.geofences),
    createGeofence: (body) => ok(session.addGeofence(body)),
    deleteGeofence: (id) => {
      session.geofences = session.geofences.filter((g) => g.id !== id);
      return Promise.resolve();
    },
    getAlerts: (limit = 100) => ok(session.state.alerts.slice(0, limit)),
    getSources: () => ok(Object.values(session.state.sources)),
    getHealthSummary: () =>
      ok(session.health.summary(Object.values(session.state.sources), { backendChecks: false })),
  };
}

export function demoTransport(session: DemoSession) {
  return (handlers: LiveHandlers) => {
    handlers.onStatus({ status: "open", attempt: 0, retryAt: null });
    return session.subscribeLive(handlers.onMessage);
  };
}

function speedFromUrl(): Speed | undefined {
  const raw = new URLSearchParams(window.location.search).get("speed");
  return raw === "1" || raw === "4" || raw === "16" ? (Number(raw) as Speed) : undefined;
}

export async function createDemoBackend(): Promise<Backend> {
  const url = `${import.meta.env.BASE_URL}demo/demo.json`;
  const res = await fetch(url);
  if (!res.ok) throw new Error(`could not load ${url}: ${res.status}`);
  const data: unknown = await res.json();
  if (!isTimeline(data)) throw new Error(`${url} is not a SkyWatch demo timeline`);

  const session = new DemoSession(data, speedFromUrl() ?? 4);
  session.start();
  const { mountDemoControls } = await import("./DemoControls");
  mountDemoControls(session);
  return { api: demoApi(session), live: demoTransport(session), feedLabel: "Replay" };
}
