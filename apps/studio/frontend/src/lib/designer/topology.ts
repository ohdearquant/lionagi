import reviewed from "../../../../backend/src/lionagi_studio/engine_topologies.json";

declare const __ENGINE_TOPOLOGY_VERSION__: string;
export const ENGINE_TOPOLOGY_VERSION = __ENGINE_TOPOLOGY_VERSION__;
export type EngineKind = keyof typeof reviewed;
export const ENGINE_KINDS = Object.keys(reviewed) as EngineKind[];

export interface TopologyStage {
  /** Stable id — node identity and layout anchor. */
  id: string;
  /** Short display name (code identity, stays English). */
  label: string;
  /** Casts role driving the stage; null for non-agent stages. */
  role: string | null;
  kind: "agent" | "team" | "tool" | "synth" | "input";
  /**
   * Key into the engine's per-stage `models={...}` routing; null means the
   * stage resolves to the engine's base `model`. Rendered on the node as the
   * resolved model chip.
   */
  modelStage: string | null;
  /** Real emission class names this stage is granted (from the source). */
  emits: string[];
  /**
   * Node-type tag shown in the card header. Defaults to the kind (entry /
   * agent / team / tool / synth); set explicitly where the runtime shape is
   * richer, e.g. planning's workers node is a self-expanding reactive DAG.
   */
  typeLabel?: string;
  /** Fan-out multiplicity annotation, e.g. "× dimension". */
  perItem?: string;
  /** Fixed cognitive-mode overlay(s) from the source. */
  mode?: string;
  /** Tools / sandbox / guard facts worth showing on the node face. */
  note?: string;
  /** Runs even after the budget is exhausted (terminal stages). */
  exempt?: boolean;
  /**
   * Spawn-unit membership: stages sharing a group id run as one sequential
   * team per spawned unit (e.g. research's exploration node). Reactions that
   * re-enter the unit observe at the group boundary, not a member stage.
   */
  group?: string;
}

export interface TopologyEdge {
  from: string;
  to: string;
  /**
   * seq — direct pipeline hand-off inside `_run()`.
   * reaction — `run.observe(<on>) → run.spawn(...)`.
   * loop — reaction that re-enters an earlier stage (recursion / fix loop).
   */
  kind: "seq" | "reaction" | "loop";
  /** Emission class that triggers a reaction/loop edge. */
  on?: string;
  /** Trigger condition, transcribed from the source (mono). */
  condition?: string;
  /** What bounds the edge: budget, depth, dedup, rounds (mono). */
  bound?: string;
  /** Passes through the quality judge when `judge_model` is configured. */
  judgeGated?: boolean;
}

export interface EngineTopology {
  kind: EngineKind;
  /** The pipeline's shape, named as the engine docstrings name it. */
  shape: "tree" | "fanout" | "chain" | "cascade" | "dag";
  stages: TopologyStage[];
  edges: TopologyEdge[];
  /** Labels for spawn-unit groups referenced by stage.group. */
  groups?: Record<string, { label: string }>;
  /**
   * Engine-internal defaults that shape the run but are NOT persisted by
   * engine_defs — rendered read-only so the diagram stays truthful without
   * pretending they are saved. Keys are knob names from the engine __init__.
   */
  defaults: Record<string, string>;
  /** Whether the persisted max_depth knob applies, and what it means here. */
  maxDepth: { applies: boolean; meaning?: string };
  /** Whether options.test_cmd applies (required for coding). */
  testCmd: { applies: boolean; required?: boolean };
  /** Source of truth for this topology. */
  sourceRef: string;
}

export const ENGINE_TOPOLOGIES = reviewed as Record<EngineKind, EngineTopology>;

/**
 * Resolve the model chip for a stage: per-stage override from the engine's
 * `models={...}` routing is not persisted by engine_defs, so in the designer
 * the resolution is `def.model ?? engine default`. Kept as a helper so the
 * node face and the config pane render the same answer.
 */
export function resolveStageModel(defModel: string | null | undefined): string {
  return defModel?.trim() || "provider default";
}
