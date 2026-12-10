/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** "1" enables the in-browser mock backend (dev server only). */
  readonly VITE_MOCK?: string;
  /** "1" builds the zero-backend demo that replays public/demo/demo.json. */
  readonly VITE_DEMO?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
