/**
 * useFleet reads live work from the server's active filter and falls back to
 * the newest page when the server does not understand that filter.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import * as React from "react";
import type { InvocationListParams, InvocationSummary, RunListParams } from "@/lib/api";
import type { RunSummary } from "@/lib/types";
import type { FleetState } from "./fleetReducer";
import { useFleet } from "./useFleet";

vi.mock("@/lib/api", () => ({
  listRuns: vi.fn(),
  listInvocations: vi.fn(),
}));

import { listInvocations, listRuns } from "@/lib/api";

function run(id: string, status: string): RunSummary {
  return {
    id,
    run_id: id,
    status,
    playbook_name: null,
    agent_name: null,
    invocation_kind: null,
    show_topic: null,
    show_play_name: null,
    source_kind: "api",
    effective_health: null,
    last_message_at: null,
    invocation_id: null,
    started_at: 999_900,
    ended_at: status === "running" ? null : 999_950,
    branch_count: 0,
    message_count: 0,
  };
}

function invocation(id: string, status: string): InvocationSummary {
  return {
    id,
    skill: "deploy",
    status,
    plugin: null,
    prompt: null,
    started_at: 999_900,
    ended_at: null,
    session_count: 0,
    created_at: 0,
    updated_at: 0,
    node_metadata: null,
    project: null,
    project_source: null,
  };
}

function runsPage(runs: RunSummary[], hasNext: boolean, activeOnly?: boolean) {
  return {
    runs,
    page: 1,
    per_page: 200,
    total: runs.length,
    total_pages: 1,
    has_next: hasNext,
    has_prev: false,
    ...(activeOnly === undefined ? {} : { active_only: activeOnly }),
  };
}

function invocationsPage(invocations: InvocationSummary[], activeOnly?: boolean, hasNext = false) {
  return {
    invocations,
    limit: 200,
    offset: 0,
    has_next: hasNext,
    total: invocations.length,
    completed_total: 0,
    ...(activeOnly === undefined ? {} : { active_only: activeOnly }),
  };
}

describe("useFleet — active reads", () => {
  let container: HTMLDivElement;
  let root: Root;
  let latest: FleetState | null;

  function Harness() {
    latest = useFleet();
    return null;
  }

  async function mount() {
    await act(async () => {
      root = createRoot(container);
      root.render(React.createElement(Harness));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  }

  beforeEach(() => {
    vi.mocked(listRuns).mockReset();
    vi.mocked(listInvocations).mockReset();
    container = document.createElement("div");
    document.body.appendChild(container);
    latest = null;
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    container.remove();
  });

  it("shows running work that is absent from the newest page when the server applies the filter", async () => {
    vi.mocked(listInvocations).mockImplementation(async (params?: InvocationListParams) =>
      params?.status === "active"
        ? invocationsPage([invocation("inv-live", "running")], true)
        : invocationsPage([]),
    );
    vi.mocked(listRuns).mockImplementation(async (params?: RunListParams) =>
      params?.status?.includes("active")
        ? runsPage([run("live-1", "running")], false, true)
        : runsPage([run("done-1", "completed")], true, false),
    );

    await mount();

    expect(listInvocations).toHaveBeenCalledTimes(1);
    expect(listInvocations).toHaveBeenCalledWith({ status: "active", limit: 200 });
    expect(listRuns).toHaveBeenCalledWith(
      expect.objectContaining({ per_page: 200, status: ["active"] }),
    );
    expect(latest?.dataState).toBe("live");
    expect(latest?.orgUnits.map((u) => u.id)).toEqual(["inv-live", "__direct__"]);
    expect(latest?.orgUnits.flatMap((u) => u.agents.map((a) => a.id))).toEqual(["live-1"]);
    expect(latest?.recent.map((r) => r.id)).toEqual(["done-1"]);
    expect(latest?.runsHasNext).toBe(true);
  });

  it("falls back to the unfiltered reads when the server does not flag the active page", async () => {
    // An older server reads "active" as a stored status: empty pages, no flag.
    vi.mocked(listInvocations).mockImplementation(async (params?: InvocationListParams) =>
      params?.status === "active"
        ? invocationsPage([])
        : invocationsPage([invocation("inv-live", "running")]),
    );
    vi.mocked(listRuns).mockImplementation(async (params?: RunListParams) =>
      params?.status?.includes("active")
        ? runsPage([], false)
        : runsPage([run("live-1", "running"), run("done-1", "completed")], false),
    );

    await mount();

    expect(listInvocations).toHaveBeenCalledTimes(2);
    expect(listInvocations).toHaveBeenLastCalledWith({ limit: 200 });
    expect(latest?.orgUnits.map((u) => u.id)).toEqual(["inv-live", "__direct__"]);
    expect(latest?.orgUnits.flatMap((u) => u.agents.map((a) => a.id))).toEqual(["live-1"]);
    expect(latest?.recent.map((r) => r.id)).toEqual(["done-1"]);
  });

  it("follows every active page so work past the first page stays in view", async () => {
    vi.mocked(listInvocations).mockImplementation(async (params?: InvocationListParams) => {
      if (params?.status !== "active") return invocationsPage([]);
      return params.offset === undefined
        ? invocationsPage([invocation("inv-1", "running")], true, true)
        : invocationsPage([invocation("inv-2", "running")], true, false);
    });
    vi.mocked(listRuns).mockImplementation(async (params?: RunListParams) => {
      if (!params?.status?.includes("active")) return runsPage([], false, false);
      return (params.page ?? 1) === 1
        ? runsPage([run("live-1", "running")], true, true)
        : runsPage([run("live-1", "running"), run("live-2", "running")], false, true);
    });

    await mount();

    expect(listInvocations).toHaveBeenCalledWith({ status: "active", limit: 200, offset: 1 });
    expect(listRuns).toHaveBeenCalledWith(
      expect.objectContaining({ page: 2, per_page: 200, status: ["active"] }),
    );
    expect(latest?.orgUnits.map((u) => u.id).sort()).toEqual(["__direct__", "inv-1", "inv-2"]);
    // live-1 moved onto the second page while it was read and is listed once.
    expect(latest?.orgUnits.flatMap((u) => u.agents.map((a) => a.id))).toEqual([
      "live-1",
      "live-2",
    ]);
  });

  it("follows the server's cursor on the active invocation list when it gives one", async () => {
    vi.mocked(listInvocations).mockImplementation(async (params?: InvocationListParams) => {
      if (params?.status !== "active") return invocationsPage([]);
      return params.cursor === undefined
        ? {
            ...invocationsPage([invocation("inv-1", "running")], true, true),
            next_cursor: "after-inv-1",
          }
        : { ...invocationsPage([invocation("inv-2", "running")], true, false), next_cursor: null };
    });
    vi.mocked(listRuns).mockImplementation(async (params?: RunListParams) =>
      runsPage([], false, params?.status?.includes("active") === true),
    );

    await mount();

    expect(listInvocations).toHaveBeenCalledWith({
      status: "active",
      limit: 200,
      cursor: "after-inv-1",
    });
    const offsets = vi.mocked(listInvocations).mock.calls.filter(([p]) => p?.offset !== undefined);
    expect(offsets).toEqual([]);
    expect(latest?.orgUnits.map((u) => u.id).sort()).toEqual(["inv-1", "inv-2"]);
  });

  it("follows the server's cursor on the active run list when it gives one", async () => {
    vi.mocked(listInvocations).mockImplementation(async (params?: InvocationListParams) =>
      invocationsPage([], params?.status === "active"),
    );
    vi.mocked(listRuns).mockImplementation(async (params?: RunListParams) => {
      if (!params?.status?.includes("active")) return runsPage([], false, false);
      return params.cursor === undefined
        ? { ...runsPage([run("live-1", "running")], true, true), next_cursor: "after-live-1" }
        : { ...runsPage([run("live-2", "running")], false, true), next_cursor: null };
    });

    await mount();

    expect(listRuns).toHaveBeenCalledWith(
      expect.objectContaining({ per_page: 200, status: ["active"], cursor: "after-live-1" }),
    );
    const byPage = vi
      .mocked(listRuns)
      .mock.calls.filter(([p]) => p?.status?.includes("active") && p.page !== undefined);
    expect(byPage).toEqual([]);
    expect(latest?.orgUnits.flatMap((u) => u.agents.map((a) => a.id))).toEqual([
      "live-1",
      "live-2",
    ]);
  });

  it("stops following active pages at the bound when the server never ends them", async () => {
    vi.mocked(listInvocations).mockImplementation(async () => invocationsPage([], true));
    vi.mocked(listRuns).mockImplementation(async (params?: RunListParams) => {
      if (!params?.status?.includes("active")) return runsPage([], false, false);
      const page = params.page ?? 1;
      return runsPage([run(`live-${page}`, "running")], true, true);
    });

    await mount();

    const activeCalls = vi
      .mocked(listRuns)
      .mock.calls.filter(([params]) => params?.status?.includes("active"));
    expect(activeCalls).toHaveLength(25);
    expect(latest?.orgUnits.flatMap((u) => u.agents.map((a) => a.id))).toHaveLength(25);
    expect(latest?.activeSetCut).toBe(true);
  });

  it("carries the invocation read's has_next to the view when its bound stops it", async () => {
    vi.mocked(listInvocations).mockImplementation(async (params?: InvocationListParams) => {
      if (params?.status !== "active") return invocationsPage([]);
      return invocationsPage([invocation(`inv-${params.offset ?? 0}`, "running")], true, true);
    });
    vi.mocked(listRuns).mockImplementation(async (params?: RunListParams) =>
      runsPage([], false, params?.status?.includes("active") === true),
    );

    await mount();

    const activeCalls = vi
      .mocked(listInvocations)
      .mock.calls.filter(([params]) => params?.status === "active");
    expect(activeCalls).toHaveLength(25);
    expect(latest?.orgUnits.filter((u) => u.id.startsWith("inv-"))).toHaveLength(25);
    expect(latest?.activeSetCut).toBe(true);
  });

  it("reports the active set whole once every active read reaches its last page", async () => {
    vi.mocked(listInvocations).mockImplementation(async (params?: InvocationListParams) =>
      invocationsPage(
        [invocation("inv-1", "running")],
        params?.status === "active" ? true : undefined,
      ),
    );
    vi.mocked(listRuns).mockImplementation(async (params?: RunListParams) =>
      params?.status?.includes("active")
        ? runsPage([run("live-1", "running")], false, true)
        : runsPage([run("done-1", "completed")], true, false),
    );

    await mount();

    expect(latest?.runsHasNext).toBe(true);
    expect(latest?.activeSetCut).toBe(false);
  });
});
