import type { Alert, AlertType } from "../api/types";
import { formatAgo, formatUtcTime } from "../lib/format";
import { Panel } from "./Panel";

interface Props {
  alerts: readonly Alert[];
  now: number;
  onSelect: (alert: Alert) => void;
}

const TYPE_LABEL: Record<AlertType, string> = {
  geofence_enter: "Geofence entry",
  geofence_exit: "Geofence exit",
  integrity: "Integrity",
};

export function AlertsFeed({ alerts, now, onSelect }: Props) {
  // Sort defensively: the reducer keeps newest-first, but REST and WS can interleave.
  const sorted = [...alerts].sort(
    (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at) || b.id - a.id,
  );
  const critical = sorted.filter((a) => a.severity === "critical").length;

  return (
    <Panel
      title="Alerts"
      className="panel--grow"
      meta={
        <>
          {critical > 0 && <span className="badge badge--critical">{critical} critical</span>}
          <span>{sorted.length}</span>
        </>
      }
    >
      {sorted.length === 0 ? (
        <p className="empty">No alerts</p>
      ) : (
        <ol className="alerts" aria-label="Alerts, newest first">
          {sorted.map((alert) => (
            <li key={alert.id}>
              <button
                type="button"
                className={`alert alert--${alert.severity}`}
                onClick={() => onSelect(alert)}
                title="Fly to alert location"
              >
                <span className="alert__top">
                  <span className="alert__severity">{alert.severity}</span>
                  <span className="alert__type">
                    {TYPE_LABEL[alert.type]}
                    {alert.rule ? ` · ${alert.rule.replaceAll("_", " ")}` : ""}
                  </span>
                  <time className="alert__time" dateTime={alert.created_at}>
                    {formatUtcTime(alert.created_at)}
                  </time>
                </span>
                <span className="alert__message">{alert.message}</span>
                <span className="alert__bottom">
                  <span className="mono">{alert.track_key}</span>
                  <span>{formatAgo(alert.created_at, now)}</span>
                </span>
              </button>
            </li>
          ))}
        </ol>
      )}
    </Panel>
  );
}
