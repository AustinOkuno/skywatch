import type { Track, TrackKind } from "../api/types";
import { ageSeconds } from "./format";

export interface TrackFilter {
  aircraft: boolean;
  vessel: boolean;
  query: string;
}

export const DEFAULT_FILTER: TrackFilter = { aircraft: true, vessel: true, query: "" };

export function matchesFilter(track: Track, filter: TrackFilter): boolean {
  if (!filter[track.kind]) return false;
  const q = filter.query.trim().toLowerCase();
  if (!q) return true;
  return (
    (track.callsign ?? "").toLowerCase().includes(q) ||
    track.entity_id.toLowerCase().includes(q) ||
    track.track_key.toLowerCase().includes(q)
  );
}

/**
 * Age after which a track is drawn dimmed. AIS position reports are far less
 * frequent than ADS-B, so vessels get a longer window.
 */
export const DIM_AFTER_S: Record<TrackKind, number> = { aircraft: 30, vessel: 180 };

export function isDimmed(track: Track, nowMs: number): boolean {
  if (track.stale) return true;
  const age = ageSeconds(track.observed_at, nowMs);
  return age !== null && age > DIM_AFTER_S[track.kind];
}

export function trackLabel(track: Pick<Track, "callsign" | "entity_id">): string {
  return track.callsign ?? track.entity_id.toUpperCase();
}

export function countByKind(tracks: Iterable<Track>): Record<TrackKind, number> {
  const counts: Record<TrackKind, number> = { aircraft: 0, vessel: 0 };
  for (const t of tracks) counts[t.kind] += 1;
  return counts;
}
