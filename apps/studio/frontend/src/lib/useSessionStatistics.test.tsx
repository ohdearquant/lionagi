import { act } from "react";
import { createRoot } from "react-dom/client";
import { it, expect, vi } from "vitest";
import {
  STATS_REFETCH_COST_MULTIPLE,
  STATS_REFETCH_INTERVAL_MS,
  STATS_REFETCH_MAX_WAIT_MS,
  useSessionStatistics,
} from "./useSessionStatistics";
import { getSessionStatistics } from "./api";
import type { SessionDetail, SessionStatistics } from "./api";
vi.mock("./api", () => ({ getSessionStatistics: vi.fn() }));

const frontier = (n: number) => ({ progression_id: "p", length: n, anchor: String(n) });
const detail = (id: string, n: number): SessionDetail => ({
  id,
  name: id,
  created_at: 0,
  updated_at: 0,
  stats: { state: "deferred", href: "/stats" },
  branches: [{ id: "b", name: "branch", created_at: 0, messages: [], frontier: frontier(n) }],
});
const totals = (n: number): SessionStatistics => ({
  message_total: n,
  message_count: n,
  roles: { user: n },
  tool_call_count: 0,
  error_count: 0,
  files: [],
  first_message_at: 0,
  last_message_at: 0,
  branches: { b: { frontier: frontier(n), message_count: n } },
});
function View({ page }: { page: SessionDetail }) {
  const result = useSessionStatistics(page);
  return (
    <button type="button" onClick={result.retry}>
      {result.stats === null
        ? "failed"
        : result.stats === undefined
          ? "loading"
          : String(result.stats.message_count)}
      {result.changed ? " changed" : ""}
    </button>
  );
}

it("tracks independent snapshots, retries, and discards a reply from the previous session", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const element = document.createElement("div");
  const root = createRoot(element);
  let accept!: (s: SessionStatistics) => void;
  vi.mocked(getSessionStatistics)
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    )
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce(totals(5));
  try {
    await act(async () => root.render(<View page={detail("one", 3)} />));
    expect(element.textContent).toBe("loading");
    const previousSignal = vi.mocked(getSessionStatistics).mock.calls[0]![1];
    await act(async () => root.render(<View page={detail("two", 4)} />));
    expect(previousSignal?.aborted).toBe(true);
    expect(element.textContent).toBe("failed");
    await act(async () => accept(totals(8)));
    expect(element.textContent).toBe("failed");
    await act(async () => element.querySelector("button")!.click());
    expect(element.textContent).toBe("5 changed");
    // The page reached the statistics' snapshot: they read as current, and nothing is asked yet.
    await act(async () => root.render(<View page={detail("two", 5)} />));
    expect(element.textContent).toBe("5");
    expect(getSessionStatistics).toHaveBeenCalledTimes(3);
    const reopened = detail("two", 5);
    await act(async () => root.render(<View page={{ ...reopened, stats: undefined }} />));
    vi.mocked(getSessionStatistics).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    );
    await act(async () => root.render(<View page={reopened} />));
    expect(element.textContent).toBe("loading");
    await act(async () => accept(totals(5)));
    expect(element.textContent).toBe("5");
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  }
});

it("asks at once on open, then at most once per interval while the page moves", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const element = document.createElement("div");
  const root = createRoot(element);
  let served = 1;
  vi.mocked(getSessionStatistics).mockImplementation(async () => totals(served));
  try {
    await act(async () => root.render(<View page={detail("live", 1)} />));
    expect(getSessionStatistics).toHaveBeenCalledTimes(1);
    expect(element.textContent).toBe("1");
    for (const n of [2, 3, 4]) {
      served = n;
      await act(async () => root.render(<View page={detail("live", n)} />));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(STATS_REFETCH_INTERVAL_MS / 4);
      });
    }
    // Three appends inside one interval: the held statistics stay shown, marked changed.
    expect(getSessionStatistics).toHaveBeenCalledTimes(1);
    expect(element.textContent).toBe("1 changed");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(STATS_REFETCH_INTERVAL_MS / 4);
    });
    expect(getSessionStatistics).toHaveBeenCalledTimes(2);
    expect(element.textContent).toBe("4");
    // A retry is not held back by the interval.
    await act(async () => element.querySelector("button")!.click());
    expect(getSessionStatistics).toHaveBeenCalledTimes(3);
  } finally {
    await act(async () => root.unmount());
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.mocked(getSessionStatistics).mockReset();
  }
});

it("lets a reply slower than the appends land, then asks for the rest after a wait it scales", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const element = document.createElement("div");
  const root = createRoot(element);
  let accept!: (s: SessionStatistics) => void;
  vi.mocked(getSessionStatistics)
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    )
    .mockResolvedValueOnce(totals(3));
  try {
    await act(async () => root.render(<View page={detail("live", 1)} />));
    const signal = vi.mocked(getSessionStatistics).mock.calls[0]![1];
    for (const n of [2, 3]) {
      await act(async () => root.render(<View page={detail("live", n)} />));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(STATS_REFETCH_INTERVAL_MS);
      });
    }
    // Two intervals and two appends with the first reply still out: it is kept, not repeated.
    expect(signal?.aborted).toBe(false);
    expect(getSessionStatistics).toHaveBeenCalledTimes(1);
    expect(element.textContent).toBe("loading");
    await act(async () => accept(totals(1)));
    await act(async () => {});
    // The reply took two intervals, so the rest is asked that many times longer after it was sent.
    expect(getSessionStatistics).toHaveBeenCalledTimes(1);
    expect(element.textContent).toBe("1 changed");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(
        2 * STATS_REFETCH_INTERVAL_MS * (STATS_REFETCH_COST_MULTIPLE - 1),
      );
    });
    expect(getSessionStatistics).toHaveBeenCalledTimes(2);
    expect(element.textContent).toBe("3");
  } finally {
    await act(async () => root.unmount());
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.mocked(getSessionStatistics).mockReset();
  }
});

it("waits longer after a slow reply, so a long session is asked less often", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const element = document.createElement("div");
  const root = createRoot(element);
  const took = STATS_REFETCH_INTERVAL_MS / 2;
  let served = 1;
  vi.mocked(getSessionStatistics).mockImplementation(
    () =>
      new Promise((resolve) => {
        const reply = totals(served);
        setTimeout(() => resolve(reply), took);
      }),
  );
  try {
    await act(async () => root.render(<View page={detail("long", 1)} />));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(took);
    });
    expect(element.textContent).toBe("1");
    served = 2;
    await act(async () => root.render(<View page={detail("long", 2)} />));
    // Half an interval per reply: the next request waits ten times that from when the last was
    // sent, well past the one-interval floor.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(took * STATS_REFETCH_COST_MULTIPLE - took - 1);
    });
    expect(getSessionStatistics).toHaveBeenCalledTimes(1);
    expect(element.textContent).toBe("1 changed");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(getSessionStatistics).toHaveBeenCalledTimes(2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(took);
    });
    expect(element.textContent).toBe("2");
  } finally {
    await act(async () => root.unmount());
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.mocked(getSessionStatistics).mockReset();
  }
});

// Serves each request after `took` ms; `during` runs while the first reply is still out. After the
// page moves, the next request goes out exactly `spacing` ms after the first was sent.
async function expectNextAskAt(spacing: number, took: number, during: () => void = () => {}) {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const element = document.createElement("div");
  const root = createRoot(element);
  let served = 1;
  vi.mocked(getSessionStatistics).mockImplementation(
    () =>
      new Promise((resolve) => {
        const reply = totals(served);
        setTimeout(() => resolve(reply), took);
      }),
  );
  try {
    await act(async () => root.render(<View page={detail("long", 1)} />));
    during();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(took);
    });
    expect(element.textContent).toBe("1");
    served = 2;
    await act(async () => root.render(<View page={detail("long", 2)} />));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(spacing - took - 1);
    });
    expect(getSessionStatistics).toHaveBeenCalledTimes(1);
    expect(element.textContent).toBe("1 changed");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(getSessionStatistics).toHaveBeenCalledTimes(2);
  } finally {
    await act(async () => root.unmount());
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.mocked(getSessionStatistics).mockReset();
  }
}

it("does not count a wall clock step while the reply is out as its cost", async () => {
  const took = STATS_REFETCH_INTERVAL_MS / 2;
  await expectNextAskAt(took * STATS_REFETCH_COST_MULTIPLE, took, () => {
    vi.setSystemTime(Date.now() + 2 * STATS_REFETCH_INTERVAL_MS);
  });
});

it("never waits longer than the longest wait after a slow reply", async () => {
  const took = 10 * STATS_REFETCH_INTERVAL_MS;
  expect(took * STATS_REFETCH_COST_MULTIPLE).toBeGreaterThan(STATS_REFETCH_MAX_WAIT_MS);
  await expectNextAskAt(STATS_REFETCH_MAX_WAIT_MS, took);
});

it("stops the reply still out when the page unmounts", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const element = document.createElement("div");
  const root = createRoot(element);
  vi.mocked(getSessionStatistics).mockImplementationOnce(() => new Promise(() => {}));
  try {
    await act(async () => root.render(<View page={detail("gone", 1)} />));
    const signal = vi.mocked(getSessionStatistics).mock.calls[0]![1];
    await act(async () => root.unmount());
    expect(signal?.aborted).toBe(true);
  } finally {
    vi.unstubAllGlobals();
    vi.mocked(getSessionStatistics).mockReset();
  }
});
