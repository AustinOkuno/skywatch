// Pure playback engine for the zero-backend demo: a timeline exported by
// `skywatch export-demo` (real backend output) + elapsed time -> the LiveMessages
// the WebSocket would have sent. No timers or I/O here, so it is unit tested.

import type {
  Alert,
  Geofence,
  LiveMessage,
  SourceHealth,
  Track,
} from "../api/types";

/** Times inside a timeline are seconds since `start`; null fields are omitted. */
export type CompactTrack = Omit<
  Track,
  "observed_at" | "stale" | "callsign" | "altitude_m" | "speed_mps" | "heading_deg"
> &
  Partial<Pick<Track, "callsign" | "altitude_m" | "speed_mps" | "heading_deg" | "stale">> & {
    observed_at: number;
  };
export type CompactAlert = Omit<Alert, "created_at" | "geofence_id" | "rule"> &
  Partial<Pick<Alert, "geofence_id" | "rule">> & { created_at: number };
export type CompactSource = Omit<
  SourceHealth,
  "last_message_at" | "last_error" | "reconnects"
> &
  Partial<Pick<SourceHealth, "last_error" | "reconnects">> & { last_message_at?: number };

export type CompactMessage =
  | { type: "track"; track: CompactTrack }
  | { type: "remove"; track_key: string }
  | { type: "alert"; alert: CompactAlert }
  | { type: "source"; source: CompactSource };

export interface DemoTimeline {
  version: number;
  /** ISO UTC start of the recording. */
  start: string;
  duration_s: number;
  meta: {
    recording?: string;
    note?: string;
    faults?: { note: string; labels: unknown[] };
    [key: string]: unknown;
  };
  geofences: Geofence[];
  /** `[seconds since start, message]`, sorted by time. */
  messages: [number, CompactMessage][];
}

export const SPEEDS = [1, 4, 16] as const;
export type Speed = (typeof SPEEDS)[number];

/** Pause between the end of the recording and the start of the next loop. */
export const LOOP_GAP_S = 3;
/** Alert ids are offset per loop so the UI (which merges by id) sees new alerts. */
export const ALERT_ID_STRIDE = 1_000_000;

export function isTimeline(data: unknown): data is DemoTimeline {
  if (!data || typeof data !== "object") return false;
  const d = data as Partial<DemoTimeline>;
  return (
    d.version === 1 &&
    typeof d.start === "string" &&
    typeof d.duration_s === "number" &&
    Array.isArray(d.geofences) &&
    Array.isArray(d.messages)
  );
}

// ---------------------------------------------------------------------------
// Clock: wall time <-> "virtual" playback seconds (unbounded across loops)
// ---------------------------------------------------------------------------

export interface PlaybackClock {
  /** Wall time (epoch ms) of the anchor. */
  wallMs: number;
  /** Virtual playback seconds at the anchor. */
  virtualS: number;
  speed: number;
}

export function startClock(wallMs: number, speed: number, virtualS = 0): PlaybackClock {
  return { wallMs, virtualS, speed };
}

export function virtualAt(clock: PlaybackClock, wallMs: number): number {
  return clock.virtualS + ((wallMs - clock.wallMs) / 1000) * clock.speed;
}

export function wallAt(clock: PlaybackClock, virtualS: number): number {
  return clock.wallMs + ((virtualS - clock.virtualS) * 1000) / clock.speed;
}

/** Re-anchor at `wallMs` so the speed change doesn't jump playback position. */
export function withSpeed(clock: PlaybackClock, wallMs: number, speed: number): PlaybackClock {
  return { wallMs, virtualS: virtualAt(clock, wallMs), speed };
}

export function loopPeriod(timeline: Pick<DemoTimeline, "duration_s">): number {
  return timeline.duration_s + LOOP_GAP_S;
}

/** Which loop and position (seconds into the recording) a virtual time falls on. */
export function position(
  timeline: Pick<DemoTimeline, "duration_s">,
  virtualS: number,
): { loop: number; offsetS: number } {
  const period = loopPeriod(timeline);
  const v = Math.max(0, virtualS);
  const loop = Math.floor(v / period);
  return { loop, offsetS: Math.min(v - loop * period, timeline.duration_s) };
}

// ---------------------------------------------------------------------------
// Cursor: walk the timeline, expanding compact messages into LiveMessages
// ---------------------------------------------------------------------------

export interface Cursor {
  loop: number;
  /** Index of the next message to emit in `timeline.messages`. */
  index: number;
  /** Track keys alive in the current loop (removed when a loop restarts). */
  live: ReadonlySet<string>;
}

export const initialCursor: Cursor = { loop: 0, index: 0, live: new Set() };

/** Maps virtual seconds to the ISO timestamp shown in the UI. */
export type TimeMapper = (virtualS: number) => string;

export function expand(
  msg: CompactMessage,
  loop: number,
  period: number,
  toIso: TimeMapper,
): LiveMessage {
  const at = (rel: number) => toIso(loop * period + rel);
  switch (msg.type) {
    case "track": {
      const t = msg.track;
      return {
        type: "track",
        track: {
          ...t,
          callsign: t.callsign ?? null,
          altitude_m: t.altitude_m ?? null,
          speed_mps: t.speed_mps ?? null,
          heading_deg: t.heading_deg ?? null,
          stale: t.stale ?? false,
          observed_at: at(t.observed_at),
        },
      };
    }
    case "alert": {
      const a = msg.alert;
      return {
        type: "alert",
        alert: {
          ...a,
          id: a.id + loop * ALERT_ID_STRIDE,
          geofence_id: a.geofence_id ?? null,
          rule: a.rule ?? null,
          created_at: at(a.created_at),
        },
      };
    }
    case "source": {
      const s = msg.source;
      return {
        type: "source",
        source: {
          ...s,
          reconnects: s.reconnects ?? 0,
          last_error: s.last_error ?? null,
          last_message_at: s.last_message_at === undefined ? null : at(s.last_message_at),
        },
      };
    }
    case "remove":
      return { type: "remove", track_key: msg.track_key };
  }
}

/**
 * Advance `cursor` to virtual time `toS` (monotonic; may cross loop
 * boundaries). Returns the messages to deliver, in order. At each loop restart
 * every live track is removed first so the next loop starts from an empty map.
 */
export function advance(
  timeline: DemoTimeline,
  cursor: Cursor,
  toS: number,
  toIso: TimeMapper,
): { cursor: Cursor; messages: LiveMessage[] } {
  const period = loopPeriod(timeline);
  const target = position(timeline, toS);
  const msgs = timeline.messages;
  const out: LiveMessage[] = [];
  let { loop, index } = cursor;
  const live = new Set(cursor.live);

  const emitUntil = (offsetS: number) => {
    while (index < msgs.length && msgs[index]![0] <= offsetS) {
      const m = msgs[index]![1];
      out.push(expand(m, loop, period, toIso));
      if (m.type === "track") live.add(m.track.track_key);
      else if (m.type === "remove") live.delete(m.track_key);
      index += 1;
    }
  };

  if (target.loop < loop) return { cursor, messages: [] }; // time never runs backwards
  if (loop < target.loop) {
    // Finish the current loop, unless we are more than a loop behind (e.g. a
    // background tab): then skip straight to the target loop.
    if (target.loop - loop === 1) emitUntil(Infinity);
    for (const key of live) out.push({ type: "remove", track_key: key });
    live.clear();
    loop = target.loop;
    index = 0;
  }
  emitUntil(target.offsetS);
  return { cursor: { loop, index, live }, messages: out };
}
