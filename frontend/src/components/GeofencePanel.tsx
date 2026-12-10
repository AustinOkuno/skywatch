import { useState } from "react";
import type { Geofence, LonLat, NewGeofence, TrackKind } from "../api/types";
import { Panel } from "./Panel";

interface Props {
  geofences: readonly Geofence[];
  drawing: boolean;
  draft: readonly LonLat[];
  error: string | null;
  onStartDrawing: () => void;
  onUndoVertex: () => void;
  onCancelDrawing: () => void;
  onSave: (geofence: NewGeofence) => Promise<void>;
  onDelete: (id: number) => void;
  onFocus: (geofence: Geofence) => void;
}

export function GeofencePanel(props: Props) {
  const { geofences, drawing, error } = props;
  return (
    <Panel title="Geofences" meta={geofences.length}>
      {geofences.length === 0 && !drawing && <p className="empty">No geofences</p>}
      <ul className="geofences">
        {geofences.map((g) => (
          <li key={g.id} className={`geofence ${g.enabled ? "" : "geofence--disabled"}`}>
            <button type="button" className="geofence__name" onClick={() => props.onFocus(g)}>
              {g.name}
            </button>
            <span className="geofence__kinds">
              {g.kinds.map((k) => (
                <span key={k} className={`tag tag--${k}`}>
                  {k === "aircraft" ? "AIR" : "SEA"}
                </span>
              ))}
            </span>
            <button
              type="button"
              className="icon-btn icon-btn--danger"
              aria-label={`Delete geofence ${g.name}`}
              onClick={() => {
                if (window.confirm(`Delete geofence "${g.name}"?`)) props.onDelete(g.id);
              }}
            >
              ×
            </button>
          </li>
        ))}
      </ul>
      {drawing ? (
        <GeofenceEditor {...props} />
      ) : (
        <button type="button" className="btn btn--primary btn--block" onClick={props.onStartDrawing}>
          Draw geofence
        </button>
      )}
      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
    </Panel>
  );
}

function GeofenceEditor({ draft, onUndoVertex, onCancelDrawing, onSave }: Props) {
  const [name, setName] = useState("");
  const [kinds, setKinds] = useState<Record<TrackKind, boolean>>({ aircraft: true, vessel: true });
  const [saving, setSaving] = useState(false);

  const selectedKinds = (Object.keys(kinds) as TrackKind[]).filter((k) => kinds[k]);
  const canSave = draft.length >= 3 && name.trim() !== "" && selectedKinds.length > 0 && !saving;

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canSave) return;
    setSaving(true);
    try {
      await onSave({ name: name.trim(), kinds: selectedKinds, enabled: true, polygon: [...draft] });
    } finally {
      setSaving(false);
    }
  };

  return (
    <form className="editor" onSubmit={submit} aria-label="New geofence">
      <p className="editor__hint">
        Click the map to add vertices · <strong>{draft.length}</strong> placed
        {draft.length < 3 && ` (need ${3 - draft.length} more)`}
      </p>
      <input
        className="search"
        placeholder="Geofence name"
        aria-label="Geofence name"
        value={name}
        onChange={(e) => setName(e.target.value)}
      />
      <div className="editor__kinds">
        {(["aircraft", "vessel"] as const).map((k) => (
          <label key={k} className="check-row">
            <input
              type="checkbox"
              checked={kinds[k]}
              onChange={(e) => setKinds({ ...kinds, [k]: e.target.checked })}
            />
            {k === "aircraft" ? "Aircraft" : "Vessels"}
          </label>
        ))}
      </div>
      <div className="editor__actions">
        <button type="button" className="btn" onClick={onUndoVertex} disabled={draft.length === 0}>
          Undo
        </button>
        <button type="button" className="btn" onClick={onCancelDrawing}>
          Cancel
        </button>
        <button type="submit" className="btn btn--primary" disabled={!canSave}>
          {saving ? "Saving…" : "Save"}
        </button>
      </div>
    </form>
  );
}
