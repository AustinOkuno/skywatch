// Zero-backend demo build (`npm run build:demo`) served by `vite preview`.
import {
  expect,
  expectMapWithTracks,
  markers,
  openFirstTrack,
  REAL_TILES,
  stat,
  test,
  TILE_HOST,
} from "./fixtures";

/** Seconds into the recording, from the demo bar ("12:00:31 UTC · 0:31 / 20:00"). */
async function offsetS(bar: import("@playwright/test").Locator): Promise<number> {
  const text = await bar.locator(".demo-bar__time").innerText();
  const m = /·\s*(\d+):(\d{2})\s*\//.exec(text);
  if (!m) throw new Error(`unexpected demo time: ${text}`);
  return Number(m[1]) * 60 + Number(m[2]);
}

test.beforeEach(async ({ page }) => {
  // Start with the first-visit intro card dismissed so it doesn't cover the map.
  await page.addInitScript(() => window.localStorage.setItem("skywatch.demo.intro.dismissed", "1"));
  await page.goto("./");
});

test("intro card explains the demo and can be closed and reopened", async ({ page: dismissed }) => {
  // beforeEach's init script only applies to its own page: a fresh page is a first visit.
  await dismissed.evaluate(() => window.localStorage.clear());
  const page = await dismissed.context().newPage();
  await page.goto("./");
  const intro = page.getByRole("region", { name: "Real-time aircraft and ship tracking for Texas" });
  await expect(intro).toBeVisible();
  await intro.getByRole("button", { name: "Explore the map" }).click();
  await expect(intro).toBeHidden();
  await page.getByRole("button", { name: "About this demo" }).click();
  await expect(intro).toBeVisible();
});

test("basemap tiles all load from OpenStreetMap, with no keyed or watermarked provider", async ({
  page,
  offHostRequests,
}) => {
  const tiles: { url: string; status: number; type: string; etag: string }[] = [];
  page.on("response", (res) => {
    if (new URL(res.url()).hostname !== TILE_HOST) return;
    const h = res.headers();
    tiles.push({ url: res.url(), status: res.status(), type: h["content-type"] ?? "", etag: h.etag ?? "" });
  });
  // Reload so every tile request is observed from the first one.
  await page.reload();
  const imgs = page.locator(".basemap img.leaflet-tile");
  await expect.poll(() => imgs.count()).toBeGreaterThan(3);
  // Every tile image decoded (an errored <img> has naturalWidth 0).
  await expect
    .poll(() => imgs.evaluateAll((els) => els.filter((e) => !(e as HTMLImageElement).naturalWidth).length))
    .toBe(0);
  expect(tiles.length).toBeGreaterThan(3);
  for (const t of tiles) {
    expect(t.status, t.url).toBe(200);
    expect(t.type, t.url).toMatch(/^image\//);
    // CARTO's keyless placeholder tiles carry a "wm-" (watermark) etag.
    expect(t.etag, t.url).not.toMatch(/^"?wm-/);
  }
  // No request ever goes to the old keyed provider, or any other tile server.
  expect(offHostRequests.filter((u) => /(^|\.)cartocdn\.com$/.test(new URL(u).hostname))).toEqual([]);
  expect(offHostRequests.every((u) => new URL(u).hostname === TILE_HOST)).toBe(true);
  await expect(page.locator(".leaflet-control-attribution")).toContainText("OpenStreetMap contributors");
  if (REAL_TILES) test.info().annotations.push({ type: "tiles", description: `${tiles.length} real tiles` });
});

test("map renders with replayed tracks and live counters", async ({ page }) => {
  await expectMapWithTracks(page, 5);
  await expect(page.locator(".conn-pill")).toHaveText("Replay");
  await expect.poll(() => stat(page, "Aircraft")).toBeGreaterThan(0);
  await expect.poll(() => stat(page, "Vessels")).toBeGreaterThan(0);
  // Seeded geofences come from the timeline.
  await expect(page.locator(".geofence").first()).toBeVisible();
});

test("playback controls change speed and advance the recording clock", async ({ page }) => {
  const bar = page.getByRole("region", { name: "Demo playback" });
  await expect(bar).toBeVisible();
  const speeds = bar.getByRole("group", { name: "Playback speed" });
  // The demo starts at 4x.
  await expect(speeds.getByRole("button", { name: "4×" })).toHaveAttribute("aria-pressed", "true");

  await speeds.getByRole("button", { name: "16×" }).click();
  await expect(speeds.getByRole("button", { name: "16×" })).toHaveAttribute("aria-pressed", "true");
  await expect(speeds.getByRole("button", { name: "4×" })).toHaveAttribute("aria-pressed", "false");
  const start = await offsetS(bar);
  // 16x: ~16 recording seconds per wall second.
  await expect.poll(() => offsetS(bar), { timeout: 5_000 }).toBeGreaterThanOrEqual(start + 20);

  await speeds.getByRole("button", { name: "1×" }).click();
  await expect(speeds.getByRole("button", { name: "1×" })).toHaveAttribute("aria-pressed", "true");
  const slow = await offsetS(bar);
  await page.waitForTimeout(1_500);
  expect(await offsetS(bar)).toBeLessThanOrEqual(slow + 3);
});

test("clicking a track opens its details, and closing clears them", async ({ page }) => {
  await expectMapWithTracks(page);
  const details = await openFirstTrack(page);
  await expect(details.locator(".details__title")).not.toBeEmpty();
  await expect(details.locator(".details__row").first()).toBeVisible();
  // The selected track is drawn with a highlighted icon.
  await expect(markers(page).locator(".trk--selected")).toBeAttached();

  await details.getByRole("button", { name: "Close details" }).click();
  await expect(details).toBeHidden();
  await expect(page.getByText("Select a track on the map for details")).toBeVisible();
});

test("alerts play back and select their track when clicked", async ({ page }) => {
  await page.getByRole("button", { name: "16×" }).click();
  const alerts = page.getByRole("list", { name: "Alerts, newest first" });
  await expect(alerts.getByRole("button").first()).toBeVisible({ timeout: 30_000 });
  await alerts.getByRole("button").first().click();
  // The alerted track is selected (it may already have left the picture).
  await expect(page.locator(".sidebar--right .details:not(.details--empty)")).toBeVisible();
});
