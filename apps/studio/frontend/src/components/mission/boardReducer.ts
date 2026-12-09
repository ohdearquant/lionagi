/**
 * Mission Control board reducer.
 *
 * All live-update sources (polling or future SSE) funnel through
 * dispatch(). Components never mutate state directly. Swapping the
 * polling loop for an SSE subscription only touches the data-source
 * layer — reducer and components are unchanged.
 */

import type { RunSummary, ScheduleSummary } from "@/lib/types";
import type {
  AttentionBoardSample,
  AttentionDisposition,
  AttentionReadItem,
  GatedPlaySummary,
  InvocationSummary,
} from "@/lib/api";
import { deriveDisplayStatus } from "@/lib/runStatus";
import { resolveRunLabel } from "@/lib/runLabel";

// ─── State shape ─────────────────────────────────────────────────────────────

export type DataState = "loading" | "live" | "stale" | "error";

export interface BoardState {
  /** Wall-clock seconds, updated every second client-side. */
  nowSec: number;
  /** Active runs — feeds live board cards. */
  activeRuns: RunSummary[];
  /** Active invocations (skill orchestrations). */
  activeInvocations: InvocationSummary[];
  /** Last 10 terminal runs (completed/failed/cancelled). */
  recentRuns: RunSummary[];
  /** Enabled schedules read from a daemon without the board route — feed systemEmpty. */
  schedules: ScheduleSummary[];
  /**
   * True once a schedules fetch has succeeded. Until then the empty
   * schedules array is a placeholder, not knowledge — it must not feed
   * the systemEmpty derivation.
   */
  schedulesKnown: boolean;
  /**
   * Gated plays read from a daemon without the board route. They feed
   * systemEmpty only: such a daemon's attention queue is not shown.
   */
  gatedPlays: GatedPlaySummary[];
  /** Items needing operator attention — open + acknowledged (visible by default). */
  attentionItems: AttentionItem[];
  /**
   * Items discharged as resolved/expected/snoozed — excluded from the
   * default view, shown only when an operator asks to see them.
   */
  dischargedAttentionItems: AttentionItem[];
  /**
   * Null when a server sample has an incomplete attention source, or when the
   * daemon has no board route.
   */
  unacknowledgedAttentionCount: number | null;
  /**
   * True when the daemon answered the board route with 404: it is older than
   * 1.2.0, the release that added the route. The attention queue is then empty
   * and the board says the daemon must be upgraded; the rest of the board still
   * reads the daemon's runs, invocations and schedules.
   */
  attentionRouteMissing: boolean;
  /**
   * True when the daemon has no work at all (no runs, invocations, or
   * schedules) — gates the zero-state guided cards. Stays false until
   * the first successful fetch so loading never flashes the cards.
   */
  systemEmpty: boolean;
  /** Data freshness state (3 distinct states + loading). */
  dataState: DataState;
  /** Epoch ms of the last successful data update. */
  lastUpdatedMs: number | null;
  /** Error message when dataState === "error". */
  errorMessage: string | null;
}

export type AttentionReason = AttentionReadItem["reason"];

export type AttentionItem = {
  id: string;
  kind: "run" | "invocation" | "schedule" | "play";
  name: string;
  startedAt: number | string | null;
  href: string;
  /** Consecutive-failure count — present on "streak" items only. */
  streakCount?: number;
  /**
   * One-line context — the failure reason on "failed" items when the run
   * carries one, or the gate feedback on "gated" play items.
   */
  reasonSummary?: string;
  /** Server-persisted discharge state, joined by id. Absent = "open". */
  disposition?: AttentionDisposition;
  /**
   * The play root's run/session id — present on "play" items whose show
   * recorded one, so the row can deep-link to the actual run instead of
   * landing on the bare fleet list.
   */
  sessionId?: string | null;
} & (
  | { reason: "unavailable"; status: null }
  | { reason: Exclude<AttentionReason, "unavailable">; status: string }
);

// ─── Actions ─────────────────────────────────────────────────────────────────

export type BoardAction =
  | { type: "TICK"; nowSec: number }
  | {
      /** The reads of a daemon without the board route (older than 1.2.0). */
      type: "DATA_OK";
      runs: RunSummary[];
      invocations: InvocationSummary[];
      /** null = schedules fetch failed this cycle — keep the last-known list. */
      schedules: ScheduleSummary[] | null;
      /** null = gated-plays fetch failed this cycle — keep the last-known list. */
      gatedPlays?: GatedPlaySummary[] | null;
      nowSec: number;
    }
  | { type: "DATA_SAMPLE"; sample: AttentionBoardSample }
  | { type: "DATA_ERROR"; message: string }
  | { type: "MARK_STALE" };

// ─── Status classification constants ─────────────────────────────────────────

// Invocations (skill orchestrations) have no reason_code/reason_summary axis
// and no orphaned bucket — they keep their own lightweight classification.
// Runs go through deriveDisplayStatus() below; do not add run lifecycle
// checks against this set.
const RUNNING_STATUSES = new Set([
  "running",
  "executing",
  "in_progress",
  "director-managed",
  "open",
]);

function displayAttentionItem(row: AttentionReadItem, runs: ReadonlyMap<string, RunSummary>) {
  const run = row.kind === "run" ? runs.get(row.id.slice("run:".length)) : undefined;
  const item: AttentionItem = {
    id: row.id,
    kind: row.kind,
    name: run ? resolveRunLabel(run) : row.name,
    ...(row.reason === "unavailable"
      ? { reason: row.reason, status: null }
      : { reason: row.reason, status: row.status ?? "" }),
    startedAt: row.started_at,
    href: row.href,
  };
  if (row.reason_summary !== undefined) item.reasonSummary = row.reason_summary;
  if (row.streak_count !== undefined) item.streakCount = row.streak_count;
  if (row.session_id !== undefined) item.sessionId = row.session_id;
  if (row.disposition !== undefined) item.disposition = row.disposition;
  return item;
}

// A daemon's runs and invocations can carry a null or missing status, because the store's status
// column is nullable. Such a row matches no status and shows an empty one, as a board row does.
function statusText(status: string | null | undefined): string {
  return status ?? "";
}

// Board order (Running now): creation order, oldest first — never recency.
// The API sorts by updated_at (recency), which is right for Recent Runs but
// wrong here — updated_at bumps on every message, so a recency-ordered board
// reshuffles mid-conversation. started_at is the moment a run actually began
// and never changes afterward, so it's the stable key; a run can in principle
// read "running" before started_at has landed (see the QUEUED/GATED aliases
// and the unrecognized-status fallback in deriveDisplayStatus), so it falls
// back to created_at, which the sessions table guarantees is always present.
// Equal keys (same second, or two undated rows) fall back to id so the order
// is total, not "whatever the array happened to hold."
export function runCreationKey(run: RunSummary): number {
  return run.started_at ?? run.created_at ?? Number.POSITIVE_INFINITY;
}

export function invocationCreationKey(inv: InvocationSummary): number {
  return inv.started_at ?? inv.created_at ?? Number.POSITIVE_INFINITY;
}

function deriveActiveRuns(runs: RunSummary[]): RunSummary[] {
  return runs
    .filter((r) => deriveDisplayStatus(r) === "running")
    .sort((a, b) => runCreationKey(a) - runCreationKey(b) || a.id.localeCompare(b.id));
}

function deriveRecentRuns(runs: RunSummary[]): RunSummary[] {
  return runs
    .filter((r) => {
      const derived = deriveDisplayStatus(r);
      return derived !== "running" && derived !== "queued";
    })
    .sort((a, b) => (b.started_at ?? 0) - (a.started_at ?? 0))
    .slice(0, 10);
}

function deriveActiveInvocations(invocations: InvocationSummary[]): InvocationSummary[] {
  return invocations
    .filter((i) => RUNNING_STATUSES.has(statusText(i.status).toLowerCase()))
    .sort(
      (a, b) => invocationCreationKey(a) - invocationCreationKey(b) || a.id.localeCompare(b.id),
    );
}

// ─── Initial state ────────────────────────────────────────────────────────────

export function initialBoardState(): BoardState {
  return {
    nowSec: Math.floor(Date.now() / 1000),
    activeRuns: [],
    activeInvocations: [],
    recentRuns: [],
    schedules: [],
    schedulesKnown: false,
    gatedPlays: [],
    attentionItems: [],
    dischargedAttentionItems: [],
    unacknowledgedAttentionCount: 0,
    attentionRouteMissing: false,
    systemEmpty: false,
    dataState: "loading",
    lastUpdatedMs: null,
    errorMessage: null,
  };
}

// ─── Reducer ──────────────────────────────────────────────────────────────────

export function boardReducer(state: BoardState, action: BoardAction): BoardState {
  switch (action.type) {
    case "TICK":
      return { ...state, nowSec: action.nowSec };

    case "DATA_OK": {
      // A daemon older than 1.2.0 has no board route, so it has no attention queue to show. Its
      // runs, invocations and schedules still fill the rest of the board.
      const { runs, invocations, nowSec } = action;
      const schedules = action.schedules ?? state.schedules;
      const schedulesKnown = state.schedulesKnown || action.schedules !== null;
      const gatedPlays = action.gatedPlays ?? state.gatedPlays;
      // A degraded schedules fetch before the first successful one leaves an
      // empty placeholder list — never declare the system empty from it.
      const systemEmpty =
        schedulesKnown &&
        runs.length === 0 &&
        invocations.length === 0 &&
        schedules.length === 0 &&
        gatedPlays.length === 0;
      return {
        ...state,
        nowSec,
        activeRuns: deriveActiveRuns(runs),
        activeInvocations: deriveActiveInvocations(invocations),
        recentRuns: deriveRecentRuns(runs),
        schedules,
        schedulesKnown,
        gatedPlays,
        attentionItems: [],
        dischargedAttentionItems: [],
        unacknowledgedAttentionCount: null,
        attentionRouteMissing: true,
        systemEmpty,
        dataState: "live",
        lastUpdatedMs: Date.now(),
        errorMessage: null,
      };
    }

    case "DATA_SAMPLE": {
      const { sample } = action;
      const runs = new Map(sample.runs.map((run) => [run.id, run]));
      return {
        ...state,
        nowSec: Math.floor(sample.now),
        activeRuns: deriveActiveRuns(sample.runs),
        activeInvocations: deriveActiveInvocations(sample.invocations),
        recentRuns: deriveRecentRuns(sample.runs),
        attentionItems: sample.active.map((row) => displayAttentionItem(row, runs)),
        dischargedAttentionItems: sample.discharged.map((row) => displayAttentionItem(row, runs)),
        unacknowledgedAttentionCount: sample.unacknowledged_count,
        attentionRouteMissing: false,
        systemEmpty: sample.system_empty,
        dataState: "live",
        lastUpdatedMs: Date.now(),
        errorMessage: null,
      };
    }

    case "DATA_ERROR":
      return {
        ...state,
        dataState: "error",
        errorMessage: action.message,
      };

    case "MARK_STALE":
      // Only transition from live → stale; don't clobber error state.
      if (state.dataState === "live") {
        return { ...state, dataState: "stale" };
      }
      return state;

    default:
      return state;
  }
}
