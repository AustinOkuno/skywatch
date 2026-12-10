import { useEffect, useState } from "react";
import type { ApiClient } from "../api/client";
import type { HistoryPoint } from "../api/types";

const REFRESH_MS = 15_000;

interface Result {
  key: string;
  points: HistoryPoint[] | null;
  failed: boolean;
}

/**
 * History for the selected track, refreshed periodically. The result is keyed
 * by track so switching selection never shows the previous track's trail,
 * without having to reset state synchronously inside the effect.
 */
export function useTrackHistory(api: ApiClient, trackKey: string | null) {
  const [result, setResult] = useState<Result | null>(null);

  useEffect(() => {
    if (!trackKey) return;
    let active = true;
    const load = () => {
      api
        .getTrackHistory(trackKey, 30)
        .then((points) => active && setResult({ key: trackKey, points, failed: false }))
        .catch(() => active && setResult({ key: trackKey, points: null, failed: true }));
    };
    load();
    const id = setInterval(load, REFRESH_MS);
    return () => {
      active = false;
      clearInterval(id);
    };
  }, [api, trackKey]);

  const current = result && result.key === trackKey ? result : null;
  const status: "loading" | "ready" | "error" = !current
    ? "loading"
    : current.failed
      ? "error"
      : "ready";
  return { points: current?.points ?? [], status };
}
