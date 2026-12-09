/**
 * Tests for the watchdog hysteresis logic in useLiveBoard.
 *
 * These tests validate the client-side watchdog timer behavior:
 * - stale badge only after >5s silence
 * - never flaps on a single frame
 * - clears only after stable resumption (>=2 successful fetches)
 *
 * Uses fake timers + vi.mock to avoid real network calls.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import * as React from "react";
import { boardReducer, initialBoardState } from "./boardReducer";
import type { BoardState } from "./boardReducer";
import { useLiveBoard } from "./useLiveBoard";
import * as boardReducerModule from "./boardReducer";
import { attentionBoardSample } from "./attentionBoard.fixture";

vi.mock("@/lib/api", async (importOriginal) => {
  const { ApiError } = await importOriginal<typeof import("@/lib/api")>();
  return {
    ApiError,
    readAttentionBoard: vi.fn().mockRejectedValue(new ApiError(404, "Attention board unavailable")),
    listRuns: vi.fn(),
    listInvocations: vi.fn(),
    listSchedules: vi.fn(),
    // The legacy cases exercise the original five reads after a 404.
    listAttentionDispositions: vi.fn().mockResolvedValue({}),
    listGatedPlays: vi.fn().mockResolvedValue([]),
  };
});

import {
  ApiError,
  listAttentionDispositions,
  listGatedPlays,
  listInvocations,
  listRuns,
  listSchedules,
  readAttentionBoard,
} from "@/lib/api";

// ─── Watchdog hysteresis: pure reducer logic ──────────────────────────────────
// The hysteresis contract is: MARK_STALE only takes effect when dataState=live.
// This is the state machine part; the timing gate is in useLiveBoard (tested separately).

describe("watchdog stale-badge hysteresis — reducer contract", () => {
  it("live → stale on MARK_STALE", () => {
    let s = initialBoardState();
    s = boardReducer(s, { type: "DATA_OK", runs: [], invocations: [], schedules: null, nowSec: 0 });
    expect(s.dataState).toBe("live");
    s = boardReducer(s, { type: "MARK_STALE" });
    expect(s.dataState).toBe("stale");
  });

  it("loading state is immune to MARK_STALE (no flap before first fetch)", () => {
    const s = boardReducer(initialBoardState(), { type: "MARK_STALE" });
    expect(s.dataState).toBe("loading");
  });

  it("error state is immune to MARK_STALE (don't clobber error with stale)", () => {
    let s: BoardState = initialBoardState();
    s = boardReducer(s, { type: "DATA_ERROR", message: "oops" });
    s = boardReducer(s, { type: "MARK_STALE" });
    expect(s.dataState).toBe("error");
    expect(s.errorMessage).toBe("oops");
  });

  it("stale is idempotent: MARK_STALE on already-stale stays stale", () => {
    let s: BoardState = initialBoardState();
    s = boardReducer(s, { type: "DATA_OK", runs: [], invocations: [], schedules: null, nowSec: 0 });
    s = boardReducer(s, { type: "MARK_STALE" });
    s = boardReducer(s, { type: "MARK_STALE" });
    expect(s.dataState).toBe("stale");
  });

  it("stale clears on DATA_OK (live resumption)", () => {
    let s: BoardState = initialBoardState();
    s = boardReducer(s, { type: "DATA_OK", runs: [], invocations: [], schedules: null, nowSec: 0 });
    s = boardReducer(s, { type: "MARK_STALE" });
    expect(s.dataState).toBe("stale");
    s = boardReducer(s, { type: "DATA_OK", runs: [], invocations: [], schedules: null, nowSec: 1 });
    expect(s.dataState).toBe("live");
  });
});

// ─── Watchdog hysteresis: timing logic (fake timers) ─────────────────────────
// We test the TIMING gate separately using fake timers and manually driven state.
// This avoids mounting React hooks in unit tests.

describe("watchdog timing — 5s silence gate", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("does not mark stale before 5s silence", () => {
    // Simulate the watchdog interval logic directly
    let state: BoardState = initialBoardState();
    // Make it live first
    state = boardReducer(state, {
      type: "DATA_OK",
      runs: [],
      invocations: [],
      schedules: null,
      nowSec: 0,
    });
    expect(state.dataState).toBe("live");

    // Simulate 4900ms passing — watchdog should NOT fire (< 5s)
    let lastSuccessAt = Date.now();
    const STALE_THRESHOLD_MS = 5_000;

    vi.advanceTimersByTime(4_900);
    const silent = Date.now() - lastSuccessAt > STALE_THRESHOLD_MS;
    expect(silent).toBe(false);

    if (silent) {
      state = boardReducer(state, { type: "MARK_STALE" });
    }
    expect(state.dataState).toBe("live");
  });

  it("marks stale after 5s silence", () => {
    let state: BoardState = initialBoardState();
    state = boardReducer(state, {
      type: "DATA_OK",
      runs: [],
      invocations: [],
      schedules: null,
      nowSec: 0,
    });

    let lastSuccessAt = Date.now();
    const STALE_THRESHOLD_MS = 5_000;

    vi.advanceTimersByTime(5_100);
    const silent = Date.now() - lastSuccessAt > STALE_THRESHOLD_MS;
    expect(silent).toBe(true);

    if (silent) {
      state = boardReducer(state, { type: "MARK_STALE" });
    }
    expect(state.dataState).toBe("stale");
  });

  it("clears stale after 2 successful fetches (stable resumption)", () => {
    let state: BoardState = initialBoardState();
    state = boardReducer(state, {
      type: "DATA_OK",
      runs: [],
      invocations: [],
      schedules: null,
      nowSec: 0,
    });
    state = boardReducer(state, { type: "MARK_STALE" });
    expect(state.dataState).toBe("stale");

    // Simulate hysteresis: was stale, need >=2 successes to clear
    let wasStale = true;
    let successStreak = 0;
    const STABLE_RESUMPTION_COUNT = 2;

    // First fetch success — streak not met yet
    successStreak += 1;
    let cleared = !wasStale || successStreak >= STABLE_RESUMPTION_COUNT;
    if (cleared) {
      wasStale = false;
      state = boardReducer(state, {
        type: "DATA_OK",
        runs: [],
        invocations: [],
        schedules: null,
        nowSec: 1,
      });
    }
    expect(successStreak).toBe(1);
    // Still stale because we haven't cleared yet
    expect(state.dataState).toBe("stale");

    // Second fetch success — meets threshold
    successStreak += 1;
    cleared = !wasStale || successStreak >= STABLE_RESUMPTION_COUNT;
    if (cleared) {
      wasStale = false;
      state = boardReducer(state, {
        type: "DATA_OK",
        runs: [],
        invocations: [],
        schedules: null,
        nowSec: 2,
      });
    }
    expect(successStreak).toBe(2);
    expect(state.dataState).toBe("live");
  });

  it("single success does not clear stale (anti-flap)", () => {
    let state: BoardState = initialBoardState();
    state = boardReducer(state, {
      type: "DATA_OK",
      runs: [],
      invocations: [],
      schedules: null,
      nowSec: 0,
    });
    state = boardReducer(state, { type: "MARK_STALE" });

    let wasStale = true;
    let successStreak = 0;
    const STABLE_RESUMPTION_COUNT = 2;

    // One success — not enough
    successStreak += 1;
    const cleared = !wasStale || successStreak >= STABLE_RESUMPTION_COUNT;
    if (cleared) {
      state = boardReducer(state, {
        type: "DATA_OK",
        runs: [],
        invocations: [],
        schedules: null,
        nowSec: 1,
      });
    }

    // Still stale — anti-flap gate held
    expect(state.dataState).toBe("stale");
  });
});

// ─── useLiveBoard — mounted behavior (real fetch path, mocked api module) ────
// Mirrors the usePulse.test.tsx mounting pattern: react-dom/client + act,
// no Testing Library dependency.

describe("useLiveBoard — schedules degrade-to-null on fetch failure", () => {
  let container: HTMLDivElement;
  let root: Root;
  let unmounted: boolean;
  let latest: BoardState | null;

  function Harness() {
    latest = useLiveBoard();
    return null;
  }

  beforeEach(() => {
    vi.mocked(listRuns).mockReset();
    vi.mocked(listInvocations).mockReset();
    vi.mocked(listSchedules).mockReset();
    container = document.createElement("div");
    document.body.appendChild(container);
    latest = null;
    unmounted = false;
  });

  afterEach(() => {
    if (!unmounted) {
      act(() => {
        root.unmount();
      });
    }
    container.remove();
  });

  it("still reaches DATA_OK with schedules: null when listSchedules rejects but runs/invocations resolve", async () => {
    vi.mocked(listRuns).mockResolvedValue({
      runs: [],
      page: 1,
      per_page: 200,
      total: 0,
      total_pages: 1,
      has_next: false,
      has_prev: false,
    });
    vi.mocked(listInvocations).mockResolvedValue({
      invocations: [],
      limit: 100,
      offset: 0,
      has_next: false,
      total: 0,
      completed_total: 0,
    });
    vi.mocked(listSchedules).mockRejectedValue(new Error("schedules endpoint down"));

    await act(async () => {
      root = createRoot(container);
      root.render(React.createElement(Harness));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(latest?.dataState).toBe("live");
    expect(latest?.schedules).toEqual([]);
    expect(latest?.schedulesKnown).toBe(false);
  });

  it("retains the prior schedule list once a later poll's schedules fetch fails", async () => {
    vi.useFakeTimers();
    const sched = {
      id: "s1",
      name: "nightly",
      description: null,
      enabled: 1,
      trigger_type: "cron" as const,
      cron_expr: "0 0 * * *",
      interval_sec: null,
      github_repo: null,
      poll_interval_sec: null,
      action_kind: "agent" as const,
      action_model: null,
      action_prompt: null,
      action_agent: null,
      action_playbook: null,
      action_project: null,
      on_success: null,
      on_fail: null,
      last_fired_at: null,
      next_fire_at: null,
      missed_fire_policy: "skip",
      overlap_policy: "skip",
      project: null,
      created_at: 0,
      updated_at: 0,
    };
    const runsResp = {
      runs: [],
      page: 1,
      per_page: 200,
      total: 0,
      total_pages: 1,
      has_next: false,
      has_prev: false,
    };
    const invsResp = {
      invocations: [],
      limit: 100,
      offset: 0,
      has_next: false,
      total: 0,
      completed_total: 0,
    };

    vi.mocked(listRuns).mockResolvedValue(runsResp);
    vi.mocked(listInvocations).mockResolvedValue(invsResp);
    vi.mocked(listSchedules).mockResolvedValueOnce({ schedules: [sched] });

    await act(async () => {
      root = createRoot(container);
      root.render(React.createElement(Harness));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(latest?.schedules).toEqual([sched]);
    expect(latest?.schedulesKnown).toBe(true);

    // Next poll (3s interval): schedules fetch fails — the reducer must keep
    // the last-known list rather than clearing it.
    vi.mocked(listSchedules).mockRejectedValueOnce(new Error("boom"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3_000);
    });
    expect(latest?.schedules).toEqual([sched]);
    expect(latest?.schedulesKnown).toBe(true);

    vi.useRealTimers();
  });
});

// ─── Poll overlap ─────────────────────────────────────────────────────────────
// The board polls on a fixed interval. The interval says how often to *want*
// fresh data, not how many requests may be open at once. When a fetch outlives
// the interval, an unguarded poller opens another one on every tick while the
// earlier ones are still outstanding, so the outstanding count grows for as
// long as the slowness lasts and the first request never gets answered.

describe("useLiveBoard — a poll slower than the interval does not stack", () => {
  let container: HTMLDivElement;
  let root: Root;
  let latestState: BoardState | null;

  function Harness() {
    latestState = useLiveBoard();
    return null;
  }

  beforeEach(() => {
    vi.mocked(listRuns).mockReset();
    vi.mocked(listInvocations).mockReset();
    vi.mocked(listSchedules).mockReset();
    container = document.createElement("div");
    document.body.appendChild(container);
    latestState = null;
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    container.remove();
    vi.useRealTimers();
  });

  it("opens no second request while the first is still outstanding", async () => {
    vi.useFakeTimers();
    // Never settles, so the first poll is still in flight for the whole test.
    vi.mocked(listRuns).mockReturnValue(new Promise<never>(() => {}));
    vi.mocked(listInvocations).mockReturnValue(new Promise<never>(() => {}));
    vi.mocked(listSchedules).mockReturnValue(new Promise<never>(() => {}));

    await act(async () => {
      root = createRoot(container);
      root.render(React.createElement(Harness));
    });

    expect(vi.mocked(listInvocations)).toHaveBeenCalledTimes(1);

    // Five interval periods elapse with that first fetch still pending.
    await act(async () => {
      vi.advanceTimersByTime(5 * 3_000);
    });

    // Unguarded this is 6 — the opening poll plus one per tick — which is the
    // defect: at a 50s fetch and a 3s interval the count climbs to ~17 and the
    // board renders nothing at all.
    expect(vi.mocked(listInvocations)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listRuns)).toHaveBeenCalledTimes(1);
  });

  it("goes live on a fetch slower than the stale threshold", async () => {
    vi.useFakeTimers();
    // 8s per fetch: longer than the 5s watchdog, so every gap between
    // successes trips "stale". That is an ordinary slow backend, not a fault,
    // and the board still owes the operator the data it successfully fetched.
    const slow = <T>(value: T) =>
      new Promise<T>((resolve) => setTimeout(() => resolve(value), 8_000));

    vi.mocked(listRuns).mockImplementation(() =>
      slow({
        runs: [],
        page: 1,
        per_page: 200,
        total: 0,
        total_pages: 1,
        has_next: false,
        has_prev: false,
      }),
    );
    vi.mocked(listInvocations).mockImplementation(() =>
      slow({
        invocations: [],
        limit: 100,
        offset: 0,
        has_next: false,
        total: 0,
        completed_total: 0,
      }),
    );
    vi.mocked(listSchedules).mockImplementation(() => slow({ schedules: [] }));

    await act(async () => {
      root = createRoot(container);
      root.render(React.createElement(Harness));
    });

    // Four full fetch cycles. The watchdog fires ~3 times inside each one.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4 * 11_000);
    });

    // The hysteresis exists to stop a stale badge flapping, not to withhold
    // data. Zeroing the success streak on every watchdog tick means a backend
    // slower than the threshold can never accumulate the consecutive
    // successes the gate asks for, so the board stays on its loading skeleton
    // forever while fetch after fetch succeeds.
    expect(latestState?.dataState).not.toBe("loading");
  });
});

// ─── The stale badge settles ─────────────────────────────────────────────────
// The watchdog writes the state it reads. Re-dispatching MARK_STALE on every
// tick after the badge is already stale keeps the board committing forever,
// which is the shape that ends in React's "Maximum update depth exceeded".
// This mounts the real hook, lets the board settle into stale, and counts the
// actions over a long silence.

describe("useLiveBoard — a settled stale board stops dispatching", () => {
  let container: HTMLDivElement;
  let root: Root;
  let latestState: BoardState | null;

  function Harness() {
    latestState = useLiveBoard();
    return null;
  }

  beforeEach(() => {
    vi.mocked(listRuns).mockReset();
    vi.mocked(listInvocations).mockReset();
    vi.mocked(listSchedules).mockReset();
    // The first two polls succeed; after that the backend goes silent so the
    // watchdog is the only writer left.
    vi.mocked(listRuns)
      .mockResolvedValueOnce({ runs: [] } as never)
      .mockResolvedValueOnce({ runs: [] } as never)
      .mockReturnValue(new Promise<never>(() => {}));
    vi.mocked(listInvocations).mockResolvedValue({ invocations: [] } as never);
    vi.mocked(listSchedules).mockResolvedValue({ schedules: [] } as never);
    container = document.createElement("div");
    document.body.appendChild(container);
    latestState = null;
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("dispatches MARK_STALE once for one silence, not once per watchdog tick", async () => {
    vi.useFakeTimers();
    // Re-renders do not prove the dispatch stopped: the reducer returns the
    // same state for a repeated MARK_STALE, so React bails out while the hook
    // still dispatches every tick. Count the actions at the reducer instead.
    const dispatched: string[] = [];
    const original = boardReducerModule.boardReducer;
    const spy = vi.spyOn(boardReducerModule, "boardReducer").mockImplementation((state, action) => {
      dispatched.push(action.type);
      return original(state, action);
    });
    try {
      await act(async () => {
        root = createRoot(container);
        root.render(React.createElement(Harness));
      });
      // Two consecutive successes: live, and hysteresis satisfied.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3_000);
      });
      expect(latestState?.dataState).toBe("live");

      // Silence past the 5s threshold arms the badge.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(8_000);
      });
      expect(latestState?.dataState).toBe("stale");

      // Twelve more seconds of silence is twelve watchdog ticks. Only the
      // per-second duration tick may commit, and only when the second changes;
      // the stale transition itself must not be repeated.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(12_000);
      });
      expect(latestState?.dataState).toBe("stale");
      // A settled board may commit for the duration tick, but the stale
      // transition itself must not be dispatched again.
      expect(dispatched.filter((type) => type === "MARK_STALE")).toHaveLength(1);
    } finally {
      spy.mockRestore();
    }
  });
});

// ─── A failure between stale and recovery ────────────────────────────────────
// Each poll's runs request is held open until the test settles it, so the
// order of successes, failures and silences is exact.

describe("useLiveBoard — a failed poll around the stale badge", () => {
  let container: HTMLDivElement;
  let root: Root;
  let latestState: BoardState | null;
  let runsRequests: Array<{ resolve: (v: unknown) => void; reject: (e: unknown) => void }>;

  function Harness() {
    latestState = useLiveBoard();
    return null;
  }

  beforeEach(() => {
    runsRequests = [];
    vi.mocked(listRuns).mockReset();
    vi.mocked(listInvocations).mockReset();
    vi.mocked(listSchedules).mockReset();
    vi.mocked(listRuns).mockImplementation(
      () =>
        new Promise((resolve, reject) => {
          runsRequests.push({ resolve, reject });
        }) as never,
    );
    vi.mocked(listInvocations).mockResolvedValue({ invocations: [] } as never);
    vi.mocked(listSchedules).mockResolvedValue({ schedules: [] } as never);
    container = document.createElement("div");
    document.body.appendChild(container);
    latestState = null;
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  async function settle(index: number, outcome: "ok" | "fail") {
    expect(runsRequests).toHaveLength(index + 1);
    await act(async () => {
      if (outcome === "ok") runsRequests[index].resolve({ runs: [] });
      else runsRequests[index].reject(new Error("backend down"));
    });
  }

  async function advance(ms: number) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  it("does not mark stale again after a success the hysteresis held back", async () => {
    vi.useFakeTimers();
    const dispatched: string[] = [];
    const original = boardReducerModule.boardReducer;
    const spy = vi.spyOn(boardReducerModule, "boardReducer").mockImplementation((state, action) => {
      dispatched.push(action.type);
      return original(state, action);
    });
    try {
      await act(async () => {
        root = createRoot(container);
        root.render(React.createElement(Harness));
      });
      await settle(0, "ok");
      await advance(3_000);
      await settle(1, "ok");
      expect(latestState?.dataState).toBe("live");

      // Poll 3 goes silent past the threshold: the badge turns stale once.
      await advance(7_000);
      expect(latestState?.dataState).toBe("stale");
      expect(dispatched.filter((type) => type === "MARK_STALE")).toHaveLength(1);

      // Poll 3 comes back once. One success after a stale badge is held back,
      // so the board has not resumed.
      const dataOkBeforeSuccess = dispatched.filter((type) => type === "DATA_OK").length;
      await settle(2, "ok");
      expect(latestState?.dataState).toBe("stale");
      expect(dispatched.filter((type) => type === "DATA_OK")).toHaveLength(dataOkBeforeSuccess);

      // Six seconds of silence. The board has not resumed since the badge was
      // set, so this silence is no new transition.
      await advance(6_000);
      expect(dispatched.filter((type) => type === "DATA_OK")).toHaveLength(dataOkBeforeSuccess);
      expect(dispatched.filter((type) => type === "MARK_STALE")).toHaveLength(1);
    } finally {
      spy.mockRestore();
    }
  });

  it("shows the first success after a failure, instead of holding it back behind the stale hysteresis", async () => {
    vi.useFakeTimers();
    await act(async () => {
      root = createRoot(container);
      root.render(React.createElement(Harness));
    });
    await settle(0, "ok");
    expect(latestState?.dataState).toBe("live");

    // Poll 2 fails, and the watchdog passes the threshold while the error shows.
    await advance(3_000);
    await settle(1, "fail");
    expect(latestState?.dataState).toBe("error");
    await advance(3_000);

    // Poll 3 succeeds once: the error gives way to the fresh data.
    await settle(2, "ok");
    expect(latestState?.dataState).toBe("live");

    // Silence after it is an ordinary stale transition.
    await advance(10_000);
    expect(latestState?.dataState).toBe("stale");
  });

  it("counts resumption from the first success after the silence, not from a success before it", async () => {
    vi.useFakeTimers();
    await act(async () => {
      root = createRoot(container);
      root.render(React.createElement(Harness));
    });
    // One success, then poll 2 goes silent past the threshold.
    await settle(0, "ok");
    await advance(3_000);
    await advance(6_000);
    expect(latestState?.dataState).toBe("stale");

    // Poll 2 comes back. With the success before the silence counted, this
    // would be the second in a row and clear the badge on one frame.
    await settle(1, "ok");
    expect(latestState?.dataState).toBe("stale");

    // A second success after the silence resumes the board.
    await advance(3_000);
    await settle(2, "ok");
    expect(latestState?.dataState).toBe("live");
  });

  it("shows the first success after a stale badge gave way to an error", async () => {
    vi.useFakeTimers();
    await act(async () => {
      root = createRoot(container);
      root.render(React.createElement(Harness));
    });
    await settle(0, "ok");
    await advance(3_000);
    await advance(6_000);
    expect(latestState?.dataState).toBe("stale");

    // Poll 2 fails after the badge was set: the error replaces it.
    await settle(1, "fail");
    expect(latestState?.dataState).toBe("error");

    // Poll 3 succeeds once: the error gives way to the fresh data, as it does
    // when no stale badge came before the failure.
    await advance(3_000);
    await settle(2, "ok");
    expect(latestState?.dataState).toBe("live");
  });
});

describe("useLiveBoard — attention endpoint rollout", () => {
  let container: HTMLDivElement;
  let root: Root;
  let latest: BoardState | null;
  const legacyReads = [
    listRuns,
    listInvocations,
    listSchedules,
    listAttentionDispositions,
    listGatedPlays,
  ];

  function Harness() {
    latest = useLiveBoard();
    return null;
  }

  async function mount() {
    await act(async () => {
      root = createRoot(container);
      root.render(React.createElement(Harness));
    });
  }

  beforeEach(() => {
    vi.mocked(readAttentionBoard).mockClear();
    for (const read of legacyReads) vi.mocked(read).mockClear();
    container = document.createElement("div");
    document.body.appendChild(container);
    latest = null;
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    vi.useRealTimers();
    // Older-server cases elsewhere in the suite start from a proven 404.
    vi.mocked(readAttentionBoard)
      .mockReset()
      .mockRejectedValue(new ApiError(404, "Attention board unavailable"));
    vi.mocked(listRuns).mockReset();
    vi.mocked(listInvocations).mockReset();
    vi.mocked(listSchedules).mockReset();
    vi.mocked(listAttentionDispositions).mockReset().mockResolvedValue({});
    vi.mocked(listGatedPlays).mockReset().mockResolvedValue([]);
  });

  it("uses one attention board read when the route is available", async () => {
    vi.mocked(readAttentionBoard).mockResolvedValueOnce(attentionBoardSample());

    await mount();

    expect(readAttentionBoard).toHaveBeenCalledOnce();
    for (const read of legacyReads) expect(read).not.toHaveBeenCalled();
    expect(latest?.dataState).toBe("live");
    expect(latest?.systemEmpty).toBe(true);
    expect(latest?.unacknowledgedAttentionCount).toBe(0);
  });

  it("keeps a partial sample live with an unknown count and without the empty state", async () => {
    vi.mocked(readAttentionBoard).mockResolvedValueOnce(
      attentionBoardSample({
        sources: {
          schedules: {
            state: "never_loaded",
            sampled_at: null,
            error_class: "timeout",
            truncated: false,
          },
        },
        unacknowledged_count: null,
        system_empty: false,
      }),
    );

    await mount();

    expect(readAttentionBoard).toHaveBeenCalledOnce();
    for (const read of legacyReads) expect(read).not.toHaveBeenCalled();
    expect(latest?.dataState).toBe("live");
    expect(latest?.unacknowledgedAttentionCount).toBeNull();
    expect(latest?.systemEmpty).toBe(false);
  });

  it("reads the same five legacy endpoints when the board route returns HTTP 404", async () => {
    vi.mocked(readAttentionBoard).mockRejectedValueOnce(new ApiError(404, "Route not found"));
    vi.mocked(listRuns).mockResolvedValueOnce({
      runs: [{ id: "session-1", run_id: null, status: "running", started_at: 100 }],
      page: 1,
      per_page: 200,
      total: 1,
      total_pages: 1,
      has_next: false,
      has_prev: false,
    });
    vi.mocked(listInvocations).mockResolvedValueOnce({
      invocations: [],
      limit: 100,
      offset: 0,
      total: 0,
      completed_total: 0,
      has_next: false,
    });
    vi.mocked(listSchedules).mockResolvedValueOnce({ schedules: [] });

    vi.mocked(listGatedPlays).mockResolvedValueOnce([
      {
        id: "play:show:review",
        topic: "show",
        play_name: "review",
        live_state: "unavailable",
        status: null,
        started_at: null,
        updated_at: null,
        feedback: null,
        session_id: null,
      },
    ]);

    await mount();

    expect(readAttentionBoard).toHaveBeenCalledOnce();
    for (const read of legacyReads) {
      expect(read).toHaveBeenCalledOnce();
      expect(vi.mocked(read).mock.invocationCallOrder[0]).toBeGreaterThan(
        vi.mocked(readAttentionBoard).mock.invocationCallOrder[0],
      );
    }
    expect(listRuns).toHaveBeenCalledWith({ per_page: 200 });
    expect(listInvocations).toHaveBeenCalledWith({ limit: 100 });
    expect(listSchedules).toHaveBeenCalledWith({ enabled: true });
    expect(listAttentionDispositions).toHaveBeenCalledWith();
    expect(listGatedPlays).toHaveBeenCalledWith();
    expect(latest?.attentionItems).toHaveLength(1);
    expect(latest?.attentionItems[0]).toMatchObject({
      id: "play:show:review",
      reason: "unavailable",
      status: null,
    });
    expect(latest?.unacknowledgedAttentionCount).toBe(1);
    expect(latest?.dataState).toBe("live");
    expect(latest?.activeRuns.map((run) => run.id)).toEqual(["session-1"]);
  });

  it.each([
    ["HTTP 503", new ApiError(503, "Service unavailable")],
    ["network failure", new TypeError("Failed to fetch")],
    ["timeout", new DOMException("Request timed out", "TimeoutError")],
    [
      "non-HTTP error carrying 404",
      Object.assign(new Error("Unexpected failure"), { status: 404 }),
    ],
  ])("does not invoke the legacy endpoints on %s", async (_name, error) => {
    vi.mocked(readAttentionBoard).mockRejectedValueOnce(error);

    await mount();

    expect(readAttentionBoard).toHaveBeenCalledOnce();
    for (const read of legacyReads) expect(read).not.toHaveBeenCalled();
    expect(latest?.dataState).toBe("error");
    expect(latest?.errorMessage).toBe(error.message);
  });

  function serveOlderEndpoints() {
    vi.mocked(listRuns).mockResolvedValue({ runs: [] } as never);
    vi.mocked(listInvocations).mockResolvedValue({ invocations: [] } as never);
    vi.mocked(listSchedules).mockResolvedValue({ schedules: [] } as never);
  }

  async function advance(ms: number) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  it("after a 404 polls only the older endpoints instead of asking for the board every poll", async () => {
    vi.useFakeTimers();
    serveOlderEndpoints();

    await mount();
    await advance(3 * 3_000);

    expect(readAttentionBoard).toHaveBeenCalledOnce();
    expect(listRuns).toHaveBeenCalledTimes(4);
    expect(latest?.dataState).toBe("live");
  });

  it("asks for the board again a minute after its 404 and uses it once the daemon serves it", async () => {
    vi.useFakeTimers();
    serveOlderEndpoints();

    await mount();
    vi.mocked(readAttentionBoard).mockResolvedValue(attentionBoardSample());
    await advance(57_000);
    expect(readAttentionBoard).toHaveBeenCalledOnce();

    await advance(3_000);
    expect(readAttentionBoard).toHaveBeenCalledTimes(2);
    const olderPolls = vi.mocked(listRuns).mock.calls.length;

    await advance(3_000);
    expect(readAttentionBoard).toHaveBeenCalledTimes(3);
    expect(listRuns).toHaveBeenCalledTimes(olderPolls);
    expect(latest?.dataState).toBe("live");
  });

  it("asks again after the minute even when the board route is still missing", async () => {
    vi.useFakeTimers();
    serveOlderEndpoints();

    await mount();
    await advance(60_000);
    expect(readAttentionBoard).toHaveBeenCalledTimes(2);

    await advance(57_000);
    expect(readAttentionBoard).toHaveBeenCalledTimes(2);
    await advance(3_000);
    expect(readAttentionBoard).toHaveBeenCalledTimes(3);
  });
});
