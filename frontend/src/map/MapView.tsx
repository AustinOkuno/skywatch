import { useEffect, useMemo, useState } from "react";
import {
  CircleMarker,
  MapContainer,
  Marker,
  Polygon,
  Polyline,
  TileLayer,
  Tooltip,
  useMap,
  useMapEvents,
} from "react-leaflet";
import type { LatLngTuple } from "leaflet";
import "leaflet/dist/leaflet.css";
import type { Geofence, HistoryPoint, LonLat, Track } from "../api/types";
import { labelBox, placeLabels } from "../lib/declutter";
import { isDimmed, OPENWATERS_ATTRIBUTION, trackLabel, usesOpenWaters } from "../lib/tracks";
import { trackIcon } from "./icons";
import { ReferenceLayers } from "./ReferenceLayers";

export interface FlyTarget {
  lat: number;
  lon: number;
  zoom: number;
  /** Bumped on every request so flying to the same place twice still works. */
  seq: number;
}

export interface MapViewProps {
  tracks: readonly Track[];
  selectedKey: string | null;
  onSelectTrack: (key: string | null) => void;
  history: readonly HistoryPoint[];
  geofences: readonly Geofence[];
  drawing: boolean;
  draft: readonly LonLat[];
  onAddVertex: (vertex: LonLat) => void;
  flyTo: FlyTarget | null;
  showLabels: boolean;
  now: number;
}

// Framed on the San Antonio–Houston–Corpus Christi triangle where most traffic is.
const TEXAS_CENTER: LatLngTuple = [29.0, -96.8];
const TEXAS_ZOOM = 7;
// OpenStreetMap's standard tiles: keyless, allowed for low-traffic sites with
// attribution and a Referer (https://operations.osmfoundation.org/policies/tiles/).
// CARTO stopped serving keyless raster tiles on 25 Sep 2026 (they now carry an
// "API KEY REQUIRED" watermark). The dark look is a CSS filter (.basemap).
export const TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
export const TILE_ATTRIBUTION =
  '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';

const toLatLng = ([lon, lat]: LonLat): LatLngTuple => [lat, lon];

function ClickHandler({
  drawing,
  onAddVertex,
  onSelectTrack,
}: Pick<MapViewProps, "drawing" | "onAddVertex" | "onSelectTrack">) {
  useMapEvents({
    click(e) {
      if (drawing) onAddVertex([e.latlng.lng, e.latlng.lat]);
      else onSelectTrack(null);
    },
  });
  return null;
}

function FlyController({ target }: { target: FlyTarget | null }) {
  const map = useMap();
  useEffect(() => {
    if (target) map.flyTo([target.lat, target.lon], target.zoom, { duration: 0.8 });
  }, [map, target]);
  return null;
}

function DrawCursor({ drawing }: { drawing: boolean }) {
  const map = useMap();
  useEffect(() => {
    const el = map.getContainer();
    el.classList.toggle("map--drawing", drawing);
    // Avoid zooming in when the user double-clicks while placing vertices.
    if (drawing) map.doubleClickZoom.disable();
    else map.doubleClickZoom.enable();
  }, [map, drawing]);
  return null;
}

/**
 * Track markers with decluttered labels: when two callsigns would overlap on
 * screen only the first is drawn (selected track first, then aircraft). Re-run
 * on every zoom/pan and position update.
 */
function TrackMarkers({
  tracks,
  selectedKey,
  showLabels,
  drawing,
  now,
  onSelectTrack,
}: Pick<MapViewProps, "tracks" | "selectedKey" | "showLabels" | "drawing" | "now" | "onSelectTrack">) {
  const map = useMap();
  const [viewSeq, setViewSeq] = useState(0);
  useMapEvents({
    zoomend: () => setViewSeq((n) => n + 1),
    moveend: () => setViewSeq((n) => n + 1),
    resize: () => setViewSeq((n) => n + 1),
  });

  const labelled = useMemo(() => {
    if (!showLabels) return new Set<string>();
    const rank = (t: Track) => (t.track_key === selectedKey ? 0 : t.kind === "aircraft" ? 1 : 2);
    const order = [...tracks].sort((a, b) => rank(a) - rank(b));
    const size = map.getSize();
    const boxes = order.flatMap((t) => {
      const p = map.latLngToContainerPoint([t.lat, t.lon]);
      if (p.x < -50 || p.y < -50 || p.x > size.x + 50 || p.y > size.y + 50) return [];
      return [labelBox(t.track_key, trackLabel(t), p.x, p.y)];
    });
    return placeLabels(boxes);
    // viewSeq: recompute after the map moves (the projection changes, not the inputs).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [map, tracks, selectedKey, showLabels, viewSeq]);

  return (
    <>
      {tracks.map((t) => {
        const isSelected = t.track_key === selectedKey;
        return (
          <Marker
            key={t.track_key}
            position={[t.lat, t.lon]}
            zIndexOffset={isSelected ? 1000 : 0}
            title={trackLabel(t)}
            icon={trackIcon({
              kind: t.kind,
              headingDeg: t.heading_deg,
              dimmed: isDimmed(t, now),
              selected: isSelected,
              label: isSelected || labelled.has(t.track_key) ? trackLabel(t) : null,
            })}
            eventHandlers={{
              click: () => {
                if (!drawing) onSelectTrack(t.track_key);
              },
            }}
            keyboard={false}
          />
        );
      })}
    </>
  );
}

/** Adds a data-source credit to Leaflet's attribution control while it applies. */
function DataAttribution({ text, show }: { text: string; show: boolean }) {
  const map = useMap();
  useEffect(() => {
    const control = map.attributionControl;
    if (!show || !control) return;
    control.addAttribution(text);
    return () => {
      control.removeAttribution(text);
    };
  }, [map, text, show]);
  return null;
}

/** All Leaflet rendering lives here so the rest of the UI is testable in jsdom. */
export default function MapView(props: MapViewProps) {
  const { tracks, selectedKey, history, geofences, drawing, draft, now, showLabels } = props;
  const selected = tracks.find((t) => t.track_key === selectedKey) ?? null;

  const trail = useMemo<LatLngTuple[]>(() => {
    const pts: LatLngTuple[] = history.map((p) => [p.lat, p.lon]);
    if (selected) pts.push([selected.lat, selected.lon]);
    return pts;
  }, [history, selected]);

  const draftLatLngs = draft.map(toLatLng);

  return (
    <MapContainer
      center={TEXAS_CENTER}
      zoom={TEXAS_ZOOM}
      minZoom={4}
      className="map"
      preferCanvas={false}
      worldCopyJump
    >
      <ReferenceLayers />
      <TileLayer
        url={TILE_URL}
        attribution={TILE_ATTRIBUTION}
        maxZoom={19}
        className="basemap"
        referrerPolicy="strict-origin-when-cross-origin"
      />
      <DataAttribution text={OPENWATERS_ATTRIBUTION} show={usesOpenWaters(tracks)} />
      <ClickHandler
        drawing={drawing}
        onAddVertex={props.onAddVertex}
        onSelectTrack={props.onSelectTrack}
      />
      <FlyController target={props.flyTo} />
      <DrawCursor drawing={drawing} />

      {geofences.map((g) => (
        <Polygon
          key={g.id}
          positions={g.polygon.map(toLatLng)}
          pathOptions={{
            className: "geofence-shape",
            color: g.enabled ? "#c084fc" : "#6b7280",
            weight: 1.5,
            dashArray: "6 4",
            fillOpacity: 0.08,
          }}
        >
          <Tooltip direction="center" className="geofence-tooltip">
            {g.name}
          </Tooltip>
        </Polygon>
      ))}

      {draft.length > 0 && (
        <>
          {draft.length >= 3 ? (
            <Polygon
              positions={draftLatLngs}
              pathOptions={{ color: "#facc15", weight: 2, dashArray: "4 4", fillOpacity: 0.12 }}
            />
          ) : (
            <Polyline positions={draftLatLngs} pathOptions={{ color: "#facc15", weight: 2 }} />
          )}
          {draftLatLngs.map((p, i) => (
            <CircleMarker
              key={i}
              center={p}
              radius={4}
              pathOptions={{ color: "#facc15", fillColor: "#111827", fillOpacity: 1, weight: 2 }}
            />
          ))}
        </>
      )}

      {selected && trail.length > 1 && (
        <Polyline
          positions={trail}
          pathOptions={{
            color: selected.kind === "aircraft" ? "#38bdf8" : "#34d399",
            weight: 2,
            opacity: 0.85,
          }}
        />
      )}

      <TrackMarkers
        tracks={tracks}
        selectedKey={selectedKey}
        showLabels={showLabels}
        drawing={drawing}
        now={now}
        onSelectTrack={props.onSelectTrack}
      />
    </MapContainer>
  );
}
