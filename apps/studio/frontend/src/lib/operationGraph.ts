import type { SignalEvent } from "./api";

// ── Types ─────────────────────────────────────────────────────────────────────

export type OperationStatus =
  | "queued"
  | "running"
  | "awaiting_approval"
  | "paused"
  | "succeeded"
  | "failed"
  | "skipped"
  | "cancelled"
  | "escalated";

export interface OperationNode {
  opId: string;
  name: string;
  status: OperationStatus;
  causeOpId: string | null;
  elapsed: number;
  firstTs: number;
  lastTs: number;
  eventCount: number;
}

export interface OperationEdge {
  source: string;
  target: string;
  continuation?: boolean;
}

export interface OperationGraphState {
  nodes: OperationNode[];
  edges: OperationEdge[];
}

// ── Status projection ─────────────────────────────────────────────────────────

const TERMINAL = new Set<OperationStatus>([
  "succeeded",
  "failed",
  "skipped",
  "cancelled",
  "escalated",
]);

const KIND_TO_STATE: Record<string, OperationStatus | undefined> = {
  NodeQueued: "queued",
  NodeStarted: "running",
  NodeAwaitingApproval: "awaiting_approval",
  NodePaused: "paused",
  NodeCompleted: "succeeded",
  NodeFailed: "failed",
  // A node an edge condition passed over. Distinct from NodeFailed on
  // purpose: it never ran, so presenting it as an error misreads a working
  // gate as a broken step. Any kind missing from this map falls through the
  // `if (!newState) continue` below and leaves the node at its initial
  // "queued", so a backend signal added without a row here reads as a node
  // that never finished -- which is why this mirrors _NODE_KIND_TO_STATE in
  // apps/studio/backend/src/lionagi_studio/operator/run_progress.py entry for entry.
  NodeSkipped: "skipped",
  NodeCancelled: "cancelled",
  NodeEscalated: "escalated",
};

/** Return the lifecycle state carried by one signal kind, if it is a node
 * lifecycle signal.  Incremental projections use this instead of keeping the
 * raw signal stream solely to rediscover the same mapping. */
export function operationStatusForSignal(kind: string): OperationStatus | undefined {
  return KIND_TO_STATE[kind];
}

// A lane-projection input: either a bare kind string (back-compat; an
// unaccompanied "NodeEscalated" with no route info still projects to
// "escalated", matching an EscalationRequest-less signal on the backend) or
// a {kind, route} pair carrying the NodeEscalated route so a soft ("fyi")
// help signal (route="notify") can be told apart from a real escalation.
export type LaneSignal = string | { kind: string; route?: string };

/** Fold one lifecycle signal into an existing lane state.  This is the
 * single-event form of laneFor(), exported for bounded incremental indexes. */
export function advanceLane(current: OperationStatus, entry: LaneSignal): OperationStatus {
  const kind = typeof entry === "string" ? entry : entry.kind;
  const route = typeof entry === "string" ? undefined : entry.route;
  if (kind === "NodeEscalated" && route === "notify") return current;
  const next = KIND_TO_STATE[kind];
  if (!next) return current;
  if (TERMINAL.has(current) && next !== "queued" && next !== "running") return current;
  return next;
}

export function laneFor(kinds: LaneSignal[]): OperationStatus {
  let state: OperationStatus = "queued";
  for (const entry of kinds) {
    state = advanceLane(state, entry);
  }
  return state;
}

// Build the laneFor() input for one signal event, carrying its route when
// present (currently only NodeEscalated sets it) so laneFor can tell a soft
// help signal apart from a real escalation.
function toLaneSignal(ev: SignalEvent): LaneSignal {
  const route = ev.payload?.route;
  return typeof route === "string" ? { kind: ev.kind, route } : ev.kind;
}

// ── Transitive reduction ──────────────────────────────────────────────────────

// The engine emits one `depends_on` entry per graph predecessor, which can
// include indirect ancestors (e.g. A→B→C also lists A as a dependency of C).
// Rendered as edges that draws A→C alongside A→B→C, which is redundant and
// clutters the DAG. Drop an edge u→v whenever v is already reachable from u
// through some other edge out of u (a path of length ≥2). Cycle-guarded via
// an in-progress set — the graph is expected to be acyclic, but a stray cycle
// must not hang the reducer.
export function transitiveReduce<E extends { source: string; target: string }>(edges: E[]): E[] {
  if (edges.length === 0) return edges;

  const outEdges = new Map<string, E[]>();
  for (const e of edges) {
    (outEdges.get(e.source) ?? outEdges.set(e.source, []).get(e.source)!).push(e);
  }

  const reachableCache = new Map<string, Set<string>>();
  const inProgress = new Set<string>();
  const reachableFrom = (node: string): Set<string> => {
    const cached = reachableCache.get(node);
    if (cached) return cached;
    if (inProgress.has(node)) return new Set(); // cycle guard
    inProgress.add(node);
    const result = new Set<string>();
    for (const e of outEdges.get(node) ?? []) {
      result.add(e.target);
      for (const r of reachableFrom(e.target)) result.add(r);
    }
    inProgress.delete(node);
    reachableCache.set(node, result);
    return result;
  };

  return edges.filter((e) => {
    for (const alt of outEdges.get(e.source) ?? []) {
      if (alt === e || alt.target === e.target) continue;
      if (reachableFrom(alt.target).has(e.target)) return false; // redundant
    }
    return true;
  });
}

// ── Display-time transitive reduction with semantic guard ──────────────────────

// An authored WorkerGraph edge can carry semantics beyond structure — a
// condition, a map, a handler, or mode="code" — matching the richness
// criteria in resolveGraphEdges (RunDetail.tsx). Such an edge is information
// the designer put there on purpose, not a redundant ancestor link, so it
// must never be dropped even when another path already reaches its target.
function defaultIsRich(e: {
  condition?: unknown;
  map?: unknown;
  handler?: unknown;
  mode?: unknown;
}): boolean {
  return Boolean(e.condition) || Boolean(e.map) || Boolean(e.handler) || e.mode === "code";
}

// Whole-graph directed-cycle check (3-color DFS). Unlike transitiveReduce's
// per-node inProgress guard — which silently treats a cyclic node as
// unreachable and can still drop edges around it — this is a guard for the
// entire reduction: depends_on graphs are expected to be acyclic, but if a
// cycle is found every edge in it may be load-bearing for the cycle itself,
// so reduction must not run at all.
export function hasCycle<E extends { source: string; target: string }>(edges: E[]): boolean {
  const adj = new Map<string, string[]>();
  for (const e of edges) {
    (adj.get(e.source) ?? adj.set(e.source, []).get(e.source)!).push(e.target);
  }

  const WHITE = 0,
    GRAY = 1,
    BLACK = 2;
  const color = new Map<string, number>();

  const dfs = (node: string): boolean => {
    const c = color.get(node) ?? WHITE;
    if (c === GRAY) return true;
    if (c === BLACK) return false;
    color.set(node, GRAY);
    for (const next of adj.get(node) ?? []) {
      if (dfs(next)) return true;
    }
    color.set(node, BLACK);
    return false;
  };

  for (const node of adj.keys()) {
    if (color.get(node) === undefined && dfs(node)) return true;
  }
  return false;
}

// Display-time transitive reduction for an authored WorkerGraph's edges.
// Drops edge (u→v) only when v is reachable from u via a path of length ≥2
// where EVERY edge on that path is itself structurally plain and connects
// two visible nodes. Three guards distinguish this from transitiveReduce
// above:
//   1. Whole-graph cycle detection — a cyclic graph is returned unchanged
//      rather than reduced around the cycle.
//   2. Semantically rich edges (see defaultIsRich) are never dropped, and
//      never count as a step of an implying path — a condition/map/handler/
//      code edge is not an unconditional implication, so it cannot stand in
//      for the plain edge it might otherwise seem to make redundant.
//   3. A path that passes through a node the caller says will not be
//      rendered (options.visibleNodes) cannot justify hiding an edge either
//      — a viewer can't confirm an implication they can't see resolve.
// Never mutates or re-persists the input; this only affects what is
// rendered.
export function transitiveReduceDisplay<E extends { source: string; target: string }>(
  edges: E[],
  options?: { isRich?: (e: E) => boolean; visibleNodes?: Set<string> },
): { kept: E[]; hidden: E[] } {
  if (edges.length === 0) return { kept: [], hidden: [] };
  if (hasCycle(edges)) return { kept: edges, hidden: [] };

  const isRich = options?.isRich ?? defaultIsRich;
  const visibleNodes = options?.visibleNodes;
  const isVisible = (id: string) => !visibleNodes || visibleNodes.has(id);

  const rich: E[] = [];
  const plain: E[] = [];
  for (const e of edges) {
    (isRich(e) ? rich : plain).push(e);
  }

  // Only a plain edge between two visible nodes can be one step of an
  // implying path — a rich edge's implication is conditional, and a step
  // through a hidden node is not one the viewer can see resolve.
  const plainOutEdges = new Map<string, E[]>();
  for (const e of plain) {
    if (!isVisible(e.source) || !isVisible(e.target)) continue;
    (plainOutEdges.get(e.source) ?? plainOutEdges.set(e.source, []).get(e.source)!).push(e);
  }

  const reachableCache = new Map<string, Set<string>>();
  const reachableFrom = (node: string): Set<string> => {
    const cached = reachableCache.get(node);
    if (cached) return cached;
    const result = new Set<string>();
    reachableCache.set(node, result); // seed before recursing; the graph is acyclic here
    for (const e of plainOutEdges.get(node) ?? []) {
      result.add(e.target);
      for (const r of reachableFrom(e.target)) result.add(r);
    }
    return result;
  };

  const hidden: E[] = [];
  const survivingPlain = plain.filter((e) => {
    // An edge touching a hidden node can't be verified as implied by a
    // visible path either — keep it rather than guess.
    if (!isVisible(e.source) || !isVisible(e.target)) return true;
    for (const alt of plainOutEdges.get(e.source) ?? []) {
      if (alt === e || alt.target === e.target) continue;
      if (reachableFrom(alt.target).has(e.target)) {
        hidden.push(e);
        return false;
      }
    }
    return true;
  });

  return { kept: [...rich, ...survivingPlain], hidden };
}

// ── Graph builder ─────────────────────────────────────────────────────────────

interface OperationAggregate {
  name: string;
  status: OperationStatus;
  causeOpId: string | null;
  elapsed: number;
  firstTs: number;
  lastTs: number;
  eventCount: number;
}

/** The one fold of signal rows into the operation graph.  The batch builder
 * (buildOperationGraph) and the live signal projection both feed it, so node
 * order, lifecycle state, timestamps, names, causal edges and escalation
 * continuations follow one set of rules.  It folds every row it is given, in
 * the order given; a caller that must drop replayed or out-of-order rows does
 * so before calling add().  Its state follows the operation graph, not the
 * number of rows, so a caller may discard rows once they are folded. */
export class OperationGraphReducer {
  private readonly order: string[] = [];
  private readonly operations = new Map<string, OperationAggregate>();
  private readonly plainEdges = new Set<string>();
  private readonly independentSpawnOrigins = new Map<string, { source: string; target: string }>();
  private readonly higherTierEscalations = new Set<string>();

  add(ev: SignalEvent): void {
    if (!ev.op_id) return;

    if (ev.kind === "NodeSpawned") {
      const parentId = ev.payload?.parent_id;
      if (
        ev.payload?.independent === true &&
        typeof parentId === "string" &&
        parentId &&
        parentId !== ev.op_id
      ) {
        const key = `${parentId}→${ev.op_id}`;
        this.independentSpawnOrigins.set(key, { source: parentId, target: ev.op_id });
      }
      return;
    }

    if (!KIND_TO_STATE[ev.kind]) return;

    if (ev.kind === "NodeEscalated" && ev.payload?.route === "higher_tier") {
      this.higherTierEscalations.add(ev.op_id);
    }

    const ts = ev.ts;
    let aggregate = this.operations.get(ev.op_id);
    if (!aggregate) {
      aggregate = {
        name: "",
        status: "queued",
        causeOpId: null,
        elapsed: 0,
        firstTs: ts,
        lastTs: ts,
        eventCount: 0,
      };
      this.operations.set(ev.op_id, aggregate);
      this.order.push(ev.op_id);
    }

    aggregate.status = advanceLane(aggregate.status, toLaneSignal(ev));
    aggregate.eventCount += 1;
    if (ts < aggregate.firstTs) aggregate.firstTs = ts;
    if (ts > aggregate.lastTs) aggregate.lastTs = ts;

    const payload = ev.payload;
    if (!payload) return;
    const name = payload.name;
    if (typeof name === "string" && name && !aggregate.name) aggregate.name = name;
    const elapsed = payload.elapsed;
    if (typeof elapsed === "number" && elapsed > aggregate.elapsed) aggregate.elapsed = elapsed;
    // The engine emits `depends_on` (all graph predecessors) and `parent_id`
    // (the sole predecessor, when there is exactly one) on every Node* signal;
    // some emitters instead set the singular `cause_op_id`. Read all three so
    // the run DAG renders edges regardless of which the emitter populated.
    const causeOpId = payload.cause_op_id;
    const parentId = payload.parent_id;
    const primaryCause =
      (typeof causeOpId === "string" && causeOpId) ||
      (typeof parentId === "string" && parentId) ||
      null;
    if (primaryCause) {
      if (!aggregate.causeOpId) aggregate.causeOpId = primaryCause;
      if (primaryCause !== ev.op_id) this.plainEdges.add(`${primaryCause}→${ev.op_id}`);
    }
    const dependsOn = payload.depends_on;
    if (Array.isArray(dependsOn)) {
      for (const dep of dependsOn) {
        if (typeof dep === "string" && dep && dep !== ev.op_id) {
          this.plainEdges.add(`${dep}→${ev.op_id}`);
        }
      }
    }
  }

  /** The graph as of the rows folded so far.  Every call returns new node and
   * edge objects, so a later add() or a caller's edit to one result cannot
   * change another. */
  snapshot(): OperationGraphState {
    const edgeSet = new Set(this.plainEdges);
    const causeByOp = new Map(
      Array.from(this.operations, ([opId, aggregate]) => [opId, aggregate.causeOpId] as const),
    );
    const nameByOp = new Map(
      Array.from(this.operations, ([opId, aggregate]) => [opId, aggregate.name] as const),
    );

    const continuationEdges: OperationEdge[] = [];
    for (const [key, origin] of this.independentSpawnOrigins) {
      // Only an escalation retry gets its parent link reclassified. Everything
      // else that spawns independently keeps whatever the lifecycle signals
      // said about it, including a plain dependency edge repeating the parent.
      if (!this.higherTierEscalations.has(origin.source)) continue;

      // For a retry, the parent link is causal provenance rather than a
      // scheduling dependency, so the repeated plain edge is removed and the
      // cause cleared before the continuation replaces them.
      edgeSet.delete(key);
      causeByOp.set(origin.target, null);

      continuationEdges.push({ ...origin, continuation: true });

      const originName = nameByOp.get(origin.source);
      const childName = nameByOp.get(origin.target);
      const originHasReadableName = Boolean(originName) && originName !== origin.source.slice(0, 8);
      const childHasFallbackName = !childName || childName === origin.target.slice(0, 8);
      if (originHasReadableName && childHasFallbackName) {
        nameByOp.set(origin.target, `${originName} escalation retry`);
      }
    }

    const nodes: OperationNode[] = this.order.map((opId) => {
      const aggregate = this.operations.get(opId)!;
      return {
        opId,
        name: nameByOp.get(opId) ?? "",
        status: aggregate.status,
        causeOpId: causeByOp.get(opId) ?? null,
        elapsed: aggregate.elapsed,
        firstTs: aggregate.firstTs,
        lastTs: aggregate.lastTs,
        eventCount: aggregate.eventCount,
      };
    });

    // Continuations are annotative provenance, so they neither participate in
    // dependency reachability nor get removed as transitively redundant.
    const edges: OperationEdge[] = [
      ...transitiveReduce(
        Array.from(edgeSet, (key) => {
          const [source, target] = key.split("→");
          return { source: source!, target: target! };
        }),
      ),
      ...continuationEdges,
    ];

    return { nodes, edges };
  }
}

export function buildOperationGraph(events: SignalEvent[]): OperationGraphState {
  const reducer = new OperationGraphReducer();
  for (const ev of events) reducer.add(ev);
  return reducer.snapshot();
}

// ── Correlation against a planned (authored) graph ────────────────────────────

// The engine's Node* signals carry the runtime Operation UUID as `op_id` and,
// when the node has an authored id (a Studio designer box, or a role/step name
// from a planner), the authored id as `payload.name`. A planned WorkerGraph's
// node ids ARE those authored names — so live status must correlate on `name`,
// never on `op_id` (which the planned graph knows nothing about).
export interface NodeSignalStatus {
  status: OperationStatus;
  elapsed: number;
  eventCount: number;
}

/** The one fold of lifecycle signals into per-name status, shared by the
 * batch builder (buildNodeStatusesByName) and the live signal projection.
 * It uses the same lifecycle update as OperationGraphReducer and builds no
 * graph. */
export class NodeStatusReducer {
  private readonly byName = new Map<string, NodeSignalStatus>();

  add(ev: SignalEvent): void {
    if (!KIND_TO_STATE[ev.kind]) return;
    const payload = ev.payload;
    const name = payload && typeof payload.name === "string" ? payload.name : "";
    if (!name) return;

    const previous = this.byName.get(name);
    const elapsed = payload.elapsed;
    const priorElapsed = previous?.elapsed ?? 0;
    this.byName.set(name, {
      status: advanceLane(previous?.status ?? "queued", toLaneSignal(ev)),
      elapsed: typeof elapsed === "number" && elapsed > priorElapsed ? elapsed : priorElapsed,
      eventCount: (previous?.eventCount ?? 0) + 1,
    });
  }

  /** Statuses by name as of the rows folded so far, as a new map of new
   * values on every call. */
  snapshot(): Map<string, NodeSignalStatus> {
    return new Map(Array.from(this.byName, ([name, value]) => [name, { ...value }] as const));
  }
}

export function buildNodeStatusesByName(events: SignalEvent[]): Map<string, NodeSignalStatus> {
  const reducer = new NodeStatusReducer();
  for (const ev of events) reducer.add(ev);
  return reducer.snapshot();
}
