import { useEffect, useState } from "react";
import type { ApiClient } from "../api/client";
import type { HealthSummary } from "../api/types";

export interface HealthSummaryState {
  summary: HealthSummary | null;
  error: string | null;
  /** Epoch ms of the last successful fetch. */
  fetchedAt: number | null;
}

const EMPTY: HealthSummaryState = { summary: null, error: null, fetchedAt: null };

/**
 * Polls `GET /api/health/summary` every `intervalMs` while `active`. Keeps the
 * last good summary when a poll fails (the error is shown next to it).
 */
export function useHealthSummary(
  api: ApiClient,
  active: boolean,
  intervalMs = 5000,
): HealthSummaryState {
  const [state, setState] = useState<HealthSummaryState>(EMPTY);
  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    const load = () =>
      api.getHealthSummary().then(
        (summary) => {
          if (!cancelled) setState({ summary, error: null, fetchedAt: Date.now() });
        },
        (err: unknown) => {
          if (!cancelled) {
            setState((prev) => ({ ...prev, error: err instanceof Error ? err.message : String(err) }));
          }
        },
      );
    void load();
    const id = setInterval(() => void load(), intervalMs);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [api, active, intervalMs]);
  return state;
}
