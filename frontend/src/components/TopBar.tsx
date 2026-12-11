import type { ConnectionState } from "../api/live";
import type { TrackKind } from "../api/types";
import { formatUtcTime } from "../lib/format";

interface Props {
  connection: ConnectionState;
  counts: Record<TrackKind, number>;
  alertCount: number;
  now: number;
  modeLabel?: string;
  view?: AppView;
  onViewChange?: (view: AppView) => void;
}

export type AppView = "map" | "health";

const VIEWS: [AppView, string][] = [
  ["map", "Map"],
  ["health", "System health"],
];

const CONN_LABEL: Record<ConnectionState["status"], string> = {
  open: "Live",
  connecting: "Connecting",
  reconnecting: "Reconnecting",
};

export function TopBar({ connection, counts, alertCount, now, modeLabel, view, onViewChange }: Props) {
  return (
    <header className="topbar">
      <div className="brand">
        <svg className="brand__mark" viewBox="0 0 24 24" width="22" height="22" aria-hidden="true">
          <circle cx="12" cy="12" r="10" fill="none" stroke="currentColor" strokeWidth="1.5" />
          <circle cx="12" cy="12" r="5" fill="none" stroke="currentColor" strokeWidth="1" opacity=".6" />
          <path d="M12 12 L12 2 A10 10 0 0 1 21 8 Z" fill="currentColor" opacity=".45" />
        </svg>
        <h1>SkyWatch</h1>
        <span className="brand__sub">Texas air &amp; maritime picture</span>
        {modeLabel && <span className="badge badge--mode">{modeLabel}</span>}
      </div>
      {view && onViewChange && (
        <nav className="view-toggle" aria-label="View">
          {VIEWS.map(([v, label]) => (
            <button
              key={v}
              type="button"
              className={`view-toggle__btn${view === v ? " is-active" : ""}`}
              aria-pressed={view === v}
              onClick={() => onViewChange(v)}
            >
              {label}
            </button>
          ))}
        </nav>
      )}
      <dl className="stats">
        <div className="stat stat--aircraft">
          <dt>Aircraft</dt>
          <dd>{counts.aircraft}</dd>
        </div>
        <div className="stat stat--vessel">
          <dt>Vessels</dt>
          <dd>{counts.vessel}</dd>
        </div>
        <div className="stat stat--alerts">
          <dt>Alerts</dt>
          <dd>{alertCount}</dd>
        </div>
      </dl>
      <div className="topbar__right">
        <span className={`conn-pill conn-pill--${connection.status}`}>
          <span className="conn-pill__dot" aria-hidden="true" />
          {CONN_LABEL[connection.status]}
        </span>
        <time className="clock mono" aria-label="UTC time">
          {formatUtcTime(now)}
        </time>
      </div>
    </header>
  );
}
