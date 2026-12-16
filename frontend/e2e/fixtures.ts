// Shared e2e fixtures: no request may leave the test servers (basemap tiles
// get a transparent PNG, everything else off-host is aborted), and any page
// error or console error fails the test.
import { test as base, expect, type Locator, type Page } from "@playwright/test";

const LOCAL_HOSTS = new Set(["127.0.0.1", "localhost"]);
// 1x1 transparent PNG.
const BLANK_TILE = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=",
  "base64",
);

/** The basemap tile host (OpenStreetMap), matched exactly on the hostname. */
export const TILE_HOST = "tile.openstreetmap.org";
export function isTileHost(hostname: string): boolean {
  return hostname === TILE_HOST;
}

/** E2E_REAL_TILES=1 lets basemap tiles through to the real tile server. */
export const REAL_TILES = process.env.E2E_REAL_TILES === "1";

export const test = base.extend<{ offHostRequests: string[] }>({
  offHostRequests: [
    async ({ context }, use) => {
      const blocked: string[] = [];
      await context.route(
        (url) => !LOCAL_HOSTS.has(url.hostname),
        (route) => {
          const url = route.request().url();
          blocked.push(url);
          if (isTileHost(new URL(url).hostname)) {
            if (REAL_TILES) return route.continue();
            return route.fulfill({ status: 200, contentType: "image/png", body: BLANK_TILE });
          }
          return route.abort("blockedbyclient");
        },
      );
      await use(blocked);
    },
    { auto: true },
  ],
  page: async ({ page }, use) => {
    const errors: string[] = [];
    page.on("pageerror", (err) => errors.push(`pageerror: ${err.message}`));
    page.on("console", (msg) => {
      if (msg.type() === "error") errors.push(`console: ${msg.text()}`);
    });
    await use(page);
    expect(errors, "page errors / console errors").toEqual([]);
  },
});

export { expect };

/** Leaflet track markers (divIcons built by map/icons.ts). */
export const markers = (page: Page): Locator => page.locator(".leaflet-marker-icon.trk-icon");

/** Number shown in a top-bar stat ("Aircraft", "Vessels", "Alerts"). */
export async function stat(page: Page, label: string): Promise<number> {
  const text = await page.locator(".topbar .stat", { hasText: label }).locator("dd").innerText();
  return Number(text);
}

/** The map renders with its offline Texas outline and at least `min` tracks. */
export async function expectMapWithTracks(page: Page, min = 1): Promise<void> {
  await expect(page.locator(".leaflet-container")).toBeVisible();
  await expect(page.locator(".leaflet-tile-pane")).toBeAttached();
  await expect.poll(() => markers(page).count()).toBeGreaterThanOrEqual(min);
}

/**
 * Click a track marker and wait for the details panel. Markers move on every
 * update and labels can overlap, so dispatch the click on the marker element
 * itself (Leaflet listens for DOM `click` on the icon).
 */
export async function openFirstTrack(page: Page): Promise<Locator> {
  const marker = markers(page).first();
  await marker.dispatchEvent("click");
  const details = page.getByRole("region", { name: "Track details" });
  await expect(details).toBeVisible();
  return details;
}
