import L from "leaflet";
import type { TrackKind } from "../api/types";

// Both shapes point north (up) in a 24x24 viewBox; the wrapper is rotated by heading.
const AIRCRAFT_PATH =
  "M12 1.5c.9 0 1.4 1 1.4 2.2v5.4l8 4.8v2.2l-8-2.5v4.6l2.3 1.8v1.7L12 20.6l-3.7 1.1V20l2.3-1.8v-4.6l-8 2.5v-2.2l8-4.8V3.7c0-1.2.5-2.2 1.4-2.2z";
const VESSEL_PATH = "M12 1.5 17 8.5V20a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2V8.5z";
const VESSEL_BRIDGE =
  '<rect x="9.5" y="12" width="5" height="4" rx=".6" class="trk__detail"/>';

const ESCAPES: Record<string, string> = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

/** divIcon html is raw HTML; callsigns come from external feeds, so escape them. */
export function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (c) => ESCAPES[c] ?? c);
}

export interface TrackIconOptions {
  kind: TrackKind;
  headingDeg: number | null;
  dimmed: boolean;
  selected: boolean;
  label: string | null;
}

export function trackIconHtml({
  kind: rawKind,
  headingDeg,
  dimmed,
  selected,
  label,
}: TrackIconOptions) {
  // Everything below lands in innerHTML: never interpolate an unchecked server value.
  const kind: TrackKind = rawKind === "vessel" ? "vessel" : "aircraft";
  const rotation = Number.isFinite(headingDeg)
    ? Math.round(headingDeg as number)
    : 0;
  const shape =
    kind === "aircraft"
      ? `<path d="${AIRCRAFT_PATH}"/>`
      : `<path d="${VESSEL_PATH}"/>${VESSEL_BRIDGE}`;
  const classes = [
    "trk",
    `trk--${kind}`,
    dimmed ? "trk--dim" : "",
    selected ? "trk--selected" : "",
    headingDeg === null ? "trk--noheading" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const labelHtml = label
    ? `<span class="trk__label">${escapeHtml(label)}</span>`
    : "";
  return (
    `<div class="${classes}">` +
    `<div class="trk__glyph" style="transform:rotate(${rotation}deg)">` +
    `<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true">${shape}</svg>` +
    `</div>${labelHtml}</div>`
  );
}

// Icons are cached by their HTML so react-leaflet doesn't swap the DOM node on
// every position update (it only calls setIcon when the icon object changes).
const cache = new Map<string, L.DivIcon>();
const MAX_CACHE = 5000;

export function trackIcon(options: TrackIconOptions): L.DivIcon {
  // Quantize heading to 2° to keep the cache small without visible jitter.
  const quantized =
    options.headingDeg === null
      ? null
      : (Math.round(options.headingDeg / 2) * 2) % 360;
  const html = trackIconHtml({ ...options, headingDeg: quantized });
  let icon = cache.get(html);
  if (!icon) {
    if (cache.size >= MAX_CACHE) cache.clear();
    icon = L.divIcon({
      html,
      className: "trk-icon",
      iconSize: [28, 28],
      iconAnchor: [14, 14],
    });
    cache.set(html, icon);
  }
  return icon;
}
