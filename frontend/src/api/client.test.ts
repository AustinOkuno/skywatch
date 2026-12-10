import { makeTrack } from "../test/fixtures";
import { ApiError, createApiClient } from "./client";

function jsonResponse(body: unknown, status = 200) {
  return new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    statusText: status === 200 ? "OK" : status === 201 ? "Created" : "Error",
    headers: { "Content-Type": "application/json" },
  });
}

describe("api client", () => {
  it("GETs tracks with an optional kind filter", async () => {
    // A Response body can only be read once: build a fresh one per call.
    const fetchFn = vi.fn(() => Promise.resolve(jsonResponse([makeTrack()])));
    const api = createApiClient(fetchFn);
    const tracks = await api.getTracks("aircraft");
    expect(tracks[0]?.callsign).toBe("SWA1234");
    expect(fetchFn).toHaveBeenCalledWith("/api/tracks?kind=aircraft", expect.any(Object));
    await api.getTracks();
    expect(fetchFn).toHaveBeenLastCalledWith("/api/tracks", expect.any(Object));
  });

  it("URL-encodes the track key for history", async () => {
    const fetchFn = vi.fn().mockResolvedValue(jsonResponse([]));
    await createApiClient(fetchFn).getTrackHistory("aircraft:a1b2c3", 15);
    expect(fetchFn.mock.calls[0]?.[0]).toBe("/api/tracks/aircraft%3Aa1b2c3/history?minutes=15");
  });

  it("POSTs a geofence as JSON and returns the created object", async () => {
    const body = { name: "Box", kinds: ["vessel" as const], enabled: true, polygon: [[0, 0], [1, 0], [1, 1]] as [number, number][] };
    const fetchFn = vi.fn().mockResolvedValue(jsonResponse({ id: 5, ...body }, 201));
    const created = await createApiClient(fetchFn).createGeofence(body);
    expect(created.id).toBe(5);
    const [url, init] = fetchFn.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/geofences");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual(body);
    expect(init.headers).toMatchObject({ "Content-Type": "application/json" });
  });

  it("handles an empty 204 response on DELETE", async () => {
    const fetchFn = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    await expect(createApiClient(fetchFn).deleteGeofence(3)).resolves.toBeUndefined();
    expect(fetchFn.mock.calls[0]?.[0]).toBe("/api/geofences/3");
  });

  it("throws a typed ApiError with status and FastAPI detail on non-2xx", async () => {
    const fetchFn = vi.fn().mockResolvedValue(jsonResponse({ detail: "polygon needs 3 points" }, 422));
    const err = await createApiClient(fetchFn).getAlerts().catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 422, body: { detail: "polygon needs 3 points" } });
    expect((err as ApiError).message).toContain("polygon needs 3 points");
  });

  it("keeps non-JSON error bodies as text", async () => {
    const fetchFn = vi.fn().mockResolvedValue(new Response("Bad Gateway", { status: 502 }));
    await expect(createApiClient(fetchFn).getSources()).rejects.toMatchObject({
      status: 502,
      body: "Bad Gateway",
    });
  });

  it("propagates network failures", async () => {
    const fetchFn = vi.fn().mockRejectedValue(new TypeError("Failed to fetch"));
    await expect(createApiClient(fetchFn).getGeofences()).rejects.toThrow("Failed to fetch");
  });

  it("uses the default alert limit and an optional base URL", async () => {
    const fetchFn = vi.fn().mockResolvedValue(jsonResponse([]));
    await createApiClient(fetchFn, "http://api.local").getAlerts();
    expect(fetchFn.mock.calls[0]?.[0]).toBe("http://api.local/api/alerts?limit=100");
  });
});
