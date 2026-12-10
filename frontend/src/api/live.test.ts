import { makeAlert, makeSource, makeTrack } from "../test/fixtures";
import {
  backoffDelay,
  createWebSocketTransport,
  initialLiveState,
  liveReducer,
  MAX_ALERTS,
  parseLiveMessage,
  type ConnectionState,
  type LiveAction,
  type LiveState,
} from "./live";
import type { LiveMessage } from "./types";

const apply = (state: LiveState, ...messages: LiveAction[]) => messages.reduce(liveReducer, state);

describe("liveReducer", () => {
  it("snapshot replaces the whole track set", () => {
    const old = apply(initialLiveState, { type: "track", track: makeTrack({ track_key: "aircraft:old" }) });
    const s = liveReducer(old, {
      type: "snapshot",
      tracks: [makeTrack(), makeTrack({ track_key: "vessel:1", kind: "vessel", entity_id: "1" })],
    });
    expect(Object.keys(s.tracks).sort()).toEqual(["aircraft:a1b2c3", "vessel:1"]);
  });

  it("track message adds and updates", () => {
    const s = apply(
      initialLiveState,
      { type: "track", track: makeTrack() },
      { type: "track", track: makeTrack({ lat: 30, observed_at: "2026-12-01T12:00:05Z" }) },
    );
    expect(s.tracks["aircraft:a1b2c3"]?.lat).toBe(30);
  });

  it("ignores a late (older) update so markers never move backwards", () => {
    const newer = makeTrack({ lat: 30, observed_at: "2026-12-01T12:00:05Z" });
    const late = makeTrack({ lat: 29, observed_at: "2026-12-01T12:00:01Z" });
    const s1 = apply(initialLiveState, { type: "track", track: newer });
    const s2 = liveReducer(s1, { type: "track", track: late });
    expect(s2).toBe(s1); // unchanged identity -> no re-render
    expect(s2.tracks["aircraft:a1b2c3"]?.lat).toBe(30);
  });

  it("compares timestamps as instants, not strings", () => {
    // Same instant as 12:00:05Z expressed with an offset and microseconds.
    const a = makeTrack({ lat: 1, observed_at: "2026-12-01T12:00:05.000000+00:00" });
    const b = makeTrack({ lat: 2, observed_at: "2026-12-01T12:00:04.900Z" });
    const s = apply(initialLiveState, { type: "track", track: a }, { type: "track", track: b });
    expect(s.tracks["aircraft:a1b2c3"]?.lat).toBe(1);
  });

  it("remove deletes the track and is a no-op for unknown keys", () => {
    const s1 = apply(initialLiveState, { type: "track", track: makeTrack() });
    const s2 = liveReducer(s1, { type: "remove", track_key: "aircraft:a1b2c3" });
    expect(s2.tracks).toEqual({});
    expect(liveReducer(s2, { type: "remove", track_key: "nope" })).toBe(s2);
  });

  it("keeps alerts newest first, deduped by id", () => {
    const s = apply(
      initialLiveState,
      { type: "alert", alert: makeAlert({ id: 1, created_at: "2026-12-01T12:00:00Z" }) },
      { type: "alert", alert: makeAlert({ id: 3, created_at: "2026-12-01T12:00:09Z" }) },
      { type: "alert", alert: makeAlert({ id: 2, created_at: "2026-12-01T12:00:05Z" }) },
      { type: "alert", alert: makeAlert({ id: 2, created_at: "2026-12-01T12:00:05Z" }) },
    );
    expect(s.alerts.map((a) => a.id)).toEqual([3, 2, 1]);
  });

  it(`caps alerts at ${MAX_ALERTS}, dropping the oldest`, () => {
    let s = initialLiveState;
    for (let i = 0; i < MAX_ALERTS + 25; i++) {
      s = liveReducer(s, {
        type: "alert",
        alert: makeAlert({ id: i, created_at: new Date(Date.UTC(2026, 11, 1, 12, 0, i)).toISOString() }),
      });
    }
    expect(s.alerts).toHaveLength(MAX_ALERTS);
    expect(s.alerts[0]?.id).toBe(MAX_ALERTS + 24);
    expect(s.alerts.at(-1)?.id).toBe(25);
  });

  it("merges REST-loaded alerts with pushed ones", () => {
    const s = apply(
      initialLiveState,
      { type: "alert", alert: makeAlert({ id: 9, created_at: "2026-12-01T12:01:00Z" }) },
      { type: "alerts_loaded", alerts: [makeAlert({ id: 9 }), makeAlert({ id: 4 })] },
    );
    expect(s.alerts.map((a) => a.id).sort()).toEqual([4, 9]);
  });

  it("upserts sources by name", () => {
    const s = apply(
      initialLiveState,
      { type: "sources_loaded", sources: [makeSource(), makeSource({ name: "aisstream" })] },
      { type: "source", source: makeSource({ status: "reconnecting", reconnects: 3 }) },
    );
    expect(s.sources["opensky"]).toMatchObject({ status: "reconnecting", reconnects: 3 });
    expect(Object.keys(s.sources)).toHaveLength(2);
  });
});

describe("parseLiveMessage", () => {
  it("accepts known message types", () => {
    expect(parseLiveMessage(JSON.stringify({ type: "remove", track_key: "x" }))).toEqual({
      type: "remove",
      track_key: "x",
    });
  });
  it.each(["not json", "null", "[]", '{"type":"bogus"}', '{"no":"type"}'])("rejects %s", (raw) => {
    expect(parseLiveMessage(raw)).toBeNull();
  });
  it("rejects non-string frames", () => {
    expect(parseLiveMessage(new ArrayBuffer(4))).toBeNull();
  });
});

describe("backoffDelay", () => {
  const noJitter = { baseMs: 1000, maxMs: 30_000, random: () => 1 };

  it("doubles from the base delay and caps at maxMs", () => {
    const schedule = Array.from({ length: 8 }, (_, i) => backoffDelay(i, noJitter));
    expect(schedule).toEqual([1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000]);
  });

  it("applies jitter within [50%, 100%] of the ceiling", () => {
    expect(backoffDelay(3, { ...noJitter, random: () => 0 })).toBe(4000);
    expect(backoffDelay(3, { ...noJitter, random: () => 0.5 })).toBe(6000);
    for (let i = 0; i < 50; i++) {
      const d = backoffDelay(4);
      expect(d).toBeGreaterThanOrEqual(8000);
      expect(d).toBeLessThanOrEqual(16000);
    }
  });
});

class FakeSocket {
  static instances: FakeSocket[] = [];
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onmessage: ((e: { data: unknown }) => void) | null = null;
  closed = false;
  constructor(readonly url: string) {
    FakeSocket.instances.push(this);
  }
  close() {
    this.closed = true;
  }
}

describe("createWebSocketTransport", () => {
  beforeEach(() => {
    FakeSocket.instances = [];
    vi.useFakeTimers();
  });
  afterEach(() => vi.useRealTimers());

  it("reconnects with backoff, resets after a successful open, and delivers messages", () => {
    const statuses: ConnectionState[] = [];
    const messages: LiveMessage[] = [];
    const transport = createWebSocketTransport("ws://x/ws/live", {
      WebSocketImpl: FakeSocket as unknown as typeof WebSocket,
      backoff: { baseMs: 1000, maxMs: 30_000, random: () => 1 },
      now: () => 0,
    });
    const stop = transport({ onMessage: (m) => messages.push(m), onStatus: (s) => statuses.push(s) });

    expect(FakeSocket.instances).toHaveLength(1);
    FakeSocket.instances[0]!.onclose?.(); // initial connect fails
    expect(statuses.at(-1)).toEqual({ status: "reconnecting", attempt: 1, retryAt: 1000 });

    vi.advanceTimersByTime(999);
    expect(FakeSocket.instances).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(FakeSocket.instances).toHaveLength(2);

    FakeSocket.instances[1]!.onclose?.(); // second failure -> 2 s
    expect(statuses.at(-1)?.retryAt).toBe(2000);
    vi.advanceTimersByTime(2000);

    const ws = FakeSocket.instances[2]!;
    ws.onopen?.();
    expect(statuses.at(-1)).toEqual({ status: "open", attempt: 0, retryAt: null });
    ws.onmessage?.({ data: JSON.stringify({ type: "remove", track_key: "k" }) });
    ws.onmessage?.({ data: "garbage" });
    expect(messages).toEqual([{ type: "remove", track_key: "k" }]);

    ws.onclose?.(); // drop after open -> backoff starts over at 1 s
    expect(statuses.at(-1)?.retryAt).toBe(1000);

    stop();
    vi.advanceTimersByTime(60_000);
    expect(FakeSocket.instances).toHaveLength(3); // no reconnect after stop
  });

  it("closes the socket on stop without scheduling a reconnect", () => {
    const transport = createWebSocketTransport("ws://x", {
      WebSocketImpl: FakeSocket as unknown as typeof WebSocket,
    });
    const onStatus = vi.fn();
    const stop = transport({ onMessage: vi.fn(), onStatus });
    stop();
    expect(FakeSocket.instances[0]!.closed).toBe(true);
    FakeSocket.instances[0]!.onclose?.();
    expect(onStatus).toHaveBeenCalledTimes(1); // only the initial "connecting"
  });
});
