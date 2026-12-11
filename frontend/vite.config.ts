/// <reference types="vitest/config" />
/// <reference types="node" />
import { rmSync } from "node:fs";
import { resolve } from "node:path";
import { defineConfig, loadEnv, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

/** public/demo/ (the recorded demo timeline) only ships in the demo build. */
function dropDemoData(): Plugin {
  let outDir = "dist";
  return {
    name: "skywatch-drop-demo-data",
    apply: "build",
    configResolved(config) {
      outDir = resolve(config.root, config.build.outDir);
    },
    closeBundle() {
      rmSync(resolve(outDir, "demo"), { recursive: true, force: true });
    },
  };
}

// The dev server (and `vite preview`) proxy API and WebSocket calls to the
// FastAPI backend; SKYWATCH_API_URL overrides the target (the e2e suite uses it).
// `--mode demo` (.env.demo sets VITE_DEMO=1) builds the zero-backend demo.
export default defineConfig(({ mode }) => {
  const demo = loadEnv(mode, process.cwd(), "VITE_").VITE_DEMO === "1";
  const api = process.env.SKYWATCH_API_URL ?? "http://localhost:8000";
  const proxy = {
    "/api": api,
    "/ws": { target: api.replace(/^http/, "ws"), ws: true },
  };
  return {
    plugins: [react(), ...(demo ? [] : [dropDemoData()])],
    server: { port: 5173, proxy },
    preview: { proxy },
    test: {
      environment: "jsdom",
      globals: true,
      setupFiles: ["./src/setupTests.ts"],
      coverage: {
        provider: "v8",
        include: ["src/**/*.{ts,tsx}"],
        exclude: ["src/**/*.test.{ts,tsx}", "src/setupTests.ts", "src/vite-env.d.ts"],
        reporter: ["text-summary", "json-summary"],
        // Gate = measured (2026-12-11: 56.1 / 55.8 / 52.8 / 58.4 %) minus ~2 points.
        // `npm run coverage` (CI) fails below these.
        thresholds: { statements: 54, branches: 53, functions: 50, lines: 56 },
      },
    },
  };
});
