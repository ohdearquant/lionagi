/**
 * Contract tests for the two SSE clients (src/api/sse.ts, src/api/signals.ts).
 *
 * Both backend routes (sessions.py stream_session_route / stream_signals) emit a
 * `{"type":"done"}` frame and then return before closing, so a *clean* finish is
 * always a `done` event. A transport EOF (reader done) WITHOUT a preceding `done`
 * means the connection dropped — backend restart, proxy close, fetch body cut —
 * and MUST throw so the caller surfaces an error instead of silently freezing the
 * live log/tree on the last received output. These tests lock that contract for
 * both clients (they previously diverged: signals threw, the session log did not).
 */
import { describe, it, expect, vi, afterEach } from "vitest";
import { streamSession } from "../src/api/sse.js";
import { streamSignals } from "../src/api/signals.js";

type StreamFn = (
  baseUrl: string,
  sessionId: string,
  token: string | undefined,
  onEvent: (e: unknown) => void,
  signal: AbortSignal
) => Promise<void>;

// A fetch stub whose response body streams frame strings or partial byte chunks,
// then reports transport EOF (`{done:true}`) — exactly what the Fetch reader does
// when the connection closes after the last chunk.
function fetchYielding(
  frames: Array<string | Uint8Array>,
  ok = true,
  releaseLock = vi.fn()
): typeof fetch {
  const encoder = new TextEncoder();
  return vi.fn(async () => {
    let i = 0;
    return {
      ok,
      status: ok ? 200 : 502,
      statusText: ok ? "OK" : "Bad Gateway",
      body: {
        getReader() {
          return {
            read: async () => {
              const chunk = frames[i++];
              if (chunk === undefined) {
                return { done: true, value: undefined };
              }
              return { done: false, value: typeof chunk === "string" ? encoder.encode(chunk) : chunk };
            },
            releaseLock,
          };
        },
      },
    };
  }) as unknown as typeof fetch;
}

const frame = (obj: unknown) => `data: ${JSON.stringify(obj)}\n\n`;

afterEach(() => {
  vi.restoreAllMocks();
});

// Both clients share the same EOF/done contract — assert it identically for each.
const clients: Array<[string, StreamFn]> = [
  ["streamSession", streamSession as StreamFn],
  ["streamSignals", streamSignals as StreamFn],
];

describe.each(clients)("%s SSE EOF contract", (_name, stream) => {
  it("throws on transport EOF before a `done` event (dropped connection)", async () => {
    globalThis.fetch = fetchYielding([frame({ type: "event", seq: 1 })]);
    const events: unknown[] = [];

    await expect(
      stream("http://x", "s1", undefined, (e) => events.push(e), new AbortController().signal)
    ).rejects.toThrow(/closed before completion/);

    // The pre-EOF event was still delivered before the drop surfaced.
    expect(events).toHaveLength(1);
  });

  it("returns cleanly on a `done` event without throwing (no false-positive)", async () => {
    // A `done` frame followed by the same transport EOF must NOT throw — the
    // client returns from inside the loop the moment it sees `done`.
    globalThis.fetch = fetchYielding([frame({ type: "event", seq: 1 }), frame({ type: "done" })]);
    const events: unknown[] = [];

    await expect(
      stream("http://x", "s1", undefined, (e) => events.push(e), new AbortController().signal)
    ).resolves.toBeUndefined();

    expect(events).toHaveLength(2);
    expect((events[1] as { type: string }).type).toBe("done");
  });

  it("throws a connect error on a non-OK response", async () => {
    globalThis.fetch = fetchYielding([], false);
    await expect(
      stream("http://x", "s1", undefined, () => {}, new AbortController().signal)
    ).rejects.toThrow(/SSE connect failed/);
  });
  it("keeps fragmented UTF-8 and multi-line data after a malformed frame", async () => {
    const bytes = new TextEncoder().encode('data: {"label":\ndata: "é"}\n\n');
    const split = bytes.indexOf(0xc3) + 1;
    const releaseLock = vi.fn();
    globalThis.fetch = fetchYielding(
      ["data: invalid\n\n", bytes.slice(0, split), bytes.slice(split), frame({ type: "done" })],
      true,
      releaseLock
    );
    const events: unknown[] = [];

    await stream("http://x", "s1", undefined, (e) => events.push(e), new AbortController().signal);

    expect(events).toEqual([{ label: "é" }, { type: "done" }]);
    expect(releaseLock).toHaveBeenCalledTimes(1);
  });

  it("releases the reader if the event callback throws", async () => {
    const failure = new Error("callback failed");
    const releaseLock = vi.fn();
    globalThis.fetch = fetchYielding([frame({ type: "event" })], true, releaseLock);
    const consume = () => {
      throw failure;
    };

    await expect(
      stream("http://x", "s1", undefined, consume, new AbortController().signal)
    ).rejects.toBe(failure);
    expect(releaseLock).toHaveBeenCalledTimes(1);
  });
});

describe("streamSession resume cursor", () => {
  it("records the last ID after the consumer and skips heartbeat and done IDs", async () => {
    globalThis.fetch = fetchYielding([
      'id: first\nid: latest\ndata: {"type":"event"}\n\n',
      'id: heartbeat-id\ndata: {"type":"heartbeat"}\n\n',
      'id: done-id\ndata: {"type":"done"}\n\n',
    ]);
    const steps: string[] = [];
    await streamSession(
      "http://x",
      "s1",
      undefined,
      (event) => {
        steps.push((event as { type: string }).type);
      },
      new AbortController().signal,
      { onCursor: (cursor) => steps.push(cursor) }
    );

    expect(steps).toEqual(["event", "latest", "heartbeat", "done"]);
  });

  it("reports the server cursor and sends it on the next connection", async () => {
    const urls: string[] = [];
    const requests: RequestInit[] = [];
    globalThis.fetch = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      urls.push(String(input));
      requests.push(init ?? {});
      return fetchYielding([
        `id: cursor-one\ndata: {"id":"message-one","branch_id":"branch-1"}\n\n`,
      ])(input, init);
    }) as unknown as typeof fetch;

    let cursor: string | undefined;
    await expect(
      streamSession(
        "http://x",
        "s1",
        "stream-token",
        () => {},
        new AbortController().signal,
        { cursor, onCursor: (next) => (cursor = next) }
      )
    ).rejects.toThrow(/closed before completion/);

    expect(cursor).toBe("cursor-one");

    await expect(
      streamSession(
        "http://x",
        "s1",
        "stream-token",
        () => {},
        new AbortController().signal,
        { cursor, onCursor: (next) => (cursor = next) }
      )
    ).rejects.toThrow(/closed before completion/);

    expect(new URL(urls[0]!).searchParams.get("cursor")).toBeNull();
    expect(new URL(urls[1]!).searchParams.get("cursor")).toBe("cursor-one");
    expect(requests.map((request) => new Headers(request.headers).get("authorization"))).toEqual([
      "Bearer stream-token",
      "Bearer stream-token",
    ]);
  });
});
