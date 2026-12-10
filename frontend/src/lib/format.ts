// Display formatting. Inputs are SI units (m, m/s, deg) per the API contract.

export const M_TO_FT = 3.28084;
export const MPS_TO_KT = 1.943844;
export const EM_DASH = "—";

const int = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });

export function formatAltitude(m: number | null): { ft: string; m: string } {
  if (m === null || !Number.isFinite(m)) return { ft: EM_DASH, m: EM_DASH };
  return { ft: `${int.format(m * M_TO_FT)} ft`, m: `${int.format(m)} m` };
}

export function formatSpeedKt(mps: number | null): string {
  if (mps === null || !Number.isFinite(mps)) return EM_DASH;
  return `${int.format(mps * MPS_TO_KT)} kt`;
}

const CARDINALS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"] as const;

export function cardinal(deg: number): string {
  const normalized = ((deg % 360) + 360) % 360;
  return CARDINALS[Math.round(normalized / 45) % 8] ?? "N";
}

export function formatHeading(deg: number | null): string {
  if (deg === null || !Number.isFinite(deg)) return EM_DASH;
  const normalized = ((deg % 360) + 360) % 360;
  return `${String(Math.round(normalized) % 360).padStart(3, "0")}° ${cardinal(normalized)}`;
}

/** Seconds elapsed between `iso` and `nowMs`, never negative. */
export function ageSeconds(iso: string | null, nowMs: number): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return null;
  return Math.max(0, Math.floor((nowMs - t) / 1000));
}

/** "12s ago", "4m ago", "2h ago". */
export function formatAgo(iso: string | null, nowMs: number): string {
  const s = ageSeconds(iso, nowMs);
  if (s === null) return "never";
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  return `${Math.floor(s / 3600)}h ago`;
}

export function formatCoord(lat: number, lon: number): string {
  const ns = lat >= 0 ? "N" : "S";
  const ew = lon >= 0 ? "E" : "W";
  return `${Math.abs(lat).toFixed(4)}° ${ns}, ${Math.abs(lon).toFixed(4)}° ${ew}`;
}

/** "14:03:22Z" */
export function formatUtcTime(iso: string | number): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return EM_DASH;
  return `${d.toISOString().slice(11, 19)}Z`;
}
