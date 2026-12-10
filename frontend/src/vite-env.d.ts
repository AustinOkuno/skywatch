/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** "1" enables the in-browser mock backend (dev server only). */
  readonly VITE_MOCK?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
