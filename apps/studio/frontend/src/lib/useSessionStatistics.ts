import { useEffect, useMemo, useState } from "react";
import { getSessionStatistics } from "./api";
import type { SessionDetail, SessionFrontier, SessionStatistics } from "./api";

function snapshotKey(rows: Array<[string, SessionFrontier | undefined]>) {
  return JSON.stringify(
    rows
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([id, f]) => [id, f?.progression_id, f?.length, f?.anchor]),
  );
}

export function useSessionStatistics(session: SessionDetail | null) {
  const id = session?.stats?.state === "deferred" ? session.id : null;
  const pageKey =
    id && session ? snapshotKey(session.branches.map((b) => [b.id, b.frontier])) : null;
  const [attempt, setAttempt] = useState(0);
  const request = useMemo(() => ({ id, pageKey, attempt }), [id, pageKey, attempt]);
  const [result, setResult] = useState<{
    request: typeof request;
    stats: SessionStatistics | null;
    changed: boolean;
  }>();
  useEffect(() => {
    const { id, pageKey } = request;
    if (!id || pageKey == null) return;
    const controller = new AbortController();
    getSessionStatistics(id, controller.signal)
      .then((stats) => {
        if (!controller.signal.aborted) {
          const returned = snapshotKey(
            Object.entries(stats.branches).map(([branch, info]) => [branch, info.frontier]),
          );
          setResult({ request, stats, changed: pageKey !== returned });
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setResult({ request, stats: null, changed: false });
      });
    return () => controller.abort();
  }, [request]);
  const current = result?.request === request ? result : undefined;
  return {
    deferred: id !== null,
    stats: current?.stats,
    changed: current?.changed,
    retry: () => setAttempt((n) => n + 1),
  };
}
