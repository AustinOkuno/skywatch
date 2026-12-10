import { useCallback, useMemo, useState } from "react";
import type { Backend } from "./api/backend";
import { useLiveData } from "./api/live";
import type { Alert, Geofence, LonLat, NewGeofence } from "./api/types";
import { AlertsFeed } from "./components/AlertsFeed";
import { ConnectionBanner } from "./components/ConnectionBanner";
import { FilterPanel } from "./components/FilterPanel";
import { GeofencePanel } from "./components/GeofencePanel";
import { SourceHealthPanel } from "./components/SourceHealthPanel";
import { TopBar } from "./components/TopBar";
import { TrackDetails } from "./components/TrackDetails";
import { useGeofences } from "./hooks/useGeofences";
import { useNow } from "./hooks/useNow";
import { useTrackHistory } from "./hooks/useTrackHistory";
import { countByKind, DEFAULT_FILTER, matchesFilter, type TrackFilter } from "./lib/tracks";
import MapView, { type FlyTarget } from "./map/MapView";

export default function App({ backend }: { backend: Backend }) {
  const { api, live } = backend;
  const data = useLiveData(live, api);
  const now = useNow(1000);

  const [filter, setFilter] = useState<TrackFilter>(DEFAULT_FILTER);
  const [showLabels, setShowLabels] = useState(true);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [flyTo, setFlyTo] = useState<FlyTarget | null>(null);
  const [drawing, setDrawing] = useState(false);
  const [draft, setDraft] = useState<LonLat[]>([]);

  const geofences = useGeofences(api, data.connection.status === "open");
  const history = useTrackHistory(api, selectedKey);

  const allTracks = useMemo(() => Object.values(data.tracks), [data.tracks]);
  const visible = useMemo(
    () => allTracks.filter((t) => matchesFilter(t, filter)),
    [allTracks, filter],
  );
  const total = useMemo(() => countByKind(allTracks), [allTracks]);
  const shown = useMemo(() => countByKind(visible), [visible]);
  const sources = useMemo(() => Object.values(data.sources), [data.sources]);
  const selected = selectedKey ? (data.tracks[selectedKey] ?? null) : null;

  const fly = useCallback((lat: number, lon: number, zoom: number) => {
    setFlyTo((prev) => ({ lat, lon, zoom, seq: (prev?.seq ?? 0) + 1 }));
  }, []);

  const onAlert = useCallback(
    (alert: Alert) => {
      fly(alert.lat, alert.lon, 10);
      setSelectedKey(alert.track_key);
    },
    [fly],
  );

  const onFocusGeofence = useCallback(
    (g: Geofence) => {
      const lats = g.polygon.map(([, lat]) => lat);
      const lons = g.polygon.map(([lon]) => lon);
      if (lats.length === 0) return;
      const lat = (Math.min(...lats) + Math.max(...lats)) / 2;
      const lon = (Math.min(...lons) + Math.max(...lons)) / 2;
      fly(lat, lon, 10);
    },
    [fly],
  );

  const stopDrawing = () => {
    setDrawing(false);
    setDraft([]);
  };

  const saveGeofence = async (body: NewGeofence) => {
    if (await geofences.create(body)) stopDrawing();
  };

  return (
    <div className="app">
      <TopBar
        connection={data.connection}
        counts={total}
        alertCount={data.alerts.length}
        now={now}
        modeLabel={backend.label}
      />
      <aside className="sidebar sidebar--left">
        <FilterPanel
          filter={filter}
          onChange={setFilter}
          shown={shown}
          total={total}
          showLabels={showLabels}
          onShowLabelsChange={setShowLabels}
        />
        <SourceHealthPanel sources={sources} now={now} />
        <GeofencePanel
          geofences={geofences.geofences}
          drawing={drawing}
          draft={draft}
          error={geofences.error}
          onStartDrawing={() => {
            setSelectedKey(null);
            setDrawing(true);
          }}
          onUndoVertex={() => setDraft((d) => d.slice(0, -1))}
          onCancelDrawing={stopDrawing}
          onSave={saveGeofence}
          onDelete={(id) => void geofences.remove(id)}
          onFocus={onFocusGeofence}
        />
      </aside>
      <main className="map-area">
        <MapView
          tracks={visible}
          selectedKey={selectedKey}
          onSelectTrack={setSelectedKey}
          history={history.points}
          geofences={geofences.geofences}
          drawing={drawing}
          draft={draft}
          onAddVertex={(v) => setDraft((d) => [...d, v])}
          flyTo={flyTo}
          showLabels={showLabels}
          now={now}
        />
        <ConnectionBanner connection={data.connection} now={now} />
        {drawing && (
          <div className="map-hint" role="note">
            Drawing geofence — click to add vertices, then name and save in the sidebar
          </div>
        )}
      </main>
      <aside className="sidebar sidebar--right">
        {selected ? (
          <TrackDetails
            track={selected}
            now={now}
            historyStatus={history.status}
            historyPoints={history.points.length}
            onClose={() => setSelectedKey(null)}
          />
        ) : selectedKey ? (
          <div className="details details--lost">
            <p>
              Track <span className="mono">{selectedKey}</span> is no longer live.
            </p>
            <button type="button" className="btn" onClick={() => setSelectedKey(null)}>
              Clear selection
            </button>
          </div>
        ) : (
          <div className="details details--empty">Select a track on the map for details</div>
        )}
        <AlertsFeed alerts={data.alerts} now={now} onSelect={onAlert} />
      </aside>
    </div>
  );
}
