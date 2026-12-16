import { StrictMode, useCallback, useRef, useState, useSyncExternalStore } from "react";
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
  // status() reads the wall clock, so two calls in a row differ. Cache the
  // snapshot and refresh it only when the player notifies (each tick), or React
  // re-renders forever ("getSnapshot should be cached").
  const cache = useRef<string | null>(null);
  const subscribe = useCallback(
    (fn: () => void) =>
      player.subscribe(() => {
        cache.current = JSON.stringify(player.status());
        fn();
      }),
    [player],
  );
  const snap = useSyncExternalStore(subscribe, () => {
    cache.current ??= JSON.stringify(player.status());
    return cache.current;
  });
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

const INTRO_KEY = "skywatch.demo.intro.dismissed";

function introDismissed(): boolean {
  try {
    return window.localStorage.getItem(INTRO_KEY) === "1";
  } catch {
    return false;
  }
}

/** First-visit card: what the demo is, what is real, and what to try. */
export function DemoIntro() {
  const [open, setOpen] = useState(() => !introDismissed());
  if (!open) {
    return (
      <button type="button" className="demo-intro-reopen" onClick={() => setOpen(true)}>
        About this demo
      </button>
    );
  }
  const close = () => {
    try {
      window.localStorage.setItem(INTRO_KEY, "1");
    } catch {
      // Private mode: the card just comes back next visit.
    }
    setOpen(false);
  };
  return (
    <section className="demo-intro" aria-labelledby="demo-intro-title">
      <button type="button" className="demo-intro__close" aria-label="Close" onClick={close}>
        ×
      </button>
      <h2 id="demo-intro-title">Real-time aircraft and ship tracking for Texas</h2>
      <p>
        This page replays 20 minutes of the real SkyWatch backend&apos;s output (OpenSky / ADS-B and
        AIS parsers, dedupe, geofences, integrity checks) in your browser.{" "}
        <b>Ships are recorded real traffic</b>: U.S. Coast Guard AIS reports for 30 Sep 2026,
        18:00&ndash;18:20 UTC (
        <a href="https://marinecadastre.gov" target="_blank" rel="noreferrer">
          NOAA MarineCadastre
        </a>
        , public domain). Aircraft are simulated in OpenSky&apos;s wire format, because live OpenSky
        data may not be redistributed. Faults are injected on purpose and labelled.
      </p>
      <ul className="demo-intro__try">
        <li>
          <b>Click a plane or ship</b> for speed, altitude and its trail
        </li>
        <li>
          <b>Click an alert</b> to fly to it: spoofed formations, cloned IDs, impossible speeds
        </li>
        <li>
          <b>Draw a geofence</b> in the left panel, or open <b>System health</b>
        </li>
      </ul>
      <p className="demo-intro__stack">FastAPI · PostgreSQL · WebSockets · React · Leaflet</p>
      <div className="demo-intro__actions">
        <button type="button" className="btn btn--primary" onClick={close}>
          Explore the map
        </button>
        <a className="btn" href={REPO_URL} target="_blank" rel="noreferrer">
          Source on GitHub
        </a>
      </div>
    </section>
  );
}

export function mountDemoControls(player: DemoPlayer) {
  const el = document.createElement("div");
  el.id = "demo-controls";
  document.body.appendChild(el);
  createRoot(el).render(
    <StrictMode>
      <DemoIntro />
      <DemoControls player={player} />
    </StrictMode>,
  );
}
