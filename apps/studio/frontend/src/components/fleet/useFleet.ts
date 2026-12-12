/**
 * Data-source hook for Fleet view.
 *
 * Polls the active invocations, the active runs and the newest runs every 3s
 * via Promise.all, following every page of the two active reads. Client-side watchdog
 * transitions to "stale" after >5s silence. Stale clears only after
 * ≥2 consecutive successful fetches (hysteresis). SSE can replace polling
 * later by changing only this file — reducer and components are unchanged.
 */

import { useEffect, useReducer, useRef } from "react";
import { listInvocations, listRuns } from "@/lib/api";
import type { InvocationListResponse, RunListParams, RunListResponse } from "@/lib/api";
import { fleetReducer, initialFleetState } from "./fleetReducer";
import type { FleetState } from "./fleetReducer";

const POLL_INTERVAL_MS = 3_000;
const PAGE_SIZE = 200;
/** Server-side status value selecting every entity still in flight. */
const ACTIVE_STATUS = "active";
const STALE_THRESHOLD_MS = 5_000;
const STABLE_RESUMPTION_COUNT = 2;
/** Most pages one poll follows on an active read, so a server that never
 * ends its pages cannot hold the poll open. */
const MAX_ACTIVE_PAGES = 25;

type RunScope = Omit<RunListParams, "page" | "per_page" | "status" | "cursor">;

/**
 * Every page of the active-filtered run list. One page holds at most
 * PAGE_SIZE runs, so live counts built from the first page alone stop there.
 * A response without active_only is returned as it came: that server did not
 * apply the filter and its pages are not the in-flight set. Pages follow the
 * server's cursor, which is keyed on creation time and id, so a run updated or
 * finished during the read cannot push an unread one past it. A server without
 * the cursor is paged by page number.
 */
async function listActiveRuns(scope: RunScope): Promise<RunListResponse> {
  const first = await listRuns({ per_page: PAGE_SIZE, status: [ACTIVE_STATUS], ...scope });
  if (first.active_only !== true) return first;
  const runs = [...first.runs];
  const seen = new Set(runs.map((r) => r.id));
  let last = first;
  for (let page = 2; last.has_next && last.runs.length > 0 && page <= MAX_ACTIVE_PAGES; page++) {
    const cursor = last.next_cursor;
    last = await listRuns(
      cursor
        ? { per_page: PAGE_SIZE, status: [ACTIVE_STATUS], cursor, ...scope }
        : { page, per_page: PAGE_SIZE, status: [ACTIVE_STATUS], ...scope },
    );
    // Rows move between pages while the poll reads them; a run seen twice
    // is listed once.
    for (const r of last.runs) {
      if (seen.has(r.id)) continue;
      seen.add(r.id);
      runs.push(r);
    }
  }
  // has_next stays true when the page bound stopped the read, so the reducer
  // still treats the active set as incomplete.
  return { ...first, runs, has_next: last.has_next };
}

/**
 * Every page of the active-filtered invocation list; see listActiveRuns. Pages
 * follow the server's cursor, which is keyed on start time and id, so a row
 * updated or finished during the read cannot push an unread one past it. A
 * server without the cursor is paged by offset.
 */
async function listActiveInvocations(): Promise<InvocationListResponse> {
  const first = await listInvocations({ status: ACTIVE_STATUS, limit: PAGE_SIZE });
  if (first.active_only !== true) return first;
  const invocations = [...first.invocations];
  const seen = new Set(invocations.map((inv) => inv.id));
  let last = first;
  let offset = first.invocations.length;
  for (
    let page = 2;
    last.has_next && last.invocations.length > 0 && page <= MAX_ACTIVE_PAGES;
    page++
  ) {
    const cursor = last.next_cursor;
    last = await listInvocations(
      cursor
        ? { status: ACTIVE_STATUS, limit: PAGE_SIZE, cursor }
        : { status: ACTIVE_STATUS, limit: PAGE_SIZE, offset },
    );
    offset += last.invocations.length;
    for (const inv of last.invocations) {
      if (seen.has(inv.id)) continue;
      seen.add(inv.id);
      invocations.push(inv);
    }
  }
  return { ...first, invocations, has_next: last.has_next };
}

export interface FleetFilters {
  project?: string;
  projectNull?: boolean;
  search?: string;
  /** Orchestration-kind facet: agent | play | flow | fanout | show. */
  kind?: string;
}

export function useFleet(filters?: FleetFilters): FleetState {
  const [state, dispatch] = useReducer(fleetReducer, undefined, initialFleetState);

  const successStreak = useRef(0);
  const wasStaleRef = useRef(false);
  const project = filters?.project;
  const projectNull = filters?.projectNull ?? false;
  const search = filters?.search;
  const kind = filters?.kind;

  useEffect(() => {
    let active = true;
    let inFlight = false;
    let lastSuccessAt = Date.now();
    let everSucceeded = false;

    const watchdog = setInterval(() => {
      if (!active) return;
      if (Date.now() - lastSuccessAt > STALE_THRESHOLD_MS) {
        // Only a view that has already shown data can go stale. Before the
        // first success there is no earlier state to flap back to, and arming
        // the hysteresis here would gate the very first render behind a run of
        // consecutive successes.
        if (!everSucceeded) return;
        // Deliberately does NOT reset successStreak. Silence means the current
        // fetch has not come back yet, which is what a slow backend looks
        // like, not a failure — the catch path owns that. Clearing the streak
        // on every tick of a gap longer than the threshold makes the streak
        // unreachable whenever a fetch is slower than STALE_THRESHOLD_MS, and
        // the view then stays on its loading skeleton through any number of
        // successful fetches.
        wasStaleRef.current = true;
        dispatch({ type: "MARK_STALE" });
      }
    }, 1_000);

    const ticker = setInterval(() => {
      if (!active) return;
      dispatch({ type: "TICK", nowSec: Math.floor(Date.now() / 1000) });
    }, 30_000);

    async function poll() {
      if (!active) return;
      // A tick that arrives while the previous poll is still outstanding is
      // dropped, not queued. Without this the interval keeps opening requests
      // regardless of how long they take, so once a fetch is slower than
      // POLL_INTERVAL_MS the outstanding count grows without bound and the
      // view never receives a first response at all.
      if (inFlight) return;
      inFlight = true;
      try {
        const nowSec = Math.floor(Date.now() / 1000);
        const scope = {
          project,
          project_null: projectNull,
          search,
          kind: kind ? [kind] : undefined,
        };
        // The unfiltered page is newest first, so on a store with a long
        // history it can be all finished rows while older work still runs.
        // The active reads select the in-flight set on the server before the
        // page limit; the unfiltered page still feeds the recent list.
        const [activeInvsResp, runsResp, activeRunsResp] = await Promise.all([
          listActiveInvocations(),
          listRuns({ per_page: PAGE_SIZE, ...scope }),
          listActiveRuns(scope),
        ]);
        // A server without the filter answers an empty page for "active";
        // only active_only says the page is the in-flight set.
        const invocations =
          activeInvsResp.active_only === true
            ? activeInvsResp.invocations
            : (await listInvocations({ limit: PAGE_SIZE })).invocations;
        const activeRunsKnown = activeRunsResp.active_only === true;
        if (!active) return;

        lastSuccessAt = Date.now();
        everSucceeded = true;
        successStreak.current += 1;

        if (!wasStaleRef.current || successStreak.current >= STABLE_RESUMPTION_COUNT) {
          wasStaleRef.current = false;
          dispatch({
            type: "DATA_OK",
            invocations,
            runs: runsResp.runs,
            runsHasNext: runsResp.has_next,
            activeRuns: activeRunsKnown ? activeRunsResp.runs : undefined,
            activeRunsHasNext: activeRunsKnown ? activeRunsResp.has_next : undefined,
            activeInvocationsHasNext:
              activeInvsResp.active_only === true ? activeInvsResp.has_next : undefined,
            nowSec,
            project,
            projectNull,
            search,
            kind,
          });
        }
      } catch (err) {
        if (!active) return;
        successStreak.current = 0;
        dispatch({
          type: "DATA_ERROR",
          message: err instanceof Error ? err.message : "API unreachable",
        });
      } finally {
        // Both branches above return early once unmounted, so releasing the
        // guard anywhere but here would leave it held and stop polling for
        // good on the next remount.
        inFlight = false;
      }
    }

    void poll();
    const poller = setInterval(() => void poll(), POLL_INTERVAL_MS);

    return () => {
      active = false;
      clearInterval(watchdog);
      clearInterval(ticker);
      clearInterval(poller);
    };
    // Changing a filter restarts polling immediately (via the effect's own
    // teardown/setup) rather than waiting up to POLL_INTERVAL_MS for the next
    // tick to pick up the new scope.
  }, [project, projectNull, search, kind]);

  return state;
}
