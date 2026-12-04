import { useEffect, useMemo, useRef, useState } from "react";
import { getSessionStatistics } from "./api";
import type { SessionDetail, SessionFrontier, SessionStatistics } from "./api";

// A live session moves its page frontier on every append. Statistics for an open session are
// requested again at most once per interval; opening a session and a retry ask at once.
export const STATS_REFETCH_INTERVAL_MS = 1000;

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
  // One object per stretch a session stays open, so a reopened session asks again at once.
  const opened = useMemo(() => ({ id }), [id]);
  const [attempt, setAttempt] = useState(0);
  const request = useMemo(() => ({ opened, pageKey, attempt }), [opened, pageKey, attempt]);
  const [result, setResult] = useState<{
    request: typeof request;
    stats: SessionStatistics | null;
    snapshot: string | null;
  }>();
  const sent = useRef<{ request: typeof request; at: number } | null>(null);
  useEffect(() => {
    const {
      opened: { id },
      pageKey,
    } = request;
    if (!id || pageKey == null) return;
    const controller = new AbortController();
    const send = () => {
      sent.current = { request, at: Date.now() };
      getSessionStatistics(id, controller.signal)
        .then((stats) => {
          if (!controller.signal.aborted) {
            const snapshot = snapshotKey(
              Object.entries(stats.branches).map(([branch, info]) => [branch, info.frontier]),
            );
            setResult({ request, stats, snapshot });
          }
        })
        .catch(() => {
          if (!controller.signal.aborted) setResult({ request, stats: null, snapshot: null });
        });
    };
    // Only a moved page waits; the same request run again (StrictMode) asks at once.
    const last = sent.current;
    const wait =
      last &&
      last.request !== request &&
      last.request.opened === request.opened &&
      last.request.attempt === request.attempt
        ? last.at + STATS_REFETCH_INTERVAL_MS - Date.now()
        : 0;
    if (wait <= 0) {
      send();
      return () => controller.abort();
    }
    const timer = setTimeout(send, wait);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [request]);
  // Until the next reply, the statistics already read for this open session stay shown,
  // marked changed when the page has moved past their snapshot.
  const current =
    result?.request === request || (result?.request.opened === opened && result.stats)
      ? result
      : undefined;
  return {
    deferred: id !== null,
    stats: current?.stats,
    changed: current ? current.stats !== null && pageKey !== current.snapshot : undefined,
    retry: () => setAttempt((n) => n + 1),
  };
}
