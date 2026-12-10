import { createApiClient, type ApiClient } from "./client";
import { createWebSocketTransport, defaultLiveUrl, type LiveTransport } from "./live";

/** Everything the UI needs from the server. Mock mode provides its own. */
export interface Backend {
  api: ApiClient;
  live: LiveTransport;
  /** Shown in the UI when not talking to the real backend. */
  label?: string;
}

export function createRealBackend(): Backend {
  return {
    api: createApiClient(),
    live: createWebSocketTransport(defaultLiveUrl()),
  };
}
