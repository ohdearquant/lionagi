/**
 * Host-level regression for the run-detail failure banner. A non-success run whose
 * GET /api/runs/{id} response carries status_reason_* must post a "reason" message
 * even when invocation_id is null, without falling back to GET /api/invocations.
 * Guards the panel wiring the pure runReasonBannerMessage unit test cannot reach.
 *
 * Also guards retarget abort-isolation: clicking a second live run while the first
 * is still streaming must abort the first stream silently, never surfacing the old
 * run's abort as an error on the newly-targeted run.
 */
import { join } from "node:path";
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import * as vscodeMock from "./mocks/vscode.js";
import { RunDetailPanel } from "../src/runs/runDetailPanel.js";
import { RunTreePanel } from "../src/runs/runTreePanel.js";
import { retryRunStream } from "../src/runs/retryRunStream.js";
import type { Run } from "../src/api/types.js";

type OpenArgs = Parameters<typeof RunDetailPanel.open>;

function failedRunNoInvocation(): Run {
  return {
    run_id: "cli-r-1",
    id: "r-1",
    name: "failing run",
    playbook_name: null,
    agent_name: null,
    invocation_kind: "agent",
    model: null,
    provider: null,
    effort: null,
    status: "failed",
    started_at: null,
    ended_at: null,
    created_at: 0,
    updated_at: null,
    last_message_at: null,
    effective_health: null,
    branch_count: 0,
    message_count: 0,
    project: null,
    project_source: null,
    invocation_id: null,
    status_reason_code: "run.failed.exit_nonzero",
    status_reason_summary: "worker exited with code 1",
    status_evidence_refs: [{ type: "log", path: "/tmp/run.log" }],
  };
}

describe("RunDetailPanel run-detail reason banner (host)", () => {
  beforeEach(() => {
    vscodeMock.__resetVscodeMock();
  });

  it("posts a reason message from run-detail fields when invocation_id is null", async () => {
    const run = failedRunNoInvocation();
    const getRun = vi.fn(async () => run);
    const getInvocation = vi.fn(async () => {
      throw new Error("getInvocation must not be called when the run carries its own reason");
    });
    const deps = {
      client: { getRun, getInvocation },
      backend: { baseUrl: "http://127.0.0.1:0" },
    } as unknown as OpenArgs[1];
    const context = { extensionPath: "/ext" } as unknown as OpenArgs[0];

    RunDetailPanel.open(context, deps, run);

    const panel = vscodeMock.__lastWebviewPanel;
    expect(panel).toBeTruthy();

    try {
      await vi.waitFor(() => {
        const posted = panel!.webview.postMessage.mock.calls.some(
          (c) => (c[0] as { type?: string })?.type === "reason"
        );
        expect(posted).toBe(true);
      });

      const reasonMsg = panel!.webview.postMessage.mock.calls
        .map((c) => c[0] as { type?: string; code?: string; summary?: string })
        .find((m) => m?.type === "reason");
      expect(reasonMsg?.summary).toBe("worker exited with code 1");
      expect(reasonMsg?.code).toBe("run.failed.exit_nonzero");
      expect(getRun).toHaveBeenCalledOnce();
      expect(getRun).toHaveBeenCalledWith("r-1");
      // Run carried its own reason → the invocation fallback must never fire.
      expect(getInvocation).not.toHaveBeenCalled();
    } finally {
      panel!.__fireDispose();
    }
  });
});

function liveRun(id: string): Run {
  return {
    run_id: `cli-${id}`,
    id,
    name: `live ${id}`,
    playbook_name: null,
    agent_name: null,
    invocation_kind: "agent",
    model: null,
    provider: null,
    effort: null,
    status: "running",
    started_at: null,
    ended_at: null,
    created_at: 0,
    updated_at: null,
    last_message_at: null,
    effective_health: null,
    branch_count: 0,
    message_count: 0,
    project: null,
    project_source: null,
    invocation_id: null,
    status_reason_code: null,
    status_reason_summary: null,
    status_evidence_refs: null,
  };
}

// A fetch that never resolves but rejects with AbortError the moment its signal
// aborts — models a held-open SSE connection cut by a retarget.
function abortingFetch(): ReturnType<typeof vi.fn> {
  return vi.fn((_url: string, init?: { signal?: AbortSignal }) => {
    const signal = init?.signal;
    return new Promise<Response>((_resolve, reject) => {
      const fail = () => reject(new DOMException("The operation was aborted.", "AbortError"));
      if (signal?.aborted) {
        fail();
        return;
      }
      signal?.addEventListener("abort", fail, { once: true });
    });
  });
}

describe("RunDetailPanel retarget abort-isolation (host)", () => {
  let realFetch: typeof globalThis.fetch;
  let fetchStub: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    vscodeMock.__resetVscodeMock();
    realFetch = globalThis.fetch;
    fetchStub = abortingFetch();
    globalThis.fetch = fetchStub as unknown as typeof globalThis.fetch;
  });

  afterEach(() => {
    globalThis.fetch = realFetch;
  });

  it("retargeting mid-stream aborts the old run's stream without posting a spurious error on the new run", async () => {
    const deps = {
      client: { getRun: vi.fn(), getInvocation: vi.fn() },
      backend: { baseUrl: "http://127.0.0.1:0" },
    } as unknown as OpenArgs[1];
    const context = { extensionPath: "/ext" } as unknown as OpenArgs[0];

    // Open a live run → streamLive holds an SSE fetch open (pending).
    RunDetailPanel.open(context, deps, liveRun("r-A"));
    const panel = vscodeMock.__lastWebviewPanel;
    expect(panel).toBeTruthy();

    try {
      await vi.waitFor(() => expect(fetchStub).toHaveBeenCalledTimes(1));

      // Retarget to a different live run: aborts run A's controller, swaps in a
      // fresh one, and starts run B's stream. Run A's fetch now rejects (abort).
      RunDetailPanel.open(context, deps, liveRun("r-B"));
      await vi.waitFor(() => expect(fetchStub).toHaveBeenCalledTimes(2));

      // Drain microtasks so run A's abort-induced catch has executed.
      await Promise.resolve();
      await Promise.resolve();

      const errors = panel!.webview.postMessage.mock.calls
        .map((c) => c[0] as { type?: string })
        .filter((m) => m?.type === "error");
      // The aborted old stream must be swallowed: streamLive tests the controller
      // it *started* with (now aborted), not the panel's current (run B's) one.
      expect(errors).toEqual([]);
    } finally {
      panel!.__fireDispose();
    }
  });
});

function responseWithFrames(frames: string[]): Response {
  const encoder = new TextEncoder();
  let index = 0;
  return {
    ok: true,
    status: 200,
    statusText: "OK",
    body: {
      getReader() {
        return {
          read: async () =>
            index < frames.length
              ? { done: false, value: encoder.encode(frames[index++]) }
              : { done: true, value: undefined },
          releaseLock() {},
        };
      },
    },
  } as unknown as Response;
}

describe("run panel stream subscriptions", () => {
  let realFetch: typeof globalThis.fetch;

  beforeEach(() => {
    vscodeMock.__resetVscodeMock();
    realFetch = globalThis.fetch;
    vi.useFakeTimers();
  });

  afterEach(() => {
    vscodeMock.__lastWebviewPanel?.__fireDispose();
    globalThis.fetch = realFetch;
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  function openPanel(kind: "detail" | "tree") {
    const deps = { backend: { baseUrl: "http://127.0.0.1:8765" } } as OpenArgs[1];
    const context = { extensionPath: "/ext" } as OpenArgs[0];
    if (kind === "tree") {
      RunTreePanel.open(context, deps, "resume-run", "run tree");
    } else {
      RunDetailPanel.open(context, deps, liveRun("resume-run"));
    }
    return vscodeMock.__lastWebviewPanel!;
  }

  it("skips the first subscription when its owner has already aborted", async () => {
    const subscribe = vi.fn();
    const onError = vi.fn();
    await retryRunStream(AbortSignal.abort(), subscribe, onError);
    expect(subscribe).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  describe.each(["detail", "tree"] as const)("%s panel", (kind) => {
    it("links the shared run panel stylesheet", () => {
      globalThis.fetch = abortingFetch() as unknown as typeof fetch;
      const { html } = openPanel(kind).webview;
      const stylesheets = html.match(/<link rel="stylesheet"[^>]*>/g);
      expect(stylesheets).toEqual([
        `<link rel="stylesheet" href="${join("/ext", "media", "runPanel.css")}">`,
      ]);
    });

    it("aborts a pending fetch without reporting an error or retrying", async () => {
      const fetchStub = abortingFetch();
      globalThis.fetch = fetchStub as unknown as typeof fetch;
      const panel = openPanel(kind);
      expect(fetchStub).toHaveBeenCalledOnce();
      const signal = fetchStub.mock.calls[0]![1]!.signal!;
      panel.__fireDispose();
      expect(signal.aborted).toBe(true);
      await vi.advanceTimersByTimeAsync(8_000);
      expect(fetchStub).toHaveBeenCalledOnce();
      expect(panel.webview.postMessage).not.toHaveBeenCalled();
    });

    it("cancels the retry timer on disposal during backoff", async () => {
      const fetchStub = vi.fn().mockRejectedValue(new Error("disconnected"));
      globalThis.fetch = fetchStub;
      const panel = openPanel(kind);
      await vi.advanceTimersByTimeAsync(500);
      expect(vi.getTimerCount()).toBe(1);
      panel.__fireDispose();
      expect(vi.getTimerCount()).toBe(0);
      await vi.advanceTimersByTimeAsync(8_000);
      expect(fetchStub).toHaveBeenCalledOnce();
      expect(panel.webview.postMessage).not.toHaveBeenCalled();
    });

    it("retries after 1, 2 and 4 seconds and reports only the final failure", async () => {
      const fetchStub = vi.fn()
        .mockRejectedValueOnce(new Error("first failure"))
        .mockRejectedValueOnce("second failure")
        .mockRejectedValueOnce(new Error("third failure"))
        .mockRejectedValue(kind === "detail" ? new Error("final failure") : "final failure");
      globalThis.fetch = fetchStub;
      const panel = openPanel(kind);
      let calls = 1;
      for (const delay of [1_000, 2_000, 4_000]) {
        await vi.advanceTimersByTimeAsync(delay - 1);
        expect(fetchStub).toHaveBeenCalledTimes(calls);
        calls++;
        expect(panel.webview.postMessage).not.toHaveBeenCalled();
        await vi.advanceTimersByTimeAsync(1);
      }
      await vi.advanceTimersByTimeAsync(8_000);
      expect(fetchStub).toHaveBeenCalledTimes(4);
      expect(panel.webview.postMessage.mock.calls).toEqual([[{ type: "error", message: "final failure" }]]);
    });
  });

  it("rebuilds the tree from replay and flushes the recovered snapshot before done", async () => {
    const started = (id: string) => "data: " + JSON.stringify({
      seq: 0, kind: "NodeStarted", op_id: id, payload: { op_id: id },
    }) + "\n\n";
    const fetchStub = vi.fn()
      .mockResolvedValueOnce(responseWithFrames([started("old-node")]))
      .mockResolvedValueOnce(responseWithFrames([started("replayed-node"), 'data: {"type":"done"}\n\n']));
    globalThis.fetch = fetchStub;
    const panel = openPanel("tree");
    await vi.advanceTimersByTimeAsync(999);
    expect(panel.webview.postMessage).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(8_000);
    expect(fetchStub).toHaveBeenCalledTimes(2);
    expect(panel.webview.postMessage.mock.calls).toEqual([
      [expect.objectContaining({ type: "snapshot", forest: [expect.objectContaining({ opId: "replayed-node" })] })],
      [{ type: "done" }],
    ]);
  });

  it("reconnects a dropped stream from the last accepted server cursor", async () => {
    const urls: string[] = [];
    globalThis.fetch = vi.fn(async (input: string | URL | Request) => {
      urls.push(String(input));
      if (urls.length === 1) {
        return responseWithFrames([
          'id: cursor-one\ndata: {"id":"message-one","branch_id":"branch-1"}\n\n',
        ]);
      }
      return responseWithFrames(['data: {"type":"done"}\n\n']);
    }) as unknown as typeof fetch;

    const panel = openPanel("detail");

    await vi.advanceTimersByTimeAsync(0);
    expect(urls).toHaveLength(1);

    await vi.advanceTimersByTimeAsync(1_000);
    expect(urls).toHaveLength(2);
    expect(new URL(urls[0]!).searchParams.get("cursor")).toBeNull();
    expect(new URL(urls[1]!).searchParams.get("cursor")).toBe("cursor-one");

    const events = panel.webview.postMessage.mock.calls
      .map((call) => call[0] as { type?: string; event?: { id?: string } })
      .filter((message) => message.type === "event");
    expect(events.map((message) => message.event?.id)).toEqual(["message-one"]);
    expect(panel.webview.postMessage).toHaveBeenCalledWith({ type: "done" });
    expect(panel.webview.postMessage).not.toHaveBeenCalledWith(expect.objectContaining({ type: "error" }));
  });
});
