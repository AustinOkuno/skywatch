# Lessons learned

Running log of mistakes caught (by CI, tests, or review) and the rule that
prevents them next time. Newest first.

| Date | What went wrong | Rule going forward |
|------|-----------------|--------------------|
| 2026-12-10 | TypeScript 7 is the npm `latest`, but `typescript-eslint` only supports `<6.1`. | Pin `typescript@~6.0` until typescript-eslint supports 7. Check peer deps before upgrading. |
| 2026-12-10 | `tsc` failed on `import "./index.css"` without Vite's ambient types. | Keep `src/vite-env.d.ts` with `/// <reference types="vite/client" />`. |
| 2026-12-10 | The dev sandbox can't reach opensky-network.org. | Build adapters against documented payloads + recorded fixtures; live capture is a manual step (`skywatch record`). |
| 2026-12-10 | GitHub contents API writes are blocked in the agent environment. | Use `git push`, never the contents API, to change files. |
