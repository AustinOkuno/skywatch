import { render, screen, within } from "@testing-library/react";
import { makeHealthSummary, NOW } from "../test/fixtures";
import { HealthView } from "./HealthView";

describe("HealthView", () => {
  it("shows overall state, checks, series and per-source rows", () => {
    render(<HealthView summary={makeHealthSummary()} error={null} fetchedAt={NOW - 3000} now={NOW} />);
    expect(screen.getByTestId("health-overall")).toHaveTextContent("Healthy");
    expect(screen.getByText(/Up 1 h · last 10 min in 10 s buckets · updated 3s ago/)).toBeInTheDocument();

    const checks = screen.getByRole("list", { name: "Readiness checks" });
    expect(within(checks).getByText("Database")).toBeInTheDocument();
    expect(within(checks).getByText("queue 17")).toBeInTheDocument();
    expect(within(checks).getByText("1/1 up")).toBeInTheDocument();

    // Rate over the two complete buckets: 42 messages per 10 s.
    const ingest = screen.getByRole("region", { name: "Ingest rate" });
    expect(ingest).toHaveTextContent("4.20 msg/s");
    expect(within(ingest).getByRole("img", { name: "opensky messages per second" })).toBeInTheDocument();

    const lag = screen.getByRole("region", { name: "Ingest → broadcast lag" });
    expect(lag).toHaveTextContent("p50 0.4 ms · p99 6.5 ms");
    // Only complete buckets are drawn; the null bucket leaves a lone point (a tick).
    const paths = lag.querySelectorAll("path");
    expect(paths).toHaveLength(2);
    expect(paths[0]?.getAttribute("d")).toMatch(/^M[\d.]+,[\d.]+L[\d.]+,[\d.]+$/);
    expect(lag.querySelectorAll("rect")).toHaveLength(2);

    expect(screen.getByRole("region", { name: "WebSocket clients" })).toHaveTextContent("2");
    expect(screen.getByRole("region", { name: "DB writer queue" })).toHaveTextContent("17");
    const outcomes = screen.getByRole("region", { name: "Pipeline outcomes" });
    expect(outcomes).toHaveTextContent("duplicate");
    expect(outcomes).toHaveTextContent("1,818 accepted/min"); // 303 per 10 s

    const opensky = screen.getByTestId("health-source-opensky");
    expect(opensky).toHaveTextContent("Connected");
    expect(opensky).toHaveTextContent("30 min"); // uptime
    expect(opensky).toHaveTextContent("1,520");
    const ais = screen.getByTestId("health-source-aisstream");
    expect(ais).toHaveTextContent("Disabled");
    expect(ais).toHaveTextContent("AISSTREAM_API_KEY is not set");
    // Disabled sources sort last.
    const rows = screen.getAllByTestId(/^health-source-/);
    expect(rows.map((r) => r.dataset.testid)).toEqual(["health-source-opensky", "health-source-aisstream"]);
  });

  it("replaces charts nobody reports with a note", () => {
    const summary = makeHealthSummary();
    summary.buckets = summary.buckets.map((b) => ({
      ...b,
      lag_p50_ms: null,
      lag_p99_ms: null,
      writer_queue_depth: null,
    }));
    render(<HealthView summary={summary} error={null} fetchedAt={null} now={NOW} />);
    expect(screen.queryByRole("region", { name: "Ingest → broadcast lag" })).toBeNull();
    expect(screen.queryByRole("region", { name: "DB writer queue" })).toBeNull();
    expect(
      screen.getByText("Not reported by this backend: ingest → broadcast lag, DB writer queue."),
    ).toBeInTheDocument();
  });

  it("marks a failing check and a not-ready system", () => {
    const summary = makeHealthSummary({
      ready: false,
      checks: { database: { ok: false, error: "ConnectionError: db down" } },
    });
    render(<HealthView summary={summary} error={null} fetchedAt={null} now={NOW} />);
    expect(screen.getByTestId("health-overall")).toHaveTextContent("Not ready");
    expect(screen.getByText("Failing")).toBeInTheDocument();
    expect(screen.getByText("ConnectionError: db down")).toBeInTheDocument();
  });

  it("shows loading, then errors with and without a previous summary", () => {
    const { rerender } = render(<HealthView summary={null} error={null} fetchedAt={null} now={NOW} />);
    expect(screen.getByText("Loading health summary…")).toBeInTheDocument();
    rerender(<HealthView summary={null} error="500 Internal" fetchedAt={null} now={NOW} />);
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load health summary: 500 Internal");
    rerender(<HealthView summary={makeHealthSummary()} error="timeout" fetchedAt={NOW} now={NOW} />);
    expect(screen.getByRole("alert")).toHaveTextContent("Refresh failed: timeout");
    expect(screen.getByTestId("health-overall")).toBeInTheDocument();
  });
});
