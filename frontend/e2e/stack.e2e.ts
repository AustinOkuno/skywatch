// Real stack: production build behind `vite preview`, proxied to FastAPI
// replaying backend/tests/fixtures/texas_sample.jsonl into a fresh Postgres DB
// (see start-backend.sh). Geofence alerts start ~5-10 s after backend start.
import { expect, expectMapWithTracks, openFirstTrack, stat, test } from "./fixtures";

test.beforeEach(async ({ page }) => {
  await page.goto("/");
});

test("live tracks stream in from the replay source", async ({ page }) => {
  await expect(page.locator(".conn-pill")).toHaveText("Live");
  await expect(page.locator(".badge--mode")).toHaveCount(0);
  await expectMapWithTracks(page, 5);
  await expect.poll(() => stat(page, "Vessels")).toBeGreaterThan(0);
  await expect.poll(() => stat(page, "Aircraft")).toBeGreaterThan(0);
  await expect(page.getByTestId("source-replay")).toBeVisible();
  // Seeded geofences (examples/geofences_texas.json) come from the REST API.
  await expect(page.locator(".geofence", { hasText: "Port of Corpus Christi" })).toBeVisible();
});

test("a geofence alert shows up and selects its track", async ({ page }) => {
  const alerts = page.getByRole("list", { name: "Alerts, newest first" });
  const alert = alerts.getByRole("button").filter({ hasText: /entered/ }).first();
  await expect(alert).toBeVisible({ timeout: 30_000 });
  await expect.poll(() => stat(page, "Alerts")).toBeGreaterThan(0);
  await alert.click();
  await expect(page.getByRole("region", { name: "Track details" })).toBeVisible();
});

test("track details load history from the API", async ({ page }) => {
  await expectMapWithTracks(page);
  const historyCalls: string[] = [];
  page.on("request", (r) => {
    if (r.url().includes("/api/tracks/")) historyCalls.push(r.url());
  });
  const details = await openFirstTrack(page);
  await expect(details.locator(".details__title")).not.toBeEmpty();
  await expect.poll(() => historyCalls.length).toBeGreaterThan(0);
});
