import { StrictMode, useSyncExternalStore } from "react";
import { createRoot } from "react-dom/client";
import { SPEEDS } from "./playback";
import type { DemoPlayer } from "./demoBackend";
import "./demo.css";

export const REPO_URL = "https://github.com/AustinOkuno/skywatch";

function clock(startIso: string, offsetS: number): string {
  const ms = Date.parse(startIso) + offsetS * 1000;
  return Number.isNaN(ms) ? "" : new Date(ms).toISOString().slice(11, 19);
}

function mmss(s: number): string {
  const total = Math.floor(s);
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

/** Floating "DEMO" badge with playback speed, shown only in the demo build. */
export function DemoControls({ player }: { player: DemoPlayer }) {
  // Snapshot as a string so useSyncExternalStore sees a stable value between ticks.
  const snap = useSyncExternalStore(
    (fn) => player.subscribe(fn),
    () => JSON.stringify(player.status()),
  );
  const status = JSON.parse(snap) as ReturnType<DemoPlayer["status"]>;
  const pct = Math.min(100, (status.offsetS / status.durationS) * 100);
  const faults = player.timeline.meta.faults;

  return (
    <div className="demo-bar" role="region" aria-label="Demo playback">
      <a className="demo-bar__badge" href={REPO_URL} target="_blank" rel="noreferrer">
        DEMO — replaying recorded data
      </a>
      <span className="demo-bar__time mono" title="Recording time (UTC)">
        {clock(status.start, status.offsetS)} UTC · {mmss(status.offsetS)} / {mmss(status.durationS)}
        {status.loop > 0 && ` · loop ${status.loop + 1}`}
      </span>
      <span className="demo-bar__progress" aria-hidden="true">
        <span style={{ width: `${pct}%` }} />
      </span>
      <span className="demo-bar__speeds" role="group" aria-label="Playback speed">
        {SPEEDS.map((s) => (
          <button
            key={s}
            type="button"
            className={s === status.speed ? "is-active" : undefined}
            aria-pressed={s === status.speed}
            onClick={() => player.setSpeed(s)}
          >
            {s}×
          </button>
        ))}
      </span>
      {faults && (
        <span className="demo-bar__note" title={faults.note}>
          incl. injected faults for demonstration
        </span>
      )}
    </div>
  );
}

export function mountDemoControls(player: DemoPlayer) {
  const el = document.createElement("div");
  el.id = "demo-controls";
  document.body.appendChild(el);
  createRoot(el).render(
    <StrictMode>
      <DemoControls player={player} />
    </StrictMode>,
  );
}
