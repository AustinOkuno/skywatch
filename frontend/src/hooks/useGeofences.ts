import { useCallback, useEffect, useState } from "react";
import type { ApiClient } from "../api/client";
import type { Geofence, NewGeofence } from "../api/types";

function message(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/**
 * Geofence list backed by the REST API (there is no live push for geofences).
 * Reloaded each time the live feed comes online, so a backend that starts
 * after the page still populates the list.
 */
export function useGeofences(api: ApiClient, online: boolean) {
  const [geofences, setGeofences] = useState<Geofence[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!online) return;
    let active = true;
    api
      .getGeofences()
      .then((list) => {
        if (!active) return;
        setGeofences(list);
        setError(null);
      })
      .catch((err: unknown) => active && setError(`Could not load geofences: ${message(err)}`));
    return () => {
      active = false;
    };
  }, [api, online]);

  const create = useCallback(
    async (body: NewGeofence): Promise<boolean> => {
      try {
        const created = await api.createGeofence(body);
        setGeofences((list) => [...list, created]);
        setError(null);
        return true;
      } catch (err) {
        setError(`Save failed: ${message(err)}`);
        return false;
      }
    },
    [api],
  );

  const remove = useCallback(
    async (id: number) => {
      try {
        await api.deleteGeofence(id);
        setGeofences((list) => list.filter((g) => g.id !== id));
        setError(null);
      } catch (err) {
        setError(`Delete failed: ${message(err)}`);
      }
    },
    [api],
  );

  return { geofences, error, create, remove };
}
