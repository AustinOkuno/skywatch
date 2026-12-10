import type { SourceHealth, SourceStatus } from "../api/types";
import { formatAgo } from "../lib/format";
import { Panel } from "./Panel";

interface Props {
  sources: readonly SourceHealth[];
  now: number;
}

const STATUS_LABEL: Record<SourceStatus, string> = {
  connected: "Connected",
  reconnecting: "Reconnecting",
  down: "Down",
  disabled: "Disabled",
};

const int = new Intl.NumberFormat("en-US");

export function SourceHealthPanel({ sources, now }: Props) {
  // Disabled sources sink to the bottom; the rest stay in stable name order.
  const sorted = [...sources].sort(
    (a, b) =>
      Number(a.status === "disabled") - Number(b.status === "disabled") ||
      a.name.localeCompare(b.name),
  );
  const healthy = sorted.filter((s) => s.status === "connected").length;
  const enabled = sorted.filter((s) => s.status !== "disabled").length;

  return (
    <Panel title="Sources" meta={`${healthy}/${enabled} up`}>
      {sorted.length === 0 ? (
        <p className="empty">No sources reporting</p>
      ) : (
        <ul className="sources">
          {sorted.map((s) => (
            <li key={s.name} className={`source source--${s.status}`} data-testid={`source-${s.name}`}>
              <span className="source__dot" aria-hidden="true" />
              <span className="source__name">{s.name}</span>
              <span className="source__status">{STATUS_LABEL[s.status]}</span>
              <span className="source__stats">
                <span title="Last message">{formatAgo(s.last_message_at, now)}</span>
                <span title="Messages received">{int.format(s.messages_total)} msgs</span>
                <span title="Reconnects">
                  {s.reconnects} reconnect{s.reconnects === 1 ? "" : "s"}
                </span>
              </span>
              {s.last_error && s.status !== "connected" && (
                <span className="source__error">{s.last_error}</span>
              )}
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}
