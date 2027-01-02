# Architecture Decision Records

This directory is the canonical ADR corpus for lionagi. Records whose code is only in the 1.x
line are on the `release/1.x` branch, listed [below](#records-on-release1x), with the earlier
"v0" corpus and the ledger that says what became of each of its records.

Each ADR follows `TEMPLATE.md` and is exactly one of two kinds:

- **Retrospective** — records what the code does today.
- **Aspirational** — records a target state that is decided but not yet implemented.

A gap between a retrospective truth and an aspirational target is an issue, never a blurred
document.

Kind describes what the document is and never changes as code lands. How much of a decided
target has actually shipped is recorded in the separate, mutable `Implementation-status`
header field (see `TEMPLATE.md`), updated as implementation progresses without a formal
amendment.

## Where a decision comes from

A decision that has one of these origins names it where it stands, in the text or in the amendment
that made it:

- a request of the maintainer, with its date,
- a failure that happened, with its issue, its commit or what was measured,
- a contract from outside, such as a published format, a provider's documentation or a license.

A decision that names none is the project's own choice. Many of these were taken over from lion1,
the runtime that 2.0 grew out of. Nothing outside the project asks for such a decision, so it can be
changed when it costs a program more than it gives, and a record says what it costs where that is
known.

## Status lifecycle

An ADR is authored `Proposed`. The flip to `Accepted` has an owner and a trigger: **the PR
that merges the ADR's first dependent implementation also flips its status**, and whoever
merges that PR owns the flip. When an implementation has already merged while the record
still reads `Proposed`, the correction is an immediate docs follow-up, not a debt to
accumulate. Decisions inside one ADR are separable: where only some decision clauses have
shipped or one clause is blocked on an external dependency, the status line says so
per-clause and `Implementation-status` names what landed and what remains.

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
- [ADR-0004](ADR-0004-directed-graph-structural-invariants.md) — Directed graph structural
  invariants
- 0005 — unused (intentional gap)
- [ADR-0162](ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) — The data classes that
  stay, and the old machinery that leaves (sequential number)
- [ADR-0166](ADR-0166-what-class-a-saved-element-may-become.md) — What class a saved element may become
  (sequential number; see Numbering)

### messages-context (0006-0010)

- [ADR-0006](ADR-0006-conversational-message-envelope-and-ordered-history.md) — Conversational
  message envelope and ordered history
- [ADR-0008](ADR-0008-pre-turn-context-provider-execution-and-attribution.md) — What a program
  looks up for a model before it is asked
- 0009-0010 — unused (intentional gaps)
- [ADR-0153](ADR-0153-the-notification.md) — The notification (sequential number; migrated from
  lion1, ADR-0147 Amendment 1 A7)
- [ADR-0154](ADR-0154-the-record-the-view-and-the-notes.md) — The record and the view
  (sequential number; migrated from lion1, ADR-0147 Amendment 1 A7)

### actions-tools (0011-0015)

- [ADR-0011](ADR-0011-function-tool-descriptor-and-branch-registry.md) — Function tool descriptor
  and Branch registry
- 0014-0015 — unused (intentional gaps)
- [ADR-0112](ADR-0112-mcp-tool-registration-naming-and-collisions.md) — MCP tool registration
  naming and collision behavior (sequential number; see Numbering)
- [ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md) — Command handling, the bus and
  hooks (sequential number; migrated from lion1, ADR-0147 Amendment 1 A7)

### session-branch (0016-0020)

- 0019-0020 — unused (intentional gaps)
- [ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) — Branch and Session over the runtime
  (sequential number; see Numbering)

### operations (0021-0026)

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

- 0031-0032 — unused (intentional gaps)
- [ADR-0157](ADR-0157-backends-and-integrations-on-the-runtime.md) — Backends and integrations on
  the runtime (sequential number; see Numbering)

### orchestration (0033-0040)

- [ADR-0033](ADR-0033-operation-graph-orchestration-boundary.md) — Operation-graph orchestration
  boundary
- 0039-0040 — unused (intentional gaps)
- [ADR-0149](ADR-0149-the-run.md) — The run (sequential number; migrated from lion1, ADR-0147
  Amendment 1 A7)
- [ADR-0150](ADR-0150-the-bounds.md) — The bounds (sequential number; migrated from lion1,
  ADR-0147 Amendment 1 A7)
- [ADR-0156](ADR-0156-the-chat-loop-the-restore-and-the-flow-driver.md) — The chat loop, the
  restore and the flow driver (sequential number; restated from lion1, ADR-0147 Amendment 1 A7)
- [ADR-0167](ADR-0167-the-command-line-and-the-mcp-server-are-packages-of-their-own.md) — The command
  line and the MCP server are packages of their own, over one module of the library (sequential number)
- [ADR-0160](ADR-0160-delegation-between-actors.md) — Delegation between actors (sequential number;
  migrated from lion1, ADR-0147 Amendment 1 A7)

### agent-roles (0041-0046)

- 0045-0046 — unused (intentional gaps)
- [ADR-0148](ADR-0148-the-actor-and-its-privileges.md) — The actor and its privileges (sequential
  number; migrated from lion1, ADR-0147 Amendment 1 A7)

### hooks (0047-0049)

- 0049 — unused (intentional gap)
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

- 0088-0089 — unused (0088 allocated to a substrates record from this gap; see below)
- [ADR-0122](ADR-0122-feature-boundaries-and-optional-runtime-profiles.md) — Feature boundaries and
  optional runtime profiles (sequential number; see Numbering)
- [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) lionagi 2 is built on the lion1 kernel,
  with storage behind an interface (sequential number, see Numbering)
- [ADR-0165](ADR-0165-what-three-earlier-records-mean-for-2-0.md) — What the declaration, dispatch and
  action records mean for 2.0 (sequential number; see Numbering)

### substrates (0090-0095)

- [ADR-0092](ADR-0092-minimal-branch-and-session-memory-store.md) — The memory of a Branch and
  of a Session
- [ADR-0088](ADR-0088-plugin-system.md) — Plugins, which are tools in a directory the
  user trusts (number from the adjacent free gap: the substrates block is exhausted)

### Records on release/1.x

Their numbers stay taken. Each is at
[`docs/adr` of that branch](https://github.com/ohdearquant/lionagi/tree/release/1.x/docs/adr):
0002, 0003, 0007, 0012, 0013, 0016, 0017, 0018, 0021, 0022, 0024, 0027, 0028, 0029, 0030, 0034,
0035, 0036, 0037, 0038, 0041, 0042, 0043, 0044, 0047, 0048, 0051, 0055, 0056, 0057, 0058, 0059,
0060, 0062, 0063, 0064, 0065, 0066, 0068, 0069, 0070, 0071, 0072, 0073, 0076, 0077, 0078, 0079,
0080, 0081, 0082, 0083, 0086, 0087, 0090, 0091, 0093, 0094, 0095, 0104, 0105, 0106, 0107, 0108,
0109, 0110, 0111, 0113, 0114, 0115, 0116, 0117, 0118, 0120, 0121, 0123, 0124, 0125, 0126, 0127,
0128, 0129, 0130, 0131, 0132, 0133, 0134, 0135, 0136, 0137, 0138, 0139, 0140, 0141, 0142, 0143,
0144, 0145.
