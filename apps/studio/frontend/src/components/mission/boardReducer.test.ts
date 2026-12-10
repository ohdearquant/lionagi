import { describe, it, expect } from "vitest";
import { boardReducer, initialBoardState } from "./boardReducer";
import type { BoardState } from "./boardReducer";
import type { RunSummary, ScheduleSummary } from "@/lib/types";
import type {
  AttentionDisposition,
  AttentionReadItem,
  GatedPlaySummary,
  InvocationSummary,
} from "@/lib/api";
import { resolveRunLabel } from "@/lib/runLabel";
import { attentionBoardSample } from "./attentionBoard.fixture";

// ─── Helpers ──────────────────────────────────────────────────────────────────

function makeRun(overrides: Partial<RunSummary> & { run_id: string; status: string }): RunSummary {
  const base: RunSummary = {
    id: overrides.id ?? overrides.run_id,
    run_id: overrides.run_id,
    status: overrides.status,
    playbook_name: null,
    agent_name: null,
    invocation_kind: null,
    show_topic: null,
    show_play_name: null,
    source_kind: "api",
    effective_health: null,
    last_message_at: null,
    invocation_id: null,
    started_at: null,
    ended_at: null,
  };
  return { ...base, ...overrides };
}

function makeInvocation(
  overrides: Partial<InvocationSummary> & { id: string; status: string; skill: string },
): InvocationSummary {
  return {
    plugin: null,
    prompt: null,
    started_at: 0,
    ended_at: null,
    session_count: 0,
    created_at: 0,
    updated_at: 0,
    node_metadata: null,
    project: null,
    project_source: null,
    ...overrides,
  };
}

function dispatchOk(
  state: BoardState,
  runs: RunSummary[],
  invocations: InvocationSummary[] = [],
  nowSec = 1_000_000,
  schedules: ScheduleSummary[] | null = null,
  gatedPlays: GatedPlaySummary[] | null = null,
): BoardState {
  return boardReducer(state, {
    type: "DATA_OK",
    runs,
    invocations,
    schedules,
    gatedPlays,
    nowSec,
  });
}

function makeGatedPlay(
  overrides: Partial<GatedPlaySummary> & { id: string; topic: string; play_name: string },
): GatedPlaySummary {
  return {
    started_at: null,
    updated_at: null,
    feedback: null,
    session_id: null,
    ...overrides,
  };
}

function makeSchedule(
  overrides: Partial<ScheduleSummary> & { id: string; name: string },
): ScheduleSummary {
  const base: ScheduleSummary = {
    id: overrides.id,
    name: overrides.name,
    description: null,
    enabled: 1,
    trigger_type: "cron",
    cron_expr: "0 * * * *",
    interval_sec: null,
    github_repo: null,
    poll_interval_sec: null,
    action_kind: "agent",
    action_model: null,
    action_agent: null,
    action_playbook: null,
    action_project: null,
    last_fired_at: null,
    next_fire_at: null,
    missed_fire_policy: "skip",
    overlap_policy: "skip",
    project: null,
    created_at: 0,
    updated_at: 0,
  };
  return { ...base, ...overrides };
}

// ─── Three distinct non-data states ──────────────────────────────────────────

describe("boardReducer — three distinct non-data states", () => {
  it("starts in loading state", () => {
    const s = initialBoardState();
    expect(s.dataState).toBe("loading");
    expect(s.errorMessage).toBeNull();
    expect(s.lastUpdatedMs).toBeNull();
  });

  it("transitions loading → live on DATA_OK", () => {
    const s = dispatchOk(initialBoardState(), []);
    expect(s.dataState).toBe("live");
  });

  it("transitions live → stale on MARK_STALE", () => {
    const live = dispatchOk(initialBoardState(), []);
    const stale = boardReducer(live, { type: "MARK_STALE" });
    expect(stale.dataState).toBe("stale");
  });

  it("does not transition loading → stale (watchdog must not clobber loading)", () => {
    const s = boardReducer(initialBoardState(), { type: "MARK_STALE" });
    // loading should remain loading — MARK_STALE only acts on "live"
    expect(s.dataState).toBe("loading");
  });

  it("transitions any state → error on DATA_ERROR", () => {
    const s = boardReducer(initialBoardState(), {
      type: "DATA_ERROR",
      message: "network failure",
    });
    expect(s.dataState).toBe("error");
    expect(s.errorMessage).toBe("network failure");
  });

  it("does not clobber error state with MARK_STALE", () => {
    const errored = boardReducer(initialBoardState(), {
      type: "DATA_ERROR",
      message: "gone",
    });
    const after = boardReducer(errored, { type: "MARK_STALE" });
    expect(after.dataState).toBe("error");
  });

  it("stale → live on next DATA_OK", () => {
    const live = dispatchOk(initialBoardState(), []);
    const stale = boardReducer(live, { type: "MARK_STALE" });
    const backToLive = dispatchOk(stale, []);
    expect(backToLive.dataState).toBe("live");
  });

  it("updates lastUpdatedMs on DATA_OK", () => {
    const before = Date.now();
    const s = dispatchOk(initialBoardState(), []);
    expect(s.lastUpdatedMs).not.toBeNull();
    expect(s.lastUpdatedMs!).toBeGreaterThanOrEqual(before);
  });

  it("does not update lastUpdatedMs on MARK_STALE", () => {
    const live = dispatchOk(initialBoardState(), []);
    const ts = live.lastUpdatedMs;
    const stale = boardReducer(live, { type: "MARK_STALE" });
    expect(stale.lastUpdatedMs).toBe(ts);
  });
});

// ─── Live board derivation ────────────────────────────────────────────────────

describe("boardReducer — active/recent derivation", () => {
  it("only running runs appear on live board", () => {
    const s = dispatchOk(initialBoardState(), [
      makeRun({ run_id: "r1", status: "running" }),
      makeRun({ run_id: "r2", status: "completed" }),
      makeRun({ run_id: "r3", status: "failed" }),
    ]);
    expect(s.activeRuns).toHaveLength(1);
    expect(s.activeRuns[0].run_id).toBe("r1");
  });

  it("recentRuns contains terminal runs, capped at 10", () => {
    const runs = Array.from({ length: 15 }, (_, i) =>
      makeRun({ run_id: `r${i}`, status: "completed", started_at: 1000 + i }),
    );
    const s = dispatchOk(initialBoardState(), runs);
    expect(s.recentRuns).toHaveLength(10);
  });

  it("recentRuns sorted most-recent first", () => {
    const s = dispatchOk(initialBoardState(), [
      makeRun({ run_id: "old", status: "completed", started_at: 100 }),
      makeRun({ run_id: "new", status: "completed", started_at: 999 }),
    ]);
    expect(s.recentRuns[0].run_id).toBe("new");
  });

  it("running items not in recentRuns", () => {
    const s = dispatchOk(initialBoardState(), [makeRun({ run_id: "r1", status: "running" })]);
    expect(s.recentRuns).toHaveLength(0);
  });

  it("a 'timeout' alias run surfaces in recentRuns — the local TERMINAL_STATUSES set this replaced only knew 'timed_out'", () => {
    const s = dispatchOk(initialBoardState(), [makeRun({ run_id: "r1", status: "timeout" })]);
    expect(s.recentRuns).toHaveLength(1);
    expect(s.activeRuns).toHaveLength(0);
  });
});

// ─── Live board ordering — creation order, oldest first, never recency ───────
//
// The bug this closes: the board reordered every few seconds because it
// inherited the API's `ORDER BY updated_at DESC`, and updated_at bumps on
// every message. These tests assert the properties the fix must hold, not
// just "sorted ascending" (a recency sort would also pass an ascending
// check on already-sorted input — it only fails once the same runs arrive
// in a *different* API order, or one of them gets a message in between).

describe("boardReducer — active board creation order", () => {
  it("orders active runs by started_at ascending, oldest first", () => {
    const s = dispatchOk(initialBoardState(), [
      makeRun({ run_id: "newest", status: "running", started_at: 300 }),
      makeRun({ run_id: "oldest", status: "running", started_at: 100 }),
      makeRun({ run_id: "middle", status: "running", started_at: 200 }),
    ]);
    expect(s.activeRuns.map((r) => r.run_id)).toEqual(["oldest", "middle", "newest"]);
  });

  it("derives an identical order from the same runs fed in a different API order — order is not inherited array position", () => {
    const runs = [
      makeRun({ run_id: "a", status: "running", started_at: 300 }),
      makeRun({ run_id: "b", status: "running", started_at: 100 }),
      makeRun({ run_id: "c", status: "running", started_at: 200 }),
    ];
    const forward = dispatchOk(initialBoardState(), runs);
    const shuffled = dispatchOk(initialBoardState(), [runs[2], runs[0], runs[1]]);
    const reversed = dispatchOk(initialBoardState(), [...runs].reverse());
    const order = forward.activeRuns.map((r) => r.run_id);
    expect(order).toEqual(["b", "c", "a"]);
    expect(shuffled.activeRuns.map((r) => r.run_id)).toEqual(order);
    expect(reversed.activeRuns.map((r) => r.run_id)).toEqual(order);
  });

  it("a run's position does not move when it receives a message (updated_at/last_message_at churn only)", () => {
    const runs = [
      makeRun({ run_id: "a", status: "running", started_at: 100, last_message_at: 100 }),
      makeRun({ run_id: "b", status: "running", started_at: 200, last_message_at: 200 }),
    ];
    const before = dispatchOk(initialBoardState(), runs);
    // "b" just talked — a recency sort would now put it first.
    const chatty = runs.map((r) => (r.run_id === "b" ? { ...r, last_message_at: 9_999_999 } : r));
    const after = dispatchOk(before, chatty);
    expect(before.activeRuns.map((r) => r.run_id)).toEqual(["a", "b"]);
    expect(after.activeRuns.map((r) => r.run_id)).toEqual(["a", "b"]);
  });

  it("breaks a tied started_at deterministically by run_id, not array order", () => {
    const tied = [
      makeRun({ run_id: "z-run", status: "running", started_at: 500 }),
      makeRun({ run_id: "a-run", status: "running", started_at: 500 }),
    ];
    const forward = dispatchOk(initialBoardState(), tied);
    const reversed = dispatchOk(initialBoardState(), [...tied].reverse());
    expect(forward.activeRuns.map((r) => r.run_id)).toEqual(["a-run", "z-run"]);
    expect(reversed.activeRuns.map((r) => r.run_id)).toEqual(["a-run", "z-run"]);
  });

  it("a run with no started_at yet falls back to created_at rather than losing its place", () => {
    const s = dispatchOk(initialBoardState(), [
      makeRun({ run_id: "has-started", status: "running", started_at: 200 }),
      makeRun({ run_id: "not-started-yet", status: "running", started_at: null, created_at: 50 }),
    ]);
    // created_at (50) predates the started run's started_at (200) — the
    // undated-by-started_at run sorts first, not last-by-default and not
    // wherever the API happened to place it.
    expect(s.activeRuns.map((r) => r.run_id)).toEqual(["not-started-yet", "has-started"]);
  });

  it("runs with neither started_at nor created_at still produce a total, stable order (tiebreak by id)", () => {
    const s = dispatchOk(initialBoardState(), [
      makeRun({ run_id: "z", status: "running", started_at: null }),
      makeRun({ run_id: "a", status: "running", started_at: null }),
      makeRun({ run_id: "m", status: "running", started_at: 10 }),
    ]);
    // Dated run sorts before the undated pair; the undated pair is ordered
    // by id, not left to whatever position the API returned them in.
    expect(s.activeRuns.map((r) => r.run_id)).toEqual(["m", "a", "z"]);
  });

  it("orders active invocations by started_at ascending, oldest first, independent of API order", () => {
    const invs = [
      makeInvocation({ id: "i-new", status: "running", skill: "s", started_at: 300 }),
      makeInvocation({ id: "i-old", status: "running", skill: "s", started_at: 100 }),
    ];
    const forward = dispatchOk(initialBoardState(), [], invs);
    const reversed = dispatchOk(initialBoardState(), [], [...invs].reverse());
    expect(forward.activeInvocations.map((i) => i.id)).toEqual(["i-old", "i-new"]);
    expect(reversed.activeInvocations.map((i) => i.id)).toEqual(["i-old", "i-new"]);
  });

  it("empty board: no runs or invocations produces empty, stable arrays", () => {
    const s = dispatchOk(initialBoardState(), [], []);
    expect(s.activeRuns).toEqual([]);
    expect(s.activeInvocations).toEqual([]);
  });
});

// ─── TICK action ─────────────────────────────────────────────────────────────

describe("boardReducer — TICK", () => {
  it("updates nowSec without touching data", () => {
    const live = dispatchOk(initialBoardState(), [makeRun({ run_id: "r1", status: "running" })]);
    const ticked = boardReducer(live, { type: "TICK", nowSec: 9_999_999 });
    expect(ticked.nowSec).toBe(9_999_999);
    expect(ticked.activeRuns).toHaveLength(1);
    expect(ticked.dataState).toBe("live");
  });
});

describe("systemEmpty", () => {
  it("starts false while loading", () => {
    expect(initialBoardState().systemEmpty).toBe(false);
  });

  it("turns true only when a successful fetch reports no work at all", () => {
    const s = dispatchOk(initialBoardState(), [], [], 1_000_000, []);
    expect(s.systemEmpty).toBe(true);
  });

  it("stays false when any run, invocation, or schedule exists", () => {
    const withRun = dispatchOk(initialBoardState(), [
      makeRun({ run_id: "r1", status: "completed", started_at: 1, ended_at: 2 }),
    ]);
    expect(withRun.systemEmpty).toBe(false);

    const withInv = dispatchOk(
      initialBoardState(),
      [],
      [makeInvocation({ id: "i1", status: "completed", skill: "s" })],
      1_000_000,
      [],
    );
    expect(withInv.systemEmpty).toBe(false);

    const withSched = dispatchOk(initialBoardState(), [], [], 1_000_000, [
      makeSchedule({ id: "sch-1", name: "s" }),
    ]);
    expect(withSched.systemEmpty).toBe(false);
  });

  it("respects last-known schedules when the schedules fetch degrades to null", () => {
    const sched = makeSchedule({ id: "sch-1", name: "s" });
    let s = dispatchOk(initialBoardState(), [], [], 1_000_000, [sched]);
    expect(s.systemEmpty).toBe(false);
    s = dispatchOk(s, [], [], 1_000_001, null);
    expect(s.systemEmpty).toBe(false);
  });

  it("keeps the last-known schedules when the schedules fetch degrades to null", () => {
    const first = makeSchedule({ id: "sch-1", name: "s" });
    const second = makeSchedule({ id: "sch-2", name: "t", enabled: 0 });
    let s = dispatchOk(initialBoardState(), [], [], 1_000_000, [first, second]);
    expect(s.schedules).toEqual([first, second]);
    s = dispatchOk(s, [], [], 1_000_001, null);
    expect(s.schedules).toEqual([first, second]);
    expect(s.schedulesKnown).toBe(true);
  });

  it("stays false when the first schedules fetch is degraded — empty placeholder is not knowledge", () => {
    let s = dispatchOk(initialBoardState(), [], [], 1_000_000, null);
    expect(s.systemEmpty).toBe(false);
    expect(s.schedulesKnown).toBe(false);
    // Once schedules are confirmed empty, the zero state may show.
    s = dispatchOk(s, [], [], 1_000_001, []);
    expect(s.systemEmpty).toBe(true);
    expect(s.schedulesKnown).toBe(true);
  });

  it("stays true across later degraded schedule fetches once schedules were confirmed", () => {
    let s = dispatchOk(initialBoardState(), [], [], 1_000_000, []);
    expect(s.systemEmpty).toBe(true);
    s = dispatchOk(s, [], [], 1_000_001, null);
    expect(s.systemEmpty).toBe(true);
  });

  it("stays false when a gated play is the only work", () => {
    const s = dispatchOk(
      initialBoardState(),
      [],
      [],
      1_000_000,
      [],
      [makeGatedPlay({ id: "p1", topic: "t", play_name: "review" })],
    );
    expect(s.systemEmpty).toBe(false);
  });
});

// ─── Daemon older than 1.2.0: no board route ─────────────────────────────────

describe("boardReducer — daemon without the board route", () => {
  it("starts without the older-daemon mark", () => {
    expect(initialBoardState().attentionRouteMissing).toBe(false);
  });

  it("shows no attention from the older reads, whatever they hold, and marks the daemon too old", () => {
    const nowSec = 1_000_000;
    const s = dispatchOk(
      initialBoardState(),
      [
        makeRun({
          run_id: "failed",
          status: "failed",
          started_at: nowSec - 600,
          ended_at: nowSec - 300,
        }),
        makeRun({ run_id: "gated", status: "needs_review", started_at: nowSec - 600 }),
        makeRun({ run_id: "live", status: "running", started_at: nowSec - 60 }),
      ],
      [makeInvocation({ id: "i1", status: "needs_review", skill: "s" })],
      nowSec,
      [makeSchedule({ id: "sch-1", name: "nightly", consecutive_failures: 5 })],
      [makeGatedPlay({ id: "p1", topic: "t", play_name: "review" })],
    );

    expect(s.attentionItems).toEqual([]);
    expect(s.dischargedAttentionItems).toEqual([]);
    expect(s.unacknowledgedAttentionCount).toBeNull();
    expect(s.attentionRouteMissing).toBe(true);
    // The rest of the board still reads the daemon; a run awaiting review stays on the board.
    expect(s.activeRuns.map((r) => r.run_id)).toEqual(["gated", "live"]);
    expect(s.recentRuns.map((r) => r.run_id)).toContain("failed");
    expect(s.systemEmpty).toBe(false);
    expect(s.dataState).toBe("live");
  });

  it("clears the mark on the first board sample from a daemon upgraded in place", () => {
    const older = dispatchOk(initialBoardState(), [], [], 1_000_000, []);
    expect(older.attentionRouteMissing).toBe(true);

    const upgraded = boardReducer(older, { type: "DATA_SAMPLE", sample: attentionBoardSample() });
    expect(upgraded.attentionRouteMissing).toBe(false);
    expect(upgraded.unacknowledgedAttentionCount).toBe(0);
  });

  it("keeps the mark through a failed poll and a stale mark", () => {
    const older = dispatchOk(initialBoardState(), []);
    const errored = boardReducer(older, { type: "DATA_ERROR", message: "gone" });
    expect(errored.attentionRouteMissing).toBe(true);
    const stale = boardReducer(older, { type: "MARK_STALE" });
    expect(stale.attentionRouteMissing).toBe(true);
  });
});

describe("boardReducer — server attention mapping", () => {
  const projectedRun: AttentionReadItem = {
    id: "run:session-1",
    kind: "run",
    name: "Server label",
    reason: "failed",
    started_at: 999_400,
    href: "/runs/session-1",
    status: "failed",
  };

  function disposition(itemId: string, state: AttentionDisposition["state"]): AttentionDisposition {
    return {
      item_id: itemId,
      state,
      note: null,
      created_at: 999_900,
      updated_at: 999_901,
      expires_at: null,
      actor: "operator",
      source_status: "failed",
      revision: 1,
    };
  }

  it("empty when the server reports no attention", () => {
    const s = boardReducer(initialBoardState(), {
      type: "DATA_SAMPLE",
      sample: attentionBoardSample(),
    });
    expect(s.attentionItems).toEqual([]);
    expect(s.dischargedAttentionItems).toEqual([]);
    expect(s.unacknowledgedAttentionCount).toBe(0);
  });

  it("keys and links a projected run by Session id, not CLI-run provenance", () => {
    const reference = makeRun({
      id: "session-1",
      run_id: "cli-run-1",
      status: "failed",
      started_at: 999_400,
    });
    const sample = attentionBoardSample({
      runs: [reference],
      active: [projectedRun],
      system_empty: false,
      unacknowledged_count: 1,
    });

    const s = boardReducer(initialBoardState(), { type: "DATA_SAMPLE", sample });

    expect(s.attentionItems[0].id).toBe("run:session-1");
    expect(s.attentionItems[0].href).toBe("/runs/session-1");
  });

  it("a matched run's attention-queue name uses the shared browser resolver", () => {
    const run = makeRun({
      id: "session-1",
      run_id: "cli-run-1",
      status: "failed",
      started_at: 999_400,
      playbook_name: "pr-merge-review",
      agent_name: "implementer",
    });
    const sample = attentionBoardSample({
      runs: [run],
      active: [projectedRun],
      system_empty: false,
      unacknowledged_count: 1,
    });

    const s = boardReducer(initialBoardState(), { type: "DATA_SAMPLE", sample });

    expect(s.attentionItems[0].name).toBe(resolveRunLabel(run));
  });

  it("carries the server play feedback and session link as display fields", () => {
    const sample = attentionBoardSample({
      active: [
        {
          id: "play:show-1:p1",
          kind: "play",
          name: "show-1 / p1",
          reason: "gated",
          started_at: "2024-01-01T00:00:00Z",
          status: "running_complete",
          href: "/fleet?s=play-session",
          session_id: "play-session",
          reason_summary: "needs another pass on the retry logic",
        },
      ],
      unacknowledged_count: 1,
      system_empty: false,
    });

    const s = boardReducer(initialBoardState(), { type: "DATA_SAMPLE", sample });

    expect(s.attentionItems).toEqual([
      {
        id: "play:show-1:p1",
        kind: "play",
        name: "show-1 / p1",
        reason: "gated",
        startedAt: "2024-01-01T00:00:00Z",
        status: "running_complete",
        href: "/fleet?s=play-session",
        sessionId: "play-session",
        reasonSummary: "needs another pass on the retry logic",
      },
    ]);
  });

  it("preserves a gated status from an older server that already projects attention", () => {
    const gate: AttentionReadItem = {
      id: "play:t:p",
      kind: "play",
      name: "t / p",
      reason: "gated",
      status: "gated",
      started_at: null,
      href: "/fleet",
    };
    const sample = attentionBoardSample({
      active: [gate],
      unacknowledged_count: 1,
      system_empty: false,
    });
    const board = boardReducer(initialBoardState(), { type: "DATA_SAMPLE", sample });
    expect(board.attentionItems[0]).toMatchObject({
      id: gate.id,
      reason: "gated",
      status: "gated",
    });
  });

  it("carries a server failure summary and leaves an omitted summary absent", () => {
    const sample = attentionBoardSample({
      active: [
        { ...projectedRun, reason_summary: "ProviderQuotaError: usage limit reached" },
        { ...projectedRun, id: "run:another-failure" },
      ],
      unacknowledged_count: 2,
      system_empty: false,
    });

    const s = boardReducer(initialBoardState(), { type: "DATA_SAMPLE", sample });

    expect(s.attentionItems[0].reasonSummary).toBe("ProviderQuotaError: usage limit reached");
    expect(s.attentionItems[1]).not.toHaveProperty("reasonSummary");
  });

  it("uses the server's visible acknowledged rows and the reported unacknowledged count", () => {
    const acknowledged = disposition(projectedRun.id, "acknowledged");
    const sample = attentionBoardSample({
      active: [
        { ...projectedRun, disposition: acknowledged },
        { ...projectedRun, id: "run:open-failure", href: "/runs/open-failure" },
      ],
      unacknowledged_count: 1,
      system_empty: false,
    });

    const s = boardReducer(initialBoardState(), { type: "DATA_SAMPLE", sample });

    expect(s.attentionItems).toHaveLength(2);
    expect(s.attentionItems[0].disposition).toEqual(acknowledged);
    expect(s.attentionItems[1]).not.toHaveProperty("disposition");
    expect(s.dischargedAttentionItems).toEqual([]);
    expect(s.unacknowledgedAttentionCount).toBe(1);
  });

  it("keeps both opaque server arrays in order and leaves an unknown count unknown", () => {
    const sample = attentionBoardSample({
      now: 1_000_003.9,
      sources: {
        gated_plays: {
          state: "never_loaded",
          sampled_at: null,
          error_class: "read_failed",
          truncated: false,
        },
      },
      // This locally eligible run is absent from the server's queue.
      runs: [makeRun({ run_id: "raw-failure", status: "failed", started_at: 999_400 })],
      active: [
        {
          ...projectedRun,
          id: "run:older",
          href: "/runs/older",
          reason: "stale",
          started_at: 999_000,
          status: null,
        },
        {
          id: "sched:nightly",
          kind: "schedule",
          name: "nightly",
          reason: "streak",
          status: "failed",
          href: "/schedules",
          started_at: null,
          streak_count: 3,
        },
      ],
      discharged: [
        {
          ...projectedRun,
          id: "run:older-closed",
          href: "/runs/older-closed",
          started_at: 999_000,
          disposition: disposition("run:older-closed", "resolved"),
        },
        {
          ...projectedRun,
          id: "run:newer-closed",
          href: "/runs/newer-closed",
          started_at: 999_950,
          disposition: disposition("run:newer-closed", "resolved"),
        },
      ],
      unacknowledged_count: null,
      system_empty: false,
    });

    const initial = { ...initialBoardState(), nowSec: 1_000_000 };
    const s = boardReducer(initial, { type: "DATA_SAMPLE", sample });

    expect(s.attentionItems.map((item) => item.id)).toEqual(["run:older", "sched:nightly"]);
    expect(s.dischargedAttentionItems.map((item) => item.id)).toEqual([
      "run:older-closed",
      "run:newer-closed",
    ]);
    expect(s.attentionItems[0]).toMatchObject({ name: "Server label", status: "" });
    expect(s.attentionItems[1]).toMatchObject({ streakCount: 3 });
    expect(s.dischargedAttentionItems[0].disposition?.state).toBe("resolved");
    expect(s.unacknowledgedAttentionCount).toBeNull();
    expect(s.dataState).toBe("live");
    expect(s.nowSec).toBe(1_000_003);
  });
});
