/**
 * Greedy label placement: pick which track labels to draw so none overlap.
 *
 * Pure (screen boxes in, keys out) so it can be unit tested; MapView feeds it
 * container-pixel positions and re-runs it on zoom/pan. Earlier items win, so
 * callers sort by priority (selected track first).
 */
export interface LabelBox {
  key: string;
  /** Top-left corner of the label in container pixels. */
  x: number;
  y: number;
  w: number;
  h: number;
}

/** Approximate label box for a track marker at screen point (px, py). */
export function labelBox(key: string, text: string, px: number, py: number): LabelBox {
  // Mirrors .trk__label: 27px right of the icon's top-left (icon is 24px, centred),
  // 10.5px monospace (~6.4px per glyph) plus 8px padding, 15px line height.
  return { key, x: px - 12 + 27, y: py - 12 + 6, w: text.length * 6.4 + 8, h: 15 };
}

function overlaps(a: LabelBox, b: LabelBox, gap: number): boolean {
  return (
    a.x < b.x + b.w + gap && b.x < a.x + a.w + gap && a.y < b.y + b.h + gap && b.y < a.y + a.h + gap
  );
}

export function placeLabels(boxes: readonly LabelBox[], gap = 2): Set<string> {
  const placed: LabelBox[] = [];
  const keys = new Set<string>();
  for (const b of boxes) {
    if (placed.some((p) => overlaps(p, b, gap))) continue;
    placed.push(b);
    keys.add(b.key);
  }
  return keys;
}
