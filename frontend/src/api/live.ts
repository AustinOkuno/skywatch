import { useEffect, useReducer, useState } from "react";
import type { ApiClient } from "./client";
import type { Alert, LiveMessage, SourceHealth, Track } from "./types";

// ---------------------------------------------------------------------------
// State + pure reducer
// ---------------------------------------------------------------------------

export const MAX_ALERTS = 200;

export interface LiveState {
  tracks: Readonly<Record<string, Track>>;
  /** Newest first, capped at MAX_ALERTS. */
  alerts: readonly Alert[];
  sources: Readonly<Record<string, SourceHealth>>;
}

export const initialLiveState: LiveState = { tracks: {}, alerts: [], sources: {} };

/** Server messages plus local actions for REST-loaded data. */
export type LiveAction =
  | LiveMessage
  | { type: "alerts_loaded"; alerts: Alert[] }
  | { type: "sources_loaded"; sources: SourceHealth[] };

function timeOf(iso: string): number {
  return Date.parse(iso);
}

/** True if `incoming` is not older than `current` (unparseable times are accepted). */
function isNotOlder(incoming: Track, current: Track | undefined): boolean {
  if (!current) return true;
  const a = timeOf(incoming.observed_at);
  const b = timeOf(current.observed_at);
  if (Number.isNaN(a) || Number.isNaN(b)) return true;
  return a >= b;
}

function mergeAlerts(existing: readonly Alert[], added: readonly Alert[]): Alert[] {
  const byId = new Map<number, Alert>();
  for (const a of existing) byId.set(a.id, a);
  for (const a of added) byId.set(a.id, a);
  return [...byId.values()]
    .sort((x, y) => timeOf(y.created_at) - timeOf(x.created_at) || y.id - x.id)
    .slice(0, MAX_ALERTS);
}

/**
 * Applies one server message (or local action) to the live state. Pure, so it
 * can be unit tested and replayed. Updates older than the track's current
 * `observed_at` are ignored so a late message can't move a marker backwards.
 */
export function liveReducer(state: LiveState, action: LiveAction): LiveState {
  switch (action.type) {
    case "snapshot": {
      // A snapshot is authoritative (sent after every (re)connect), so it
      // replaces the track set rather than merging into it.
      const tracks: Record<string, Track> = {};
      for (const t of action.tracks) {
        if (isNotOlder(t, tracks[t.track_key])) tracks[t.track_key] = t;
      }
      return { ...state, tracks };
    }
    case "track": {
      const t = action.track;
      if (!isNotOlder(t, state.tracks[t.track_key])) return state;
      return { ...state, tracks: { ...state.tracks, [t.track_key]: t } };
    }
    case "remove": {
      if (!(action.track_key in state.tracks)) return state;
      const tracks = { ...state.tracks };
      delete tracks[action.track_key];
      return { ...state, tracks };
    }
    case "alert":
      return { ...state, alerts: mergeAlerts(state.alerts, [action.alert]) };
    case "alerts_loaded":
      return { ...state, alerts: mergeAlerts(state.alerts, action.alerts) };
    case "source":
      return {
        ...state,
        sources: { ...state.sources, [action.source.name]: action.source },
      };
    case "sources_loaded": {
      const sources = { ...state.sources };
      for (const s of action.sources) sources[s.name] = s;
      return { ...state, sources };
    }
    default:
      return state;
  }
}

const MESSAGE_TYPES = new Set(["snapshot", "track", "remove", "alert", "source"]);

/** Parses a raw WebSocket frame; returns null for anything malformed. */
export function parseLiveMessage(raw: unknown): LiveMessage | null {
  if (typeof raw !== "string") return null;
  let data: unknown;
  try {
    data = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!data || typeof data !== "object") return null;
  const type = (data as { type?: unknown }).type;
  if (typeof type !== "string" || !MESSAGE_TYPES.has(type)) return null;
  return data as LiveMessage;
}

// ---------------------------------------------------------------------------
// Reconnect backoff
// ---------------------------------------------------------------------------

export interface BackoffOptions {
  baseMs: number;
  maxMs: number;
  /** Returns [0, 1). Full jitter keeps clients from reconnecting in lockstep. */
  random: () => number;
}

export const DEFAULT_BACKOFF: BackoffOptions = {
  baseMs: 1000,
  maxMs: 30_000,
  random: Math.random,
};

/**
 * Delay before reconnect attempt `attempt` (0-based): base * 2^attempt capped
 * at maxMs, then scaled into [50%, 100%] of that by jitter.
 */
export function backoffDelay(attempt: number, opts: BackoffOptions = DEFAULT_BACKOFF): number {
  const ceiling = Math.min(opts.maxMs, opts.baseMs * 2 ** Math.max(0, attempt));
  return Math.round(ceiling * (0.5 + 0.5 * opts.random()));
}

// ---------------------------------------------------------------------------
// Transport: anything that delivers LiveMessages and connection status.
// The real one is a WebSocket; mock mode swaps in an in-browser generator.
// ---------------------------------------------------------------------------

export type ConnectionStatus = "connecting" | "open" | "reconnecting";

export interface ConnectionState {
  status: ConnectionStatus;
  /** Consecutive failed attempts since the last successful open. */
  attempt: number;
  /** Epoch ms of the next reconnect attempt while waiting, else null. */
  retryAt: number | null;
}

export interface LiveHandlers {
  onMessage(message: LiveMessage): void;
  onStatus(state: ConnectionState): void;
}

/** Starts delivering messages; returns a function that stops for good. */
export type LiveTransport = (handlers: LiveHandlers) => () => void;

export function defaultLiveUrl(loc: Location = window.location): string {
  const scheme = loc.protocol === "https:" ? "wss" : "ws";
  return `${scheme}://${loc.host}/ws/live`;
}

export interface WebSocketTransportOptions {
  WebSocketImpl?: typeof WebSocket;
  backoff?: BackoffOptions;
  now?: () => number;
}

export function createWebSocketTransport(
  url: string,
  opts: WebSocketTransportOptions = {},
): LiveTransport {
  const WS = opts.WebSocketImpl ?? WebSocket;
  const backoff = opts.backoff ?? DEFAULT_BACKOFF;
  const now = opts.now ?? Date.now;

  return (handlers) => {
    let socket: WebSocket | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;
    let stopped = false;

    const connect = () => {
      handlers.onStatus({
        status: attempt === 0 ? "connecting" : "reconnecting",
        attempt,
        retryAt: null,
      });
      const ws = new WS(url);
      socket = ws;
      ws.onopen = () => {
        attempt = 0;
        handlers.onStatus({ status: "open", attempt: 0, retryAt: null });
      };
      ws.onmessage = (event: MessageEvent) => {
        const message = parseLiveMessage(event.data);
        if (message) handlers.onMessage(message);
      };
      // `error` is always followed by `close`, so reconnect logic lives here only.
      ws.onclose = () => {
        if (stopped || socket !== ws) return;
        socket = null;
        const delay = backoffDelay(attempt, backoff);
        attempt += 1;
        handlers.onStatus({ status: "reconnecting", attempt, retryAt: now() + delay });
        timer = setTimeout(connect, delay);
      };
    };

    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      socket?.close();
      socket = null;
    };
  };
}

// ---------------------------------------------------------------------------
// React hook
// ---------------------------------------------------------------------------

export interface LiveData extends LiveState {
  connection: ConnectionState;
}

/**
 * Subscribes to the live transport and keeps state in a reducer. Alerts and
 * source health are also fetched over REST whenever the feed (re)opens,
 * because the socket only pushes changes for those.
 */
export function useLiveData(transport: LiveTransport, api: ApiClient): LiveData {
  const [state, dispatch] = useReducer(liveReducer, initialLiveState);
  const [connection, setConnection] = useState<ConnectionState>({
    status: "connecting",
    attempt: 0,
    retryAt: null,
  });

  useEffect(() => {
    let active = true;
    const loadRest = () => {
      api
        .getAlerts(100)
        .then((alerts) => active && dispatch({ type: "alerts_loaded", alerts }))
        .catch(() => undefined);
      api
        .getSources()
        .then((sources) => active && dispatch({ type: "sources_loaded", sources }))
        .catch(() => undefined);
    };
    const stop = transport({
      onMessage: (message) => {
        if (active) dispatch(message);
      },
      onStatus: (next) => {
        if (!active) return;
        setConnection(next);
        if (next.status === "open") loadRest();
      },
    });
    return () => {
      active = false;
      stop();
    };
  }, [transport, api]);

  return { ...state, connection };
}
