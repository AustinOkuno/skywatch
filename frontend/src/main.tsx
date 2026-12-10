import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { createRealBackend, type Backend } from "./api/backend";
import "./index.css";

async function loadBackend(): Promise<Backend> {
  // `import.meta.env.DEV` is a compile-time constant, so in production builds
  // this branch (and the dynamically imported mock module) is dropped entirely.
  if (import.meta.env.DEV && import.meta.env.VITE_MOCK === "1") {
    const { createMockBackend } = await import("./mock/mockBackend");
    return createMockBackend();
  }
  return createRealBackend();
}

void loadBackend().then((backend) => {
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <App backend={backend} />
    </StrictMode>,
  );
});
