import type { TrackKind } from "../api/types";
import type { TrackFilter } from "../lib/tracks";
import { Panel } from "./Panel";

interface Props {
  filter: TrackFilter;
  onChange: (filter: TrackFilter) => void;
  shown: Record<TrackKind, number>;
  total: Record<TrackKind, number>;
  showLabels: boolean;
  onShowLabelsChange: (show: boolean) => void;
}

const KINDS: { kind: TrackKind; label: string }[] = [
  { kind: "aircraft", label: "Aircraft" },
  { kind: "vessel", label: "Vessels" },
];

export function FilterPanel({
  filter,
  onChange,
  shown,
  total,
  showLabels,
  onShowLabelsChange,
}: Props) {
  return (
    <Panel title="Layers">
      <div className="kind-toggles">
        {KINDS.map(({ kind, label }) => (
          <label key={kind} className={`kind-toggle kind-toggle--${kind}`}>
            <input
              type="checkbox"
              checked={filter[kind]}
              onChange={(e) => onChange({ ...filter, [kind]: e.target.checked })}
            />
            <span className="kind-toggle__swatch" aria-hidden="true" />
            <span className="kind-toggle__label">{label}</span>
            <span className="kind-toggle__count" aria-label={`${label} shown`}>
              {shown[kind]}
              <span className="muted">/{total[kind]}</span>
            </span>
          </label>
        ))}
      </div>
      <input
        className="search"
        type="search"
        placeholder="Search callsign or ID"
        aria-label="Search callsign or ID"
        value={filter.query}
        onChange={(e) => onChange({ ...filter, query: e.target.value })}
      />
      <label className="check-row">
        <input
          type="checkbox"
          checked={showLabels}
          onChange={(e) => onShowLabelsChange(e.target.checked)}
        />
        Show callsign labels
      </label>
    </Panel>
  );
}
