import { createApiClient, type ApiClient } from "./client";
import { createWebSocketTransport, defaultLiveUrl, type LiveTransport } from "./live";

/** Everything the UI needs from the server. Mock mode provides its own. */
export interface Backend {
  api: ApiClient;
  live: LiveTransport;
  /** Shown in the UI when not talking to the real backend. */
  label?: string;
  /**
   * Replaces "Live" on the connection pill when the data is not a live feed
   * (demo replay, mock data), so the UI never claims live data it doesn't have.
   */
  feedLabel?: string;
}

export function createRealBackend(): Backend {
  return {
    api: createApiClient(),
    live: createWebSocketTransport(defaultLiveUrl()),
  };
}
