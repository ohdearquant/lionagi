# Architecture Decision Records

This directory is the canonical ADR corpus for lionagi. It replaces the earlier corpus now
preserved at `docs/_archive/v0/` (moved there intact, original filenames kept). Every archived
record has an explicit disposition — carried forward into a new ADR, merged into one, or
retired — recorded in `dispositions.yaml` in this directory (one row per archived record).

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

| Area | Block | Area | Block |
|------|-------|------|-------|
| core-data-model | 0001-0005 | persistence-state | 0055-0061 |
| messages-context | 0006-0010 | cli-surface | 0062-0067 |
| actions-tools | 0011-0015 | scheduling-control-plane | 0068-0075 |
| session-branch | 0016-0020 | studio | 0076-0085 |
| operations | 0021-0026 | governance | 0086-0089 |
| service-providers | 0027-0032 | substrates | 0090-0095 |
| orchestration | 0033-0040 | agent-roles | 0041-0046 |
| hooks | 0047-0049 | utilities | 0050-0054 |

ADR-0094 and ADR-0095 are documented numbering exceptions: both retain numbers from the
substrates block (0090-0095) despite declaring `scheduling-control-plane` as their area.
They landed in that range before the area mismatch was identified; retaining the numbers
avoids collisions with other ADR work and preserves existing inbound references.

ADR-0104 is a documented numbering exception for the same reason: it declares `cli-surface`
but carries a number far outside that block (0062-0067), which was allocated before the
per-area scheme was applied to it. It is indexed under cli-surface and keeps its number, so
inbound references stay valid.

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
- [ADR-0013](ADR-0013-built-in-tool-provider-and-branch-binding.md) — Built-in tool provider and
  Branch binding
- 0014-0015 — unused (intentional gaps)
- [ADR-0112](ADR-0112-mcp-tool-registration-naming-and-collisions.md) — MCP tool registration
  naming and collision behavior (sequential number; see Numbering)
- [ADR-0121](ADR-0121-authoritative-action-execution-and-native-agent-harness.md) — Authoritative
  action execution and native agent harness (sequential number; see Numbering)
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
- [ADR-0024](ADR-0024-lndl-operate-integration-adapter.md) — LNDL operate integration adapter
- 0025-0026 — unused (intentional gaps)
- [ADR-0132](ADR-0132-batched-lndl-rounds-for-api-model-legs.md) — Batched LNDL rounds for
  API-model legs (sequential number; see Numbering)
- [ADR-0137](ADR-0137-failed-rounds-and-the-output-limit-on-api-model-legs.md) — Failed
  rounds and the output limit on API-model legs (sequential number; see Numbering)
- [ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) — The operations and a flow
  over the runtime (sequential number; see Numbering)

### service-providers (0027-0032)

- [ADR-0027](ADR-0027-model-service-facade-and-endpoint-resolution.md) — Model-service facade and
  endpoint resolution
- [ADR-0028](ADR-0028-validated-provider-adapter-catalog.md) — Validated provider-adapter catalog
- [ADR-0029](ADR-0029-unified-request-admission-deadline-and-resilience-policy.md) — Unified
  request admission, deadline, and resilience policy
- [ADR-0030](ADR-0030-agentic-provider-adapter-boundary.md) — Agentic provider-adapter boundary
- 0031-0032 — unused (intentional gaps)
- [ADR-0126](ADR-0126-provider-credential-routing-and-monthly-account-budgets.md) — Provider
  credential routing and monthly account budgets (sequential number; see Numbering)
- [ADR-0133](ADR-0133-machine-wide-admission-for-cli-agents.md) — Machine-wide admission for
  CLI agents (sequential number; see Numbering)
- [ADR-0140](ADR-0140-provider-discovery-contract.md) — Provider discovery and composition
  through the 1.x transition (sequential number; see Numbering)
- [ADR-0142](ADR-0142-child-agent-credential-isolation.md) — Child-agent credential isolation
  from the OS keychain and credential helpers (sequential number; see Numbering)
- [ADR-0157](ADR-0157-backends-and-integrations-on-the-runtime.md) — Backends and integrations on
  the runtime (sequential number; see Numbering)

### orchestration (0033-0040)

- [ADR-0033](ADR-0033-operation-graph-orchestration-boundary.md) — Operation-graph orchestration
  boundary
- [ADR-0034](ADR-0034-domain-engine-coordination-and-autonomy-safeguards.md) — Domain-engine
  coordination and autonomy safeguards
- [ADR-0035](ADR-0035-persisted-run-completion-contract.md) — Persisted run-completion contract
- [ADR-0036](ADR-0036-casts-role-palettes-as-playstyle.md) — Casts role palettes as playstyle
- [ADR-0037](ADR-0037-resident-engine-host-and-task-queue.md) — Resident engine host and task
  queue
- [ADR-0038](ADR-0038-escalation-tier-routing.md) — Escalation tier routing
- 0039-0040 — unused (intentional gaps)
- [ADR-0110](ADR-0110-deterministic-manifest-fanout.md) — Deterministic manifest fan-out —
  legs from briefs, no planner (sequential number; see Numbering)
- [ADR-0111](ADR-0111-run-base-ref-provenance-and-preconditions.md) — A run records the code
  it was reasoning about, and can refuse to start (sequential number; see Numbering)
- [ADR-0123](ADR-0123-canonical-run-identity-and-execution-projections.md) — Canonical Run identity
  and execution projections (sequential number; see Numbering)
- [ADR-0124](ADR-0124-invocation-terminal-callback-cutover.md) — Invocation terminal callback
  cutover (sequential number; see Numbering)
- [ADR-0149](ADR-0149-the-run.md) — The run (sequential number; migrated from lion1, ADR-0147
  Amendment 1 A7)
- [ADR-0150](ADR-0150-the-bounds.md) — The bounds (sequential number; migrated from lion1,
  ADR-0147 Amendment 1 A7)
- [ADR-0156](ADR-0156-the-chat-loop-the-restore-and-the-flow-driver.md) — The chat loop, the
  restore and the flow driver (sequential number; restated from lion1, ADR-0147 Amendment 1 A7)
- [ADR-0160](ADR-0160-delegation-between-actors.md) — Delegation between actors (sequential number;
  migrated from lion1, ADR-0147 Amendment 1 A7)

### agent-roles (0041-0046)

- [ADR-0041](ADR-0041-agent-specification-and-branch-construction.md) — Agent specification and
  Branch construction boundary
- [ADR-0042](ADR-0042-casts-pattern-catalog-and-typed-role-authoring.md) — Casts pattern catalog
  and typed role authoring
- [ADR-0043](ADR-0043-per-role-configuration-resolution.md) — Per-role configuration resolution
- [ADR-0044](ADR-0044-agent-prompt-directives-and-executable-permissions.md) — Agent prompt
  directives and executable permissions
- 0045-0046 — unused (intentional gaps)
- [ADR-0148](ADR-0148-the-actor-and-its-privileges.md) — The actor and its privileges (sequential
  number; migrated from lion1, ADR-0147 Amendment 1 A7)

### hooks (0047-0049)

- [ADR-0047](ADR-0047-hook-mechanism-scopes-and-canonical-ownership.md) — Hook mechanism scopes
  and canonical ownership
- [ADR-0048](ADR-0048-interoperable-external-hooks.md) — Interoperable external hooks
  (Claude Code / Codex hook contract)
- 0049 — unused (intentional gap)
- [ADR-0120](ADR-0120-interception-observation-and-durable-delivery-planes.md) — Interception,
  observation, and durable delivery planes (sequential number; see Numbering)
- [ADR-0134](ADR-0134-hooks-for-spawned-cli-agents.md) — Hooks for spawned CLI agents: one
  registry, rendered at the spawn seam (sequential number; see Numbering)

### utilities (0050-0054)

- [ADR-0050](ADR-0050-foundational-utility-and-typed-adaptation-strata.md) — Foundational utility
  and typed adaptation strata
- [ADR-0051](ADR-0051-lndl-language-and-operations-boundary.md) — LNDL language and operations
  boundary
- [ADR-0052](ADR-0052-supported-validation-and-testing-surfaces.md) — Supported validation and
  testing surfaces
- 0053-0054 — unused (intentional gaps)
- [ADR-0119](ADR-0119-deterministic-declaration-and-configuration-substrate.md) — Deterministic
  declaration and configuration substrate (sequential number; see Numbering)
- [ADR-0151](ADR-0151-the-language.md) — The language (sequential number; migrated from lion1,
  ADR-0147 Amendment 1 A7)
- [ADR-0155](ADR-0155-the-program.md) — The program (sequential number; migrated from lion1,
  ADR-0147 Amendment 1 A7)

### persistence-state (0055-0061)

- [ADR-0055](ADR-0055-operational-state-persistence-boundary.md) — Operational state persistence
  boundary
- [ADR-0056](ADR-0056-statedb-sqlalchemy-core-backend.md) — StateDB SQLAlchemy Core backend
- [ADR-0057](ADR-0057-operational-lifecycle-and-transition-audit.md) — Operational lifecycle and
  transition audit
- [ADR-0058](ADR-0058-unified-lifecycle-transition-service.md) — Unified lifecycle transition
  service; proposed scoped Schedule definition amendment
- [ADR-0059](ADR-0059-durable-dispatch-outbox.md) — Durable dispatch outbox
- [ADR-0060](ADR-0060-run-supervision-terminal-callback-and-orphan-detection.md) — Run
  supervision: generic terminal callback and two-stage orphan detection (superseded by ADR-0095)
- 0061 — unused (intentional gap)
- [ADR-0105](ADR-0105-resumed-session-lifecycle-and-terminal-notification.md) — Resumed session
  lifecycle and terminal notification (sequential number; see Numbering)
- [ADR-0109](ADR-0109-mirrored-session-idleness-is-not-completion.md) — A mirrored session's
  idleness is not its completion (sequential number; see Numbering)
- [ADR-0117](ADR-0117-normalized-progression-membership-and-online-cutover.md) — Normalized
  progression membership and online cutover (sequential number; see Numbering)
- [ADR-0118](ADR-0118-declared-entity-schema-as-single-authority.md) — Declared entity schema as
  the single authority for state and studio persistence (sequential number; see Numbering)
- [ADR-0128](ADR-0128-writing-run-state-into-a-store-another-schema-lineage-manages.md) — Writing
  run state into a store another schema lineage manages (sequential number; see Numbering)

### cli-surface (0062-0067)

- [ADR-0062](ADR-0062-cli-command-surface-ownership.md) — CLI command-surface ownership
- [ADR-0063](ADR-0063-project-attribution-cascade.md) — Project attribution cascade
- [ADR-0064](ADR-0064-cli-execution-outcome-and-completion-record.md) — CLI execution outcome and
  completion record
- [ADR-0065](ADR-0065-marketplace-catalog-and-directory-discovery.md) — Marketplace catalog and
  directory discovery
- [ADR-0066](ADR-0066-li-mcp-v2-verb-surface.md) — `li mcp` v2 verb surface (discrete core
  plus one parser-generated dispatch verb)
- 0067 — unused (intentional gap)
- [ADR-0104](ADR-0104-li-kill-detached-play-reaping-and-terminal-notify.md) — `li kill` reaping of
  detached-play workers and terminal-notify on kill; Amendment 4 adds stopping the recorded CLI
  worker of a terminal session (sequential number; see Numbering)
- [ADR-0106](ADR-0106-lion-machine-result-contract-v1.md) — The lion machine-result contract,
  v1 (sequential number; see Numbering)
- [ADR-0107](ADR-0107-conclusive-orphan-terminal-reaping.md) — Conclusive orphan terminal
  reaping (sequential number; see Numbering)

### scheduling-control-plane (0068-0075)

- [ADR-0068](ADR-0068-three-public-orchestration-lanes.md) — Three public orchestration lanes
- [ADR-0069](ADR-0069-reactive-flow-steering-and-recovery.md) — Reactive flow steering and
  recovery
- [ADR-0070](ADR-0070-studio-scheduling-and-dispatch-delivery.md) — Studio scheduling and dispatch
  delivery
- [ADR-0071](ADR-0071-durable-ad-hoc-task-queue.md) — Durable ad-hoc task queue
- [ADR-0072](ADR-0072-unified-task-admission-and-lifecycle.md) — Unified task admission and
  lifecycle
- [ADR-0073](ADR-0073-fixed-workflow-definition-execution.md) — Fixed workflow-definition
  execution
- 0074-0075 — unused (intentional gaps)
- [ADR-0108](ADR-0108-agent-run-steering-at-turn-end.md) — Agent-run steering at the turn-end
  boundary (sequential number; see Numbering)
- [ADR-0141](ADR-0141-recorded-chain-decisions-for-schedule-runs.md) — Recorded chain decisions
  for schedule runs (sequential number; see Numbering)

### studio (0076-0085)

- [ADR-0076](ADR-0076-studio-daemon-route-registry-and-local-control-plane.md) — Studio daemon
  route registry and local control plane
- [ADR-0077](ADR-0077-studio-state-and-filesystem-boundary.md) — Studio state and filesystem
  boundary
- [ADR-0078](ADR-0078-studio-application-service-boundary.md) — Studio application-service
  boundary
- [ADR-0079](ADR-0079-studio-web-client-architecture-and-deployment.md) — Studio web client
  architecture and deployment
- [ADR-0080](ADR-0080-studio-six-space-cockpit-information-architecture.md) — Studio six-space
  cockpit information architecture
- [ADR-0081](ADR-0081-studio-execution-and-artifact-workspace-target.md) — Studio execution and
  artifact workspace target
- [ADR-0082](ADR-0082-vscode-studio-observability-client.md) — VS Code Studio observability client
- [ADR-0083](ADR-0083-studio-operator-command-protocol.md) — Studio operator-command protocol
- 0084-0085 — unused (intentional gaps)
- [ADR-0113](ADR-0113-execution-graph-as-primary-run-canvas.md) — The execution graph as the
  primary run canvas (sequential number; see Numbering)
- [ADR-0116](ADR-0116-editor-client-capability-expansion.md) — Editor client capability
  expansion; revises ADR-0082 D2 (sequential number; see Numbering)
- [ADR-0131](ADR-0131-operator-decisions-require-a-launcher-issued-decision-capability.md) —
  Operator decisions require a launcher-issued decision capability (sequential number; see
  Numbering)
- [ADR-0135](ADR-0135-bounded-opt-in-session-and-run-listing.md) — Bounded opt-in session and
  run listing; standalone Proposed v2 contract, preserving v1 (sequential number; see Numbering)
- [ADR-0138](ADR-0138-studio-backend-attachment-daemon-ownership-and-extraction.md) —
  Studio backend attachment, daemon ownership, and extraction from the wheels (sequential number; see
  Numbering)
- [ADR-0139](ADR-0139-cli-package-location-and-console-script-ownership.md) — CLI package
  location and console-script ownership (sequential number; see Numbering)
- [ADR-0144](ADR-0144-bounded-session-detail-and-separate-session-statistics.md) — Bounded
  session detail and separately loaded session statistics (sequential number; see Numbering)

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

### substrates (0090-0095)

- [ADR-0090](ADR-0090-local-sandbox-and-measured-cell-backend-seams.md) — Local sandbox and
  measured-cell backend seams
- [ADR-0091](ADR-0091-per-worker-worktree-execution-isolation.md) — Per-worker worktree execution
  isolation
- [ADR-0092](ADR-0092-minimal-branch-and-session-memory-store.md) — Minimal Branch and session
  memory store
- [ADR-0093](ADR-0093-external-memory-adapter-fidelity-contract.md) — External memory adapter
  fidelity contract
- [ADR-0094](ADR-0094-automated-pr-review-pipeline.md) — Automated PR-review pipeline over
  github-poll schedules (area: scheduling-control-plane; numbering exception)
- [ADR-0095](ADR-0095-run-terminal-callbacks-and-orphan-recovery.md) — Run-terminal
  callbacks and orphan recovery (area: scheduling-control-plane; numbering exception;
  supersedes ADR-0060). The proposed [commit-ordered consumer enrollment amendment](ADR-0095-run-terminal-callbacks-and-orphan-recovery.md#proposed-partial-amendment-commit-ordered-consumer-enrollment)
  is pending sign-off.
- [ADR-0088](ADR-0088-plugin-system.md) — Plugin system (directory-bundle manifest with
  lazy activation; number from the adjacent free gap — the substrates block is exhausted)

### cli-orchestration (sequential numbers only)

Ratified 2026-08-11 as the seventeenth area: the CLI orchestration surface — `li o flow` /
`li o fanout`, playbooks and flow definitions, orchestration guidance packs. It postdates
the block regime, so it holds no number block; its records carry sequential numbers (≥0104).

- [ADR-0114](ADR-0114-executable-flow-definition-and-role-capabilities.md) — An executable
  flow definition, and roles whose declared capabilities are real (sequential number; see
  Numbering)
- [ADR-0115](ADR-0115-orchestration-guidance-as-an-enforced-pack.md) — Orchestration
  guidance as an enforced pack (sequential number; see Numbering)
- [ADR-0143](ADR-0143-named-interactive-sessions.md): Named interactive sessions
  (sequential number; see Numbering)

Remaining areas land here as their records are accepted.

Status-set literals quoted in these records (terminal sets, valid-status vocabularies) are
checked against the lifecycle policy registry in CI (`scripts/check_adr_status_sets.py`);
a registry change that stale-ifies a quoted set fails the docs job.
