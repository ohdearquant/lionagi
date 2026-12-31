# Architecture Decision Records

This directory is the canonical ADR corpus for lionagi. Records whose code is only in the 1.x
line are on the `release/1.x` branch, listed [below](#records-on-release1x), with the earlier
"v0" corpus and the ledger that says what became of each of its records.

Each ADR follows `TEMPLATE.md` and is exactly one of two kinds:

- **Retrospective** — records what the code does today, honestly, including a
  current-vs-ideal delta table whose rows are phrased to lift directly into issues.
- **Aspirational** — records a target state that is decided but not yet implemented.

A gap between a retrospective truth and an aspirational target is an issue, never a blurred
document.

Kind describes what the document is and never changes as code lands. How much of a decided
target has actually shipped is recorded in the separate, mutable `Implementation-status`
header field (see `TEMPLATE.md`), updated as implementation progresses without a formal
amendment.

## Status lifecycle

An ADR is authored `Proposed`. The flip to `Accepted` has an owner and a trigger: **the PR
that merges the ADR's first dependent implementation also flips its status**, and whoever
merges that PR owns the flip. When an implementation has already merged while the record
still reads `Proposed`, the correction is an immediate docs follow-up, not a debt to
accumulate. Decisions inside one ADR are separable: where only some decision clauses have
shipped or one clause is blocked on an external dependency, the status line says so
per-clause and `Implementation-status` names what landed and what remains.

## Architecture-quality figures (κ and τ)

Several ADRs report two figures in their Consequences sections. κ is a coupling density:
directed dependencies divided by n × (n − 1) over the components that ADR's own design diagram
names, where a component is a named box and an edge is a direct dependency drawn in that
diagram. τ is an estimated fraction of components testable in isolation through their declared
seams. Both are the author's structural reading of the recorded design: arithmetically
consistent within each ADR, not independently re-derived from source, and not comparable
across ADRs whose component maps differ in granularity. Read them as review aids for the
specific component map shown, not as corpus-wide measurements.

## Numbering

Numbers are allocated in per-area blocks so areas can be authored independently without
collisions. Unused numbers inside a block are intentional gaps, not missing documents.

| Area | Block |
|------|-------|
| core-data-model | 0001-0005 |
| messages-context | 0006-0010 |
| actions-tools | 0011-0015 |
| session-branch | 0016-0020 |
| operations | 0021-0026 |
| governance | 0086-0089 |
| service-providers | 0027-0032 |
| substrates | 0090-0095 |
| orchestration | 0033-0040 |
| agent-roles | 0041-0046 |
| hooks | 0047-0049 |
| utilities | 0050-0054 |

The blocks 0055-0085 belong to areas of the 1.x line.

Numbers 0096-0103 belong to no area block and are reserved but unused: they fall between the
end of the block regime (0095) and the start of the sequential regime (0104), and no document
will be created to fill them.

From ADR-0104 onward, numbers are in practice allocated **sequentially** rather than from the
area block, and each such record is indexed under the area it declares. This is a description
of what the corpus does, not a second scheme competing with the blocks: the blocks still hold
for 0001-0095, and every number is unique either way. A record numbered past 0104 carries a
"sequential number" note in the index so a reader is not left to reconcile its number against
its area block.

## Index

### core-data-model (0001-0005)

- [ADR-0001](ADR-0001-element-identity-and-polymorphic-serialization-envelope.md) — Element
  identity and polymorphic serialization envelope
- [ADR-0002](ADR-0002-uuid-keyed-ordered-collection-model.md) — UUID-keyed ordered collection
  model
- [ADR-0003](ADR-0003-in-process-event-execution-lifecycle.md) — In-process Event execution
  lifecycle
- [ADR-0004](ADR-0004-directed-graph-structural-invariants.md) — Directed graph structural
  invariants
- 0005 — unused (intentional gap)
- [ADR-0129](ADR-0129-ordering-multiplicity-and-holder-coordination.md) — Ordering multiplicity and
  holder-side coordination for collections (sequential number; see Numbering)
- [ADR-0162](ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) — The data classes that
  stay, and the old machinery that leaves (sequential number)
- [ADR-0166](ADR-0166-what-class-a-saved-element-may-become.md) — What class a saved element may become
  (sequential number; see Numbering)

### messages-context (0006-0010)

- [ADR-0006](ADR-0006-conversational-message-envelope-and-ordered-history.md) — Conversational
  message envelope and ordered history
- [ADR-0007](ADR-0007-canonical-turn-request-compilation-boundary.md) — Canonical turn-request
  compilation boundary
- [ADR-0008](ADR-0008-pre-turn-context-provider-execution-and-attribution.md) — Pre-turn context-
  provider execution and attribution
- 0009-0010 — unused (intentional gaps)
- [ADR-0127](ADR-0127-prompt-cache-placement-for-prefix-caching-providers.md) — Prompt-cache
  placement for prefix-caching providers (sequential number; see Numbering)
- [ADR-0130](ADR-0130-per-request-input-ceiling-and-context-management-past-it.md) — Per-request
  input ceiling and context management past it (sequential number; see Numbering)
- [ADR-0153](ADR-0153-the-notification.md) — The notification (sequential number; migrated from
  lion1, ADR-0147 Amendment 1 A7)
- [ADR-0154](ADR-0154-the-record-the-view-and-the-notes.md) — The record, the view and the notes
  (sequential number; migrated from lion1, ADR-0147 Amendment 1 A7)

### actions-tools (0011-0015)

- [ADR-0011](ADR-0011-function-tool-descriptor-and-branch-registry.md) — Function tool descriptor
  and Branch registry
- [ADR-0012](ADR-0012-branch-action-execution-and-event-lifecycle.md) — Branch action execution
  and event lifecycle
- 0014-0015 — unused (intentional gaps)
- [ADR-0112](ADR-0112-mcp-tool-registration-naming-and-collisions.md) — MCP tool registration
  naming and collision behavior (sequential number; see Numbering)
- [ADR-0121](ADR-0121-authoritative-action-execution-and-native-agent-harness.md) — Authoritative
  action execution and native agent harness (sequential number; see Numbering). Superseded by
  ADR-0165
- [ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md) — Command handling, the bus and
  hooks (sequential number; migrated from lion1, ADR-0147 Amendment 1 A7)

### session-branch (0016-0020)

- [ADR-0016](ADR-0016-branch-conversation-aggregate-and-attachment-boundary.md) — Branch
  conversation aggregate and attachment boundary
- [ADR-0017](ADR-0017-session-membership-and-coordination-boundary.md) — Session membership and
  coordination boundary
- [ADR-0018](ADR-0018-turn-scoped-branch-execution-state.md) — Turn-scoped Branch execution state
- 0019-0020 — unused (intentional gaps)
- [ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) — Branch and Session over the runtime
  (sequential number; see Numbering)

### operations (0021-0026)

- [ADR-0021](ADR-0021-branch-operation-facade-and-turn-adapters.md) — Branch operation facade and
  turn-adapter contract
- [ADR-0022](ADR-0022-composed-branch-operation-pipeline.md) — Composed branch operation pipeline
- [ADR-0023](ADR-0023-dependency-aware-operation-graph-execution-kernel.md) — Dependency-aware
  operation-graph execution kernel
- 0025-0026 — unused (intentional gaps)
- [ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) — The operations and a flow
  over the runtime (sequential number; see Numbering)
- [ADR-0163](ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) — One `Spec` and
  `Operable`, and the operations on the runtime (sequential number; see Numbering)
- [ADR-0164](ADR-0164-a-flow-without-a-graph-class.md) — A flow without a graph class (sequential
  number; see Numbering)

### service-providers (0027-0032)

- [ADR-0029](ADR-0029-unified-request-admission-deadline-and-resilience-policy.md) — Unified
  request admission, deadline, and resilience policy
- 0031-0032 — unused (intentional gaps)
- [ADR-0140](ADR-0140-provider-discovery-contract.md) — Provider discovery and composition
  through the 1.x transition (sequential number; see Numbering)
- [ADR-0142](ADR-0142-child-agent-credential-isolation.md) — Child-agent credential isolation
  from the OS keychain and credential helpers (sequential number; see Numbering)
- [ADR-0157](ADR-0157-backends-and-integrations-on-the-runtime.md) — Backends and integrations on
  the runtime (sequential number; see Numbering)

### orchestration (0033-0040)

- [ADR-0033](ADR-0033-operation-graph-orchestration-boundary.md) — Operation-graph orchestration
  boundary
- [ADR-0038](ADR-0038-escalation-tier-routing.md) — Escalation tier routing
- 0039-0040 — unused (intentional gaps)
- [ADR-0149](ADR-0149-the-run.md) — The run (sequential number; migrated from lion1, ADR-0147
  Amendment 1 A7)
- [ADR-0150](ADR-0150-the-bounds.md) — The bounds (sequential number; migrated from lion1,
  ADR-0147 Amendment 1 A7)
- [ADR-0156](ADR-0156-the-chat-loop-the-restore-and-the-flow-driver.md) — The chat loop, the
  restore and the flow driver (sequential number; restated from lion1, ADR-0147 Amendment 1 A7)
- [ADR-0160](ADR-0160-delegation-between-actors.md) — Delegation between actors (sequential number;
  migrated from lion1, ADR-0147 Amendment 1 A7)

### agent-roles (0041-0046)

- [ADR-0044](ADR-0044-agent-prompt-directives-and-executable-permissions.md) — Agent prompt
  directives and executable permissions
- 0045-0046 — unused (intentional gaps)
- [ADR-0148](ADR-0148-the-actor-and-its-privileges.md) — The actor and its privileges (sequential
  number; migrated from lion1, ADR-0147 Amendment 1 A7)

### hooks (0047-0049)

- [ADR-0047](ADR-0047-hook-mechanism-scopes-and-canonical-ownership.md) — Hook mechanism scopes
  and canonical ownership
- 0049 — unused (intentional gap)
- [ADR-0120](ADR-0120-interception-observation-and-durable-delivery-planes.md) — Interception,
  observation, and durable delivery planes (sequential number; see Numbering)
- [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md) — Hooks and events of a Session (sequential
  number)

### utilities (0050-0054)

- [ADR-0050](ADR-0050-foundational-utility-and-typed-adaptation-strata.md) — Foundational utility
  and typed adaptation strata
- [ADR-0052](ADR-0052-supported-validation-and-testing-surfaces.md) — Supported validation and
  testing surfaces
- 0053-0054 — unused (intentional gaps)
- [ADR-0119](ADR-0119-deterministic-declaration-and-configuration-substrate.md) — Deterministic
  declaration and configuration substrate (sequential number; see Numbering)
- [ADR-0151](ADR-0151-the-language.md) — The language (sequential number; migrated from lion1,
  ADR-0147 Amendment 1 A7)
- [ADR-0155](ADR-0155-the-program.md) — The program (sequential number; migrated from lion1,
  ADR-0147 Amendment 1 A7)

### governance (0086-0089)

- [ADR-0086](ADR-0086-local-tool-controls-and-session-authorization.md) — Local tool controls and
  session authorization observation
- [ADR-0087](ADR-0087-evidence-backed-governed-execution.md) — Evidence-backed governed execution
- 0088-0089 — unused (0088 allocated to a substrates record from this gap; see below)
- [ADR-0122](ADR-0122-feature-boundaries-and-optional-runtime-profiles.md) — Feature boundaries and
  optional runtime profiles (sequential number; see Numbering)
- [ADR-0125](ADR-0125-bringing-the-lion1-runtime-into-lionagi.md) — Bringing the lion1 runtime into
  lionagi: order, the internal actor, and consolidation (sequential number; see Numbering)
- [ADR-0136](ADR-0136-moving-non-core-packages-into-lionhub.md) — Moving the packages built on the
  core into lionhub, and removing their old import paths in 2.0 (sequential number; see Numbering)
- [ADR-0145](ADR-0145-lionagi-2-0-0-compatibility.md) LionAGI 2.0.0 compatibility and migration
  (sequential number, see Numbering)
- [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) lionagi 2 is built on the lion1 kernel,
  with storage behind an interface (sequential number, see Numbering)
- [ADR-0165](ADR-0165-what-three-earlier-records-mean-for-2-0.md) — What the declaration, dispatch and
  action records mean for 2.0 (sequential number; see Numbering)

### substrates (0090-0095)

- [ADR-0092](ADR-0092-minimal-branch-and-session-memory-store.md) — Minimal Branch and session
  memory store
- [ADR-0093](ADR-0093-external-memory-adapter-fidelity-contract.md) — External memory adapter
  fidelity contract
- [ADR-0088](ADR-0088-plugin-system.md) — Plugin system (directory-bundle manifest with
  lazy activation; number from the adjacent free gap — the substrates block is exhausted)

### Records on release/1.x

Their numbers stay taken. Each is at
[`docs/adr` of that branch](https://github.com/ohdearquant/lionagi/tree/release/1.x/docs/adr):
0013, 0024, 0027, 0028, 0030, 0034, 0035, 0036, 0037, 0041, 0042, 0043, 0048, 0051, 0055, 0056,
0057, 0058, 0059, 0060, 0062, 0063, 0064, 0065, 0066, 0068, 0069, 0070, 0071, 0072, 0073, 0076,
0077, 0078, 0079, 0080, 0081, 0082, 0083, 0090, 0091, 0094, 0095, 0104, 0105, 0106, 0107, 0108,
0109, 0110, 0111, 0113, 0114, 0115, 0116, 0117, 0118, 0123, 0124, 0126, 0128, 0131, 0132, 0133,
0134, 0135, 0137, 0138, 0139, 0141, 0143, 0144.
