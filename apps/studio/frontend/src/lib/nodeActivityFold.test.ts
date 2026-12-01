import { describe, expect, it } from "vitest";

import type { SignalEvent } from "./api";
import { buildNodeActivityByName, deriveNodeActivity } from "./nodeActivity";
import type { NodeActivitySnapshot } from "./nodeActivity";
import { SignalProjection } from "./signalProjection";

// The full-history derivation (deriveNodeActivity, and buildNodeActivityByName
// over it) and the live signal projection read the tool, text, counter and
// lifecycle fields through one fold. Each expectation below is written out as
// literal fields for both paths, rather than comparing one path to the other.

function event(
  seq: number,
  kind: string,
  opId: string,
  payload: Record<string, unknown> = {},
  ts = seq * 1_000,
): SignalEvent {
  return { id: `event-${seq}`, session_id: "session-1", seq, kind, op_id: opId, ts, payload };
}

function live(rows: SignalEvent[]): { projection: SignalProjection; accepted: boolean[] } {
  const projection = new SignalProjection();
  const accepted = rows.map((row) => projection.append(row));
  return { projection, accepted };
}

describe("row order, repeated rows and stale rows", () => {
  // The first row carries the newest timestamp, the second is repeated, and
  // the last is older by sequence than the newest row the stream has seen.
  const FIRST = event(
    1,
    "NodeStarted",
    "op-a",
    { name: "draft", text: "first", token_count: 3 },
    5_000,
  );
  const SECOND = event(2, "AssistantDelta", "op-a", { name: "draft", text: "second" });
  const STALE: SignalEvent = {
    ...event(1, "ToolCallStarted", "op-a", { name: "draft", tool_name: "rg" }),
    id: "stale",
  };
  const ROWS = [FIRST, SECOND, SECOND, STALE];

  it("batch folds every row, in the order given", () => {
    expect(deriveNodeActivity(ROWS)).toEqual({
      activity: "tool",
      activityDetail: "rg",
      lastText: "second",
      counter: 3,
      lastEventAt: 5_000,
      liveSignalAt: 5_000,
      eventCount: 4,
    });
  });

  it("live refuses the repeated row and the stale one", () => {
    const { projection, accepted } = live(ROWS);
    expect(accepted).toEqual([true, true, false, false]);
    expect(Array.from(projection.nodeActivity)).toEqual([
      [
        "draft",
        {
          activity: "streaming",
          activityDetail: null,
          lastText: "second",
          counter: 3,
          lastEventAt: 5_000,
          liveSignalAt: 5_000,
          eventCount: 2,
        },
      ],
    ]);
  });
});

// op-x reports work before it is named. Live, that row is held until op-x
// names itself "b", then merged into "b" without displacing the newer text
// op-w already filed there, and "b" keeps the place of op-x's first row.
// op-z never carries a name and is never shown.
describe("direct and late name binding, in first-arrival order", () => {
  const ROWS = [
    event(1, "AssistantDelta", "op-x", { text: "early" }),
    event(2, "NodeStarted", "op-y", { name: "a" }),
    event(3, "AssistantDelta", "op-w", { name: "b", text: "direct" }),
    event(4, "NodeStarted", "op-x", { name: "b" }),
    event(5, "ToolCallStarted", "op-x", { tool_name: "rg" }),
    event(6, "NodeQueued", "op-z"),
  ];
  const EXPECTED: Array<[string, NodeActivitySnapshot]> = [
    [
      "b",
      {
        activity: "tool",
        activityDetail: "rg",
        lastText: "direct",
        counter: null,
        lastEventAt: 5_000,
        liveSignalAt: 5_000,
        eventCount: 4,
      },
    ],
    [
      "a",
      {
        activity: "thinking",
        activityDetail: null,
        lastText: null,
        counter: null,
        lastEventAt: 2_000,
        liveSignalAt: null,
        eventCount: 1,
      },
    ],
  ];

  it("batch reference", () => {
    expect(Array.from(buildNodeActivityByName(ROWS))).toEqual(EXPECTED);
  });

  it("live", () => {
    expect(Array.from(live(ROWS).projection.nodeActivity)).toEqual(EXPECTED);
  });
});

describe("a zero counter, non-finite counters, field aliases and tool precedence", () => {
  const ZERO = event(1, "NodeStarted", "op-a", { name: "zero", token_count: 0 });
  const ALIASES = event(2, "Whatever", "op-b", {
    name: "alias",
    text: "",
    assistant_text: "alias text",
    token_count: Number.NaN,
    tokens: Number.POSITIVE_INFINITY,
    event_count: 9,
    tool_name: "",
    tool: "grep",
  });
  // A zero counter is a reading, so it is kept and it arms the work clock.
  const ZERO_ACTIVITY: NodeActivitySnapshot = {
    activity: "thinking",
    activityDetail: null,
    lastText: null,
    counter: 0,
    lastEventAt: 1_000,
    liveSignalAt: 1_000,
    eventCount: 1,
  };
  // Empty strings and non-finite numbers fall through to the next alias, and
  // a tool name outranks text on the same row.
  const ALIAS_ACTIVITY: NodeActivitySnapshot = {
    activity: "tool",
    activityDetail: "grep",
    lastText: "alias text",
    counter: 9,
    lastEventAt: 2_000,
    liveSignalAt: 2_000,
    eventCount: 1,
  };

  it("batch", () => {
    expect(deriveNodeActivity([ZERO])).toEqual(ZERO_ACTIVITY);
    expect(deriveNodeActivity([ALIASES])).toEqual(ALIAS_ACTIVITY);
  });

  it("live", () => {
    expect(Array.from(live([ZERO, ALIASES]).projection.nodeActivity)).toEqual([
      ["zero", ZERO_ACTIVITY],
      ["alias", ALIAS_ACTIVITY],
    ]);
  });
});

describe("separate clocks for work and for lifecycle", () => {
  const ROWS = [
    event(1, "NodeStarted", "op-a", { name: "writer" }),
    event(2, "AssistantDelta", "op-a", { name: "writer", text: "partial" }),
    event(9, "NodeCompleted", "op-a", { name: "writer" }),
  ];
  const EXPECTED: NodeActivitySnapshot = {
    activity: "streaming",
    activityDetail: null,
    lastText: "partial",
    counter: null,
    lastEventAt: 9_000,
    liveSignalAt: 2_000,
    eventCount: 3,
  };

  it("batch", () => {
    expect(deriveNodeActivity(ROWS)).toEqual(EXPECTED);
  });

  it("live", () => {
    expect(Array.from(live(ROWS).projection.nodeActivity)).toEqual([["writer", EXPECTED]]);
  });
});

describe("empty snapshots", () => {
  const UNATTRIBUTED = event(1, "HookSignal", "", { text: "unattributed" });

  it("batch", () => {
    expect(deriveNodeActivity([])).toEqual({
      activity: null,
      activityDetail: null,
      lastText: null,
      counter: null,
      lastEventAt: null,
      liveSignalAt: null,
      eventCount: 0,
    });
    expect(buildNodeActivityByName([UNATTRIBUTED]).size).toBe(0);
  });

  it("live", () => {
    const projection = new SignalProjection();
    expect(projection.snapshot().nodeActivity.size).toBe(0);
    expect(projection.append(UNATTRIBUTED)).toBe(true);
    expect(projection.snapshot().nodeActivity.size).toBe(0);
  });
});

describe("live reads are copies", () => {
  const THINKING: NodeActivitySnapshot = {
    activity: "thinking",
    activityDetail: null,
    lastText: null,
    counter: null,
    lastEventAt: 1_000,
    liveSignalAt: null,
    eventCount: 1,
  };
  const LATER: NodeActivitySnapshot = {
    activity: "streaming",
    activityDetail: null,
    lastText: "later",
    counter: null,
    lastEventAt: 2_000,
    liveSignalAt: 2_000,
    eventCount: 2,
  };

  it("an edit to one read and a later row leave each other alone", () => {
    const projection = new SignalProjection();
    projection.append(event(1, "NodeStarted", "op-a", { name: "draft" }));
    const first = projection.nodeActivity;
    first.get("draft")!.lastText = "edited";
    first.set("other", { ...THINKING });
    expect(Array.from(projection.nodeActivity)).toEqual([["draft", THINKING]]);

    projection.append(event(2, "AssistantDelta", "op-a", { text: "later" }));
    expect(Array.from(projection.snapshot().nodeActivity)).toEqual([["draft", LATER]]);
    expect(Array.from(first)).toEqual([
      ["draft", { ...THINKING, lastText: "edited" }],
      ["other", THINKING],
    ]);
  });
});
