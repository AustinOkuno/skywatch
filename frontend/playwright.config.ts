/// <reference types="node" />
// End-to-end browser tests (`npm run e2e`). Three projects, each against its
// own server so they can run in one invocation:
//   demo  - `build:demo` output served by `vite preview` (zero backend)
//   mock  - Vite dev server with VITE_MOCK=1 (in-browser fake backend)
//   stack - production build via `vite preview`, proxied to the real FastAPI
//           backend replaying backend/tests/fixtures/texas_sample.jsonl into
//           Postgres (DATABASE_URL; the database is reset on every start)
// E2E_SKIP_STACK=1 drops the stack project and its servers (no Postgres needed).
// Tile and other off-host requests are blocked in e2e/fixtures.ts.
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import { defineConfig, devices, type PlaywrightTestConfig } from "@playwright/test";

const env = process.env;
const port = (name: string, fallback: number) => Number(env[name] ?? fallback);
const BACKEND_PORT = port("E2E_BACKEND_PORT", 8611);
const STACK_PORT = port("E2E_STACK_PORT", 5611);
const DEMO_PORT = port("E2E_DEMO_PORT", 5612);
const MOCK_PORT = port("E2E_MOCK_PORT", 5613);
const skipStack = env.E2E_SKIP_STACK === "1";

const venvPython = resolve(import.meta.dirname, "../backend/.venv/bin/python");
const python = env.SKYWATCH_PYTHON ?? (existsSync(venvPython) ? venvPython : "python");
const databaseUrl =
  env.E2E_DATABASE_URL ?? "postgresql+psycopg://skywatch:skywatch@localhost:5432/skywatch_e2e_app";

// Browsers come from PLAYWRIGHT_BROWSERS_PATH (CI: `playwright install`).
// E2E_CHROMIUM points at a preinstalled binary instead.
const launchOptions = env.E2E_CHROMIUM ? { executablePath: env.E2E_CHROMIUM } : {};

const vite = "node node_modules/vite/bin/vite.js";
const webServers: NonNullable<PlaywrightTestConfig["webServer"]> = [
  {
    name: "demo",
    command:
      `${vite} build --mode demo --base=/skywatch/ --outDir e2e-dist/demo --logLevel warn && ` +
      `${vite} preview --mode demo --base=/skywatch/ --outDir e2e-dist/demo ` +
      `--host 127.0.0.1 --port ${DEMO_PORT} --strictPort`,
    url: `http://127.0.0.1:${DEMO_PORT}/skywatch/`,
    timeout: 120_000,
    reuseExistingServer: false,
  },
  {
    name: "mock",
    command: `${vite} --host 127.0.0.1 --port ${MOCK_PORT} --strictPort`,
    env: { VITE_MOCK: "1" },
    url: `http://127.0.0.1:${MOCK_PORT}/`,
    timeout: 60_000,
    reuseExistingServer: false,
  },
];
if (!skipStack) {
  webServers.push(
    {
      name: "backend",
      command: "sh e2e/start-backend.sh",
      env: {
        SKYWATCH_PYTHON: python,
        DATABASE_URL: databaseUrl,
        E2E_BACKEND_PORT: String(BACKEND_PORT),
        CORS_ORIGINS: `http://127.0.0.1:${STACK_PORT}`,
      },
      url: `http://127.0.0.1:${BACKEND_PORT}/healthz`,
      timeout: 60_000,
      reuseExistingServer: false,
    },
    {
      name: "stack",
      command:
        `${vite} build --outDir e2e-dist/app --logLevel warn && ` +
        `${vite} preview --outDir e2e-dist/app --host 127.0.0.1 --port ${STACK_PORT} --strictPort`,
      env: { SKYWATCH_API_URL: `http://127.0.0.1:${BACKEND_PORT}` },
      url: `http://127.0.0.1:${STACK_PORT}/`,
      timeout: 120_000,
      reuseExistingServer: false,
    },
  );
}

const project = (name: string, baseURL: string) => ({
  name,
  testMatch: `${name}.e2e.ts`,
  use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 }, baseURL, launchOptions },
});

export default defineConfig({
  testDir: "e2e",
  outputDir: "test-results",
  fullyParallel: true,
  forbidOnly: !!env.CI,
  retries: env.CI ? 1 : 0,
  timeout: 45_000,
  expect: { timeout: 15_000 },
  reporter: env.CI ? [["list"], ["html", { open: "never" }]] : "list",
  use: { trace: "off", screenshot: "only-on-failure" },
  projects: [
    project("demo", `http://127.0.0.1:${DEMO_PORT}/skywatch/`),
    project("mock", `http://127.0.0.1:${MOCK_PORT}/`),
    ...(skipStack ? [] : [project("stack", `http://127.0.0.1:${STACK_PORT}/`)]),
  ],
  webServer: webServers,
});
