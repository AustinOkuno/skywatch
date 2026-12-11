import { maxOf, sparklinePath } from "../lib/health";

export interface SparkSeries {
  label: string;
  values: readonly (number | null)[];
  /** CSS modifier for the stroke colour, e.g. "p99" -> `.spark__line--p99`. */
  tone?: string;
}

interface Props {
  series: readonly SparkSeries[];
  /** ISO start time of each bucket, for the hover titles. */
  times: readonly string[];
  format: (v: number) => string;
  label: string;
  height?: number;
}

const W = 240;

function hhmmss(iso: string): string {
  return iso.slice(11, 19);
}

/**
 * Inline SVG sparkline (one or more series on one shared y-scale). Each bucket
 * has a transparent hit column with a native tooltip listing every series.
 * Gaps (null) are left blank rather than drawn as zero.
 */
export function Sparkline({ series, times, format, label, height = 36 }: Props) {
  const n = times.length;
  const max = Math.max(...series.map((s) => maxOf(s.values)), 0);
  const col = n > 1 ? W / (n - 1) : W;
  return (
    <svg
      className="spark"
      viewBox={`0 -2 ${W} ${height + 4}`}
      preserveAspectRatio="none"
      role="img"
      aria-label={label}
      height={height + 4}
    >
      <line className="spark__base" x1={0} x2={W} y1={height} y2={height} />
      {series.map((s) => (
        <path
          key={s.label}
          className={`spark__line${s.tone ? ` spark__line--${s.tone}` : ""}`}
          d={sparklinePath(s.values, W, height, max)}
        />
      ))}
      {times.map((t, i) => (
        <rect
          key={t}
          className="spark__hit"
          x={Math.max(0, i * col - col / 2)}
          width={col}
          y={-2}
          height={height + 4}
        >
          <title>
            {`${hhmmss(t)} UTC\n${series
              .map((s) => {
                const v = s.values[i];
                return `${s.label}: ${v === null || v === undefined ? "no data" : format(v)}`;
              })
              .join("\n")}`}
          </title>
        </rect>
      ))}
    </svg>
  );
}
