import { useEffect, useMemo, useRef, useState } from "react";
import { getSessionStatistics } from "./api";
import type { SessionDetail, SessionFrontier, SessionStatistics } from "./api";

// A live session moves its page frontier on every append. Statistics for an open session are
// requested again at most once per interval; opening a session and a retry ask at once.
export const STATS_REFETCH_INTERVAL_MS = 1000;
// Each request recomputes the statistics from the whole session, so a long session's request
// takes longer. The next request after a moved page also waits at least this many times as long
// as the last reply took, so one open view keeps the server busy at most a tenth of the time
// while replies take up to a tenth of the longest wait.
export const STATS_REFETCH_COST_MULTIPLE = 10;
// The wait never grows past this, so one slow, stalled or failed reply holds the statistics back
// at most this long.
export const STATS_REFETCH_MAX_WAIT_MS = 30_000;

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
  const sent = useRef<{ request: typeof request; at: number; took: number | null } | null>(null);
  const inFlight = useRef<{ request: typeof request; controller: AbortController } | null>(null);
  useEffect(() => {
    const flying = inFlight.current;
    if (
      flying &&
      (flying.request.opened !== request.opened || flying.request.attempt !== request.attempt)
    ) {
      // A switch, a close or a retry: the reply still out answers nothing that is shown.
      flying.controller.abort();
      inFlight.current = null;
    }
    const {
      opened: { id },
      pageKey,
    } = request;
    if (!id || pageKey == null) return;
    // A page move keeps the reply still out for this open session, so a reply slower than
    // the appends still lands. This effect runs again when it does, and asks for the rest.
    if (inFlight.current || result?.request === request) return;
    const send = () => {
      const controller = new AbortController();
      inFlight.current = { request, controller };
      // A monotonic clock, so a wall clock step while the reply is out is not read as its cost.
      const at = performance.now();
      const asked = { request, at, took: null as number | null };
      sent.current = asked;
      const settle = (stats: SessionStatistics | null) => {
        if (controller.signal.aborted) return;
        inFlight.current = null;
        // A failed reply counts too: it spent the server's time all the same.
        asked.took = performance.now() - at;
        const snapshot = stats
          ? snapshotKey(
              Object.entries(stats.branches).map(([branch, info]) => [branch, info.frontier]),
            )
          : null;
        setResult({ request, stats, snapshot });
      };
      getSessionStatistics(id, controller.signal).then(settle, () => settle(null));
    };
    // Only a moved page waits; the same request run again (StrictMode) asks at once.
    const last = sent.current;
    const wait =
      last &&
      last.request !== request &&
      last.request.opened === request.opened &&
      last.request.attempt === request.attempt
        ? last.at +
          Math.min(
            STATS_REFETCH_MAX_WAIT_MS,
            Math.max(STATS_REFETCH_INTERVAL_MS, (last.took ?? 0) * STATS_REFETCH_COST_MULTIPLE),
          ) -
          performance.now()
        : 0;
    if (wait <= 0) {
      send();
      return;
    }
    const timer = setTimeout(send, wait);
    return () => clearTimeout(timer);
  }, [request, result]);
  useEffect(() => {
    const flights = inFlight;
    return () => {
      flights.current?.controller.abort();
      flights.current = null;
    };
  }, []);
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
