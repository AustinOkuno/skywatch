import { makeHealthBucket, makeHealthSummary, makeSource } from "../test/fixtures";
import {
  formatDuration,
  formatRate,
  HealthRecorder,
  lastValue,
  overallHealth,
  quantile,
  recentRate,
  sourceNames,
  sparklinePath,
  totalRate,
} from "./health";

describe("sparklinePath", () => {
  it("scales to the box with 0 at the bottom", () => {
    expect(sparklinePath([0, 5, 10], 100, 20)).toBe("M0,20L50,10L100,0");
  });

  it("uses an explicit max and clamps out-of-range values", () => {
    expect(sparklinePath([0, 40, -3], 10, 10, 20)).toBe("M0,10L5,0L10,10");
  });

  it("breaks the line at gaps and draws lone points as a tick", () => {
    expect(sparklinePath([1, 1, null, 1, null], 40, 10)).toBe("M0,0L10,0M29,0L31,0");
  });

  it("handles empty, all-null and all-zero input", () => {
    expect(sparklinePath([], 10, 10)).toBe("");
    expect(sparklinePath([null, null], 10, 10)).toBe("");
    expect(sparklinePath([0, 0], 10, 10)).toBe("M0,10L10,10");
    expect(sparklinePath([3], 10, 10)).toBe("M4,0L6,0");
  });
});

describe("summary helpers", () => {
  it("lastValue skips trailing gaps", () => {
    expect(lastValue([1, 2, null])).toBe(2);
    expect(lastValue([null])).toBeNull();
  });

  it("totalRate and sourceNames cover every source", () => {
    expect(totalRate(makeHealthBucket())).toBeCloseTo(4.2);
    expect(sourceNames(makeHealthSummary())).toEqual(["aisstream", "opensky"]);
  });

  it("recentRate ignores the partial current bucket", () => {
    const buckets = [
      makeHealthBucket({ messages: { a: 10 } }),
      makeHealthBucket({ messages: { a: 30 } }),
      makeHealthBucket({ messages: { a: 1000 }, seconds: 1 }),
    ];
    expect(recentRate(buckets, (b) => b.messages.a ?? 0)).toBe(2);
    expect(recentRate(buckets, (b) => b.messages.a ?? 0, 10)).toBe(3);
    expect(recentRate([makeHealthBucket({ messages: { a: 5 }, seconds: 5 })], (b) => b.messages.a ?? 0)).toBe(1);
    expect(recentRate([], () => 1)).toBe(0);
  });

  it("formats durations and rates", () => {
    expect(formatDuration(42.9)).toBe("42 s");
    expect(formatDuration(600)).toBe("10 min");
    expect(formatDuration(3 * 3600 + 5 * 60)).toBe("3 h 5 min");
    expect(formatDuration(7200)).toBe("2 h");
    expect(formatDuration(2 * 86400 + 4 * 3600)).toBe("2 d 4 h");
    expect(formatDuration(null)).toBe("—");
    expect(formatRate(0.2)).toBe("0.20");
    expect(formatRate(12.34)).toBe("12.3");
    expect(formatRate(345.6)).toBe("346");
    expect(formatRate(1234)).toBe("1.2k");
  });

  it("overallHealth: not ready is down; trouble or backlog is degraded", () => {
    expect(overallHealth(makeHealthSummary())).toBe("healthy");
    expect(overallHealth(makeHealthSummary({ ready: false }))).toBe("down");
    const s = makeHealthSummary();
    s.sources[0] = { ...s.sources[0]!, status: "reconnecting" };
    expect(overallHealth(s)).toBe("degraded");
    expect(overallHealth(makeHealthSummary(), 10)).toBe("degraded"); // queue 17
  });

  it("quantile is nearest-rank", () => {
    expect(quantile([1, 2, 3, 4], 0.5)).toBe(2);
    expect(quantile([1, 2, 3, 4], 0.99)).toBe(4);
  });
});

describe("HealthRecorder", () => {
  const T = Date.parse("2026-12-01T12:00:00Z");

  it("buckets inputs like the backend and reports a partial current bucket", () => {
    let now = T;
    const h = new HealthRecorder(() => now, 10, 60, T - 1000);
    h.message("opensky", 4);
    h.outcome("new");
    h.outcome("duplicate", 3);
    for (let i = 1; i <= 100; i++) h.lag(i);
    h.gauges(2, 5);
    h.gauges(1, 3);
    now = T + 4000;
    const s = h.summary([makeSource()]);
    expect(s.buckets).toHaveLength(1);
    const [b] = s.buckets;
    expect(b).toMatchObject({
      start: "2026-12-01T12:00:00.000Z",
      seconds: 4,
      messages: { opensky: 4 },
      messages_per_s: { opensky: 1 },
      lag_p50_ms: 50,
      lag_p99_ms: 99,
      lag_samples: 100,
      ws_clients: 1,
      writer_queue_depth: 5,
    });
    expect(b?.outcomes).toEqual({ new: 1, updated: 0, late: 0, duplicate: 3, rejected: 0 });
    expect(s.uptime_s).toBe(5);
    expect(s.ready).toBe(true);
  });

  it("keeps a bounded window, fills gaps and back-fills by time", () => {
    let now = T;
    const h = new HealthRecorder(() => now, 10, 60);
    h.message("a", 1, T - 30_000); // falls out of the window below
    for (let i = 0; i < 20; i++) h.message("a", 1, T + i * 10_000);
    now = T + 19 * 10_000;
    h.message("a", 5, T + 15 * 10_000); // back-fill into an existing bucket
    let s = h.summary([]);
    expect(s.buckets).toHaveLength(6);
    expect(s.buckets.map((b) => b.messages.a)).toEqual([1, 6, 1, 1, 1, 1]);
    now += 35_000;
    s = h.summary([]);
    expect(s.buckets).toHaveLength(6);
    expect(s.buckets.slice(-3).every((b) => b.ws_clients === null && !b.messages.a)).toBe(true);
  });

  it("tracks status since/uptime and derives readiness from sources", () => {
    let now = T;
    const h = new HealthRecorder(() => now);
    h.status("opensky", "connected");
    now = T + 90_000;
    h.status("opensky", "connected"); // unchanged
    const s = h.summary([
      makeSource(),
      makeSource({ name: "sbs", status: "down" }),
      makeSource({ name: "ais", status: "disabled" }),
    ]);
    expect(s.sources[0]).toMatchObject({ status_since: "2026-12-01T12:00:00.000Z", uptime_s: 90 });
    expect(s.sources[1]).toMatchObject({ status_since: null, uptime_s: null });
    expect(s.checks.sources).toMatchObject({ ok: true, enabled: ["opensky", "sbs"], not_down: ["opensky"] });
    const down = h.summary([makeSource({ status: "down" })]);
    expect(down.ready).toBe(false);
  });
});
