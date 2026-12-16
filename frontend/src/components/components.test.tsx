import { fireEvent, render, screen, within } from "@testing-library/react";
import { makeAlert, makeSource, makeTrack, NOW } from "../test/fixtures";
import { AlertsFeed } from "./AlertsFeed";
import { ConnectionBanner } from "./ConnectionBanner";
import { GeofencePanel } from "./GeofencePanel";
import { SourceHealthPanel } from "./SourceHealthPanel";
import { TopBar } from "./TopBar";
import { TrackDetails } from "./TrackDetails";

describe("AlertsFeed", () => {
  const alerts = [
    makeAlert({ id: 1, created_at: "2026-12-01T11:58:00Z", message: "oldest" }),
    makeAlert({ id: 3, created_at: "2026-12-01T12:00:05Z", message: "newest", severity: "critical", type: "integrity", rule: "position_jump" }),
    makeAlert({ id: 2, created_at: "2026-12-01T11:59:00Z", message: "middle", severity: "warning" }),
  ];

  it("renders newest first with severity styling", () => {
    render(<AlertsFeed alerts={alerts} now={NOW} onSelect={vi.fn()} />);
    const items = within(screen.getByRole("list", { name: /alerts/i })).getAllByRole("button");
    expect(items.map((b) => within(b).getByText(/oldest|middle|newest/).textContent)).toEqual([
      "newest",
      "middle",
      "oldest",
    ]);
    expect(items[0]).toHaveClass("alert--critical");
    expect(items[1]).toHaveClass("alert--warning");
    expect(items[0]).toHaveTextContent("Integrity · position jump");
    expect(items[0]).toHaveTextContent("5s ago");
    expect(screen.getByText("1 critical")).toBeInTheDocument();
  });

  it("calls onSelect with the clicked alert", () => {
    const onSelect = vi.fn();
    render(<AlertsFeed alerts={alerts} now={NOW} onSelect={onSelect} />);
    fireEvent.click(screen.getByText("middle"));
    expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ id: 2 }));
  });

  it("shows an empty state", () => {
    render(<AlertsFeed alerts={[]} now={NOW} onSelect={vi.fn()} />);
    expect(screen.getByText("No alerts")).toBeInTheDocument();
  });
});

describe("SourceHealthPanel", () => {
  it("shows a status per source with message age, reconnects and errors", () => {
    render(
      <SourceHealthPanel
        now={NOW}
        sources={[
          makeSource({ name: "opensky" }),
          makeSource({ name: "aisstream", status: "reconnecting", reconnects: 1, last_error: "1006 abnormal closure", last_message_at: "2026-12-01T11:59:00Z" }),
          makeSource({ name: "adsb-exchange", status: "disabled", last_message_at: null, messages_total: 0, reconnects: 0 }),
          makeSource({ name: "sbs", status: "down", last_error: "ECONNREFUSED" }),
        ]}
      />,
    );
    const opensky = screen.getByTestId("source-opensky");
    expect(opensky).toHaveClass("source--connected");
    expect(opensky).toHaveTextContent("Connected");
    expect(opensky).toHaveTextContent("10s ago");
    expect(opensky).toHaveTextContent("1,520 msgs");
    expect(opensky).toHaveTextContent("2 reconnects");

    const ais = screen.getByTestId("source-aisstream");
    expect(ais).toHaveClass("source--reconnecting");
    expect(ais).toHaveTextContent("1m ago");
    expect(ais).toHaveTextContent("1 reconnect");
    expect(ais).toHaveTextContent("1006 abnormal closure");

    expect(screen.getByTestId("source-sbs")).toHaveTextContent("Down");
    expect(screen.getByTestId("source-adsb-exchange")).toHaveTextContent("never");
    // 1 of 3 enabled sources is up; the disabled one is listed last.
    expect(screen.getByText("1/3 up")).toBeInTheDocument();
    expect(screen.getAllByRole("listitem").at(-1)).toHaveAttribute("data-testid", "source-adsb-exchange");
  });
});

describe("TrackDetails", () => {
  const get = (label: string) => screen.getByText(label).nextElementSibling;

  it("formats units for an aircraft", () => {
    render(
      <TrackDetails track={makeTrack()} now={NOW} historyStatus="ready" historyPoints={12} onClose={vi.fn()} />,
    );
    expect(screen.getByRole("heading", { name: "SWA1234" })).toBeInTheDocument();
    expect(get("Track ID")).toHaveTextContent("a1b2c3");
    expect(get("Source")).toHaveTextContent("opensky");
    expect(get("Altitude")).toHaveTextContent("10,000 ft · 3,048 m");
    expect(get("Speed")).toHaveTextContent("250 kt");
    expect(get("Heading")).toHaveTextContent("271° W");
    expect(get("Last seen")).toHaveTextContent("10s ago");
    expect(screen.getByText(/12 pts/)).toBeInTheDocument();
  });

  it("handles a vessel with no altitude or callsign and marks it stale", () => {
    render(
      <TrackDetails
        track={makeTrack({ kind: "vessel", track_key: "vessel:367000001", entity_id: "367000001", callsign: null, altitude_m: null, stale: true })}
        now={NOW}
        historyStatus="loading"
        historyPoints={0}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("heading", { name: "367000001" })).toBeInTheDocument();
    expect(get("Altitude")).toHaveTextContent("—");
    expect(screen.getByText("stale")).toBeInTheDocument();
    expect(screen.getByText(/Loading track history/)).toBeInTheDocument();
  });
});

describe("ConnectionBanner", () => {
  it("is hidden while open", () => {
    const { container } = render(
      <ConnectionBanner connection={{ status: "open", attempt: 0, retryAt: null }} now={NOW} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("shows a retry countdown while reconnecting", () => {
    render(
      <ConnectionBanner connection={{ status: "reconnecting", attempt: 3, retryAt: NOW + 3200 }} now={NOW} />,
    );
    expect(screen.getByRole("status")).toHaveTextContent("retrying in 4s (attempt 3)");
  });
});

describe("TopBar connection pill", () => {
  const counts = { aircraft: 1, vessel: 2 };
  const open = { status: "open", attempt: 0, retryAt: null } as const;
  const pill = (c: HTMLElement) => c.querySelector(".conn-pill");

  it("says Live only for a real live feed", () => {
    const { container } = render(<TopBar connection={open} counts={counts} alertCount={0} now={NOW} />);
    expect(pill(container)).toHaveTextContent("Live");
    expect(pill(container)).toHaveClass("conn-pill--open");
  });

  it("says Replay, without the live styling, for the recorded demo", () => {
    const { container } = render(
      <TopBar connection={open} counts={counts} alertCount={0} now={NOW} feedLabel="Replay" />,
    );
    expect(pill(container)).toHaveTextContent("Replay");
    expect(pill(container)).not.toHaveTextContent("Live");
    expect(pill(container)).toHaveClass("conn-pill--replay");
  });

  it("still reports a lost connection in replay mode", () => {
    const { container } = render(
      <TopBar
        connection={{ status: "reconnecting", attempt: 1, retryAt: null }}
        counts={counts}
        alertCount={0}
        now={NOW}
        feedLabel="Replay"
      />,
    );
    expect(pill(container)).toHaveTextContent("Reconnecting");
  });
});

describe("GeofencePanel editor", () => {
  const props = {
    geofences: [],
    drawing: true,
    error: null,
    onStartDrawing: vi.fn(),
    onUndoVertex: vi.fn(),
    onCancelDrawing: vi.fn(),
    onDelete: vi.fn(),
    onFocus: vi.fn(),
  };

  it("enables Save only with >= 3 vertices and a name, then posts the body", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const draft: [number, number][] = [[-97, 27], [-96, 27], [-96, 28]];
    const { rerender } = render(<GeofencePanel {...props} draft={draft.slice(0, 2)} onSave={onSave} />);
    const save = screen.getByRole("button", { name: "Save" });
    fireEvent.change(screen.getByLabelText("Geofence name"), { target: { value: " Port " } });
    expect(save).toBeDisabled();

    rerender(<GeofencePanel {...props} draft={draft} onSave={onSave} />);
    fireEvent.click(screen.getByLabelText("Aircraft"));
    expect(save).toBeEnabled();
    fireEvent.click(save);
    expect(onSave).toHaveBeenCalledWith({ name: "Port", kinds: ["vessel"], enabled: true, polygon: draft });
    await screen.findByRole("button", { name: "Save" });
  });
});
