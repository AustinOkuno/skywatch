import type {
  Alert,
  Geofence,
  HealthSummary,
  HistoryPoint,
  NewGeofence,
  SourceHealth,
  Track,
  TrackKind,
} from "./types";

/** Thrown for any non-2xx response. `body` is the parsed JSON (or text) if any. */
export class ApiError extends Error {
  readonly status: number;
  readonly body: unknown;

  constructor(status: number, statusText: string, body: unknown, path: string) {
    super(`${status} ${statusText} for ${path}${detailOf(body)}`);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }
}

function detailOf(body: unknown): string {
  // FastAPI errors look like {"detail": "..."}.
  if (body && typeof body === "object" && "detail" in body) {
    const detail = (body as { detail: unknown }).detail;
    return `: ${typeof detail === "string" ? detail : JSON.stringify(detail)}`;
  }
  return "";
}

export interface ApiClient {
  getTracks(kind?: TrackKind): Promise<Track[]>;
  getTrackHistory(trackKey: string, minutes?: number): Promise<HistoryPoint[]>;
  getGeofences(): Promise<Geofence[]>;
  createGeofence(geofence: NewGeofence): Promise<Geofence>;
  deleteGeofence(id: number): Promise<void>;
  getAlerts(limit?: number): Promise<Alert[]>;
  getSources(): Promise<SourceHealth[]>;
  getHealthSummary(): Promise<HealthSummary>;
}

type FetchFn = (input: string, init?: RequestInit) => Promise<Response>;

async function readBody(res: Response): Promise<unknown> {
  const text = await res.text();
  if (!text) return undefined;
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return text;
  }
}

/**
 * Typed wrappers for the REST endpoints in docs/API.md.
 * `fetchFn` is injectable so tests can pass a mock.
 */
export function createApiClient(
  // Wrapped so `fetch` is never called detached from `window` ("Illegal invocation").
  fetchFn: FetchFn = (input, init) => fetch(input, init),
  baseUrl = "",
): ApiClient {
  async function request<T>(path: string, init?: RequestInit): Promise<T> {
    const res = await fetchFn(`${baseUrl}${path}`, {
      ...init,
      headers: { Accept: "application/json", ...init?.headers },
    });
    const body = await readBody(res);
    if (!res.ok) throw new ApiError(res.status, res.statusText, body, path);
    return body as T;
  }

  return {
    getTracks: (kind) =>
      request<Track[]>(kind ? `/api/tracks?kind=${kind}` : "/api/tracks"),
    getTrackHistory: (trackKey, minutes = 30) =>
      request<HistoryPoint[]>(
        `/api/tracks/${encodeURIComponent(trackKey)}/history?minutes=${minutes}`,
      ),
    getGeofences: () => request<Geofence[]>("/api/geofences"),
    createGeofence: (geofence) =>
      request<Geofence>("/api/geofences", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(geofence),
      }),
    deleteGeofence: async (id) => {
      await request<unknown>(`/api/geofences/${id}`, { method: "DELETE" });
    },
    getAlerts: (limit = 100) => request<Alert[]>(`/api/alerts?limit=${limit}`),
    getSources: () => request<SourceHealth[]>("/api/sources"),
    getHealthSummary: () => request<HealthSummary>("/api/health/summary"),
  };
}
