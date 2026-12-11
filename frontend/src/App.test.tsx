import { act, fireEvent, render, screen } from "@testing-library/react";
import App from "./App";
import type { Backend } from "./api/backend";
import type { ApiClient } from "./api/client";
import type { LiveHandlers } from "./api/live";
import { makeAlert, makeHealthSummary, makeSource, makeTrack } from "./test/fixtures";

// Leaflet doesn't render meaningfully in jsdom; replace the map with a stub
// that exposes the props we care about.
vi.mock("./map/MapView", () => ({
  default: (props: { tracks: { track_key: string }[]; onSelectTrack: (k: string) => void }) => (
    <div data-testid="map">
      {props.tracks.map((t) => (
        <button key={t.track_key} onClick={() => props.onSelectTrack(t.track_key)}>
          marker {t.track_key}
        </button>
      ))}
    </div>
  ),
}));

function fakeBackend() {
  let handlers: LiveHandlers | undefined;
  const api: ApiClient = {
    getTracks: vi.fn().mockResolvedValue([]),
    getTrackHistory: vi.fn().mockResolvedValue([]),
    getGeofences: vi.fn().mockResolvedValue([]),
    createGeofence: vi.fn(),
    deleteGeofence: vi.fn(),
    getAlerts: vi.fn().mockResolvedValue([makeAlert()]),
    getSources: vi.fn().mockResolvedValue([makeSource()]),
    getHealthSummary: vi.fn(() => Promise.resolve(makeHealthSummary())),
  };
  const backend: Backend = {
    api,
    live: (h) => {
      handlers = h;
      return () => undefined;
    },
  };
  return { backend, api, push: () => handlers! };
}

test("wires live data into the map, sidebars and banner", async () => {
  const { backend, api, push } = fakeBackend();
  render(<App backend={backend} />);
  expect(screen.getByRole("heading", { name: "SkyWatch" })).toBeInTheDocument();

  act(() => push().onStatus({ status: "reconnecting", attempt: 2, retryAt: null }));
  expect(screen.getByRole("status")).toHaveTextContent("Live feed lost");

  act(() => {
    push().onStatus({ status: "open", attempt: 0, retryAt: null });
    push().onMessage({ type: "snapshot", tracks: [makeTrack(), makeTrack({ track_key: "vessel:1", kind: "vessel", entity_id: "1", callsign: "MV ONE" })] });
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(await screen.findByText("MV EXAMPLE entered Port of Corpus Christi")).toBeInTheDocument();
  expect(await screen.findByTestId("source-opensky")).toBeInTheDocument();

  // Filtering removes vessels from the map.
  fireEvent.click(screen.getByRole("checkbox", { name: /vessels/i }));
  expect(screen.queryByText("marker vessel:1")).not.toBeInTheDocument();

  // Selecting a marker shows details and fetches history.
  fireEvent.click(screen.getByText("marker aircraft:a1b2c3"));
  expect(screen.getByRole("heading", { name: "SWA1234" })).toBeInTheDocument();
  expect(api.getTrackHistory).toHaveBeenCalledWith("aircraft:a1b2c3", 30);
});

test("toggles to the system health view, polls only while it is shown", async () => {
  const { backend, api } = fakeBackend();
  render(<App backend={backend} />);
  expect(api.getHealthSummary).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "System health" }));
  expect(screen.getByRole("button", { name: "System health" })).toHaveAttribute("aria-pressed", "true");
  expect(await screen.findByTestId("health-overall")).toHaveTextContent("Healthy");
  expect(api.getHealthSummary).toHaveBeenCalledTimes(1);
  expect(window.location.hash).toBe("#health");

  fireEvent.click(screen.getByRole("button", { name: "Map" }));
  expect(screen.queryByTestId("health-overall")).not.toBeInTheDocument();
  expect(window.location.hash).toBe("");
  expect(screen.getByTestId("map")).toBeInTheDocument();
});

test("switches view when the URL hash changes", async () => {
  const { backend } = fakeBackend();
  render(<App backend={backend} />);
  act(() => {
    window.location.hash = "#health";
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  });
  expect(screen.getByRole("button", { name: "System health" })).toHaveAttribute("aria-pressed", "true");
  act(() => {
    window.location.hash = "";
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  });
  expect(screen.getByRole("button", { name: "Map" })).toHaveAttribute("aria-pressed", "true");
});
