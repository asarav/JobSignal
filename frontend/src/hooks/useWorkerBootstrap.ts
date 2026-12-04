import { useEffect } from "react";
import { workerClient } from "../services/workerClient";
import { useWorkerStore } from "../stores/workerStore";

/**
 * Performs the protocol v1 handshake and health round-trip on mount.
 *
 * A worker that is still opening its database answers "not available yet";
 * `WorkerClient.request` retries that answer, so a slow cold start stays on
 * "Connecting…" instead of failing. The handshake is retried again as soon as
 * the worker reports `worker.ready`, which is the moment it can serve.
 */
export function useWorkerBootstrap() {
  const status = useWorkerStore((state) => state.status);
  const refresh = useWorkerStore((state) => state.refresh);

  useEffect(() => {
    if (status === "idle") {
      void refresh();
    }
  }, [status, refresh]);

  useEffect(() => {
    let stop: (() => void) | null = null;
    let cancelled = false;
    void workerClient
      .onEvent((event) => {
        if (event.topic !== "worker.ready") return;
        if (useWorkerStore.getState().status !== "ready") void refresh();
      })
      .then((unlisten) => {
        if (cancelled) unlisten();
        else stop = unlisten;
      })
      .catch(() => {
        // A bridge without events still recovers through the next request.
      });
    return () => {
      cancelled = true;
      stop?.();
    };
  }, [refresh]);

  return { status, refresh };
}
