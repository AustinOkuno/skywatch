import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { createRealBackend, type Backend } from "./api/backend";
import "./index.css";

async function loadBackend(): Promise<Backend> {
  // Public demo build (`npm run build:demo`): replays real backend output from
  // demo/demo.json. VITE_DEMO is replaced at build time, so normal builds drop
  // this branch and never include the demo chunk.
  if (import.meta.env.VITE_DEMO === "1") {
    const { createDemoBackend } = await import("./demo/demoBackend");
    return createDemoBackend();
  }
  // `import.meta.env.DEV` is a compile-time constant, so in production builds
  // this branch (and the dynamically imported mock module) is dropped entirely.
  if (import.meta.env.DEV && import.meta.env.VITE_MOCK === "1") {
    const { createMockBackend } = await import("./mock/mockBackend");
    return createMockBackend();
  }
  return createRealBackend();
}

const root = document.getElementById("root")!;
loadBackend().then(
  (backend) => {
    createRoot(root).render(
      <StrictMode>
        <App backend={backend} />
      </StrictMode>,
    );
  },
  (err: unknown) => {
    root.textContent = `SkyWatch failed to start: ${err instanceof Error ? err.message : String(err)}`;
  },
);
