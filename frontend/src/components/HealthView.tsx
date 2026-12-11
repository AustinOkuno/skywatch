import type { ReactNode } from "react";
import type { HealthSummary, SourceStatus } from "../api/types";
import { formatAgo } from "../lib/format";
import {
  completeBuckets,
  formatDuration,
  formatRate,
  lastValue,
  OUTCOMES,
  overallHealth,
  recentRate,
  sourceNames,
  totalRate,
  type OverallHealth,
} from "../lib/health";
import { Sparkline } from "./Sparkline";

interface Props {
  summary: HealthSummary | null;
  error: string | null;
  fetchedAt: number | null;
  now: number;
}

const OVERALL: Record<OverallHealth, { icon: string; label: string }> = {
  healthy: { icon: "✓", label: "Healthy" },
  degraded: { icon: "!", label: "Degraded" },
  down: { icon: "✕", label: "Not ready" },
};

const STATUS_LABEL: Record<SourceStatus, string> = {
  connected: "Connected",
  reconnecting: "Reconnecting",
  down: "Down",
  disabled: "Disabled",
};

const CHECK_LABEL: Record<string, string> = {
  database: "Database",
  writer: "DB writer",
  sources: "Sources",
};

const int = new Intl.NumberFormat("en-US");
const ms = (v: number) => (v >= 100 ? `${v.toFixed(0)} ms` : `${v.toFixed(1)} ms`);

function Card({ title, value, children }: { title: string; value: ReactNode; children: ReactNode }) {
  const id = `health-${title.toLowerCase().replace(/\W+/g, "-")}`;
  return (
    <section className="health-card" aria-labelledby={id}>
      <header className="health-card__header">
        <h3 id={id}>{title}</h3>
        <span className="health-card__value mono">{value}</span>
      </header>
      {children}
    </section>
  );
}

function Axis({ windowS }: { windowS: number }) {
  return (
    <div className="health-axis" aria-hidden="true">
      <span>−{formatDuration(windowS)}</span>
      <span>now</span>
    </div>
  );
}

function checkDetail(name: string, c: Record<string, unknown>): string {
  if (typeof c.error === "string") return c.error;
  if (name === "writer" && typeof c.queue_depth === "number") return `queue ${int.format(c.queue_depth)}`;
  if (name === "sources" && Array.isArray(c.enabled) && Array.isArray(c.not_down)) {
    return `${c.not_down.length}/${c.enabled.length} up`;
  }
  return "";
}

export function HealthView({ summary, error, fetchedAt, now }: Props) {
  if (!summary) {
    return (
      <div className="health">
        <h2 className="health__title">System health</h2>
        <p className={error ? "health__error" : "empty"} role={error ? "alert" : undefined}>
          {error ? `Could not load health summary: ${error}` : "Loading health summary…"}
        </p>
      </div>
    );
  }

  const { buckets } = summary;
  // The last bucket is still filling: it would draw every line dropping at the
  // right edge, so charts and "current" values use complete buckets only.
  const done = completeBuckets(buckets);
  const times = done.map((b) => b.start);
  const names = sourceNames(summary);
  const overall = overallHealth(summary);
  const total = recentRate(buckets, (b) => Object.values(b.messages).reduce((a, v) => a + v, 0));
  const p50 = lastValue(done.map((b) => b.lag_p50_ms));
  const p99 = lastValue(done.map((b) => b.lag_p99_ms));
  const ws = lastValue(done.map((b) => b.ws_clients));
  const queue = lastValue(done.map((b) => b.writer_queue_depth));
  // A metric nobody reports (e.g. lag and DB queue in the browser demo) gets a
  // one-line note instead of an empty chart.
  const hasLag = buckets.some((b) => b.lag_p50_ms !== null);
  const hasQueue = buckets.some((b) => b.writer_queue_depth !== null);
  const unreported = [!hasLag && "ingest → broadcast lag", !hasQueue && "DB writer queue"].filter(
    (x): x is string => Boolean(x),
  );
  const accepted = recentRate(buckets, (b) => b.outcomes.new + b.outcomes.updated + b.outcomes.late);
  const sorted = [...summary.sources].sort(
    (a, b) =>
      Number(a.status === "disabled") - Number(b.status === "disabled") || a.name.localeCompare(b.name),
  );

  return (
    <div className="health">
      <header className="health__header">
        <h2 className="health__title">System health</h2>
        <span className={`health-pill health-pill--${overall}`} data-testid="health-overall">
          <span aria-hidden="true">{OVERALL[overall].icon}</span> {OVERALL[overall].label}
        </span>
        <span className="health__meta">
          Up {formatDuration(summary.uptime_s)} · last {formatDuration(summary.window_s)} in{" "}
          {summary.bucket_s} s buckets
          {fetchedAt !== null && <> · updated {formatAgo(new Date(fetchedAt).toISOString(), now)}</>}
          {done.length < 3 && <> · charts fill in as buckets complete</>}
        </span>
        {error && (
          <span className="health__error" role="alert">
            Refresh failed: {error}
          </span>
        )}
      </header>

      <ul className="health-checks" aria-label="Readiness checks">
        {Object.entries(summary.checks).map(([name, c]) => (
          <li key={name} className={`health-check health-check--${c.ok ? "ok" : "fail"}`}>
            <span aria-hidden="true">{c.ok ? "✓" : "✕"}</span>
            <span className="health-check__name">{CHECK_LABEL[name] ?? name}</span>
            <span className="health-check__state">{c.ok ? "OK" : "Failing"}</span>
            <span className="health-check__detail">{checkDetail(name, c)}</span>
          </li>
        ))}
      </ul>

      <div className="health-grid">
        <Card title="Ingest rate" value={`${formatRate(total)} msg/s`}>
          <Sparkline
            series={[{ label: "all sources", values: done.map(totalRate) }]}
            times={times}
            format={(v) => `${formatRate(v)} msg/s`}
            label="Total messages per second"
          />
          <ul className="health-rows">
            {names.map((name) => {
              const values = done.map((b) => b.messages_per_s[name] ?? 0);
              return (
                <li key={name} className="health-row">
                  <span className="health-row__name">{name}</span>
                  <Sparkline
                    series={[{ label: name, values }]}
                    times={times}
                    format={(v) => `${formatRate(v)} msg/s`}
                    label={`${name} messages per second`}
                    height={16}
                  />
                  <span className="health-row__value mono">
                    {formatRate(recentRate(buckets, (b) => b.messages[name] ?? 0))}/s
                  </span>
                </li>
              );
            })}
          </ul>
          <Axis windowS={summary.window_s} />
        </Card>

        <Card
          title="Pipeline outcomes"
          value={`${int.format(Math.round(accepted * 60))} accepted/min`}
        >
          <ul className="health-rows">
            {OUTCOMES.map((o) => {
              const values = done.map((b) => b.outcomes[o]);
              const lastMinute = recentRate(buckets, (b) => b.outcomes[o]) * 60;
              return (
                <li key={o} className={`health-row health-row--${o}`}>
                  <span className="health-row__name">{o}</span>
                  <Sparkline
                    series={[{ label: o, values }]}
                    times={times}
                    format={(v) => int.format(v)}
                    label={`${o} observations per bucket`}
                    height={16}
                  />
                  <span className="health-row__value mono" title="Per minute, last minute">
                    {int.format(Math.round(lastMinute))}/min
                  </span>
                </li>
              );
            })}
          </ul>
          <Axis windowS={summary.window_s} />
        </Card>

        {hasLag && (
          <Card
            title="Ingest → broadcast lag"
            value={p50 === null ? "—" : `p50 ${ms(p50)} · p99 ${p99 === null ? "—" : ms(p99)}`}
          >
            <Sparkline
              series={[
                { label: "p50", values: done.map((b) => b.lag_p50_ms) },
                { label: "p99", values: done.map((b) => b.lag_p99_ms), tone: "p99" },
              ]}
              times={times}
              format={ms}
              label="Ingest to broadcast lag, p50 and p99"
              height={56}
            />
            <div className="health-legend">
              <span className="health-legend__item">
                <span className="health-legend__swatch" aria-hidden="true" /> p50
              </span>
              <span className="health-legend__item">
                <span className="health-legend__swatch health-legend__swatch--p99" aria-hidden="true" /> p99
              </span>
              {p50 === null && <span className="health-legend__note">no lag samples in this window</span>}
            </div>
            <Axis windowS={summary.window_s} />
          </Card>
        )}

        <Card title="WebSocket clients" value={ws === null ? "—" : int.format(ws)}>
          <Sparkline
            series={[{ label: "clients", values: done.map((b) => b.ws_clients) }]}
            times={times}
            format={(v) => int.format(v)}
            label="Connected WebSocket clients"
            height={56}
          />
          <Axis windowS={summary.window_s} />
        </Card>

        {hasQueue && (
          <Card title="DB writer queue" value={queue === null ? "—" : int.format(queue)}>
            <Sparkline
              series={[{ label: "queue depth (max)", values: done.map((b) => b.writer_queue_depth) }]}
              times={times}
              format={(v) => int.format(v)}
              label="Store writer queue depth"
              height={56}
            />
            <Axis windowS={summary.window_s} />
          </Card>
        )}
      </div>
      {unreported.length > 0 && (
        <p className="health__unreported">Not reported by this backend: {unreported.join(", ")}.</p>
      )}

      <section className="health-sources" aria-labelledby="health-sources-title">
        <h3 id="health-sources-title">Sources</h3>
        <table className="health-table">
          <thead>
            <tr>
              <th scope="col">Source</th>
              <th scope="col">Status</th>
              <th scope="col">Uptime</th>
              <th scope="col">Last message</th>
              <th scope="col" className="num">
                Msg/s
              </th>
              <th scope="col" className="num">
                Messages
              </th>
              <th scope="col" className="num">
                Parse errors
              </th>
              <th scope="col" className="num">
                Reconnects
              </th>
              <th scope="col">Last error</th>
            </tr>
          </thead>
          <tbody>
            {sorted.map((s) => (
              <tr key={s.name} className={`source--${s.status}`} data-testid={`health-source-${s.name}`}>
                <th scope="row">
                  <span className="source__dot" aria-hidden="true" /> {s.name}
                </th>
                <td>{STATUS_LABEL[s.status]}</td>
                <td>
                  {s.uptime_s !== null
                    ? formatDuration(s.uptime_s)
                    : s.status_since
                      ? `${STATUS_LABEL[s.status].toLowerCase()} ${formatAgo(s.status_since, now)}`
                      : "—"}
                </td>
                <td>{formatAgo(s.last_message_at, now)}</td>
                <td className="num mono">
                  {s.status === "disabled" ? "—" : formatRate(recentRate(buckets, (b) => b.messages[s.name] ?? 0))}
                </td>
                <td className="num mono">{int.format(s.messages_total)}</td>
                <td className="num mono">{s.parse_errors === undefined ? "—" : int.format(s.parse_errors)}</td>
                <td className="num mono">{s.reconnects}</td>
                <td className="health-table__error">{s.last_error ?? ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
    </div>
  );
}
