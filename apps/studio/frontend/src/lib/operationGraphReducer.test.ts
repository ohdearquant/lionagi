import { describe, expect, it } from "vitest";

import type { SignalEvent } from "./api";
import {
  buildNodeStatusesByName,
  buildOperationGraph,
  NodeStatusReducer,
  OperationGraphReducer,
} from "./operationGraph";
import type { NodeSignalStatus, OperationGraphState } from "./operationGraph";
import { SignalProjection } from "./signalProjection";

// Each expectation below is written out for the batch entry point
// (buildOperationGraph / buildNodeStatusesByName) and for the live one
// (SignalProjection) separately, rather than comparing one against the other.

function event(
  seq: number,
  kind: string,
  opId: string,
  payload: Record<string, unknown> = {},
): SignalEvent {
  return {
    id: `event-${seq}`,
    session_id: "session-1",
    seq,
    kind,
    op_id: opId,
    ts: seq * 1_000,
    payload,
  };
}

function live(
  rows: SignalEvent[],
  cap?: number,
): { projection: SignalProjection; accepted: boolean[] } {
  const projection = new SignalProjection(cap);
  const accepted = rows.map((row) => projection.append(row));
  return { projection, accepted };
}

// An escalation retry: op-a escalates to a higher tier and spawns op-b
// independently; op-c depends on both.
const RETRY_ROWS: SignalEvent[] = [
  event(1, "NodeSpawned", "op-b", { parent_id: "op-a", independent: true }),
  event(2, "NodeQueued", "op-a", { name: "draft" }),
  event(3, "NodeStarted", "op-a", { name: "draft" }),
  event(4, "NodeEscalated", "op-a", { name: "draft", route: "higher_tier" }),
  event(5, "NodeQueued", "op-b", { parent_id: "op-a", depends_on: ["op-a"] }),
  event(6, "NodeStarted", "op-b"),
  event(7, "NodeCompleted", "op-b", { elapsed: 4 }),
  event(8, "NodeQueued", "op-c", { name: "report", depends_on: ["op-a", "op-b"] }),
];

const RETRY_GRAPH: OperationGraphState = {
  nodes: [
    {
      opId: "op-a",
      name: "draft",
      status: "escalated",
      causeOpId: null,
      elapsed: 0,
      firstTs: 2_000,
      lastTs: 4_000,
      eventCount: 3,
    },
    {
      opId: "op-b",
      name: "draft escalation retry",
      status: "succeeded",
      causeOpId: null,
      elapsed: 4,
      firstTs: 5_000,
      lastTs: 7_000,
      eventCount: 3,
    },
    {
      opId: "op-c",
      name: "report",
      status: "queued",
      causeOpId: null,
      elapsed: 0,
      firstTs: 8_000,
      lastTs: 8_000,
      eventCount: 1,
    },
  ],
  edges: [
    { source: "op-a", target: "op-c" },
    { source: "op-b", target: "op-c" },
    { source: "op-a", target: "op-b", continuation: true },
  ],
};

describe("operation graph: escalation retry labels and edges", () => {
  it("batch", () => {
    expect(buildOperationGraph(RETRY_ROWS)).toEqual(RETRY_GRAPH);
  });

  it("live, with the raw window evicting all but two rows", () => {
    const { projection, accepted } = live(RETRY_ROWS, 2);
    expect(accepted).toEqual(RETRY_ROWS.map(() => true));
    expect(projection.events.map((row) => row.seq)).toEqual([7, 8]);
    expect(projection.operationGraph).toEqual(RETRY_GRAPH);
  });
});

// A replayed row and a row older than the newest one: the batch folds every
// row it is handed, while the live stream refuses both before the reducer.
const REPLAYED_ROWS: SignalEvent[] = [
  event(1, "NodeQueued", "op-a", { name: "draft" }),
  event(3, "NodeStarted", "op-a", { name: "draft" }),
  event(2, "NodeCompleted", "op-a", { name: "draft", elapsed: 5 }),
  event(2, "NodeCompleted", "op-a", { name: "draft", elapsed: 5 }),
];

describe("repeated and out-of-order rows", () => {
  it("batch folds every row in the order given", () => {
    expect(buildOperationGraph(REPLAYED_ROWS)).toEqual({
      nodes: [
        {
          opId: "op-a",
          name: "draft",
          status: "succeeded",
          causeOpId: null,
          elapsed: 5,
          firstTs: 1_000,
          lastTs: 3_000,
          eventCount: 4,
        },
      ],
      edges: [],
    });
    expect(Array.from(buildNodeStatusesByName(REPLAYED_ROWS))).toEqual([
      ["draft", { status: "succeeded", elapsed: 5, eventCount: 4 }],
    ]);
  });

  it("live admits only rows newer than the newest it has", () => {
    const { projection, accepted } = live(REPLAYED_ROWS);
    expect(accepted).toEqual([true, true, false, false]);
    expect(projection.operationGraph).toEqual({
      nodes: [
        {
          opId: "op-a",
          name: "draft",
          status: "running",
          causeOpId: null,
          elapsed: 0,
          firstTs: 1_000,
          lastTs: 3_000,
          eventCount: 2,
        },
      ],
      edges: [],
    });
    expect(Array.from(projection.nodeStatuses)).toEqual([
      ["draft", { status: "running", elapsed: 0, eventCount: 2 }],
    ]);
  });
});

// A soft escalation (route "notify") leaves the lane where it was, for the
// per-name status as for the graph. A row without a name counts in the graph
// and not in the per-name status.
const NOTIFY_ROWS: SignalEvent[] = [
  event(1, "NodeStarted", "op-a", { name: "draft" }),
  event(2, "NodeEscalated", "op-a", { name: "draft", route: "notify" }),
  event(3, "NodeStarted", "op-a"),
  event(4, "NodeCompleted", "op-a", { name: "draft", elapsed: 2 }),
];

describe("authored-node status counts", () => {
  const expectedStatuses = [["draft", { status: "succeeded", elapsed: 2, eventCount: 3 }]];
  const expectedNode = {
    opId: "op-a",
    name: "draft",
    status: "succeeded",
    causeOpId: null,
    elapsed: 2,
    firstTs: 1_000,
    lastTs: 4_000,
    eventCount: 4,
  };

  it("batch", () => {
    expect(Array.from(buildNodeStatusesByName(NOTIFY_ROWS))).toEqual(expectedStatuses);
    expect(buildOperationGraph(NOTIFY_ROWS).nodes).toEqual([expectedNode]);
  });

  it("live", () => {
    const { projection } = live(NOTIFY_ROWS);
    expect(Array.from(projection.nodeStatuses)).toEqual(expectedStatuses);
    expect(projection.operationGraph.nodes).toEqual([expectedNode]);
  });
});

// A caller that edits a result must not change the reducer, and a later row
// must not change a result already returned.
describe("snapshots are independent", () => {
  const FIRST = event(1, "NodeQueued", "op-a", { name: "draft" });
  const SECOND = event(2, "NodeStarted", "op-a", {
    name: "draft",
    parent_id: "op-root",
    elapsed: 1,
  });
  const EDITED_GRAPH = {
    nodes: [
      {
        opId: "op-a",
        name: "edited",
        status: "failed",
        causeOpId: null,
        elapsed: 0,
        firstTs: 1_000,
        lastTs: 1_000,
        eventCount: 1,
      },
    ],
    edges: [{ source: "x", target: "y" }],
  };
  const LATER_GRAPH = {
    nodes: [
      {
        opId: "op-a",
        name: "draft",
        status: "running",
        causeOpId: "op-root",
        elapsed: 1,
        firstTs: 1_000,
        lastTs: 2_000,
        eventCount: 2,
      },
    ],
    edges: [{ source: "op-root", target: "op-a" }],
  };

  function edit(graph: OperationGraphState, statuses: Map<string, NodeSignalStatus>): void {
    graph.nodes[0]!.name = "edited";
    graph.nodes[0]!.status = "failed";
    graph.edges.push({ source: "x", target: "y" });
    statuses.get("draft")!.status = "failed";
    statuses.set("other", { status: "failed", elapsed: 0, eventCount: 0 });
  }

  it("batch reducers", () => {
    const graph = new OperationGraphReducer();
    const statuses = new NodeStatusReducer();
    graph.add(FIRST);
    statuses.add(FIRST);
    const firstGraph = graph.snapshot();
    const firstStatuses = statuses.snapshot();
    edit(firstGraph, firstStatuses);
    graph.add(SECOND);
    statuses.add(SECOND);

    expect(firstGraph).toEqual(EDITED_GRAPH);
    expect(graph.snapshot()).toEqual(LATER_GRAPH);
    expect(Array.from(statuses.snapshot())).toEqual([
      ["draft", { status: "running", elapsed: 1, eventCount: 2 }],
    ]);
  });

  it("live", () => {
    const projection = new SignalProjection();
    projection.append(FIRST);
    const firstGraph = projection.operationGraph;
    const firstStatuses = projection.nodeStatuses;
    edit(firstGraph, firstStatuses);
    projection.append(SECOND);

    expect(firstGraph).toEqual(EDITED_GRAPH);
    expect(projection.operationGraph).toEqual(LATER_GRAPH);
    expect(Array.from(projection.nodeStatuses)).toEqual([
      ["draft", { status: "running", elapsed: 1, eventCount: 2 }],
    ]);
  });
});
