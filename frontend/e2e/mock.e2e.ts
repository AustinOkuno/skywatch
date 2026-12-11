// Vite dev server with VITE_MOCK=1: the in-browser fake backend.
import { expect, expectMapWithTracks, markers, openFirstTrack, test } from "./fixtures";

test.beforeEach(async ({ page }) => {
  await page.goto("/");
});

test("mock mode is labelled and shows simulated traffic", async ({ page }) => {
  await expect(page.locator(".badge--mode")).toHaveText("MOCK DATA");
  await expectMapWithTracks(page, 3);
  await expect(page.locator(".conn-pill")).toHaveText("Live");
  await expect(page.locator(".source").first()).toBeVisible();
});

test("layer toggles filter the map", async ({ page }) => {
  await expectMapWithTracks(page, 3);
  const aircraftShown = page.getByLabel("Aircraft shown");
  await expect.poll(async () => Number((await aircraftShown.innerText()).split("/")[0])).toBeGreaterThan(0);

  await page.locator(".kind-toggle--aircraft input").uncheck();
  await expect(aircraftShown).toHaveText(/^0\//);
  await expect(markers(page).locator(".trk--aircraft")).toHaveCount(0);
  await page.locator(".kind-toggle--vessel input").uncheck();
  await expect(markers(page)).toHaveCount(0);

  await page.locator(".kind-toggle--aircraft input").check();
  await expect.poll(() => markers(page).count()).toBeGreaterThan(0);
});

test("clicking a track opens details with its history trail", async ({ page }) => {
  await expectMapWithTracks(page);
  const details = await openFirstTrack(page);
  await expect(details.locator(".details__title")).not.toBeEmpty();
  // Clicking empty map clears the selection.
  await page.locator(".leaflet-container").click({ position: { x: 20, y: 400 } });
  await expect(details).toBeHidden();
});

test("draws and saves a geofence", async ({ page }) => {
  await expectMapWithTracks(page);
  // Geofences load asynchronously once the live feed opens.
  await expect(page.locator(".geofence").first()).toBeVisible();
  const before = await page.locator(".geofence").count();
  await page.getByRole("button", { name: "Draw geofence" }).click();
  await expect(page.getByRole("note")).toContainText("Drawing geofence");
  const map = page.locator(".leaflet-container");
  const vertices: [number, number][] = [
    [300, 300],
    [420, 300],
    [420, 420],
  ];
  for (const [x, y] of vertices) {
    await map.click({ position: { x, y } });
  }
  const form = page.getByRole("form", { name: "New geofence" });
  await expect(form).toContainText("3 placed");
  await form.getByLabel("Geofence name").fill("E2E box");
  await form.getByRole("button", { name: "Save" }).click();
  await expect(page.locator(".geofence")).toHaveCount(before + 1);
  await expect(page.locator(".geofence", { hasText: "E2E box" })).toBeVisible();
});
