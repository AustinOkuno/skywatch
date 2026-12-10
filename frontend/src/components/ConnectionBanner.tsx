import type { ConnectionState } from "../api/live";

interface Props {
  connection: ConnectionState;
  now: number;
}

/** Shown over the map whenever the live feed is not open. */
export function ConnectionBanner({ connection, now }: Props) {
  if (connection.status === "open") return null;

  let text: string;
  if (connection.status === "connecting") {
    text = "Connecting to live feed…";
  } else if (connection.retryAt !== null && connection.retryAt > now) {
    const secs = Math.ceil((connection.retryAt - now) / 1000);
    text = `Live feed lost — retrying in ${secs}s (attempt ${connection.attempt})`;
  } else {
    text = `Live feed lost — reconnecting (attempt ${connection.attempt})`;
  }

  return (
    <div className={`conn-banner conn-banner--${connection.status}`} role="status">
      <span className="conn-banner__spinner" aria-hidden="true" />
      {text}
      {connection.status === "reconnecting" && (
        <span className="conn-banner__hint">Positions shown may be out of date</span>
      )}
    </div>
  );
}
