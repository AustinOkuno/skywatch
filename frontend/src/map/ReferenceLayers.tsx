import { Pane, Polygon, Polyline } from "react-leaflet";
import type { LatLngTuple } from "leaflet";

// Simplified Texas border ([lat, lon]). Drawn under the tracks so the map keeps
// its context even when basemap tiles are unavailable (offline demo, tile outage).
// The pane sits below the tile pane (z 200), so loaded tiles simply cover it.
const TEXAS: LatLngTuple[] = [
  [36.5, -103.04], [36.5, -100.0], [34.56, -100.0], [34.37, -99.2], [34.15, -98.6],
  [33.88, -97.95], [33.85, -97.2], [33.85, -96.6], [33.93, -95.6], [33.8, -94.9],
  [33.64, -94.48], [33.55, -94.04], [32.0, -94.04], [31.6, -93.8], [31.18, -93.55],
  [30.6, -93.72], [30.07, -93.72], [29.69, -93.84], [29.55, -94.4], [29.35, -94.75],
  [29.15, -95.05], [28.88, -95.4], [28.6, -96.0], [28.3, -96.6], [27.95, -97.0],
  [27.5, -97.25], [26.9, -97.35], [26.07, -97.17], [25.95, -97.15], [25.88, -97.5],
  [26.1, -98.2], [26.25, -98.6], [26.45, -99.1], [27.0, -99.45], [27.5, -99.5],
  [28.2, -100.3], [28.9, -100.65], [29.77, -101.4], [29.8, -102.0], [29.77, -102.4],
  [29.65, -102.7], [29.0, -103.0], [28.97, -103.15], [29.15, -103.6], [29.35, -104.0],
  [29.65, -104.5], [30.1, -104.7], [30.65, -105.0], [31.08, -105.6], [31.47, -106.2],
  [31.78, -106.53], [32.0, -106.62], [32.0, -103.06],
];

const GRATICULE: LatLngTuple[][] = [];
for (let lat = 24; lat <= 38; lat += 2) GRATICULE.push([[lat, -110], [lat, -90]]);
for (let lon = -110; lon <= -90; lon += 2) GRATICULE.push([[22, lon], [40, lon]]);

export function ReferenceLayers() {
  return (
    <Pane name="reference" style={{ zIndex: 150 }}>
      {GRATICULE.map((line, i) => (
        <Polyline
          key={i}
          positions={line}
          interactive={false}
          pathOptions={{ color: "#1c2533", weight: 1 }}
        />
      ))}
      <Polygon
        positions={TEXAS}
        interactive={false}
        pathOptions={{ color: "#3b4b61", weight: 1.2, fillColor: "#121a24", fillOpacity: 0.55 }}
      />
    </Pane>
  );
}
