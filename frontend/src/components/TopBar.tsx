import type { ConnectionState } from "../api/live";
import type { TrackKind } from "../api/types";
import { formatUtcTime } from "../lib/format";

interface Props {
  connection: ConnectionState;
  counts: Record<TrackKind, number>;
  alertCount: number;
  now: number;
  modeLabel?: string;
  /** Shown instead of "Live" while connected to a non-live feed (demo replay, mock). */
  feedLabel?: string;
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

export function TopBar({
  connection,
  counts,
  alertCount,
  now,
  modeLabel,
  feedLabel,
  view,
  onViewChange,
}: Props) {
  // Connected to a replay or mock feed: say so instead of claiming "Live".
  const replaying = connection.status === "open" && feedLabel !== undefined;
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
        <a
          className="repo-link"
          href="https://github.com/AustinOkuno/skywatch"
          target="_blank"
          rel="noreferrer"
          aria-label="Source on GitHub"
        >
          <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
            <path
              fill="currentColor"
              d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z"
            />
          </svg>
          <span className="repo-link__text">Source</span>
        </a>
        <span className={`conn-pill conn-pill--${replaying ? "replay" : connection.status}`}>
          <span className="conn-pill__dot" aria-hidden="true" />
          {replaying ? feedLabel : CONN_LABEL[connection.status]}
        </span>
        <time className="clock mono" aria-label="UTC time">
          {formatUtcTime(now)}
        </time>
      </div>
    </header>
  );
}
