// Pure helpers for the System health view, plus `HealthRecorder`: an in-browser
// version of the backend's rolling health history, used by the mock and demo
// backends to answer `getHealthSummary()` from the messages they emit.

import type {
  HealthBucket,
  HealthSource,
  HealthSummary,
  PipelineOutcome,
  SourceHealth,
} from "../api/types";

export const OUTCOMES: readonly PipelineOutcome[] = ["new", "updated", "late", "duplicate", "rejected"];

/**
 * SVG path for a sparkline. `null` values break the line (no data in that
 * bucket). x is spread evenly over `width`; y is scaled to [0, max] with 0 at the
 * bottom. A lone point (between gaps) becomes a short tick so it stays visible.
 */
export function sparklinePath(
  values: readonly (number | null)[],
  width: number,
  height: number,
  max = maxOf(values),
): string {
  const n = values.length;
  if (n === 0) return "";
  const step = n > 1 ? width / (n - 1) : 0;
  const top = max > 0 ? max : 1;
  const y = (v: number) => round(height - (Math.min(Math.max(v, 0), top) / top) * height);
  const parts: string[] = [];
  let run: [number, number][] = [];
  const flush = () => {
    if (run.length === 1) {
      // Single point: draw a short horizontal tick so it stays visible.
      const [x, yy] = run[0]!;
      parts.push(`M${round(Math.max(x - 1, 0))},${yy}L${round(Math.min(x + 1, width))},${yy}`);
    } else if (run.length > 1) {
      parts.push(`M${run.map(([x, yy]) => `${x},${yy}`).join("L")}`);
    }
    run = [];
  };
  values.forEach((v, i) => {
    if (v === null || !Number.isFinite(v)) {
      flush();
      return;
    }
    run.push([round(n > 1 ? i * step : width / 2), y(v)]);
  });
  flush();
  return parts.join("");
}

function round(v: number): number {
  return Math.round(v * 10) / 10;
}

export function maxOf(values: readonly (number | null)[]): number {
  let m = 0;
  for (const v of values) if (v !== null && Number.isFinite(v) && v > m) m = v;
  return m;
}

/** Most recent non-null value, or null. */
export function lastValue(values: readonly (number | null)[]): number | null {
  for (let i = values.length - 1; i >= 0; i--) {
    const v = values[i];
    if (v !== null && v !== undefined) return v;
  }
  return null;
}

/** All buckets but the current, partial one (unless it is the only one). */
export function completeBuckets<T>(buckets: readonly T[]): readonly T[] {
  return buckets.length > 1 ? buckets.slice(0, -1) : buckets;
}

/** Total messages/s across sources in one bucket. */
export function totalRate(b: HealthBucket): number {
  return Object.values(b.messages_per_s).reduce((a, v) => a + v, 0);
}

/** Every source name that appears in the buckets or the source list, sorted. */
export function sourceNames(s: HealthSummary): string[] {
  const names = new Set(s.sources.map((x) => x.name));
  for (const b of s.buckets) for (const k of Object.keys(b.messages)) names.add(k);
  return [...names].sort();
}

/**
 * Average rate over the last `seconds` of complete buckets (the current partial
 * bucket is noisy). Falls back to the partial bucket when nothing else exists.
 */
export function recentRate(
  buckets: readonly HealthBucket[],
  pick: (b: HealthBucket) => number,
  seconds = 60,
): number {
  const done = completeBuckets(buckets);
  let count = 0;
  let span = 0;
  for (let i = done.length - 1; i >= 0 && span < seconds; i--) {
    const b = done[i]!;
    count += pick(b);
    span += b.seconds;
  }
  return span > 0 ? count / span : 0;
}

/** "45 s", "12 min", "3 h 5 min", "2 d 4 h". */
export function formatDuration(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0) return "—";
  const s = Math.floor(seconds);
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60);
  if (h < 24) return m % 60 ? `${h} h ${m % 60} min` : `${h} h`;
  const d = Math.floor(h / 24);
  return h % 24 ? `${d} d ${h % 24} h` : `${d} d`;
}

/** Compact number: 0.42, 7.5, 128, 1.2k. */
export function formatRate(v: number | null): string {
  if (v === null || !Number.isFinite(v)) return "—";
  if (v >= 1000) return `${(v / 1000).toFixed(1)}k`;
  if (v >= 100) return v.toFixed(0);
  if (v >= 10) return v.toFixed(1);
  return v.toFixed(2);
}

export type OverallHealth = "healthy" | "degraded" | "down";

/**
 * Not ready = down. Ready but a source is reconnecting/down, or the writer has
 * a backlog = degraded.
 */
export function overallHealth(s: HealthSummary, backlog = 1000): OverallHealth {
  if (!s.ready) return "down";
  const sourceTrouble = s.sources.some((x) => x.status === "reconnecting" || x.status === "down");
  const queue = lastValue(s.buckets.map((b) => b.writer_queue_depth)) ?? 0; // incl. current
  return sourceTrouble || queue >= backlog ? "degraded" : "healthy";
}

// ------------------------------------------------------------------ recorder
interface MutableBucket {
  index: number;
  messages: Record<string, number>;
  outcomes: Record<PipelineOutcome, number>;
  lags: number[];
  lagCount: number;
  ws: number | null;
  queue: number | null;
}

const MAX_LAGS = 512;

/**
 * Same shape and bucketing as the backend's `HealthHistory`, fed by the mock and
 * demo backends. Every input takes an optional epoch-ms time so callers can
 * back-fill history. Times are bucketed by `floor(ms / bucketMs)`.
 */
export class HealthRecorder {
  private buckets: MutableBucket[] = [];
  private since = new Map<string, { status: string; at: number }>();
  readonly startedAt: number;

  constructor(
    private readonly now: () => number,
    readonly bucketS = 10,
    readonly windowS = 600,
    startedAt?: number,
  ) {
    this.startedAt = startedAt ?? now();
  }

  private get maxBuckets() {
    return Math.ceil(this.windowS / this.bucketS);
  }

  private bucket(at: number): MutableBucket {
    const index = Math.floor(at / (this.bucketS * 1000));
    const last = this.buckets.at(-1);
    if (last && index <= last.index) {
      // Back-filled or out-of-order time: find its bucket, else use the newest.
      return this.buckets.find((b) => b.index === index) ?? last;
    }
    const from = last ? Math.max(last.index + 1, index - this.maxBuckets + 1) : index;
    for (let i = from; i <= index; i++) {
      this.buckets.push({
        index: i,
        messages: {},
        outcomes: { new: 0, updated: 0, late: 0, duplicate: 0, rejected: 0 },
        lags: [],
        lagCount: 0,
        ws: null,
        queue: null,
      });
    }
    if (this.buckets.length > this.maxBuckets) this.buckets.splice(0, this.buckets.length - this.maxBuckets);
    return this.buckets.at(-1)!;
  }

  message(source: string, n = 1, at = this.now()) {
    const b = this.bucket(at);
    b.messages[source] = (b.messages[source] ?? 0) + n;
  }

  outcome(name: PipelineOutcome, n = 1, at = this.now()) {
    this.bucket(at).outcomes[name] += n;
  }

  lag(ms: number, at = this.now()) {
    const b = this.bucket(at);
    b.lagCount += 1;
    if (b.lags.length < MAX_LAGS) b.lags.push(ms);
  }

  gauges(wsClients: number, queueDepth: number | null, at = this.now()) {
    const b = this.bucket(at);
    b.ws = wsClients;
    if (queueDepth !== null) b.queue = Math.max(b.queue ?? 0, queueDepth);
  }

  status(name: string, status: string, at = this.now()) {
    const cur = this.since.get(name);
    if (!cur || cur.status !== status) this.since.set(name, { status, at });
  }

  /**
   * `backendChecks: false` reports only the sources check (for the demo, which
   * has no database or writer to vouch for).
   */
  summary(sources: readonly SourceHealth[], { backendChecks = true } = {}): HealthSummary {
    const now = this.now();
    this.bucket(now);
    const bucketMs = this.bucketS * 1000;
    const buckets: HealthBucket[] = this.buckets.map((b) => {
      const start = b.index * bucketMs;
      const seconds = Math.min(this.bucketS, Math.max((now - start) / 1000, 0));
      const lags = [...b.lags].sort((x, y) => x - y);
      const perS: Record<string, number> = {};
      for (const [k, v] of Object.entries(b.messages)) perS[k] = seconds > 0 ? v / seconds : 0;
      return {
        start: new Date(start).toISOString(),
        seconds,
        messages: { ...b.messages },
        messages_per_s: perS,
        outcomes: { ...b.outcomes },
        lag_p50_ms: lags.length ? quantile(lags, 0.5) : null,
        lag_p99_ms: lags.length ? quantile(lags, 0.99) : null,
        lag_samples: b.lagCount,
        ws_clients: b.ws,
        writer_queue_depth: b.queue,
      };
    });
    const rows: HealthSource[] = sources.map((s) => {
      const since = this.since.get(s.name);
      const sinceAt = since && since.status === s.status ? since.at : null;
      return {
        ...s,
        status_since: sinceAt === null ? null : new Date(sinceAt).toISOString(),
        uptime_s: s.status === "connected" && sinceAt !== null ? (now - sinceAt) / 1000 : null,
      };
    });
    const enabled = sources.filter((s) => s.status !== "disabled");
    const notDown = enabled.filter((s) => s.status !== "down").map((s) => s.name);
    const sourcesCheck = { ok: notDown.length > 0, enabled: enabled.map((s) => s.name), not_down: notDown };
    const allChecks: HealthSummary["checks"] = backendChecks
      ? { database: { ok: true }, writer: { ok: true, running: true }, sources: sourcesCheck }
      : { sources: sourcesCheck };
    return {
      now: new Date(now).toISOString(),
      started_at: new Date(this.startedAt).toISOString(),
      uptime_s: (now - this.startedAt) / 1000,
      bucket_s: this.bucketS,
      window_s: this.windowS,
      buckets,
      sources: rows,
      ready: Object.values(allChecks).every((c) => c.ok),
      checks: allChecks,
    };
  }
}

/** Nearest-rank quantile of an ascending, non-empty array (as the backend). */
export function quantile(sorted: readonly number[], q: number): number {
  const rank = Math.max(1, Math.ceil(q * sorted.length));
  return sorted[Math.min(rank, sorted.length) - 1]!;
}
