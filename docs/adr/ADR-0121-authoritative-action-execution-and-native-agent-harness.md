# ADR-0121: Authoritative action execution and native agent harness

- **Status**: Superseded by [ADR-0165](ADR-0165-what-three-earlier-records-mean-for-2-0.md) D4,
  whose table says where each decision went. The text below is as it was proposed
- **Kind**: Aspirational
- **Implementation-status**: not-started
- **Area**: actions-tools
- **Date**: 2026-08-16
- **Relations**: extends ADR-0012 (action lifecycle), ADR-0044 (tool controls),
  ADR-0086 (local-tool controls), ADR-0090 (sandbox backend), and ADR-0091
  (per-worker isolation); reconciles and partially supersedes ADR-0087 (evidence-backed governed
  execution) as specified in the authority-reconciliation table below, with D10 retaining the
  outcome/evidence behavior; depends on ADR-0119 (deterministic declaration substrate) and
  ADR-0120 (interception and observation planes); coordinates with ADR-0123 (canonical Run)

Line citations not attributed to a named revision are re-derived at `e1800c3be46fcd082d8ced7c4c7811f1971fe455`.

## Context

LionAGI currently has the ingredients of an execution system without one authoritative execution
boundary. The result is a set of individually reasonable seams that do not compose into a security
contract.

`protocols.generic.Processor` owns queue workers, capacity, event lifecycle, and a boolean
`request_permission(**event.request)` seam. `RateLimitedAPIExecutor` uses that boolean for quota
admission. `FunctionCalling` invokes a Python callable directly, with no hook layer, which its
owning manager's docstring already documents. `ActionManager.invoke()`
(`lionagi/protocols/action/manager.py::ActionManager.invoke`) does run the tool-pre and tool-post hooks; what it
never calls is `authorize`. So the three routes carry three different control sets rather than
one route carrying controls and the others carrying none, and the missing control on the manager
route is Session authorization specifically. Session authorization is reached only through the
`_act` operation, whose sole operational caller in the package is
`lionagi/operations/act/act.py::_act`, while Agent factory paths attach tool preprocessors one
registration at a time. A caller that holds an `ActionManager`, a fresh plugin Tool, or a callable
can therefore select a path that does not pass every intended control.

Native coding-agent providers introduce a different boundary. Claude Code, Codex, Gemini, and
similar subprocesses execute many tools inside the provider process. LionAGI sees streamed tool
records after the provider has decided and often after the action has occurred. Those actions
cannot honestly be described as having passed LionAGI's Python `PermissionPolicy`.

The existing `AgentSpec.yolo` flag makes the mismatch worse: one boolean maps to provider-specific
settings with materially different meanings, including approval bypass, workspace write access,
or a provider's own “yolo” mode. A worktree or subprocess is also not a security sandbox.
ADR-0090 already records that its local backend is an execution target for measurement and
isolation, not an OS security boundary.

The desired outcome is not one universal Executor base class. State transactions, flow scheduling,
rate-limit admission, and callable invocation have different invariants. The desired outcome is one
authority for each security-relevant invocation, a provider-neutral harness contract that reports
what a provider can actually enforce, and evidence tied to one explicit execution scope and, when
durable Run semantics are enabled, one canonical Run.

### Current failures and drift

**P1 — callable invocation is bypassable.** The governed `_act` path is not the only public route
to `ActionManager.invoke()` or `FunctionCalling.invoke()`. Hook attachment is construction-path
dependent. Plugin materialization can create a fresh Tool after policy hooks were attached.

**P2 — one boolean conflates admission, authorization, and deferral.** Processor permission is
used for worker capacity and rate limiting. A temporary quota condition is neither a security
denial nor user approval. Boolean results cannot express defer, escalation, provenance, or an
expiry.

**P3 — policy is mutable and serializes in one direction only.** `PermissionPolicy` is a plain
mutable dataclass, and `mode` can be reassigned after construction on an instance a caller already
holds.

The reconstruction gap is on the write side, not the read side. `_resolve_permissions`
(`lionhub/src/lionhub/agent/spec.py::_resolve_permissions`) accepts a `PermissionPolicy`, accepts a mapping through
`PermissionPolicy.from_dict`, accepts the four preset names, and raises `TypeError` or `ValueError`
on anything else, so a declared mapping is read and applied. What is missing is the inverse:
`PermissionPolicy` defines `from_dict` and no `to_dict`, and `AgentSpec.to_yaml`
(`lionhub/src/lionhub/agent/spec.py::AgentSpec.to_yaml`) emits no `permissions` key at all. Measured: a spec composed with
`{"mode": "rules", "deny": {"bash": ["rm"]}}` round-trips through `to_yaml` then `from_yaml` to
`permissions=None`, while `model` survives the identical round trip. A reconstructed agent
therefore has a different effective policy from the declared agent, and the direction of the
difference is always toward fewer restrictions.

**P4 — transformation can invalidate an earlier decision.** Existing preprocessors may rewrite
arguments. A path may authorize the original request but invoke the transformed request without
schema normalization and a second security evaluation.

**P5 — denial and failure have inconsistent shapes.** Session gates, hook decisions, preprocessors,
and callable failures return or raise different values. Some `on_error` hook fields are stored but
never invoked. This makes callers infer whether a tool ran from exceptions and message contents.

**P6 — provider-native execution is observational.** Provider stream `tool_use` and `tool_result`
records prove only what the adapter observed. They do not prove that LionAGI admitted the action,
that an OS sandbox enforced a filesystem boundary, or that an approval prompt was shown.

**P7 — harness configuration has no capability negotiation.** Unsupported provider settings can
be ignored, approximated, or mapped to a stronger setting without a typed report. Required
controls must fail closed; optional controls may degrade only when the caller can inspect and
persist that fact.

**P8 — the shipped subagent permission vocabulary is false.** `SubagentRequest.permissions`
advertises `"inherit"`, then forwards it into `AgentSpec.compose()`, whose resolver accepts only
`safe`, `read_only`, `allow_all`, and `deny_all`. The advertised value raises rather than
inheriting anything. The narrow fix that deletes the option is scoped separately in the
implementation sequence below and does not wait on this record; what survives it is the design
statement, which is that true inheritance needs an unresolved sentinel and an explicit resolution
boundary, never a string preset. A vocabulary that names a behavior the resolver cannot produce is
the failure mode, and removing one such name does not by itself prevent the next.

| Concern | Decision |
|---|---|
| Invocation authority | D1: `ActionExecutor` is the only LionAGI-owned callable and MCP invocation path. |
| Manager responsibility | D2: `ActionManager` registers and resolves actions; it never executes them. |
| Request and decisions | D3: immutable `ExecutionRequest` and typed `ActionAdmissionDecision` replace boolean permission seams. |
| Enforcement order | D4: one compiled plan runs validation, authorization, transformation, revalidation, invocation, and evidence exactly once. |
| Policies | D5: declared policy is immutable, serializable, resolved before execution, and attached to the execution scope and optional Run. |
| Native harness | D6: `HarnessSpec` is provider-neutral; adapters compile it and return a `CapabilityReport`. |
| Security planes | D7: harness admission, provider-native controls, Action admission, and local effect containment remain distinct. |
| Capability negotiation | D8: requested provider controls are enforced, degraded, or unsupported and required gaps fail closed. |
| Existing executors | D9: generic Processor is narrowed to event driving; flow and state compose shared mechanics instead of inheriting action semantics. |
| Evidence and compatibility | D10: outcomes preserve requested/decided/enforced/observed/invoked truth, and legacy paths delegate before deletion. |

This ADR is a design gate. Implementation of the authoritative path and harness begins only after
review and acceptance. Narrow fixes that remove a provably invalid public option or redact secrets
may land independently when they do not preselect the larger design.

### Authority reconciliation with ADR-0087

ADR-0087 already specifies stronger evidence semantics than an ordinary executor outcome. This
record does not replace them with a StateDB log. The clause boundary is normative:

| ADR-0087 clause | Result under ADR-0121 |
|---|---|
| D1 invocation controller | **Superseded:** universal `ActionExecutor`, not an optional manager-installed controller, owns invocation. Its private adapter reuses the one-use-token/no-bypass invariant. |
| D2 evidence records/hash | **Retained:** ADR-0087 owns governed evidence record types, redaction, `sha256-v1`, and chain canonicalization until separately amended. |
| D3 evidence store | **Retained:** append-only `EvidenceStore` is authoritative for governed evidence. A StateStore backend may implement that protocol but cannot weaken, replace, update, or delete its records. |
| D4 gate result | **Coordinated:** `GateResult` is an immutable policy-evaluation fact; `ActionAdmissionDecision` is per-action executor control flow. One deterministic reducer connects them without evaluating a control twice. |
| D5 context/policy | **Coordinated:** ADR-0121 owns declaration, inheritance, serialization, and compilation; ADR-0087 owns activated immutable snapshots, exact version/digest pins, history, and `PolicySnapshotStore`. There is no second resolved-policy store or digest. |
| D6 certificate | **Retained:** only `CertificateIssuer` mints a process-only `TaskCertificate` from a closed, verified chain. ActionExecutor does not mint per-action certificates. |
| D7 projection | **Retained:** observations contain post-append references only and remain non-authoritative. |
| D8 later controls | **Still deferred:** `ESCALATE` creates an approval request; it does not silently activate exception grants or break-glass. |

Four profiles prevent an optional persistence feature from becoming a false security claim:

- **minimal SDK:** ActionExecutor plus an ephemeral execution scope; no Run, durable evidence, or
  certificate claim;
- **durable:** a canonical `run_id` plus StateStore/outbox attempt and outcome projections; it may
  still be ungoverned;
- **governed:** the exact ADR-0087 `PolicySnapshotStore` and append-only `EvidenceStore`; every
  required pre-call append is part of control flow;
- **certifiable:** governed execution plus an explicit closed task boundary and verified expected
  evidence-chain head.

The profile is selected by the composition root, which means a caller cannot see it from where it
stands. That gap is the failure this list exists to prevent: code written against the governed
profile, deployed under minimal, behaves like ordinary execution and reports nothing unusual, and
a caller that believes it holds durable evidence is wrong in the direction that matters. The
active profile is therefore a required field on `ExecutionOutcome`, not only a deployment fact and
not only a log line, so that a caller asserting on evidence asserts against the profile that
actually produced it. Assertions of the form "this ran governed" have a value to read; without it
they can only be assumptions.

## Decision

### D1 — `ActionExecutor` owns every LionAGI action invocation

An **Action** is a callable, built-in tool, plugin tool, or MCP operation that LionAGI can invoke
itself. All Action invocation goes through one injected `ActionExecutor` port. The rule applies to
Session operations, direct SDK use, agents, flows, plugins, CLI, Studio, and MCP composition roots.

```python
class ActionExecutor(Protocol):
    async def execute(
        self,
        request: ExecutionRequest,
        *,
        context: ExecutionContext,
    ) -> ExecutionOutcome: ...
```

No public object exposes an alternate method that calls the underlying Python callable or MCP
transport. Low-level invocation remains private to the executor adapter. Tests may use a test
adapter through the same port.

`FunctionCalling` becomes an internal attempt record/state machine owned by ActionExecutor, or a
compatibility façade that delegates to it. It is not an independently invokable authority.

### D2 — `ActionManager` is a registry and resolver

`ActionManager` owns:

- canonical action identity and aliases;
- schema/spec lookup;
- version and source provenance;
- registration collision rules;
- resolution of one declared reference to an `ActionDescriptor`.

It does not own permission, retries, hooks, message creation, or invocation. Its compatibility
`invoke()` method, while supported, must construct an `ExecutionRequest` and delegate to the
injected ActionExecutor. If no executor is available it raises one typed configuration error; it
must never fall back to a direct callable.

Plugin discovery returns descriptors or factories. Materializing a fresh Tool cannot bypass
policy because policy is compiled into the executor plan at execution time, not attached as a
mutable hook during one construction path.

### D3 — requests and decisions are immutable typed values

The authoritative request uses the deterministic declaration substrate from ADR-0119:

```python
class ExecutionScopeKind(str, Enum):
    EPHEMERAL_OPERATION = "ephemeral_operation"
    DURABLE_RUN = "durable_run"

@dataclass(frozen=True, slots=True, init=False, eq=False)
class EphemeralOperationScopeRef(Params):
    kind: Literal[ExecutionScopeKind.EPHEMERAL_OPERATION]
    scope_id: IDType

@dataclass(frozen=True, slots=True, init=False, eq=False)
class DurableRunScopeRef(Params):
    kind: Literal[ExecutionScopeKind.DURABLE_RUN]
    run_id: IDType
    owner_attempt_id: IDType | UnsetType = Unset

ExecutionScopeRef = EphemeralOperationScopeRef | DurableRunScopeRef

@dataclass(frozen=True, slots=True, init=False, eq=False)
class ExecutionRequest(Params):
    request_id: IDType
    action: ActionRef
    arguments: Mapping[str, JsonValue]
    principal_claim: PrincipalRef | UnsetType
    execution_scope: ExecutionScopeRef
    session_id: IDType | UnsetType = Unset
    deadline: datetime | UnsetType = Unset
    idempotency_key: str | UnsetType = Unset
    metadata: Mapping[str, JsonValue] = field(default_factory=dict)

@dataclass(frozen=True, slots=True, init=False, eq=False)
class ExecutionContext(Params):
    context_id: IDType
    execution_scope: ExecutionScopeRef
    authenticated_principal: PrincipalRef
    tenant: TenantRef | UnsetType = Unset
    policy_snapshot: PolicySnapshotRef | UnsetType = Unset
    effect_backend: ActionBackendRef
    authentication_evidence: tuple[EvidenceRef, ...] = ()

class AdmissionDisposition(str, Enum):
    ALLOW = "allow"
    DEFER = "defer"
    DENY = "deny"
    ESCALATE = "escalate"

@dataclass(frozen=True, slots=True, init=False, eq=False)
class ActionAdmissionDecision(Params):
    disposition: AdmissionDisposition
    reason: DecisionReason
    evaluator: str
    evidence: tuple[EvidenceRef, ...] = ()
    retry_at: datetime | UnsetType = Unset
    approval: ApprovalRequest | UnsetType = Unset
```

`execution_scope` is a closed tagged union and names the owner of this operation even in a minimal,
in-memory SDK call. `EphemeralOperationScopeRef.scope_id` is correlation only and can never be
resolved as a Run. `DurableRunScopeRef.run_id` is the sole Run claim; its optional
`owner_attempt_id` identifies the already-created enclosing OperationAttempt, not the action
attempt being minted. Separate request/context `run_id` and parent-attempt fields are forbidden,
so there is no duplicate scalar to reconcile. The scope contract lives below StateDB and can
therefore be created without importing persistence. A composition root that advertises history,
resume, scheduling, or certifiable Run evidence must resolve the durable scope through the
canonical Run repository from ADR-0123 before execution.

`ExecutionContext` is created by a trusted ingress/composition root, not deserialized from the
same request it authorizes. It binds the executor instance to the authoritative tenant and
principal (or an explicit anonymous/local principal), authentication/provenance evidence, exact
policy snapshot reference, execution scope, optional canonical Run, and selected effect backend.
`principal_claim` is untrusted policy input until the context binds or rejects it. Supplying an
actor label is never proof of authentication, preserving ADR-0087's epistemic boundary. A context
whose scope or Run disagrees with the request fails before policy evaluation.

Callers never construct or pass ADR-0087 `OperationContext` independently. Only the governed path,
after preflight, calls ActionExecutor's private `OperationContextFactory`. It derives the record
from exactly six explicit inputs: the trusted `ExecutionContext`, immutable `ExecutionRequest`,
resolved `ActionDescriptor`, exact activated `PolicySnapshot`, verified `ActionPreflightReport`,
and active `GovernanceBinding`. The preflight report
contains the selected effect-backend identity, complete capability report/digest, and capacity
lease; the boundary binding supplies the stable `task_boundary_id` and its one `chain_id`. The
factory mints only `operation_id`, derives `actor` only from `authenticated_principal`, derives an
optional canonical Run and enclosing attempt solely from `execution_scope`, and binds Session,
tool/action identity, policy version/digest, and the verified backend/capability digest. Any
mismatch among the six inputs fails before `OPERATION_STARTED`.
ADR-0087's OperationContext is therefore the frozen governed-evidence projection of this context,
not a peer authority or caller override. Minimal and durable-ungoverned profiles continue with
`ExecutionContext` only; they construct no ADR-0087 OperationContext, append no governed evidence,
and make no certificate claim.

Semantics are closed:

- `ALLOW` permits the current normalized request at this stage;
- `DEFER` is a capacity/quota/deadline scheduling result and may include `retry_at`;
- `DENY` is a terminal policy result for this attempt;
- `ESCALATE` requests approval from a named authority. It is not an implicit allow and does not
  block a worker while awaiting a human;
- an evaluator exception is not an ordinary DENY unless the declared security policy maps that
  evaluator failure to a fail-closed denial;
- `Unset` means inherit/unresolved where inheritance is allowed; `None` means explicitly disabled
  only for fields whose contract declares that meaning.

Capacity admission and security authorization can use the same decision value, but they are
separate named evaluators and stages. The old `Processor.request_permission()` is renamed or
adapted as capacity admission; it is not security evidence.

The ADR-0087-to-executor reducer is closed:

- a hard gate deny becomes `DENY`;
- an unresolved soft deny appends `OPERATION_DENIED`, then becomes `ESCALATE` when a named approval
  authority exists and otherwise `DENY`;
- a soft deny with a prevalidated, already recorded exception becomes `ALLOW` and permanently
  degrades any later certificate;
- an advisory deny becomes `ALLOW` carrying the denying `GateResult` evidence reference;
- all applicable allows become `ALLOW`;
- capacity/quota returns `DEFER`; it is neither a `GateResult` nor a certificate fact.

Gate-derived escalation is a terminal denial of the current governed operation. Approval resolution
starts a new attempt and new request identity; it never wakes the old worker or changes the
`OPERATION_DENIED` record into an allow.

### D4 — one compiled plan defines the enforcement order

The operation owner compiles an immutable `ActionExecutionPlan` before any side effect. The fixed
stage order is:

1. resolve the ActionDescriptor and capture version/source provenance;
2. parse and schema-normalize the request without executing user code;
3. bind the trusted ExecutionContext, retrieve/verify the exact activated policy snapshot when
   governed, probe the selected effect backend against its required containment rules, and acquire
   a bounded capacity/deadline admission lease; unsupported required containment returns `DENY`
   and unavailable capacity returns `DEFER`, both before opening a governed operation;
4. in governed mode only, derive ADR-0087 OperationContext, append `POLICY_BOUND` and
   `OPERATION_STARTED`, and require both receipts; ungoverned profiles skip this stage without
   fabricating policy, boundary, chain, or evidence values;
5. evaluate Session/tenant/principal authorization;
6. apply invocation-specific intrinsic guards owned by the action, already-selected effect backend,
   or transport;
7. evaluate the resolved action/run policy;
8. run explicitly configured user transformations;
9. normalize and schema-validate the transformed request;
10. re-run every security evaluator whose inputs may have changed;
11. append each governed `GATE_EVALUATED`, exception, and denial record as it is produced and
    complete the pre-call evidence checkpoint;
12. release the executor's private one-use invocation token and invoke exactly once;
13. normalize success or captured failure into an `ExecutionOutcome` and append the matching
    governed terminal record;
14. persist Run/message/outbox state according to profile: governed execution projects only from
    verified ADR-0087 append receipts; durable-ungoverned execution commits its authoritative typed
    attempt/outcome and outbox intent in one StateStore transaction; minimal execution has no
    durable projection requirement. Post/error observations are emitted only from the applicable
    committed authority.

Stages 5–10 use ADR-0120's ordered interceptor mechanics with domain-specific typed contexts. A user
transformation cannot remove or reorder security stages. Each security decision is bound to a
canonical digest of the arguments it evaluated. Step 10 is skipped only when the digest and all
policy inputs are unchanged, and that fact is recorded.

In governed mode evidence append is control flow, not post-processing. Every required pre-call
append must return ADR-0087's `AppendReceipt` before stage 12. Failure raises its
`GovernanceEvidenceError(call_executed=False)` and the callable is unreachable. Completion/failure
append uses ADR-0087's after-call distinction: an evidence failure reports `call_executed=True`
and never retries the side effect. Cancellation, timeout, and an ambiguous external result append
new closed terminal evidence types `OPERATION_CANCELLED`, `OPERATION_TIMED_OUT`, and
`EXTERNAL_RESULT_AMBIGUOUS`; ADR-0087's certificate completeness set is amended to include them.
`DEFER` and preflight containment `DENY` occur before `OPERATION_STARTED`. A gate-derived
`ESCALATE` occurs after start, closes the current operation with `OPERATION_DENIED`, and can become
certifiable as a faithfully denied operation; approval creates a new attempt.

Retries create new attempt identity. An idempotency policy may reuse an external idempotency key,
but it never re-enters the invocation stage of the same attempt after an ambiguous result without
a transport-specific reconciliation decision.

Cancellation propagates through the executor. Only bounded evidence/teardown work may be shielded
using LionAGI concurrency primitives. Raw `asyncio.create_task`, `asyncio.Queue`, and direct
semaphore/counter mutation are not part of the public executor contract.

### D5 — permission policy is declared, resolved, and snapshotted

`PermissionPolicy` becomes an immutable `Params`/`Spec`-composed declaration and compiler input.
The runtime output is the exact activated ADR-0087 `PolicySnapshot`; there is no second resolved
policy object, store, or digest. Every executable rule must be represented losslessly in the
snapshot's closed `CompiledPolicyRule` union, referenced by its gate binding, and covered in full
by its digest; out-of-band executable rules are forbidden.
The declaration contains typed rules, not executable callbacks. Rules identify:

- principal and tenant scope;
- action/tool allow and deny patterns;
- workspace read/write roots;
- network destinations and modes;
- subprocess policy;
- MCP server/tool/resource grants;
- secret/environment exposure policy;
- approval requirements and approver class;
- budgets, expiry, and provenance.

Policy composition has one precedence rule: explicit deny dominates allow; narrower scoped rules
may reduce but cannot silently expand a parent policy; expansion requires an identified authority
and evidence. The resolved snapshot has no `Unset` values and is immutable. Its exact
`(policy_id, version, digest)` reference is attached to the execution scope and, when present, the
Run before execution.

AgentSpec serialization includes the declared policy in every supported format. Mapping input is
validated into `PermissionPolicy`; it is never silently ignored. Documentation, schema, and
round-trip tests are generated from the same declaration.

The compatibility `yolo` field is deprecated. During migration it compiles to one named legacy
profile per provider and produces a degradation warning. It is never treated as a portable proof
that a provider grants the same filesystem, network, approval, and subprocess behavior.

True permission inheritance uses `Unset` in a child declaration, resolves against a captured
parent policy, and stores the resolved snapshot. A literal `"inherit"` is not a policy preset.

### D6 — native coding agents use a provider-neutral harness contract

A **Harness** is the controlled launch and observation boundary around a native coding-agent
provider. It is not an Action and does not route the provider's internal tools through
ActionExecutor unless the provider explicitly delegates those calls back to LionAGI.

```python
@dataclass(frozen=True, slots=True, init=False, eq=False)
class HarnessSpec(Params):
    provider: ProviderRef
    model: str | UnsetType = Unset
    workspace: WorkspacePolicy
    approval: ApprovalPolicy
    tools: ToolPolicy
    filesystem: FilesystemPolicy
    network: NetworkPolicy
    subprocess: SubprocessPolicy
    mcp: MCPGrantPolicy
    environment: EnvironmentPolicy
    resources: ResourceBudget
    required_capabilities: tuple[CapabilityRequirement, ...] = ()

class HarnessAdapter(Protocol):
    async def probe(self) -> ProviderCapabilitySet: ...
    def compile(
        self,
        spec: HarnessSpec,
        capabilities: ProviderCapabilitySet,
    ) -> HarnessPlan: ...
    async def spawn(self, plan: HarnessPlan, context: HarnessContext) -> HarnessHandle: ...
```

`HarnessPlan` is an immutable, redacted description of the exact provider version, executable,
argv/config, environment allowlist, workspace lease, declared controls, and expected evidence. It
is attached to the execution scope and, for a durable profile, the Run before spawn. Secrets are
referenced, not serialized into plans or logs.

Adapter probing is versioned and cached only with provider executable/version identity. A static
assumption about a provider option is not sufficient evidence when the local provider version can
change its meaning.

### D7 — admission, effect containment, and provider controls remain explicit

| Plane | Authority | What it can prove |
|---|---|---|
| Harness spawn admission | LionAGI policy and composition root | LionAGI decided whether and how to launch the provider |
| Provider-native sandbox/approval | Provider plus OS/container backend | Which declared controls the provider/backend reports as enforced |
| LionAGI Action admission/invocation | ActionExecutor | LionAGI authorized and invoked a local/MCP Action through its controlled path |
| Local Action effect containment | selected `ActionExecutionBackend` plus named OS/container/remote authority | Which filesystem, network, subprocess, environment, and secret-exposure constraints the backend actually enforces |

`ActionExecutionBackend` has a provider-independent `probe()` and `invoke()` port and returns a
versioned `ActionBackendCapabilityReport` before invocation. The ordinary in-process Python backend
reports effect containment as unsupported: an argument/path guard is admission evidence, not proof
that arbitrary callable code could not access another path or open a socket. A required containment
capability that the selected backend cannot enforce returns `DENY` before `OPERATION_STARTED`.
Optional admission-only restrictions may proceed only when policy labels the weaker claim and the
outcome/report preserve that degradation. This report is distinct from the native-harness
`CapabilityReport`; neither subclasses a generic catch-all capability authority.

The executor freezes the verified result together with its admission lease before deriving an
OperationContext:

```python
@dataclass(frozen=True, slots=True, init=False, eq=False)
class ActionPreflightReport(Params):
    report_id: IDType
    request_id: IDType
    action_descriptor_digest: Digest
    effect_backend: ActionBackendRef
    capability_report: ActionBackendCapabilityReport
    capability_digest: Digest
    admission_lease: AdmissionLeaseRef
    verified_at: datetime
    expires_at: datetime | UnsetType = Unset
```

ActionExecutor creates this value from its selected backend and capacity-admission port; callers
cannot submit one. Its digest covers the entire capability report, backend/version identity,
action descriptor, request, lease, and expiry. An expired lease, changed backend report, or digest
mismatch fails before `OPERATION_STARTED`.

A provider-native tool call does not become a LionAGI Action merely because its stream uses the
words `tool_use` or `tool_result`. The adapter emits an observation with provider event identity,
reported arguments/results subject to redaction, and capability/evidence references. It must not
emit or satisfy an ADR-0087 `GateResult`, governed evidence record, or `TaskCertificate`.

If a provider supports calling a LionAGI MCP server, the MCP server independently routes each
LionAGI-owned action through ActionExecutor. Provider approval and LionAGI authorization are both
required when both planes apply.

Worktrees, subprocesses, and path checks are isolation/convenience mechanisms unless a named OS or
container backend attests stronger enforcement. Documentation and UI must not call them a sandbox
without that capability evidence.

### D8 — capability negotiation is typed and fails closed

Compilation produces a report:

```python
@dataclass(frozen=True, slots=True, init=False, eq=False)
class CapabilityReport(Params):
    provider: ProviderRef
    provider_version: str
    enforced: tuple[CapabilityResult, ...]
    degraded: tuple[CapabilityResult, ...]
    unsupported: tuple[CapabilityResult, ...]
    probe_evidence: tuple[EvidenceRef, ...]
```

Rules:

- every requested control appears exactly once in enforced, degraded, or unsupported;
- an unsupported or degraded **required** capability prevents spawn;
- an optional degradation requires an explicit policy opt-in and is persisted on the Run;
- omission, unknown provider version, or adapter compilation failure is unsupported, not allow;
- provider claims and OS/backend evidence are labeled separately;
- the report and plan are canonically serializable, redacted, and hashable under ADR-0119;
- capability names are namespaced and versioned; they are not an untyped set of strings.

`session/capabilities.py` currently describes structured-emission schemas. It is renamed to an
emission contract or moved to the owning operation; it does not become a security capability
authority because of its filename.

### D9 — execution types are narrowed instead of unified by inheritance

The word Executor is reserved for a component that owns the complete lifecycle of one kind of
execution. Names become explicit:

| Current concept | Target responsibility |
|---|---|
| generic `Processor` / `Executor` | `EventDriver`: worker queue and executable Event lifecycle |
| `RateLimitedAPIExecutor` | service request driver composed with capacity admission |
| `ActionManager` | registry/resolver only |
| `ActionExecutor` | governed callable/MCP invocation authority |
| flow dependency/reactive executors | flow scheduler/driver; compose common task/concurrency primitives |
| persistence “executor” wording | `StateStore` / `TransactionRunner` |
| native coding provider | `HarnessAdapter` + provider process handle |

`iModel` stops reaching into queue, semaphore, and worker counters. It calls an explicit service
port. Shared internal primitives may provide task groups, queues, deadlines, and cancellation, but
inheritance does not imply shared policy semantics.

### D10 — outcomes and evidence are first-class

`ExecutionOutcome` is a closed tagged union for success, denial, deferral, escalation, captured
failure, cancellation, timeout, and ambiguous external result. It distinguishes a successful
`None` return from a failure and includes no raw exception or secret by default. Every variant
carries the active runtime profile, so the strength of the guarantees behind an outcome is
readable from the outcome rather than inferred from where the code was deployed.

Every attempt can be audited as:

```text
request digest
  -> resolved action + schema version
  -> ordered admission/policy decisions
  -> optional transformation digest change
  -> revalidation/recheck decisions
  -> invocation receipt or explicit no-invocation reason
  -> normalized outcome
  -> observation and durable evidence references
```

Governed evidence is committed only through ADR-0087 `EvidenceStore`. In that profile,
StateStore/outbox persists canonical Run projections, attempt/outcome records, messages, and
evidence references only after the corresponding verified `AppendReceipt`. One backend may
implement both ports, but cross-store atomicity is not assumed or fabricated. Observation or
Run-projection failure cannot veto or erase an evidence append. Conversely, a required pre-call
evidence failure prevents invocation; a post-call append failure preserves ADR-0087's explicit
`call_executed=True` uncertainty rather than rewriting the action outcome or retrying.

Durable-ungoverned execution has no evidence receipt to project and makes no governance or
certificate claim. Its authoritative typed attempt, normalized outcome, message changes, and
outbox intents commit atomically through StateStore under the canonical Run/OperationAttempt
identity. Minimal execution returns its typed outcome without promising either durable authority.

When governed evidence and StateStore are separate, a durable profile that claims Run or
OperationAttempt projections must also provide ADR-0087's `EvidenceProjectionSource`. Every
successful append becomes discoverable through its at-least-once durable cursor. An
`EvidenceProjector` reads receipts/records after the last cursor and applies each projection with
idempotency key `(chain_id, record_id, projection_version)`; the projection rows and advanced
cursor commit in one StateStore transaction. A crash before that transaction replays the record;
a duplicate delivery is a no-op after digest comparison; a conflicting digest fails closed and
raises operator attention. Synchronous stage 14 may reduce latency, but it uses the same
idempotency key and never substitutes for the projector. If projection is unavailable after a side
effect, the execution response exposes `projection_pending`/`call_executed=True`; restart recovery
drains the durable source rather than inferring an outcome. A backend unable to provide durable
enumeration cannot advertise the durable-governed profile.

## Placement

The target dependencies are:

```text
lionagi/ln/types + concurrency + serialization
  -> lionagi/protocols/execution/       # request, decisions, outcome, ports
  -> lionagi/service/actions/           # ActionExecutor implementation
  -> lionagi/agent/harness/              # neutral specs and provider adapter protocol
  -> lionagi/providers/*/harness.py      # provider-specific compilation/spawn
  -> CLI / MCP / Studio composition roots
```

Policy declarations belong in contracts, not CLI or Studio. Provider flags belong only in
provider adapters. UI and CLI consume generated schemas/projections and display capability
degradation explicitly.

## Migration plan

### Phase 0 — characterize and close false claims

- enumerate every callable/MCP/direct-manager invocation route and add a bypass test matrix;
- characterize current hook order, denial shapes, successful-`None`, captured failure,
  cancellation, retries, and message/evidence behavior;
- inventory AgentSpec/PermissionPolicy formats and add negative tests for silently ignored policy;
- inventory every provider's current `yolo` mapping and tool-event semantics;
- freeze ADR-0087 evidence-chain/certificate fixtures and map each clause through the reconciliation
  table above;
- correct stale ADR-0012/ADR-0044/ADR-0086 implementation-status text;
- remove or correct the unsupported subagent `"inherit"` option in an independent narrow fix.

No enforcement order is changed in Phase 0.

### Phase 1 — declarations and compatibility adapters

- land immutable ExecutionRequest, ExecutionContext, ActionAdmissionDecision, ExecutionOutcome, policy
  declarations, HarnessSpec, HarnessPlan, provider CapabilityReport, and
  ActionBackendCapabilityReport values using ADR-0119;
- extend ADR-0087's terminal evidence taxonomy for cancellation, timeout, and ambiguous external
  results; retain its canonical chain, store, exact policy pin, and certificate verifier;
- implement current Processor boolean and existing hook/preprocessor behavior as named adapters;
- make permission serialization lossless and reject invalid mappings;
- add redaction/canonical-digest tests.

### Phase 2 — authoritative local/MCP actions

- introduce ActionExecutor behind the existing `_act` path;
- make `ActionManager.invoke()` and FunctionCalling compatibility methods delegate to it;
- move plugin materialization before plan compilation;
- enforce transform-normalize-recheck order;
- require pre-call ADR-0087 append receipts in governed mode and preserve its post-call evidence
  failure distinction;
- select/probe the local effect backend and fail closed for required containment it cannot report;
- close all direct invocation routes with import/static checks and runtime tests;
- project append receipts and outcomes to StateStore/outbox where durable Run mode is enabled.

The phase is not complete while a public production caller can reach the underlying callable or
MCP transport without ActionExecutor.

### Phase 3 — native harness adapters

- implement provider capability probes and plan compilers one provider at a time;
- replace portable `yolo` semantics with explicit profiles and degradation reports;
- attach the redacted plan, capability report, and resolved policy to the execution scope and to
  canonical Run when durable mode is selected;
- distinguish provider-native tool observations from LionAGI Action evidence;
- integrate workspace leases and OS/container backends without upgrading their claimed guarantee.

A provider is enabled for a requested profile only after its required-capability matrix passes.

### Phase 4 — narrow and delete

- rename/narrow generic Processor and flow/state types without compatibility breakage;
- remove construction-time policy hook attachment after all consumers use compiled plans;
- remove direct invocation APIs after a documented deprecation window;
- delete legacy `yolo` and duplicated provider mappings after saved configs are migrated;
- delete compatibility denial/error adapters once all supported callers consume typed outcomes.

## Acceptance gates

1. **No bypass:** static and runtime matrices prove every LionAGI-owned callable and MCP action
   enters ActionExecutor exactly once.
2. **No stale authorization:** any argument/policy mutation after a decision forces normalization
   and security recheck before invocation.
3. **Typed lifecycle:** allow, defer, deny, escalate, successful `None`, failure, cancellation,
   timeout, and ambiguous results have distinct stable outcomes.
4. **Policy parity:** AgentSpec policy round-trips through all supported formats and invalid
   mappings fail loudly.
5. **Capability honesty:** every requested harness control is enforced, degraded, or unsupported;
   required degradation/absence fails before spawn.
6. **Evidence integrity:** a provider-native observation cannot satisfy a LionAGI authorization
   assertion; governed evidence is redacted, hash-chain verified, and bound to
   request/plan/policy digests. Every injected pre-call append failure prevents invocation; every
   post-call append failure reports `call_executed=True` and never retries.
7. **Scope and Run binding:** every request has one closed tagged `ExecutionScopeRef`. Ephemeral SDK
   scopes carry no Run claim; a durable scope contains the only `run_id` and optional enclosing
   attempt, and binds resolved policy, optional HarnessPlan/CapabilityReport, attempts, and
   outcomes to the one canonical Run identity defined by ADR-0123.
8. **House rules:** executor/harness production paths use LionAGI concurrency, serialization, and
   schema primitives; raw lower-level use is confined to those internal libraries/adapters.
9. **Compatibility:** existing supported SDK entry points delegate through the authority during
   migration and have explicit deprecation tests.
10. **Negative growth:** each migration phase removes the replaced enforcement path in the same
    or immediately following phase.
11. **Trusted identity:** request principal/tenant claims cannot override ExecutionContext; missing,
    mismatched, unauthenticated, and cross-scope cases fail before policy evaluation. A supplied
    ADR-0087 OperationContext is rejected, while the private factory binds actor/scope/Run/backend/
    policy fields exactly from trusted inputs.
12. **Effect honesty:** the in-process backend reports containment unsupported; required filesystem,
    network, subprocess, environment, or secret containment denies until a backend proves it.
13. **Certificate completeness:** success, captured failure, denial, cancellation, timeout, and
    ambiguous-result operations each close with exactly one allowed ADR-0087 terminal record;
    preflight defer/containment denial creates no `OPERATION_STARTED`; gate-derived escalation
    closes the current operation with `OPERATION_DENIED`, and any approved retry is a new attempt.
14. **Projection recovery:** crash injection after every governed evidence append and before/after
    StateStore commit proves at-least-once discovery, idempotent replay, atomic cursor advancement,
    conflict attention, and eventual Run/OperationAttempt projection without repeating a callable.

## Issue disposition

This ADR consolidates #1196, #1381, #1973, #3028, #3130, #3194, and the authoritative-controller
slice of #2161. #1393 is narrowed to evidence storage and TaskCertificate policy; its remaining
governance work consumes this executor rather than making enforcement optional.

Adjacent issues retain separate owners:

- #1971 decides naming/semantics and must not unify structured-emission grants, tool permissions,
  harness capabilities, and worker resource requirements under one `Capability` base;
- #1195 remains an execution-target/backend issue after the harness seam, while #1382 is a later
  measurement/benchmark rather than an enforcement prerequisite;
- #2069 owns MCP peer/transport authentication, which action authorization cannot replace;
- #2394 owns service request admission/deadline/resilience outside the Action lifecycle;
- #2921 implements accepted MCP qualified-name behavior, which the harness consumes;
- #2387 is rescoped from one pinned provider version to provider-adapter translation of typed
  permissions;
- #2653, #2664, #2932, #2956, #3189, and related Run evidence work consume ADR-0123 rather than
  becoming harness internals;
- #3066 and #3129 remain scheduler/process-lifecycle correctness work and do not wait for this ADR.

Credential and secret-redaction bugs remain immediate fixes. Issues already fixed on main or
owned by an open PR are verified and closed rather than copied into this ADR's breakdown.

After acceptance, implementation is split by phase and enforcement boundary. No issue may add a
new direct invocation route, provider-wide boolean permission shortcut, or untyped capability set.

## Consequences

### Positive

- Policy cannot be bypassed by selecting a different LionAGI call path.
- Capacity deferral, security denial, approval escalation, and execution failure become explicit.
- Native provider limits are represented honestly instead of normalized behind `yolo`.
- AgentSpec, CLI, Studio, and persisted Run evidence can consume one declared policy/harness
  schema.
- Manager, executor, flow scheduler, state store, and harness roles become smaller and testable.

### Costs and risks

- Closing direct SDK paths is a compatibility migration and may expose callers that relied on
  undocumented invocation behavior.
- Provider capability probing varies by version and requires conservative maintenance.
- Immutable request/outcome evidence adds objects and persistence volume; redaction and retention
  remain mandatory.
- Human approval requires an asynchronous control-plane protocol; workers cannot simply wait on a
  callback indefinitely.
- An ActionExecutor is only authoritative for actions it owns. It cannot retrofit enforcement into
  opaque provider-internal tools.

## Alternatives rejected

### Keep attaching preprocessors to each Tool

Rejected because construction and plugin paths can omit attachment, ordering differs, and mutable
tools cannot prove which policy guarded one invocation.

### Make SessionObserver or HookBus the permission authority

Rejected because observation must not suppress audit delivery, and a general dispatcher does not
own resolution, revalidation, invocation, or atomic evidence.

### Route every provider-native tool event through ActionExecutor after the fact

Rejected because post-hoc observation cannot authorize an action that already happened. Only a
provider callback that blocks and delegates before execution can join that path.

### Treat all Executor classes as one inheritance hierarchy

Rejected because queue driving, flow scheduling, database transactions, provider processes, and
governed callable invocation have different state machines. They may compose common primitives and
ports without sharing a misleading base policy.

### Define safe/read-only/yolo as portable provider presets

Rejected because providers and OS backends enforce different capabilities. A neutral request plus
typed capability/degradation report is the portable contract.

### Wait for a perfect OS sandbox before defining the harness

Rejected because honest capability reporting permits useful execution now without overstating its
guarantees, and provides the seam for stronger backends later.

## Proposed amendment — D5 MCP grant declaration and authority

This amendment specifies how an MCP grant declaration is resolved under D5. It remains Proposed
with this ADR; it does not assert that the grant or its provider enforcement is implemented.

The following table describes each declaration before composition with a parent policy. An
explicit deny-all never falls back to ambient server discovery.

| Declaration | Meaning |
|---|---|
| No `mcp` key | `Unset`: inherit the captured parent's MCP grant; without a captured parent, preserve today's ambient discovery. |
| `mcp: {}` | Explicit deny-all. |
| `mcp: {enabled: false}` | Explicit deny-all. |
| `mcp: {servers: []}` | Explicit deny-all. |
| `mcp: {enabled: false, servers: []}` | Explicit deny-all. |
| `mcp: {servers: [name, ...]}` | Request the named servers, subject to the captured parent policy. |
| `mcp: {enabled: true, servers: [name, ...]}` | Request the named servers, subject to the captured parent policy. |
| `mcp: {enabled: false, servers: [name, ...]}` | A non-empty server list contradicts deny-all; refuse. |
| `mcp: {enabled: true, servers: []}` | Explicit deny-all; the server list governs. |
| `mcp: null` or `mcp: {servers: null}` | Malformed; refuse. |
| `mcp: {enabled: true}` without `servers` | Refuse. |
| Any other value | Malformed; refuse. |

The table is closed: a declaration that matches none of its rows is malformed and refused with
an error naming the layer and the value. That covers an `mcp` value that is not a mapping, a key
other than `enabled` and `servers`, an `enabled` that is not `true` or `false` (including
`null`), a `servers` value that is not a list, an entry that is not a non-empty string, and a
name listed more than once. When `enabled` is absent, `servers` alone determines the meaning
shown above. A requested name
must match a server in the selected configuration exactly, case-sensitively and without normalization.

A declaration or an MCP configuration read from a document that repeats a key within one
mapping is refused before spawn, never resolved by the parser's last-value rule. This covers the
`mcp` declaration, the selected configuration including its mapping from names to servers, and
an inline configuration. The JSON and YAML parsers lionagi reads them with (`json`,
`yaml.safe_load`) keep the last value silently, so `{servers: [a], servers: []}` parses as
deny-all and two readers of one document could otherwise disagree on the grant or the transport.
Keys are compared as the parser decodes them, after JSON escapes, so `"\u0073erver"` and
`"server"` are one key; no Unicode normalization is applied, matching the parsers, which apply
none and so never merge two spellings that normalize alike. A YAML merge key (`<<`) is refused in
a declaration or a configuration, because a merge supplies keys that the mapping can override
without repeating them; an alias used as a value copies its anchor's value and repeats no key.
The refusal happens while the document is parsed, because the parsed result no longer carries
the repeat.

A profile supplies a default, not the parent authority. The captured run or engine policy is the
parent. Resolution takes the first layer that declares an `mcp` key: the call, then the profile,
then the captured parent. The table above gives the declared value its meaning, and a value the
table refuses is refused at that layer; it never falls through to the next layer. Every layer
that declares an `mcp` key is checked against the table, including a layer that an earlier one
shadows, so a malformed profile value is refused even when the call declares a valid grant. Only
the resolved grant is checked against the captured parent: a profile grant that a call replaces
never reaches the exceeds-parent check. Because the
profile is a default, a call's grant replaces a profile's deny-all, and a call's deny-all replaces
a profile's grant; a call may select a narrower or wider grant than the profile default. A
profile's explicit deny-all overrides the parent. If neither the call nor the profile declares an
`mcp` key, inherit the captured parent's grant; with no captured parent, preserve today's ambient
discovery, meaning the MCP servers the agent's provider or runtime finds today when nothing is
declared, unchanged by this amendment. Deny-by-default therefore applies to declared and
inherited grants only. A call or profile grant naming a server outside the captured parent's grant is refused
before spawn, names the outside servers, and is never clamped to the parent. The resolved snapshot
records the refusal with the layer that declared the grant, `source=call` or `source=profile`, and
reason `exceeds-parent`. If there is no captured parent, as in a bare SDK `create_agent` call with
no run or engine, there is no exceeds-parent check: the layer that resolved the grant is the
authority, and the snapshot records that layer, `source=call` or `source=profile`. A captured
parent that itself resolved to ambient discovery declares no grant, so a child that declares one
is resolved as if no parent were captured, and a child that declares nothing keeps ambient
discovery. D5's
explicit-deny precedence and parent-policy constraints apply between the resolved grant and the
captured parent.

An implementation of this amendment ships conformance tests for every row of the table above and
for each layering case in this section, including the closure cases, a shadowed malformed layer,
a repeated key, a call that replaces a profile's `khive_injection` opt-in, and a
`khive_injection` opt-in outside the resolved grant.

Deny-all covers every model-visible MCP tool regardless of ingress, including servers discovered
by a provider. The `khive_injection` agent option calls its server through the MCP connection pool
and places the result in the model's context, so deny-all covers it as well. `khive_injection`
is an agent option, not an `mcp` key: it takes its value from the first layer that sets it, the
call and then the profile, and the captured parent supplies none. An opt-in that a call's value
replaces is therefore not an opt-in, and whichever layer the effective opt-in comes from, the
check runs against the resolved grant. An effective opt-in under a grant that resolves to
deny-all is a contradiction and must be refused. Under a resolved grant that names servers, it is
a request for its server like any other: the server is identified by the name its configuration
has in the selected MCP configuration, and opting in is refused before spawn unless the resolved
grant names that server and the captured parent permits it. The option's server configuration
names a server in one of two ways, told apart by the test the connection pool itself applies
(`lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._resolve_config`, `lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._resolve_identity`): a mapping with a top-level
`server` key is a reference, whatever else it carries, and any other mapping is an inline
transport configuration. A reference names its server by the value of `server` alone, compared
exactly, case-sensitively and without normalization. The pool resolves that name and ignores
every other key of a reference, so the check ignores them too, and a `server` value that is not
a string is refused. The check resolves the name against the configuration the pool resolves it
against, so the two can never name different servers. An inline transport configuration names
the entry of the selected
configuration that is equal to it once both drop their top-level keys beginning with `_`; a
nested key beginning with `_` is part of the transport and is compared. The top-level keys are lionagi's own annotations on a
configuration. The connection pool drops
every one of them, whatever its name, when it fingerprints a transport:
`material = {k: v for k, v in config.items() if not k.startswith("_")}`
(`lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._policy_key`), and a registered tool proxy drops them before
it reconnects: `config_for_client = {k: v for k, v in mcp_config.items() if not k.startswith("_")}`
(`lionagi/service/connections/mcp_wrapper.py::create_mcp_tool.mcp_callable`). When the pool builds a client it reads only the transport keys it names and ignores the
rest (`lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._handshake_timeout`, `lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._server_label`, `lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._stdio_handshake_mode`, `lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._create_client`). The one such key read after a tool is built, `_original_tool_name`, names the
tool that admission checks (`lionagi/protocols/action/manager.py::ActionManager._validate_prebuilt_mcp_tool_admission`) and picks the tool to call
on the server already chosen (`lionagi/service/connections/mcp_wrapper.py::create_mcp_tool.mcp_callable`). It never selects the transport, so these keys
are no part of it. Equal means the two have the same canonical form, compared exactly as text: the
typed serialization that the pool's `_policy_key` builds with `server_name=None` before hashing it
(`lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._policy_key`). The form tags value types recursively,
orders dictionary entries by their typed keys, preserves sequence order, and writes floats with
`float.hex()`, so `1` and `1.0` differ, parsed `1e2` and `100.0` match, and a list and a tuple
differ. A configuration holding a value with no JSON form at any depth, a float that is not finite
or a dictionary key that is not a string, is refused before the comparison, as are a value of a
type the form does not support, a cyclic container and a repeated key (above). That refusal is the
check's own: the form accepts a non-finite float and a non-string key (`lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._policy_key.typed`,
`lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._policy_key.typed`), and it orders two NaN keys by insertion.
Nothing is expanded before the comparison: an entry is compared as the selected configuration
declares it and an inline configuration as the option gives it, so an environment or secret
reference and any placeholder are compared as the text they are written as. Two configurations
that spell such a reference or a placeholder differently therefore do not match
through their resolved values; the opt-in is refused instead. The comparison is not the pool's
client-cache key, which also carries the effective security policy and, for a reference, the
server name. An inline configuration's cache key does not depend on the mapping object's identity,
so two equal inline configurations under one security policy share a client
(`lionagi/service/connections/mcp_wrapper.py::MCPConnectionPool._resolve_identity`). An inline
configuration equal to more than one entry is refused as ambiguous.
A `khive_injection` whose configuration matches no named server is permitted only under ambient
discovery, never under a declared or inherited grant. Every requested
server name that is unknown or absent must be
refused. A required control that an adapter cannot enforce remains subject to D8's refusal before
spawn.

## Accepted amendment to D6 for per-leg MCP attribution and preflight

**Status: Accepted.** This amendment applies D6 and D8 to the optional strict preflight requested
in [#2956](https://github.com/ohdearquant/lionagi/issues/2956). Existing launches continue to use
their current admission rules.

**When refusal takes effect.** Strict preflight has two phases.

1. Before paying for a planner call, check the planner and every leg whose role is already known
   from a static graph or an explicit agent/profile assignment. A declared roster counts only
   when the orchestration path already enforces it. A suggested roster or a list of available
   profiles cannot establish which roles will run. If a required observation for a known leg
   is missing or disagrees with its requirement, record which leg and server failed and refuse
   before calling the planner. The planner and each known leg start and attest before the
   planner's first model call, so refusal there costs no model call. A written graph already
   supplies its assignments and skips paid planning.
2. For an assignment first selected by the planner or at a later reactive spawn, check that
   particular leg before its first model call and, in governed execution, before its
   `OPERATION_STARTED` append. A required failure denies that leg and is visible in parent
   status even when another leg passes. This guarantee starts when the assignment becomes known.
   A planner that has already selected it may have incurred cost. Earlier planning spend and
   independently admitted work remain visible.

**Who can attest.** The D6 spawning adapter produces the D8 `CapabilityReport` from the same
child leg and receiving server connection that the check covers. The child keeps that report,
keyed by its minted actor, with the server and leg it describes. The adapter writes the report
and holds it in its own process, or the parent holds it in a private descriptor or record.
The leg's model and tools have no write access to that storage. Without a filesystem sandbox,
a tool can write any file its user can write. Never store the report at a path within the
leg's writable reach. A report discovered at a path or supplied by another writer counts as
unavailable.

Parent `job.status` aggregates the child reports and retains each denial or degradation
reason. It cannot substitute its own probe, another child's result, a declared server list,
or an actor string written to a launch
configuration. The same actor can be minted for multiple runs, so the report must stay with the
particular child that produced it. The child attests after its process starts and before its
first model call, because the actor, route and counts it reports exist only once its server
connection is open. D8's refusal before spawn still applies to every control the adapter can
judge from the compiled plan. For these observations, which cannot be made before spawn, the
refusal point is instead the child's first model call and, in governed execution, its
`OPERATION_STARTED` append. A child that has not attested makes neither.

For each server the report distinguishes the requested actor or explicit anonymous intent from
the actor actually observed. An anonymous fallback cannot supply the caller's intent. The report
records expected and observed client/daemon configuration fingerprints and their parity, the
observed daemon or in-process fallback route, and the counts
visible after that leg's profile filtering. MCP tool count and Khive verb count are separate
measurements. A server exposing one MCP request tool can expose many verbs. Requested pack names
alone cannot establish parity. Cumulative bridge counters, even all zero, cannot establish a
route for one leg.

Apply D8 per requested observation. An adapter unable to observe the actor, route, pack
configuration or a post-profile count in time for its admission check marks that capability
unsupported. A required unsupported or mismatched result denies at the applicable phase.
An optional weaker claim requires D8's
explicit opt-in and carries its observed scope and reason in the child's report and parent
status. A measured zero is a value. An absent report or field on a legacy job reads as
explicitly unknown. Preserve its recorded declarations, including a declared empty set.
A profile exclusion, an omitted handoff and an observed empty inventory have different meanings.

**Current implementation and scope.** The deployment's optional child mint derives the submitting
actor plus the configured suffix. Two runs with the same pair receive the same actor name, even
with separate run directories. The mint fields and the job's declared server list establish
launch intent. The provider handoff may separately report that it could not apply the set. These
records supply no per-leg receipt. [Mint derivation](https://github.com/ohdearquant/lionagi/blob/e81f5490e714a449704b165e49adfb0ec4fe4e3b/lionhub/src/lionhub/serve/mcp/_child_actor.py#L66-L92) · [Recorded declarations and mint](https://github.com/ohdearquant/lionagi/blob/e81f5490e714a449704b165e49adfb0ec4fe4e3b/lionhub/src/lionhub/serve/mcp/jobs.py#L1809-L1826) · [Worker handoff](https://github.com/ohdearquant/lionagi/blob/e81f5490e714a449704b165e49adfb0ec4fe4e3b/lionhub/src/lionhub/serve/cli/orchestrate/_orchestration.py#L1026-L1060) · [Written versus paid planning](https://github.com/ohdearquant/lionagi/blob/e81f5490e714a449704b165e49adfb0ec4fe4e3b/lionhub/src/lionhub/serve/cli/orchestrate/flow.py#L3893-L3922).

[#3026](https://github.com/ohdearquant/lionagi/issues/3026) owns worker server-availability
inventory. [#4499](https://github.com/ohdearquant/lionagi/issues/4499) tracks configuration,
namespace and nested-orchestrator attribution. Their work and proposed changes to ADR-0041
retain their own review gates. This amendment sets the evidence needed for a preflight claim.
It does not decide acceptance item 4 of #2956, which #4499 owns.

**Acceptance cases for a future implementation.**

| Case | Required observation |
|---|---|
| Known planner or role requires an attributable actor or matching fingerprint and gets an unattributed actor, mismatch or unavailable report | Parent identifies the failed leg and server. Planner call count is zero. |
| Paid planner selects a new role whose required daemon route falls back | Its child records denial before its model call or governed start. Parent reports the denial alongside any planner cost. |
| Two children share a minted actor and only one attests successfully | Each leg retains its own result. Parent aggregation cannot use one result for both. |
| A leg tool writes a well-formed report for its own leg | The parent records that leg's report as unavailable. A required observation therefore denies admission. |
| Bridge counters are zero or a different client reports a matching actor | The required same-leg observation is still unsupported. |
| Optional post-profile count is unavailable under an explicit degradation opt-in | The report names the weaker claim and its reason. Verified zero, a declared exclusion and a legacy unknown remain distinguishable. |

## Proposed amendment — D6 records the MCP handoff to each CLI worker

**Status: Proposed.** A worker can say it had no access to a configured server. The
parent should be able to show which names reached that worker, what the child reported
about each connection and whether the record covers tool activity. This observation
changes no launch, grant, discovery, retry or admission decision. The separate D6
preflight proposal governs the evidence required for admission.

**One record per launch.** Keep the observations with the worker leg. Identify the run
and branch, the operation and attempt where available, and the launch within that
attempt. Distinguish repeated launches even when the role, server name and actor are
identical. A retry, a resumed run or a replacement process cannot inherit another
child's observations. Attach the record to the branch metadata and project it into the
owning run manifest and parent `job.status`. Preserve failed launches in the run record
even when no branch snapshot survives. An unavailable record stays unknown.

For example, a worker received two servers, one of which still had a pending connection
at initialization. The worker's empty Python tool registry tells the reader nothing
about the calls inside its CLI. This is the observation within that launch.

```json
{
  "handoff": "sent",
  "servers": ["catalog", "notes"],
  "exclusive": false,
  "connections": [
    {"server": "catalog", "state": "connected", "phase": "init"},
    {"server": "notes", "state": "pending", "phase": "init"}
  ],
  "tool_activity": "not_captured",
  "tool_invocations": null
}
```

**Selection and handoff.** Keep the existing submit-time `declared_mcp_servers`,
`excluded_mcp_servers` and legacy `mcp_config_servers` semantics. Preserve the worker's
effective selection and the reason for a difference, including a live or restored
profile exclusion. The [forwarding rule](../internals/agent-runtime.md#mcp-server-forwarding)
distinguishes setting up a request from starting a child.

| Handoff | Meaning of `servers` |
| --- | --- |
| `sent` | The process started with this final selection. An explicitly empty set is `[]`. |
| `unchanged` | No selection was handed over. Keep null, including when the provider may inherit its own settings. |
| `unsupported` | The adapter could not apply the requested set. Keep null and the existing warning. |
| `launch_failed` | The process did not start. Keep null and a bounded reason. |
| `unknown` | Evidence is absent or incomplete. Keep null. |

Record sorted names from the final launch configuration. Record `exclusive` only when
the adapter knows whether the selection bounds the child's configuration. Preserve
unknown as null. With a nonexclusive handoff, other servers can be present. Retain the
difference between a profile exclusion and an ordinary empty selection even when both
produce `[]`. Account for per-call overrides. Endpoint assignment, branch construction
and command preparation for the same process do not count as separate launches.

**Connection observations.** Scope `connections` to the names in `servers`.
For each handed name, match only reports from this launch with that exact name.
Discard every unmatched report, even a valid extra connection on a nonexclusive
launch. Never add its name to the handoff or let it determine a handed server's
state. When `servers` is null or empty, store `connections: []`. An empty list
means there are no handed names to describe. It says nothing about other
connections or tool activity. Keep the handoff state and coverage independent.

At initialization use the [Claude Code server status](https://code.claude.com/docs/en/agent-sdk/mcp)
from the child's `system` event with subtype `init`. Preserve `connected`, `pending`,
`failed`, `needs-auth` and `disabled`. A cached tool list can leave a connection pending.
A missing, conflicting or unfamiliar report gives `unobserved`. Keep that state for
providers that report no connection status. Record a later verified change separately
from the initial observation, with its phase. The process starting, a tool name in a
prompt, the child's own narrative and the absence of a tool in an initial list establish
no server connection.

**Activity coverage.** Begin with `tool_activity: "not_captured"` and a null invocation
count wherever there is no coverage. Incomplete observations can establish activity
with `partial` coverage, leaving the exact count null. Only `complete` coverage of the
entire launch with deduplicated invocation identities can report a count, including
zero. A tool search, invocation and result are different events. Do not infer a search
from an invocation or conclude a tool was never searched for from a missing callback.

Keep only the names eligible for display, launch references, phase, bounded state and
reason codes and coverage. Discard raw events, commands, configuration, environment,
paths, arguments, tool inputs, outputs and transcripts. Preserve existing callbacks.
A branch or manifest projection cannot attest to actor identity, daemon parity or route.

**Acceptance.** Inspect branch, manifest and parent status for two simultaneous workers
with different profile selections, including a restored exclusion. Cover no instruction,
explicit empty, a per-call replacement, unsupported provider, spawn failure, pending
then connected, failed connection, absent evidence and an old job. Give a child
an inherited connection with no handoff, with an empty handoff and alongside a
nonexclusive selection. Check that only the selected names appear and that activity
coverage survives in all three cases. Check a retry and a new process on the same
branch. Test an empty registry after real CLI activity, a
search without a call, duplicate events, an interrupted stream and a complete measured
zero. Verify the existing callbacks and aliases, isolation of concurrent launches and
absence of raw event data on every projection.
