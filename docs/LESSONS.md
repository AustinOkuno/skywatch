# Lessons learned

Running log of mistakes caught (by CI, tests, or review) and the rule that
prevents them next time. Newest first.

| Date | What went wrong | Rule going forward |
|------|-----------------|--------------------|
| 2026-12-10 | websockets >= 15 `connect()` auto-uses `HTTPS_PROXY` from the environment (`proxy=True` default), so local `ws://127.0.0.1` tests only work while `NO_PROXY` happens to cover localhost. | Adapters expose a `proxy` arg; tests against local servers pass `proxy=None`. |
| 2026-12-10 | dump1090/readsb SBS `date_gen`/`time_gen` are the receiver's *local* time with no offset. | SBS `observed_at` = line receive time (UTC); never parse SBS dates as UTC. |
| 2026-12-10 | ruff ASYNC110 rejects `while cond: await asyncio.sleep(0)` polling in tests. | Have fakes set an `asyncio.Event` and `await asyncio.wait_for(ev.wait(), 1)`. |
| 2026-12-10 | TypeScript 7 is the npm `latest`, but `typescript-eslint` only supports `<6.1`. | Pin `typescript@~6.0` until typescript-eslint supports 7. Check peer deps before upgrading. |
| 2026-12-10 | `tsc` failed on `import "./index.css"` without Vite's ambient types. | Keep `src/vite-env.d.ts` with `/// <reference types="vite/client" />`. |
| 2026-12-10 | The dev sandbox can't reach opensky-network.org. | Build adapters against documented payloads + recorded fixtures; live capture is a manual step (`skywatch record`). |
| 2026-12-10 | GitHub contents API writes are blocked in the agent environment. | Use `git push`, never the contents API, to change files. |
