import { describe, expect, it } from "vitest";
import { initialLiveState, liveReducer } from "../api/live";
import {
  ALERT_ID_STRIDE,
  LOOP_GAP_S,
  advance,
  initialCursor,
  isTimeline,
  position,
  startClock,
  virtualAt,
  wallAt,
  withSpeed,
  type DemoTimeline,
} from "./playback";
import { DemoSession, demoApi } from "./demoBackend";

const timeline: DemoTimeline = {
  version: 1,
  start: "2026-12-01T12:00:00Z",
  duration_s: 10,
  meta: {},
  geofences: [
    { id: 1, name: "Port", kinds: ["vessel"], enabled: true, polygon: [[0, 0], [1, 0], [1, 1]] },
  ],
  messages: [
    [1, { type: "source", source: { name: "aisstream", status: "connected", messages_total: 1, last_message_at: 1 } }],
    [1, { type: "track", track: { track_key: "vessel:1", kind: "vessel", entity_id: "1", source: "aisstream", lat: 27.8, lon: -97.2, observed_at: 0.5 } }],
    [4, { type: "track", track: { track_key: "vessel:1", kind: "vessel", entity_id: "1", source: "aisstream", lat: 27.81, lon: -97.21, observed_at: 3.5 } }],
    [5, { type: "alert", alert: { id: 1, type: "geofence_enter", severity: "info", track_key: "vessel:1", geofence_id: 1, message: "X entered Port", lat: 27.81, lon: -97.21, created_at: 3.5 } }],
    [6, { type: "track", track: { track_key: "aircraft:a", kind: "aircraft", entity_id: "a", source: "opensky", callsign: "SWA1", lat: 29, lon: -98, altitude_m: 3000, observed_at: 6 } }],
    [8, { type: "remove", track_key: "vessel:1" }],
  ],
};

// Virtual seconds map 1:1 onto ISO times after the recording start (for asserting).
const toIso = (v: number) => new Date(Date.parse(timeline.start) + v * 1000).toISOString();

describe("playback clock", () => {
  it("scales elapsed wall time by speed and round-trips", () => {
    const c = startClock(1_000, 16);
    expect(virtualAt(c, 2_000)).toBe(16);
    expect(wallAt(c, 16)).toBe(2_000);
  });

  it("keeps the position when the speed changes", () => {
    const c4 = startClock(0, 4);
    const c16 = withSpeed(c4, 5_000, 16);
    expect(virtualAt(c16, 5_000)).toBe(20);
    expect(virtualAt(c16, 6_000)).toBe(36);
  });

  it("wraps into loops with a gap after the recording", () => {
    expect(position(timeline, 3)).toEqual({ loop: 0, offsetS: 3 });
    expect(position(timeline, 11)).toEqual({ loop: 0, offsetS: 10 }); // in the gap
    expect(position(timeline, 10 + LOOP_GAP_S + 2)).toEqual({ loop: 1, offsetS: 2 });
  });
});

describe("advance", () => {
  it("emits exactly the messages due, expanded to the live contract", () => {
    const first = advance(timeline, initialCursor, 4, toIso);
    expect(first.messages.map((m) => m.type)).toEqual(["source", "track", "track"]);
    const track = first.messages[2]!;
    expect(track).toEqual({
      type: "track",
      track: expect.objectContaining({
        track_key: "vessel:1",
        callsign: null,
        altitude_m: null,
        stale: false,
        observed_at: "2026-12-01T12:00:03.500Z",
      }),
    });
    const second = advance(timeline, first.cursor, 5, toIso);
    expect(second.messages).toHaveLength(1);
    expect(second.messages[0]).toMatchObject({
      type: "alert",
      alert: { id: 1, rule: null, created_at: "2026-12-01T12:00:03.500Z" },
    });
    expect(advance(timeline, second.cursor, 5, toIso).messages).toEqual([]);
  });

  it("removes live tracks and renumbers alerts when it loops", () => {
    const a = advance(timeline, initialCursor, 7, toIso); // vessel:1 + aircraft:a live
    const period = 10 + LOOP_GAP_S;
    const b = advance(timeline, a.cursor, period + 5, toIso);
    const types = b.messages.map((m) => (m.type === "remove" ? `remove:${m.track_key}` : m.type));
    // rest of loop 0 (remove vessel:1 at 8 s), then aircraft:a cleared, then loop 1 up to 5 s
    expect(types).toEqual(["remove:vessel:1", "remove:aircraft:a", "source", "track", "track", "alert"]);
    expect(b.cursor.loop).toBe(1);
    const alert = b.messages.at(-1)!;
    expect(alert.type === "alert" && alert.alert.id).toBe(1 + ALERT_ID_STRIDE);
    // loop-1 timestamps come after loop-0 ones, so the reducer accepts them
    const track = b.messages[3]!;
    expect(track.type === "track" && track.track.observed_at).toBe(toIso(period + 0.5));
  });

  it("skips whole loops it fell behind on instead of replaying them", () => {
    const a = advance(timeline, initialCursor, 7, toIso);
    const b = advance(timeline, a.cursor, 3 * (10 + LOOP_GAP_S) + 1, toIso);
    expect(b.cursor.loop).toBe(3);
    expect(b.messages.filter((m) => m.type === "alert")).toEqual([]);
    expect(b.messages.filter((m) => m.type === "remove")).toHaveLength(2);
  });

  it("drives the live reducer to the recorded state", () => {
    const { messages } = advance(timeline, initialCursor, 9, toIso);
    const state = messages.reduce(liveReducer, initialLiveState);
    expect(Object.keys(state.tracks)).toEqual(["aircraft:a"]);
    expect(state.alerts).toHaveLength(1);
    expect(state.sources.aisstream?.last_message_at).toBe("2026-12-01T12:00:01.000Z");
  });
});

describe("DemoSession REST answers", () => {
  it("serves tracks, history, alerts and local-only geofences from timeline state", async () => {
    let now = 0;
    const session = new DemoSession(timeline, 1, () => now);
    const api = demoApi(session);
    now = 4_500;
    session.tick();
    expect((await api.getTracks()).map((t) => t.track_key)).toEqual(["vessel:1"]);
    expect(await api.getTracks("aircraft")).toEqual([]);
    expect((await api.getTrackHistory("vessel:1")).map((p) => p.lat)).toEqual([27.8, 27.81]);
    await expect(api.getTrackHistory("nope")).rejects.toThrow("404");
    now = 5_000;
    session.tick();
    expect(await api.getAlerts()).toHaveLength(1);
    expect((await api.getSources())[0]?.name).toBe("aisstream");
    const g = await api.createGeofence({ name: "Mine", kinds: ["aircraft"], enabled: true, polygon: [] });
    expect(g.id).toBe(2);
    await api.deleteGeofence(1);
    expect((await api.getGeofences()).map((x) => x.id)).toEqual([2]);
    expect(timeline.geofences).toHaveLength(1); // the timeline itself is untouched
  });

  it("plays faster after a speed change without jumping back", async () => {
    let now = 0;
    const session = new DemoSession(timeline, 1, () => now);
    now = 2_000;
    session.tick(); // 2 s in: vessel:1 at its first position
    session.setSpeed(16);
    expect(session.status()).toMatchObject({ speed: 16, offsetS: 2, loop: 0 });
    now = 2_250; // +0.25 s wall = +4 s recording
    session.tick();
    expect(session.status().offsetS).toBe(6);
    expect(Object.keys(session.state.tracks).sort()).toEqual(["aircraft:a", "vessel:1"]);
    expect(session.state.tracks["vessel:1"]?.lat).toBe(27.81);
  });

  it("answers a health summary built from the replayed messages", async () => {
    let now = 0;
    const session = new DemoSession(timeline, 1, () => now);
    now = 9_000;
    session.tick();
    const summary = await demoApi(session).getHealthSummary();
    const tracks = Object.values(summary.buckets.at(-1)?.messages ?? {}).reduce((a, v) => a + v, 0);
    const outcomes = summary.buckets.at(-1)!.outcomes;
    expect(tracks).toBeGreaterThan(0);
    expect(outcomes.new + outcomes.updated).toBe(tracks);
    expect(summary.buckets.at(-1)?.lag_p50_ms).toBeNull(); // not recorded in the demo
    expect(summary.sources.map((s) => s.name)).toEqual(["aisstream"]);
    expect(summary.ready).toBe(true);
    expect(Object.keys(summary.checks)).toEqual(["sources"]); // no DB in the demo
  });

  it("validates the timeline shape", () => {
    expect(isTimeline(timeline)).toBe(true);
    expect(isTimeline({ version: 2 })).toBe(false);
    expect(isTimeline(null)).toBe(false);
  });
});
