import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { normalizeSignalEvent, resolveAuthToken } from "./api";
import type { SignalEvent } from "./api";

// A new module load selects the destination for the current page configuration.
async function loadApiBase(): Promise<string> {
  vi.resetModules();
  return (await import("./api")).API_BASE;
}

describe("loaded API_BASE", () => {
  beforeEach(() => {
    // Reset any window overrides between tests
    delete (window as Window & { __STUDIO_API_BASE__?: string }).__STUDIO_API_BASE__;
    vi.unstubAllGlobals();
  });

  it("returns window.__STUDIO_API_BASE__ when set", async () => {
    (window as Window & { __STUDIO_API_BASE__?: string }).__STUDIO_API_BASE__ =
      "http://custom-host:9000";
    expect(await loadApiBase()).toBe("http://custom-host:9000");
  });

  it("ignores empty __STUDIO_API_BASE__", async () => {
    (window as Window & { __STUDIO_API_BASE__?: string }).__STUDIO_API_BASE__ = "";
    const result = await loadApiBase();
    // Falls through to same-origin ("") for jsdom (no port) — must not be the override value
    expect(result).not.toBe("http://custom-host:9000");
  });

  it("returns same-origin empty string when no overrides and no port (production)", async () => {
    // jsdom default: window.location.port === '' — production same-origin deployment
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: { ...window.location, port: "", hostname: "server.example", protocol: "http:" },
    });
    const result = await loadApiBase();
    expect(result).toBe("");
  });

  it("returns same-origin empty string for port 8765 (single-origin production)", async () => {
    // Browser opened http://server.example:8765 — SPA and API on same origin
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: {
        ...window.location,
        port: "8765",
        hostname: "server.example",
        protocol: "http:",
      },
    });
    const result = await loadApiBase();
    expect(result).toBe("");
  });

  it("uses the same-origin Vite proxy on dev port 3000", async () => {
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: {
        ...window.location,
        port: "3000",
        hostname: "localhost",
        protocol: "http:",
      },
    });
    const result = await loadApiBase();
    expect(result).toBe("");
  });

  it("uses the same-origin Vite proxy on dev port 5173", async () => {
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: {
        ...window.location,
        port: "5173",
        hostname: "localhost",
        protocol: "http:",
      },
    });
    const result = await loadApiBase();
    expect(result).toBe("");
  });

  it("keeps a remotely accessed dev server on its same-origin proxy", async () => {
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: {
        ...window.location,
        port: "3000",
        hostname: "dev.example.com",
        protocol: "http:",
      },
    });
    const result = await loadApiBase();
    expect(result).toBe("");
  });

  it("same-origin for non-localhost host on port 8765", async () => {
    // Docker/remote deployment: http://192.0.2.10:8765 → same origin
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: {
        ...window.location,
        port: "8765",
        hostname: "192.0.2.10",
        protocol: "http:",
      },
    });
    const result = await loadApiBase();
    expect(result).toBe("");
  });

  it("is same-origin for HTTPS on a non-local hostname (single-origin Docker deploy)", async () => {
    // https://server.example — Docker/reverse-proxy deployment serving the
    // SPA and API from one origin behind TLS termination.
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: {
        ...window.location,
        port: "",
        hostname: "server.example",
        protocol: "https:",
      },
    });
    const result = await loadApiBase();
    expect(result).toBe("");
  });

  it("still honors an explicit runtime override for a hosted-static deploy on HTTPS", async () => {
    // https://lion-studio.khive.ai — static SPA driving a separate local
    // daemon must opt in explicitly rather than relying on a hostname guess.
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: "http://127.0.0.1:8765",
      location: {
        ...window.location,
        port: "",
        hostname: "lion-studio.khive.ai",
        protocol: "https:",
      },
    });
    const result = await loadApiBase();
    expect(result).toBe("http://127.0.0.1:8765");
  });

  it("does not apply the hosted-https default over plain http on a remote hostname", async () => {
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: {
        ...window.location,
        port: "",
        hostname: "lion-studio.khive.ai",
        protocol: "http:",
      },
    });
    const result = await loadApiBase();
    expect(result).toBe("");
  });

  it("does not apply the hosted-https default for https on localhost", async () => {
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: {
        ...window.location,
        port: "",
        hostname: "localhost",
        protocol: "https:",
      },
    });
    const result = await loadApiBase();
    expect(result).toBe("");
  });

  describe("VITE_STUDIO_API_BASE (build-time env)", () => {
    afterEach(() => {
      vi.unstubAllEnvs();
    });

    it("uses VITE_STUDIO_API_BASE when no runtime override is set", async () => {
      vi.stubEnv("VITE_STUDIO_API_BASE", "https://api.hosted.example");
      vi.stubGlobal("window", {
        ...window,
        __STUDIO_API_BASE__: undefined,
        location: { ...window.location, port: "", hostname: "server.example", protocol: "https:" },
      });
      expect(await loadApiBase()).toBe("https://api.hosted.example");
    });

    it("ignores an empty VITE_STUDIO_API_BASE and falls through to origin logic", async () => {
      vi.stubEnv("VITE_STUDIO_API_BASE", "");
      vi.stubGlobal("window", {
        ...window,
        __STUDIO_API_BASE__: undefined,
        location: { ...window.location, port: "", hostname: "server.example", protocol: "http:" },
      });
      expect(await loadApiBase()).toBe("");
    });

    it("prefers the runtime override over VITE_STUDIO_API_BASE when both are set", async () => {
      vi.stubEnv("VITE_STUDIO_API_BASE", "https://api.hosted.example");
      vi.stubGlobal("window", {
        ...window,
        __STUDIO_API_BASE__: "http://127.0.0.1:8765",
        location: { ...window.location, port: "", hostname: "server.example", protocol: "https:" },
      });
      expect(await loadApiBase()).toBe("http://127.0.0.1:8765");
    });
  });
});

describe("resolveAuthToken", () => {
  beforeEach(() => {
    delete (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__;
    vi.unstubAllGlobals();
  });

  it("returns undefined when token is not set", () => {
    expect(resolveAuthToken()).toBeUndefined();
  });

  it("returns the token when __STUDIO_AUTH_TOKEN__ is set", () => {
    (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__ =
      "deadbeef0102030405060708090a0b0c";
    expect(resolveAuthToken()).toBe("deadbeef0102030405060708090a0b0c");
  });

  it("returns undefined for empty string token", () => {
    (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__ = "";
    expect(resolveAuthToken()).toBeUndefined();
  });
});

describe("engine run summary transport", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it("uses the canonical list route and carries the opaque cursor", async () => {
    const fetchMock = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) =>
      Promise.resolve(
        new Response(JSON.stringify({ version: 1, items: [], next_cursor: null }), {
          status: 200,
        }),
      ),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { listEngineRuns } = await import("./api");

    const page = await listEngineRuns({ limit: 20, cursor: "opaque-cursor" });

    expect(page).toEqual({ version: 1, items: [], next_cursor: null });
    expect(String(fetchMock.mock.calls[0]?.[0])).toMatch(
      /\/api\/engine-runs\/\?limit=20&cursor=opaque-cursor$/,
    );
  });

  it("reveals a redacted spec only when explicitly requested", async () => {
    const fetchMock = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) =>
      Promise.resolve(new Response(JSON.stringify({ id: "run-1" }), { status: 200 })),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { getEngineRun } = await import("./api");

    await getEngineRun("run-1");
    await getEngineRun("run-1", { includeSpec: true });

    expect(String(fetchMock.mock.calls[0]?.[0])).toMatch(/\/api\/engine-runs\/run-1$/);
    expect(String(fetchMock.mock.calls[1]?.[0])).toMatch(
      /\/api\/engine-runs\/run-1\?include_spec=true$/,
    );
  });
});

describe("fetchJson Authorization header", () => {
  beforeEach(() => {
    delete (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__;
    vi.unstubAllGlobals();
  });

  it("attaches Authorization header when token is present", async () => {
    (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__ =
      "abc123token456";

    const captured: RequestInit[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        captured.push(init ?? {});
        return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
      }),
    );

    // Import fetchJson indirectly via a public wrapper. getStats() calls fetchJson internally.
    const { getStats } = await import("./api");
    await getStats();

    expect(captured.length).toBeGreaterThan(0);
    const headers = captured[0]?.headers as Record<string, string> | undefined;
    expect(headers?.["Authorization"]).toBe("Bearer abc123token456");
  });

  it("does not attach Authorization header when token is absent", async () => {
    const captured: RequestInit[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        captured.push(init ?? {});
        return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
      }),
    );

    const { getStats } = await import("./api");
    await getStats();

    expect(captured.length).toBeGreaterThan(0);
    const headers = captured[0]?.headers as Record<string, string> | undefined;
    expect(headers?.["Authorization"]).toBeUndefined();
  });
});

describe("fetchJson unsafe-request content type", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.resetModules();
  });

  function captureFetch(): RequestInit[] {
    const captured: RequestInit[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init?: RequestInit) => {
        captured.push(init ?? {});
        return Promise.resolve(
          new Response(JSON.stringify({ run_id: "run-1" }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }),
    );
    return captured;
  }

  it("marks a bodyless POST as JSON so the CSRF guard accepts the SPA call", async () => {
    const captured = captureFetch();
    const { triggerSchedule } = await import("./api");

    await triggerSchedule("schedule-1");

    expect(new Headers(captured[0]?.headers).get("content-type")).toBe("application/json");
  });

  it("marks a bodyless DELETE as JSON too", async () => {
    const captured = captureFetch();
    const { deleteSchedule } = await import("./api");

    await deleteSchedule("schedule-1");

    expect(new Headers(captured[0]?.headers).get("content-type")).toBe("application/json");
  });

  it("sends the required schedule-disable reason as a JSON body", async () => {
    const captured = captureFetch();
    const { disableSchedule } = await import("./api");

    await disableSchedule("schedule-1", { reason: "Investigating missed alerts" });

    expect(captured).toHaveLength(1);
    expect(captured[0]?.method).toBe("POST");
    expect(new Headers(captured[0]?.headers).get("content-type")).toBe("application/json");
    expect(JSON.parse(String(captured[0]?.body))).toEqual({
      reason: "Investigating missed alerts",
    });
  });

  it("preserves JSON body bytes, methods, and escaped IDs on ordinary writes", async () => {
    const captured = captureFetch();
    const { createProject, updateSchedule, updateProject } = await import("./api");

    await createProject({ name: "café" });
    await updateSchedule("a/b", { enabled: false, max_runs: 0, on_fail: null });
    await updateProject("a b", { github: undefined, description: "" });

    const calls = vi.mocked(fetch).mock.calls;
    expect(calls.map(([url]) => new URL(String(url), "http://localhost").pathname)).toEqual([
      "/api/projects/",
      "/api/schedules/a%2Fb",
      "/api/projects/a%20b",
    ]);
    expect(captured.map(({ method, body }) => [method, body])).toEqual([
      ["POST", '{"name":"café"}'],
      ["PATCH", '{"enabled":false,"max_runs":0,"on_fail":null}'],
      ["PUT", '{"description":""}'],
    ]);
    for (const init of captured) {
      expect(new Headers(init.headers).get("content-type")).toBe("application/json");
      expect(new Headers(init.headers).has("X-Studio-Decision-Token")).toBe(false);
      expect(init.redirect).toBe("follow");
    }
  });

  it("does not add a content type to safe GET requests", async () => {
    const captured = captureFetch();
    const { getStats } = await import("./api");

    await getStats();

    expect(new Headers(captured[0]?.headers).has("content-type")).toBe(false);
  });

  it("reads the pinned revision through the workflow definition endpoint", async () => {
    const captured = captureFetch();
    const { getWorkflowRevision } = await import("./api");

    await getWorkflowRevision("a b", 2);

    const [[url]] = vi.mocked(fetch).mock.calls;
    const request = new URL(String(url), "http://localhost");
    expect(request.pathname).toBe("/api/workflow-defs/a%20b");
    expect(request.search).toBe("?revision=2");
    expect(captured[0]?.method ?? "GET").toBe("GET");
  });
});

describe("generic SSE retry policy", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.resetModules();
    vi.useFakeTimers();
  });

  afterEach(() => {
    delete (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__;
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  it("does not reconnect forever after a permanent 4xx response", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response(null, { status: 404 })));
    vi.stubGlobal("fetch", fetchMock);
    const { streamSession } = await import("./api");

    const close = streamSession("missing-session", vi.fn());
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    close();
  });

  it("still reconnects after a transient 5xx response", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response(null, { status: 503 })));
    vi.stubGlobal("fetch", fetchMock);
    const { streamSession } = await import("./api");

    const close = streamSession("busy-session", vi.fn());
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(2_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    close();
  });

  it("reconnects a signal stream from the highest delivered sequence", async () => {
    const urls: string[] = [];
    const fetchMock = vi.fn((url: string) => {
      urls.push(url);
      return Promise.resolve(
        new Response(
          'data: {"id":"sig-7","session_id":"session-1","seq":7,"kind":"NodeStarted","op_id":"op-1","ts":1,"payload":{}}\n\n',
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        ),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    const { streamSignals } = await import("./api");

    const close = streamSignals("session-1", vi.fn());
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(2_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(new URL(urls[0]!, "http://studio.test").searchParams.get("after_seq")).toBe("0");
    expect(new URL(urls[1]!, "http://studio.test").searchParams.get("after_seq")).toBe("7");
    close();
  });

  it("holds the signal cursor over a consumer that threw, then advances past one that did not", async () => {
    const urls: string[] = [];
    const fetchMock = vi.fn((url: string) => {
      urls.push(url);
      return Promise.resolve(
        new Response(
          'data: {"id":"sig-7","session_id":"session-1","seq":7,"kind":"NodeStarted","op_id":"op-1","ts":1,"payload":{}}\n\n',
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        ),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    const { streamSignals } = await import("./api");

    let deliveries = 0;
    const close = streamSignals("session-1", () => {
      deliveries += 1;
      if (deliveries === 1) throw new Error("consumer failed on this signal");
    });

    await vi.advanceTimersByTimeAsync(0);
    await vi.advanceTimersByTimeAsync(2_000);
    await vi.advanceTimersByTimeAsync(2_000);
    expect(fetchMock).toHaveBeenCalledTimes(3);

    // The second request repeats the signal the consumer never took. The third
    // has moved past it, which is what says the cursor advances at all — a
    // cursor that simply never moved would satisfy the first half alone.
    expect(
      urls.map((url) => new URL(url, "http://studio.test").searchParams.get("after_seq")),
    ).toEqual(["0", "0", "7"]);
    close();
  });

  it("reconnects a session-message stream from the last server-issued cursor", async () => {
    const urls: string[] = [];
    const requests: RequestInit[] = [];
    (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__ = "stream-token";
    const fetchMock = vi.fn((url: string, init?: RequestInit) => {
      urls.push(url);
      requests.push(init ?? {});
      const cursor = urls.length === 1 ? "cursor-one" : "cursor-two";
      const messageId = urls.length === 1 ? "message-one" : "message-two";
      return Promise.resolve(
        new Response(`id: ${cursor}\ndata: {"id":"${messageId}","branch_id":"branch-1"}\n\n`, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    const { streamSession } = await import("./api");

    const events: Array<Record<string, unknown>> = [];
    const close = streamSession("session-1", (event) => events.push(event));
    await vi.advanceTimersByTimeAsync(0);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(2_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(new URL(urls[0]!, "http://studio.test").searchParams.get("cursor")).toBeNull();
    expect(new URL(urls[1]!, "http://studio.test").searchParams.get("cursor")).toBe("cursor-one");
    expect(requests.map((request) => new Headers(request.headers).get("authorization"))).toEqual([
      "Bearer stream-token",
      "Bearer stream-token",
    ]);
    expect(events.map((event) => event.id)).toEqual(["message-one", "message-two"]);
    close();
  });

  it.each(["streamSession", "streamSignals"] as const)(
    "%s reports a stream the server ended as closed, and does not reconnect it",
    async (name) => {
      const fetchMock = vi.fn(() =>
        Promise.resolve(
          new Response('data: {"type":"done"}\n\n', {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          }),
        ),
      );
      vi.stubGlobal("fetch", fetchMock);
      const api = await import("./api");
      const states: string[] = [];
      const events: Array<{ type?: unknown }> = [];

      api[name](
        "session-1",
        (event) => events.push(event as { type?: unknown }),
        (state) => states.push(state),
      );
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(10_000);

      // "closed" rather than a stream left reading "open": a consumer deciding
      // whether the stream still carries the run must not take an ended one
      // for a live one.
      expect(states).toEqual(["connecting", "open", "closed"]);
      expect(events.map((event) => event.type)).toEqual(["done"]);
      expect(fetchMock).toHaveBeenCalledTimes(1);
    },
  );
});

describe("fetchJson HTML-fallback / no-backend guard", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.resetModules();
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: { ...window.location, port: "", hostname: "server.example", protocol: "http:" },
    });
  });

  it("throws a clear error when the SPA rewrite returns index.html for an /api/* path", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response("<!doctype html><html><body>app</body></html>", {
            status: 200,
            headers: { "Content-Type": "text/html" },
          }),
        ),
      ),
    );

    const { getStats } = await import("./api");
    await expect(getStats()).rejects.toThrow(/returned HTML instead of JSON/);
    await expect(getStats()).rejects.toThrow(/VITE_STUDIO_API_BASE/);
  });

  it("still parses a normal JSON response with an explicit content-type", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response(JSON.stringify({ playbooks: 3, agents: 1 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );

    const { getStats } = await import("./api");
    const result = await getStats();
    expect(result).toEqual({ playbooks: 3, agents: 1 });
  });

  it("still parses a JSON response when no content-type header is present (existing behavior)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify({ playbooks: 5 }), { status: 200 }))),
    );

    const { getStats } = await import("./api");
    const result = await getStats();
    expect(result).toEqual({ playbooks: 5 });
  });

  it("returns undefined for a 204 No Content response instead of throwing", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(null, { status: 204 }))),
    );

    const { deleteEngineDef } = await import("./api");
    const result = await deleteEngineDef("def-1");
    expect(result).toBeUndefined();
  });
});

describe("fetchJson validation-error messages", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.resetModules();
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: { ...window.location, port: "", hostname: "server.example", protocol: "http:" },
    });
  });

  function stub422(detail: unknown) {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response(JSON.stringify({ detail }), {
            status: 422,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
  }

  it("names the field and the reason for a validation error instead of the status code", async () => {
    stub422([{ type: "missing", loc: ["body", "instruction"], msg: "Field required", input: {} }]);

    const { getStats } = await import("./api");
    await expect(getStats()).rejects.toThrow(/instruction/);
    await expect(getStats()).rejects.toThrow(/Field required/);
    await expect(getStats()).rejects.not.toThrow(/Request failed/);
  });

  it("joins several validation errors and reports the field path of each", async () => {
    stub422([
      { type: "missing", loc: ["body", "prompt"], msg: "Field required" },
      {
        type: "string_type",
        loc: ["body", "opts", "effort"],
        msg: "Input should be a valid string",
      },
    ]);

    const { getStats } = await import("./api");
    await expect(getStats()).rejects.toThrow(/prompt: Field required/);
    await expect(getStats()).rejects.toThrow(/opts\.effort: Input should be a valid string/);
  });

  it("caps a long validation list rather than rendering an unreadable wall of text", async () => {
    stub422(
      Array.from({ length: 7 }, (_, i) => ({
        type: "missing",
        loc: ["body", `field${i}`],
        msg: "Field required",
      })),
    );

    const { getStats } = await import("./api");
    // The first few are named; the rest are counted, so the message stays readable.
    await expect(getStats()).rejects.toThrow(/field0: Field required/);
    await expect(getStats()).rejects.toThrow(/\+4 more/);
    await expect(getStats()).rejects.not.toThrow(/field6/);
  });

  it("falls back to the status code when the array carries nothing readable", async () => {
    // A non-Pydantic array body must not produce a confident-looking empty message.
    stub422([1, 2, 3]);

    const { getStats } = await import("./api");
    await expect(getStats()).rejects.toThrow(/Request failed: 422/);
  });

  it("still prefers a plain string detail (unchanged behavior)", async () => {
    stub422("that playbook is already running");

    const { getStats } = await import("./api");
    await expect(getStats()).rejects.toThrow(/that playbook is already running/);
  });
});

describe("engine defs API", () => {
  type FetchCall = { url: string; init?: RequestInit };

  function stubFetch(response: unknown, status = 200): FetchCall[] {
    const calls: FetchCall[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        calls.push({ url, init });
        return Promise.resolve(
          new Response(JSON.stringify(response), {
            status,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }),
    );
    return calls;
  }

  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.resetModules();
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: { ...window.location, port: "8765", hostname: "localhost", protocol: "http:" },
    });
  });

  it("reads each preset once across cursor pages and preserves an incomplete end", async () => {
    const pages = [
      { items: [{ id: "a" }, { id: "b" }], next_cursor: "seek+/=" },
      {
        items: [{ id: "b" }, { id: "c" }],
        next_cursor: null,
        stop_reason: "id_exceeds_cursor_bound",
      },
    ];
    const fetch = vi.fn(() => Promise.resolve(Response.json(pages.shift())));
    vi.stubGlobal("fetch", fetch);
    const { listEnginePresets } = await import("./api");
    expect(await listEnginePresets()).toEqual({
      items: [{ id: "a" }, { id: "b" }, { id: "c" }],
      stopReason: "id_exceeds_cursor_bound",
    });
    expect(fetch).toHaveBeenNthCalledWith(
      2,
      expect.stringContaining("cursor=seek%2B%2F%3D"),
      expect.anything(),
    );
  });

  it("listEngineDefs — GET /api/engine-defs/ with no params", async () => {
    const payload = [{ id: "abc", name: "My Engine", kind: "research" }];
    const calls = stubFetch(payload);
    const { listEngineDefs } = await import("./api");
    const result = await listEngineDefs();
    expect(result).toEqual(payload);
    expect(calls[0]?.url).toMatch(/\/api\/engine-defs\//);
    expect(calls[0]?.init?.method).toBeUndefined(); // GET
  });

  it("listEngineDefs — appends kind query param when provided", async () => {
    const calls = stubFetch([]);
    const { listEngineDefs } = await import("./api");
    await listEngineDefs({ kind: "coding" });
    expect(calls[0]?.url).toMatch(/[?&]kind=coding/);
  });

  it("getEngineDef — GET /api/engine-defs/:id", async () => {
    const def = { id: "def-1", name: "Coder", kind: "coding" };
    const calls = stubFetch(def);
    const { getEngineDef } = await import("./api");
    const result = await getEngineDef("def-1");
    expect(result).toEqual(def);
    expect(calls[0]?.url).toMatch(/\/api\/engine-defs\/def-1/);
  });

  it("getEngineDef — URL-encodes the id", async () => {
    const calls = stubFetch({ id: "x y", name: "X Y", kind: "review" });
    const { getEngineDef } = await import("./api");
    await getEngineDef("x y");
    expect(calls[0]?.url).toContain("x%20y");
  });

  it("createEngineDef — POST /api/engine-defs/ with body", async () => {
    const response = { id: "new-id", name: "Research Bot", created_at: 1234567890 };
    const calls = stubFetch(response, 200);
    const { createEngineDef } = await import("./api");
    const result = await createEngineDef({ name: "Research Bot", kind: "research" });
    expect(result).toEqual(response);
    expect(calls[0]?.init?.method).toBe("POST");
    expect((calls[0]?.init?.headers as Record<string, string>)["Content-Type"]).toBe(
      "application/json",
    );
    const body = JSON.parse(calls[0]?.init?.body as string);
    expect(body.name).toBe("Research Bot");
    expect(body.kind).toBe("research");
  });

  it("updateEngineDef — PUT /api/engine-defs/:id with body", async () => {
    const calls = stubFetch({ ok: true });
    const { updateEngineDef } = await import("./api");
    const result = await updateEngineDef("def-1", { model: "claude-opus-4-5" });
    expect(result).toEqual({ ok: true });
    expect(calls[0]?.init?.method).toBe("PUT");
    expect((calls[0]?.init?.headers as Record<string, string>)["Content-Type"]).toBe(
      "application/json",
    );
    expect(calls[0]?.url).toMatch(/\/api\/engine-defs\/def-1/);
    const body = JSON.parse(calls[0]?.init?.body as string);
    expect(body.model).toBe("claude-opus-4-5");
  });

  it("deleteEngineDef — DELETE /api/engine-defs/:id", async () => {
    const calls = stubFetch({ ok: true });
    const { deleteEngineDef } = await import("./api");
    const result = await deleteEngineDef("def-1");
    expect(result).toEqual({ ok: true });
    expect(calls[0]?.init?.method).toBe("DELETE");
    expect(calls[0]?.url).toMatch(/\/api\/engine-defs\/def-1/);
  });

  it("launchEngine — POST /api/launches/ with action_kind=engine", async () => {
    const response = {
      invocation_id: "inv-1",
      action_kind: "engine",
    };
    const calls = stubFetch(response, 202);
    const { launchEngine } = await import("./api");
    const result = await launchEngine({
      action_kind: "engine",
      action_engine_def: "def-1",
      action_prompt: "build a crawler",
    });
    expect(result).toEqual(response);
    expect(calls[0]?.init?.method).toBe("POST");
    expect(calls[0]?.url).toMatch(/\/api\/launches\//);
    expect((calls[0]?.init?.headers as Record<string, string>)["Content-Type"]).toBe(
      "application/json",
    );
    const body = JSON.parse(calls[0]?.init?.body as string);
    expect(body.action_kind).toBe("engine");
    expect(body.action_engine_def).toBe("def-1");
    expect(body.action_prompt).toBe("build a crawler");
  });
});

// ─── Runs/sessions query construction (Fleet filters, cursor pagination) ─────

describe("runs/sessions query construction", () => {
  type FetchCall = { url: string; init?: RequestInit };

  function stubFetch(response: unknown, status = 200): FetchCall[] {
    const calls: FetchCall[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        calls.push({ url, init });
        return Promise.resolve(
          new Response(JSON.stringify(response), {
            status,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }),
    );
    return calls;
  }

  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.resetModules();
    vi.stubGlobal("window", {
      ...window,
      __STUDIO_API_BASE__: undefined,
      location: { ...window.location, port: "8765", hostname: "localhost", protocol: "http:" },
    });
  });

  it("listRuns sends search and project_null (project_null wins over project)", async () => {
    const calls = stubFetch({
      runs: [],
      page: 1,
      per_page: 20,
      total: 0,
      total_pages: 0,
      has_next: false,
      has_prev: false,
    });
    const { listRuns } = await import("./api");
    await listRuns({ search: "50%off", project: "org/alpha", project_null: true });
    const url = new URL(calls[0]!.url, "http://localhost");
    expect(url.searchParams.get("search")).toBe("50%off");
    expect(url.searchParams.get("project_null")).toBe("true");
    expect(url.searchParams.has("project")).toBe(false);
  });

  it("listRuns sends project when project_null is not set", async () => {
    const calls = stubFetch({
      runs: [],
      page: 1,
      per_page: 20,
      total: 0,
      total_pages: 0,
      has_next: false,
      has_prev: false,
    });
    const { listRuns } = await import("./api");
    await listRuns({ project: "org/alpha" });
    const url = new URL(calls[0]!.url, "http://localhost");
    expect(url.searchParams.get("project")).toBe("org/alpha");
    expect(url.searchParams.has("project_null")).toBe(false);
  });

  it("listRunProjects — GET /api/runs/projects", async () => {
    const payload = { projects: [{ project: "org/alpha", count: 3, last_activity: 1 }], total: 3 };
    const calls = stubFetch(payload);
    const { listRunProjects } = await import("./api");
    const result = await listRunProjects();
    expect(result).toEqual(payload);
    expect(calls[0]?.url).toMatch(/\/api\/runs\/projects/);
  });

  it("getSession sends message_cursor, not message_offset, when a cursor is given", async () => {
    const calls = stubFetch({ id: "s1", name: "s", created_at: 1, updated_at: 1, branches: [] });
    const { getSession } = await import("./api");
    await getSession("s1", { messageCursor: "cursor-1", messageLimit: 50 });
    const url = new URL(calls[0]!.url, "http://localhost");
    expect(url.searchParams.get("message_cursor")).toBe("cursor-1");
    expect(url.searchParams.get("message_limit")).toBe("50");
    expect(url.searchParams.has("message_offset")).toBe(false);
  });

  it("getSession omits message_cursor entirely when not given (first page)", async () => {
    const calls = stubFetch({ id: "s1", name: "s", created_at: 1, updated_at: 1, branches: [] });
    const { getSession } = await import("./api");
    await getSession("s1");
    const url = new URL(calls[0]!.url, "http://localhost");
    expect(url.searchParams.has("message_cursor")).toBe(false);
  });
});

// The backend stamps a signal's `ts` with time.time() — Unix SECONDS — and the
// frontend compares it against Date.now(), which is milliseconds. The gap is
// about 1.7 trillion, so an un-normalized fresh event reads as ancient rather
// than as malformed: nothing throws, and every node carrying a signal quietly
// reports itself stalled. Converting once here is what keeps every consumer
// from having to know where the number came from.
describe("normalizeSignalEvent", () => {
  const raw: SignalEvent = {
    id: "e1",
    session_id: "s1",
    seq: 1,
    kind: "NodeStarted",
    op_id: "op1",
    ts: 1_770_000_000,
    payload: { name: "plan" },
  };

  it("converts the backend's seconds into epoch milliseconds", () => {
    expect(normalizeSignalEvent(raw).ts).toBe(1_770_000_000_000);
  });

  it("leaves every other field alone", () => {
    const out = normalizeSignalEvent(raw);
    expect({ ...out, ts: raw.ts }).toEqual(raw);
  });

  it("does not mutate the event it was given", () => {
    normalizeSignalEvent(raw);
    expect(raw.ts).toBe(1_770_000_000);
  });

  it("lands on the same clock Date.now() reports", () => {
    // The assertion that actually matters: a timestamp taken now, stamped the
    // way the backend stamps it, must come back within a second of Date.now()
    // — and the un-normalized value must NOT, or this conversion is decorative.
    const now = Date.now();
    const asBackendSends = { ...raw, ts: now / 1000 };

    expect(Math.abs(normalizeSignalEvent(asBackendSends).ts - now)).toBeLessThan(1000);
    expect(Math.abs(asBackendSends.ts - now)).toBeGreaterThan(1_000_000_000);
  });
});

describe("loaded API_BASE ?api= override", () => {
  // Suite-owned storage: the CI runner's test environment has no
  // window.sessionStorage (locally jsdom provides one), and the impl reads
  // window.sessionStorage under try/catch — so without this stub the tests
  // below throw in CI while passing locally.
  const storage = new Map<string, string>();
  const storageStub = {
    getItem: (k: string) => storage.get(k) ?? null,
    setItem: (k: string, v: string) => void storage.set(k, String(v)),
    removeItem: (k: string) => void storage.delete(k),
    clear: () => void storage.clear(),
  } as unknown as Storage;

  beforeEach(() => {
    vi.unstubAllGlobals();
    delete (window as Window & { __STUDIO_API_BASE__?: string }).__STUDIO_API_BASE__;
    storage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    storage.clear();
  });

  const stubLocation = (search: string) => {
    vi.stubGlobal("window", {
      ...window,
      sessionStorage: storageStub,
      location: {
        ...window.location,
        port: "",
        hostname: "studio.example",
        protocol: "https:",
        search,
      },
    });
  };

  it("a loopback ?api= wins over the baked base", async () => {
    stubLocation("?api=http://127.0.0.1:8766");
    (window as Window & { __STUDIO_API_BASE__?: string }).__STUDIO_API_BASE__ =
      "http://127.0.0.1:8765";
    expect(await loadApiBase()).toBe("http://127.0.0.1:8766");
  });

  it.each([
    ["http://127.0.0.0:8766", "http://127.0.0.0:8766"],
    ["http://127.0.0.2:8766", "http://127.0.0.2:8766"],
    ["https://127.42.0.1:8766", "https://127.42.0.1:8766"],
    ["http://127.255.255.255:8766", "http://127.255.255.255:8766"],
    ["http://127.2:8766", "http://127.0.0.2:8766"],
    ["http://2130706434:8766", "http://127.0.0.2:8766"],
    ["http://localhost:8766", "http://localhost:8766"],
    ["http://[::1]:8766", "http://[::1]:8766"],
    ["http://[0:0:0:0:0:0:0:1]:8766", "http://[::1]:8766"],
  ])("accepts and persists the loopback origin %s", async (raw, origin) => {
    stubLocation(`?${new URLSearchParams({ api: raw })}`);
    (window as Window & { __STUDIO_API_BASE__?: string }).__STUDIO_API_BASE__ =
      "http://127.0.0.1:8765";
    expect(await loadApiBase()).toBe(origin);
    expect(storage.get("studio.apiBaseOverride")).toBe(origin);
    stubLocation("");
    expect(await loadApiBase()).toBe(origin);
  });

  it.each([
    "https://evil.example",
    "http://127.0.0.2.evil.example:8766",
    "http://127.0.0.2@evil.example:8766",
    "http://localhost.evil.example:8766",
    "http://app.localhost:8766",
    "http://126.255.255.255:8766",
    "http://128.0.0.0:8766",
    "http://192.168.1.5:8766",
    "http://0.0.0.0:8766",
    "http://[::]:8766",
    "http://[::2]:8766",
    "http://[::ffff:127.0.0.2]:8766",
    "http://127.0.0.256:8766",
    "ftp://127.0.0.2:8766",
    "ws://127.0.0.2:8766",
  ])("ignores an unsafe override from either query or storage: %s", async (raw) => {
    stubLocation(`?${new URLSearchParams({ api: raw })}`);
    (window as Window & { __STUDIO_API_BASE__?: string }).__STUDIO_API_BASE__ =
      "http://127.0.0.1:8765";
    expect(await loadApiBase()).toBe("http://127.0.0.1:8765");
    expect(storage.has("studio.apiBaseOverride")).toBe(false);

    storage.set("studio.apiBaseOverride", raw);
    stubLocation("");
    expect(await loadApiBase()).toBe("http://127.0.0.1:8765");
  });

  it("a malformed ?api= is ignored", async () => {
    stubLocation("?api=notaurl");
    expect(await loadApiBase()).toBe("");
  });

  it("the override persists for the tab after the query param is gone", async () => {
    stubLocation("?api=http://localhost:8766");
    expect(await loadApiBase()).toBe("http://localhost:8766");
    stubLocation("");
    expect(await loadApiBase()).toBe("http://localhost:8766");
  });
});

describe("the shell token does not follow a ?api= override to another daemon", () => {
  // The override is loopback-only, which bounds who can receive a redirected
  // request but says nothing about whether they should be trusted with the
  // shell's credential: anything able to bind a local port qualifies.
  const storage = new Map<string, string>();
  const storageStub = {
    getItem: (k: string) => storage.get(k) ?? null,
    setItem: (k: string, v: string) => void storage.set(k, String(v)),
    removeItem: (k: string) => void storage.delete(k),
    clear: () => void storage.clear(),
  } as unknown as Storage;

  const stubLocation = (search: string) => {
    vi.stubGlobal("window", {
      ...window,
      sessionStorage: storageStub,
      location: {
        ...window.location,
        port: "",
        hostname: "studio.example",
        protocol: "https:",
        search,
      },
    });
  };

  const setInjected = (base?: string, token?: string) => {
    const w = window as Window & {
      __STUDIO_API_BASE__?: string;
      __STUDIO_AUTH_TOKEN__?: string;
    };
    if (base === undefined) delete w.__STUDIO_API_BASE__;
    else w.__STUDIO_API_BASE__ = base;
    if (token === undefined) delete w.__STUDIO_AUTH_TOKEN__;
    else w.__STUDIO_AUTH_TOKEN__ = token;
  };

  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllGlobals();
    vi.stubEnv("VITE_STUDIO_API_BASE", "");
    setInjected(undefined, undefined);
    storage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    vi.resetModules();
    setInjected(undefined, undefined);
    storage.clear();
  });

  it.each(["127.0.0.1", "127.0.0.2"])(
    "withholds the token when the override names a different daemon on %s",
    async (host) => {
      stubLocation(`?api=http://${host}:8766`);
      setInjected("http://127.0.0.1:8765", "shell-token");
      const { resolveAuthToken } = await import("./api");
      // Precondition, so this is not asserting against a base that never moved.
      expect((await import("./api")).API_BASE).toBe(`http://${host}:8766`);
      expect(resolveAuthToken()).toBeUndefined();
    },
  );

  it.each(["127.0.0.1", "127.0.0.2"])(
    "still sends the token to its issuing origin on %s",
    async (host) => {
      // An override that names the daemon the shell started is that daemon's
      // own origin, so the token still goes to it.
      stubLocation(`?api=http://${host}:8765`);
      setInjected(`http://${host}:8765`, "shell-token");
      const { resolveAuthToken } = await import("./api");
      expect((await import("./api")).API_BASE).toBe(`http://${host}:8765`);
      expect(resolveAuthToken()).toBe("shell-token");
      const { listInvocations } = await import("./api");
      const fetchMock = vi
        .fn()
        .mockResolvedValue(new Response("{}", { headers: { "Content-Type": "application/json" } }));
      vi.stubGlobal("fetch", fetchMock);
      await listInvocations();
      const [url, init] = fetchMock.mock.calls[0];
      expect(new URL(url).origin).toBe(`http://${host}:8765`);
      expect(new Headers(init.headers).get("Authorization")).toBe("Bearer shell-token");
    },
  );

  it("withholds the token when no issuing origin was injected", async () => {
    // Fail closed: with nothing declaring which daemon the token belongs to,
    // an override cannot be shown to be that daemon.
    stubLocation("?api=http://127.0.0.1:8766");
    setInjected(undefined, "shell-token");
    const { resolveAuthToken } = await import("./api");
    expect(resolveAuthToken()).toBeUndefined();
  });

  it.each([undefined, "http://127.0.0.1:8765"])(
    "does not grant an override credentials after the injected issuer changes from %s",
    async (issuer) => {
      const destination = "http://127.0.0.2:8766";
      stubLocation(`?api=${destination}`);
      setInjected(issuer, "shell-token");
      const client = await import("./api");
      expect(client.resolveAuthToken()).toBeUndefined();
      window.__STUDIO_API_BASE__ = destination;
      const fetchMock = vi.fn<typeof fetch>(() =>
        Promise.resolve(new Response("{}", { headers: { "Content-Type": "application/json" } })),
      );
      vi.stubGlobal("fetch", fetchMock);

      await client.listInvocations();

      expect(client.API_BASE).toBe(destination);
      expect(fetchMock).toHaveBeenCalledTimes(1);
      const [url, init] = fetchMock.mock.calls[0]!;
      expect(url).toBe(`${destination}/api/invocations/`);
      expect(new Headers(init?.headers).has("Authorization")).toBe(false);
      expect(client.resolveAuthToken()).toBeUndefined();
    },
  );

  it("keeps authenticating the captured issuing origin after the injection changes", async () => {
    const destination = "http://127.0.0.2:8766";
    stubLocation(`?api=${destination}`);
    setInjected(`${destination}/shell`, "shell-token");
    const client = await import("./api");
    expect(client.resolveAuthToken()).toBe("shell-token");
    window.__STUDIO_API_BASE__ = "http://127.0.0.1:8765";
    const fetchMock = vi.fn<typeof fetch>(() =>
      Promise.resolve(new Response("{}", { headers: { "Content-Type": "application/json" } })),
    );
    vi.stubGlobal("fetch", fetchMock);

    await client.listInvocations();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe(`${destination}/api/invocations/`);
    expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer shell-token");
    expect(client.resolveAuthToken()).toBe("shell-token");
  });

  it("sends no token on the file, signal and operator-stream paths when a late base matches the override origin, not the captured issuer", async () => {
    const destination = "http://127.0.0.2:8766";
    stubLocation(`?api=${destination}`);
    setInjected("http://127.0.0.1:8765", "shell-token");
    const client = await import("./api");
    expect(client.API_BASE).toBe(destination);
    window.__STUDIO_API_BASE__ = destination;
    const fetchMock = vi.fn<typeof fetch>(() =>
      Promise.resolve(new Response(null, { status: 404 })),
    );
    vi.stubGlobal("fetch", fetchMock);

    await client.getRunFile("run-1", "out.txt");
    const close = client.streamSignals("session-1", vi.fn());
    const closeOperator = client.streamOperatorConversation("conversation-1", 0, {
      onFrame: vi.fn(),
    });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    close();
    closeOperator();

    const urls = fetchMock.mock.calls.map(([url]) => String(url));
    // Membership rather than index order: the two streams start concurrently.
    for (const expected of [
      `${destination}/api/runs/run-1/file?`,
      `${destination}/api/sessions/session-1/signals?`,
      `${destination}/api/operator/conversations/conversation-1/stream?`,
    ]) {
      expect(urls.filter((url) => url.startsWith(expected))).toHaveLength(1);
    }
    for (const [, init] of fetchMock.mock.calls) {
      expect(new Headers(init?.headers).has("Authorization")).toBe(false);
    }
    expect(client.resolveAuthToken()).toBeUndefined();
  });

  it("sends the token on the run-file read when the override matches its issuing origin", async () => {
    const destination = "http://127.0.0.2:8766";
    stubLocation(`?api=${destination}`);
    setInjected(destination, "shell-token");
    const client = await import("./api");
    expect(client.API_BASE).toBe(destination);
    expect(client.resolveAuthToken()).toBe("shell-token");
    const fetchMock = vi.fn<typeof fetch>(() =>
      Promise.resolve(new Response("{}", { headers: { "Content-Type": "application/json" } })),
    );
    vi.stubGlobal("fetch", fetchMock);

    await client.getRunFile("run-1", "out.txt");

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(String(url).startsWith(`${destination}/api/runs/run-1/file?`)).toBe(true);
    expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer shell-token");
  });

  it("sends the token on the operator stream when the override matches its issuing origin", async () => {
    const destination = "http://127.0.0.2:8766";
    stubLocation(`?api=${destination}`);
    setInjected(destination, "shell-token");
    const client = await import("./api");
    expect(client.API_BASE).toBe(destination);
    expect(client.resolveAuthToken()).toBe("shell-token");
    const fetchMock = vi.fn<typeof fetch>(() =>
      Promise.resolve(new Response(null, { status: 404 })),
    );
    vi.stubGlobal("fetch", fetchMock);

    const close = client.streamOperatorConversation("conversation-1", 0, { onFrame: vi.fn() });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    close();

    const [url, init] = fetchMock.mock.calls[0]!;
    expect(
      String(url).startsWith(`${destination}/api/operator/conversations/conversation-1/stream?`),
    ).toBe(true);
    expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer shell-token");
  });

  it("withholds the token when the injected base is unparseable", async () => {
    stubLocation("?api=http://127.0.0.1:8766");
    setInjected("not a url", "shell-token");
    const { resolveAuthToken } = await import("./api");
    expect(resolveAuthToken()).toBeUndefined();
  });

  it("is unchanged when no override is active", async () => {
    // The arm that would catch this fix over-reaching into the ordinary path.
    stubLocation("");
    setInjected("http://127.0.0.1:8765", "shell-token");
    const { resolveAuthToken } = await import("./api");
    expect(resolveAuthToken()).toBe("shell-token");
  });

  it.each([
    ["build", "https://api.example"],
    ["build", "/proxy"],
    ["runtime", "https://api.example"],
    ["runtime", "/proxy"],
    ["same-origin", ""],
  ])(
    "authenticates the configured %s base %s after a later override appears",
    async (source, base) => {
      stubLocation("");
      setInjected(source === "runtime" ? base : undefined, "shell-token");
      if (source === "build") vi.stubEnv("VITE_STUDIO_API_BASE", base);
      const client = await import("./api");
      expect(client.API_BASE).toBe(base);
      const fetchMock = vi.fn<typeof fetch>(() =>
        Promise.resolve(new Response("{}", { headers: { "Content-Type": "application/json" } })),
      );
      vi.stubGlobal("fetch", fetchMock);

      await client.listInvocations();
      window.location.search = "?api=http://127.0.0.1:8766";
      expect(window.location.search).toBe("?api=http://127.0.0.1:8766");
      await client.listInvocations();

      expect(fetchMock).toHaveBeenCalledTimes(2);
      for (const [url, init] of fetchMock.mock.calls) {
        expect(url).toBe(`${base}/api/invocations/`);
        expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer shell-token");
      }
    },
  );

  it("is unchanged when a rejected override leaves the baked base in place", async () => {
    // A non-loopback ?api= never becomes the base, so nothing was redirected
    // and there is no reason to withhold.
    stubLocation("?api=https://evil.example");
    setInjected("http://127.0.0.1:8765", "shell-token");
    const { resolveAuthToken } = await import("./api");
    expect((await import("./api")).API_BASE).toBe("http://127.0.0.1:8765");
    expect(resolveAuthToken()).toBe("shell-token");
  });

  it("keeps withholding after the query param is gone", async () => {
    // The override persists per-tab, so the suppression has to persist with it
    // rather than lapsing on the next SPA navigation.
    stubLocation("?api=http://127.0.0.1:8766");
    setInjected("http://127.0.0.1:8765", "shell-token");
    const { resolveAuthToken } = await import("./api");
    expect(resolveAuthToken()).toBeUndefined();
    stubLocation("");
    expect((await import("./api")).API_BASE).toBe("http://127.0.0.1:8766");
    expect(resolveAuthToken()).toBeUndefined();
  });
  it.each(["unavailable storage", "rewritten query"] as const)(
    "keeps the frozen request destination unauthenticated after navigation with %s",
    async (navigation) => {
      stubLocation("?api=http://127.0.0.2:8766");
      setInjected("http://127.0.0.1:8765", "shell-token");
      if (navigation === "unavailable storage") {
        vi.stubGlobal("window", {
          ...window,
          sessionStorage: {
            getItem: () => {
              throw new Error("Storage unavailable");
            },
            setItem: () => {
              throw new Error("Storage unavailable");
            },
          },
        });
      }
      const client = await import("./api");
      expect(client.API_BASE).toBe("http://127.0.0.2:8766");
      expect(client.resolveAuthToken()).toBeUndefined();
      window.location.search =
        navigation === "unavailable storage" ? "" : "?api=http://127.0.0.1:8765";
      expect(client.API_BASE).toBe("http://127.0.0.2:8766");
      const fetchMock = vi
        .fn()
        .mockResolvedValue(new Response("{}", { headers: { "Content-Type": "application/json" } }));
      vi.stubGlobal("fetch", fetchMock);
      await client.listInvocations();
      const [url, init] = fetchMock.mock.calls[0];
      expect(new URL(url).origin).toBe("http://127.0.0.2:8766");
      expect(new Headers(init.headers).has("Authorization")).toBe(false);
      expect(client.resolveAuthToken()).toBeUndefined();
    },
  );
});

describe("a page paired by `li studio`", () => {
  // jsdom's `window.localStorage` has no Storage methods in this vitest
  // environment, so the page's storage is a working in-memory one that, like a
  // browser's, keeps what it is given across the module reloads these tests do.
  let localStorageStub: Storage;

  beforeEach(() => {
    delete (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__;
    vi.unstubAllGlobals();
    const data = new Map<string, string>();
    localStorageStub = {
      getItem: (key: string) => data.get(key) ?? null,
      setItem: (key: string, value: string) => {
        data.set(key, String(value));
      },
      removeItem: (key: string) => {
        data.delete(key);
      },
      clear: () => data.clear(),
      key: () => null,
      get length() {
        return data.size;
      },
    } as Storage;
    vi.stubGlobal("localStorage", localStorageStub);
    vi.resetModules();
    window.history.replaceState(null, "", "/");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
    window.sessionStorage.removeItem("studio.apiBaseOverride");
  });

  async function pairedModules(token: string) {
    const pairing = await import("./pairing");
    const api = await import("./api");
    window.history.replaceState(null, "", "/#pair=one-time-code");
    pairing.takePairingCodeFromLocation();
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response(JSON.stringify({ token, token_source: "launch" }), { status: 200 }),
        ),
      ),
    );
    expect(await pairing.redeemPairingCode(api.API_BASE)).toBe("paired");
    return api;
  }

  it("sends the paired bearer when no token was injected", async () => {
    const api = await pairedModules("launch-bearer");
    const captured: RequestInit[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init?: RequestInit) => {
        captured.push(init ?? {});
        return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
      }),
    );

    expect(api.resolveAuthToken()).toBe("launch-bearer");
    await api.getStats();

    const headers = captured[0]?.headers as Record<string, string> | undefined;
    expect(headers?.["Authorization"]).toBe("Bearer launch-bearer");
  });

  it("prefers a token the desktop shell injected", async () => {
    const api = await pairedModules("launch-bearer");
    (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__ = "shell-token";
    expect(api.resolveAuthToken()).toBe("shell-token");
  });

  it("reports a refusal from the daemon so the gate can name the remedy", async () => {
    const { onAccessRefused } = await import("./connectivity");
    const api = await import("./api");
    const refused = vi.fn();
    const unsubscribe = onAccessRefused(refused);
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(new Response(JSON.stringify({ detail: "Unauthorized" }), { status: 401 })),
      ),
    );

    await expect(api.getStats()).rejects.toThrow();
    expect(refused).toHaveBeenCalledTimes(1);
    unsubscribe();
  });

  it("does not report other failures as a refusal", async () => {
    const { onAccessRefused } = await import("./connectivity");
    const api = await import("./api");
    const refused = vi.fn();
    const unsubscribe = onAccessRefused(refused);
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(new Response(JSON.stringify({ detail: "Forbidden" }), { status: 403 })),
      ),
    );

    await expect(api.getStats()).rejects.toThrow();
    expect(refused).not.toHaveBeenCalled();
    unsubscribe();
  });

  it("redeems and reads the paired bearer under the viewer override's base", async () => {
    // A viewer override selects the destination at load, so the code has to be
    // spent against that base and the bearer read back under it: a bearer saved
    // under one base and read under another would silently send no token.
    const destination = "http://127.0.0.2:8766";
    window.history.replaceState(null, "", `/?api=${destination}`);
    const pairing = await import("./pairing");
    const api = await import("./api");
    expect(api.API_BASE).toBe(destination);

    window.history.replaceState(null, "", `/?api=${destination}#pair=one-time-code`);
    pairing.takePairingCodeFromLocation();
    const redeem = vi.fn((_url: string, _init?: RequestInit) =>
      Promise.resolve(
        new Response(JSON.stringify({ token: "launch-bearer", token_source: "launch" }), {
          status: 200,
        }),
      ),
    );
    vi.stubGlobal("fetch", redeem);
    expect(await pairing.redeemPairingCode(api.API_BASE)).toBe("paired");
    expect(redeem.mock.calls[0]?.[0]).toBe(`${destination}/api/studio/pair`);

    expect(pairing.pairedBearer(destination)).toBe("launch-bearer");
    expect(pairing.pairedBearer("http://127.0.0.1:8765")).toBeUndefined();
    expect(api.resolveAuthToken()).toBe("launch-bearer");

    const captured: RequestInit[] = [];
    const fetchMock = vi.fn((url: string, init?: RequestInit) => {
      captured.push(init ?? {});
      return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    });
    vi.stubGlobal("fetch", fetchMock);
    await api.getStats();

    expect(fetchMock.mock.calls[0]?.[0]).toBe(`${destination}/api/stats`);
    const headers = captured[0]?.headers as Record<string, string> | undefined;
    expect(headers?.["Authorization"]).toBe("Bearer launch-bearer");
  });

  it("keeps sending the paired bearer after the page reloads", async () => {
    await pairedModules("launch-bearer");
    vi.resetModules();
    const api = await import("./api");
    const captured: RequestInit[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init?: RequestInit) => {
        captured.push(init ?? {});
        return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
      }),
    );

    expect(api.resolveAuthToken()).toBe("launch-bearer");
    await api.getStats();

    const headers = captured[0]?.headers as Record<string, string> | undefined;
    expect(headers?.["Authorization"]).toBe("Bearer launch-bearer");
  });

  it("forgets the paired bearer when the daemon refuses it", async () => {
    const api = await pairedModules("launch-bearer");
    const pairing = await import("./pairing");
    const { onAccessRefused } = await import("./connectivity");
    let bearerWhenReported: string | undefined = "not reported";
    const refused = vi.fn(() => {
      bearerWhenReported = pairing.pairedBearer(api.API_BASE);
    });
    const unsubscribe = onAccessRefused(refused);
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(new Response(JSON.stringify({ detail: "Unauthorized" }), { status: 401 })),
      ),
    );

    await expect(api.getStats()).rejects.toThrow();

    // The listener already finds the bearer gone, so the gate that names the
    // remedy never sees a page that still holds the refused bearer.
    expect(refused).toHaveBeenCalledTimes(1);
    expect(bearerWhenReported).toBeUndefined();
    expect(localStorageStub.getItem("studio.pairedBearer")).toBeNull();
    expect(api.resolveAuthToken()).toBeUndefined();
    unsubscribe();

    vi.resetModules();
    const reloaded = await import("./api");
    expect(reloaded.resolveAuthToken()).toBeUndefined();
  });

  it("keeps the paired bearer when a request that carried an injected token is refused", async () => {
    const api = await pairedModules("launch-bearer");
    (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__ = "shell-token";
    const captured: RequestInit[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init?: RequestInit) => {
        captured.push(init ?? {});
        return Promise.resolve(
          new Response(JSON.stringify({ detail: "Unauthorized" }), { status: 401 }),
        );
      }),
    );

    await expect(api.getStats()).rejects.toThrow();

    const headers = captured[0]?.headers as Record<string, string> | undefined;
    expect(headers?.["Authorization"]).toBe("Bearer shell-token");
    expect(localStorageStub.getItem("studio.pairedBearer")).not.toBeNull();
    delete (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__;
    expect(api.resolveAuthToken()).toBe("launch-bearer");
  });

  // The requests other than fetchJson that carry the bearer: the event streams
  // behind the show, session and signal views, the operator stream, and the
  // run-file read. Each runs one request, waits for the daemon's answer to be
  // handled, and returns what that path hands back to its caller.
  type Api = typeof import("./api");
  const BEARER_REQUESTS: Array<{
    name: string;
    run: (api: Api) => Promise<unknown>;
    // What the path does with the answer besides reacting to a refusal.
    keepsReporting: (outcome: unknown, status: number) => void;
  }> = [
    {
      name: "an event stream",
      run: async (api) => {
        vi.useFakeTimers();
        try {
          const close = api.streamSignals("session-1", vi.fn());
          // Long enough for a retry to show: a permanent client error stops the loop.
          await vi.advanceTimersByTimeAsync(10_000);
          close();
        } finally {
          vi.useRealTimers();
        }
        return undefined;
      },
      keepsReporting: () => {},
    },
    {
      name: "the operator stream",
      run: async (api) => {
        const onError = vi.fn();
        const close = api.streamOperatorConversation("conversation-1", 0, {
          onFrame: vi.fn(),
          onError,
        });
        await vi.waitFor(() => expect(onError).toHaveBeenCalledTimes(1));
        close();
        return onError;
      },
      keepsReporting: (outcome, status) => {
        const onError = outcome as ReturnType<typeof vi.fn>;
        expect(onError).toHaveBeenCalledTimes(1);
        expect(onError.mock.calls[0]?.[0]).toEqual(
          new Error(`Operator stream request failed: ${status}`),
        );
        expect(onError.mock.calls[0]?.[1]).toBe(true);
      },
    },
    {
      name: "a run file read",
      run: (api) => api.getRunFile("run-1", "out.txt"),
      keepsReporting: (outcome, status) => {
        expect(outcome).toMatchObject({ ok: false, status });
      },
    },
  ];

  async function answerWith(api: Api, status: number, run: (api: Api) => Promise<unknown>) {
    const fetchMock = vi.fn<typeof fetch>(() =>
      Promise.resolve(new Response(JSON.stringify({ detail: "No" }), { status })),
    );
    vi.stubGlobal("fetch", fetchMock);
    const outcome = await run(api);
    // One request: a refusal is not retried, and the bearer went out on it.
    expect(fetchMock).toHaveBeenCalledTimes(1);
    return { fetchMock, outcome };
  }

  function sentAuthorization(fetchMock: ReturnType<typeof vi.fn<typeof fetch>>) {
    return new Headers(fetchMock.mock.calls[0]?.[1]?.headers).get("Authorization");
  }

  it.each(BEARER_REQUESTS)(
    "forgets the paired bearer and reports a refusal when $name is refused",
    async ({ run, keepsReporting }) => {
      const api = await pairedModules("launch-bearer");
      const pairing = await import("./pairing");
      const { onAccessRefused } = await import("./connectivity");
      let bearerWhenReported: string | undefined = "not reported";
      const refused = vi.fn(() => {
        bearerWhenReported = pairing.pairedBearer(api.API_BASE);
      });
      const unsubscribe = onAccessRefused(refused);

      const { fetchMock, outcome } = await answerWith(api, 401, run);
      unsubscribe();

      expect(sentAuthorization(fetchMock)).toBe("Bearer launch-bearer");
      // The listener already finds the bearer gone, as it does after a refused
      // fetchJson request, so the gate never sees a page still holding it.
      expect(refused).toHaveBeenCalledTimes(1);
      expect(bearerWhenReported).toBeUndefined();
      expect(localStorageStub.getItem("studio.pairedBearer")).toBeNull();
      expect(api.resolveAuthToken()).toBeUndefined();
      keepsReporting(outcome, 401);
    },
  );

  it.each(BEARER_REQUESTS)(
    "keeps the paired bearer and reports no refusal when $name fails with a 404",
    async ({ run, keepsReporting }) => {
      const api = await pairedModules("launch-bearer");
      const { onAccessRefused } = await import("./connectivity");
      const refused = vi.fn();
      const unsubscribe = onAccessRefused(refused);

      const { fetchMock, outcome } = await answerWith(api, 404, run);
      unsubscribe();

      expect(sentAuthorization(fetchMock)).toBe("Bearer launch-bearer");
      expect(refused).not.toHaveBeenCalled();
      expect(JSON.parse(String(localStorageStub.getItem("studio.pairedBearer")))).toMatchObject({
        token: "launch-bearer",
      });
      expect(api.resolveAuthToken()).toBe("launch-bearer");
      keepsReporting(outcome, 404);
    },
  );

  // The injected value equal to the stored bearer is the arm a check that only
  // compared values would get wrong.
  it.each(
    BEARER_REQUESTS.flatMap((request) =>
      ["shell-token", "launch-bearer"].map((injected) => ({ ...request, injected })),
    ),
  )(
    "keeps the stored bearer when $name carried the injected token $injected and is refused",
    async ({ run, injected }) => {
      const api = await pairedModules("launch-bearer");
      (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__ = injected;
      const { onAccessRefused } = await import("./connectivity");
      const refused = vi.fn();
      const unsubscribe = onAccessRefused(refused);

      const { fetchMock } = await answerWith(api, 401, run);
      unsubscribe();

      expect(sentAuthorization(fetchMock)).toBe(`Bearer ${injected}`);
      // The refusal is still reported, as for fetchJson; the shell's token is
      // not the page's to drop, and the stored bearer is not what was refused.
      expect(refused).toHaveBeenCalledTimes(1);
      expect(JSON.parse(String(localStorageStub.getItem("studio.pairedBearer")))).toMatchObject({
        token: "launch-bearer",
      });
      expect(window.__STUDIO_AUTH_TOKEN__).toBe(injected);
      delete (window as Window & { __STUDIO_AUTH_TOKEN__?: string }).__STUDIO_AUTH_TOKEN__;
      expect(api.resolveAuthToken()).toBe("launch-bearer");
    },
  );
});

it("lists later workflow pages and preserves the structured compiler reason", async () => {
  const { listWorkflowDefs, checkWorkflowRun } = await import("./api");
  const result = (body: unknown, status: number = 200) =>
    new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(result(Array.from({ length: 200 }, (_, i) => ({ id: String(i) }))))
    .mockResolvedValueOnce(result([{ id: "later-page" }]))
    .mockResolvedValueOnce(
      result({ detail: { error: "missing workflow input topic", node_id: "chat" } }, 422),
    );
  vi.stubGlobal("fetch", fetcher);
  try {
    expect((await listWorkflowDefs()).at(-1)?.id).toBe("later-page");
    expect(fetcher.mock.calls[1][0]).toContain("offset=200");
    await expect(
      checkWorkflowRun(
        "saved/id",
        { inputs: {}, expected_spec: null },
        new AbortController().signal,
      ),
    ).rejects.toThrow("missing workflow input topic");
    expect(fetcher.mock.calls[2][0]).toContain("/saved%2Fid/check-run");
  } finally {
    vi.unstubAllGlobals();
  }
});
