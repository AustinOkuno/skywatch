import type { Track } from "../api/types";
import {
  formatAgo,
  formatAltitude,
  formatCoord,
  formatHeading,
  formatSpeedKt,
} from "../lib/format";
import { isDimmed, trackLabel } from "../lib/tracks";

interface Props {
  track: Track;
  now: number;
  historyStatus: "loading" | "ready" | "error";
  historyPoints: number;
  onClose: () => void;
}

export function TrackDetails({ track, now, historyStatus, historyPoints, onClose }: Props) {
  const alt = formatAltitude(track.altitude_m);
  const dim = isDimmed(track, now);
  const rows: [string, string][] = [
    ["Track ID", track.entity_id],
    ["Source", track.source],
    ["Altitude", track.altitude_m === null ? alt.ft : `${alt.ft} · ${alt.m}`],
    ["Speed", formatSpeedKt(track.speed_mps)],
    ["Heading", formatHeading(track.heading_deg)],
    ["Position", formatCoord(track.lat, track.lon)],
    ["Last seen", formatAgo(track.observed_at, now)],
  ];
  const historyText =
    historyStatus === "loading"
      ? "Loading track history…"
      : historyStatus === "error"
        ? "History unavailable"
        : `${historyPoints} pts · 30 min trail`;

  return (
    <section className={`details details--${track.kind}`} aria-label="Track details">
      <header className="details__header">
        <span className={`details__kind details__kind--${track.kind}`}>{track.kind}</span>
        <h2 className="details__title">{trackLabel(track)}</h2>
        {dim && <span className="badge badge--stale">stale</span>}
        <button type="button" className="icon-btn" onClick={onClose} aria-label="Close details">
          ×
        </button>
      </header>
      <dl className="details__grid">
        {rows.map(([label, value]) => (
          <div key={label} className="details__row">
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      <p className="details__footer mono">
        {track.track_key} · {historyText}
      </p>
    </section>
  );
}
