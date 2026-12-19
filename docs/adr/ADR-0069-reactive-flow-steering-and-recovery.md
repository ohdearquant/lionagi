# ADR-0069: Reactive flow steering and recovery

- **Status**: Accepted, amended 2026-10-16 (see Amendment 1); Amendment 2 (2026-10-26) is Proposed;
  Amendment 3 (2026-10-26, items 7 to 9 added 2026-11-29) is Accepted (2026-11-29); Amendment 4
  (2026-11-23) is Accepted (2026-11-29); Amendment 5 (2026-12-02) is Accepted (2026-12-02);
  Amendment 6 (2026-12-06) is Accepted (2026-12-06).
  The bound on the wait in Amendment 3, items 1 and 8, is Accepted (2026-12-14).
- **Amendment 7 (2026-12-12)** Proposed
- **Kind**: Retrospective
- **Area**: scheduling-control-plane
- **Date**: 2026-07-09
- **Relations**: supersedes v0-0085, v0-0088; amended by ADR-0108, which widens the
  `message` verb's consumer set to the `agent` invocation kind, so this document's
  rule that an invocation kind outside `{"flow", "play"}` fails without inserting a
  row no longer holds for that verb, and widens the terminal `result` vocabulary
  below, which is no longer a closed list of three; amended by Amendment 1, which
  records that today's resume pre-marks a recorded `completed` node from its stored
  `status` alone, and files the settle check that would narrow that as delta rows 2,
  6, 7, 8, and 9; Amendment 2 (Proposed) specifies a version 3 checkpoint, a base
  snapshot plus an ordered journal, in place of D4's full snapshot per outcome, and
  states which version 2 durability guarantees version 3 keeps; Amendment 4 lets a
  flow run a written graph of agent legs in place of the planner

## Context

`li play` is command sugar for `li o flow -p <name>`, so playbook runs and planned reactive
flows use the same planning engine, dependency-aware executor, live control poller, and checkpoint
writer. The executor may accept `SpawnRequest` values when reactive expansion is enabled, subject
to a role filter and operation budget.

Live control and cross-process recovery are separate mechanisms. Live control writes
`session_controls` rows from one process and requires a poller plus in-memory executor in the
original process. Recovery writes `checkpoint.json` into the run directory and reconstructs a new
executor in a later process. Neither mechanism is a durable job queue or a universal runner handle.

This ADR answers five concrete problems:

- **P1 — A separate CLI process needs to steer a live executor.** It cannot hold an in-memory
  Python reference, so requests need a durable transport and a single consumer.
- **P2 — Pause cannot safely interrupt an arbitrary provider call.** The implemented safe boundary
  is immediately before an operation acquires execution capacity and invokes its provider.
- **P3 — Operator messages can be duplicated or missed.** Message application and DB stamping have
  different crash semantics from idempotent pause/resume, and rendering must happen before an
  operation's last provider-call boundary.
- **P4 — Process death loses the in-memory DAG.** Planned topology, results, context, and
  configuration need an independently readable checkpoint.
- **P5 — Reactive topology and branch conversation are not reconstructible from the current
  checkpoint.** Resume must refuse or explicitly degrade rather than call a partial replay exact.

| Concern | Decision |
|---|---|
| Control addressing and transport | D1: Queue ordered `pause`, `resume`, and `message` rows only for live flow/play sessions. |
| Cooperative pause semantics | D2: Gate new operation starts at the executor boundary; never preempt an in-flight provider call. |
| Context-mode steering | D3: Apply messages at most once to shared flow context and render them once into a pending operation instruction. |
| Checkpoint persistence | D4: Atomically replace a versioned full-state JSON checkpoint after operation outcomes. |
| Resume and reactive-growth bounds | D5: Replay the recorded plan without planning; rebuild checkpointed spawn entries that carry their reconstruction fields, refuse the whole resume on any entry that cannot, and gate degraded inherited context. |

Out of scope:

- Terminal cancellation is not shipped; `stop` is reserved in the table but has no CLI producer or
  executor consumer.
- Operation-node message injection is not shipped; only context-mode `msg` exists.
- Mid-provider interruption, provider fallback, usage quotas, and model changes are not control
  verbs.
- Fixed WorkflowDef and scheduled-run controls are not implied; those paths do not run this poller.
- Checkpoints are not queue leases, worker heartbeats, or exactly-once job persistence.
- Full filesystem crash durability is not claimed: replacement is atomic to readers, but the
  current writer does not issue an explicit file or directory `fsync`.

## Decision

### D1 — Ordered session-control rows are the live transport

The public writers that create rows are:

```python
# lionagi/cli/orchestrate/_control.py
def run_ctl_pause(args: argparse.Namespace) -> int: ...
def run_ctl_resume(args: argparse.Namespace) -> int: ...
def run_ctl_msg(args: argparse.Namespace) -> int: ...

async def _enqueue_control_inner(
    *, entity_id: str, verb: str, payload: dict[str, Any] | None
) -> tuple[str, int]: ...
```

One further public writer does not create rows but closes them, and a reader who takes the
list above as the whole set will not find it:

```python
# lionagi/cli/orchestrate/_control.py
def run_ctl_resolve(args: argparse.Namespace) -> int: ...
```

It is how a person records the outcome of a control whose claimant never came back. It is
covered in the result-vocabulary table below and in ADR-0108; it is named here because this
is the section a reader consults for the set of writers.

Their persisted contract is:

```sql
-- lionagi/state/schema.sql
CREATE TABLE session_controls (
  id          TEXT PRIMARY KEY,
  session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  verb        TEXT NOT NULL CHECK(verb IN ('pause', 'resume', 'message', 'stop')),
  payload     JSON,
  created_at  REAL NOT NULL,
  applied_at  REAL,
  result      TEXT
);

CREATE INDEX idx_session_controls_pending
  ON session_controls(session_id, applied_at) WHERE applied_at IS NULL;
```

Publicly accepted verbs are `pause`, `resume`, and `message`. `stop` is schema-reserved and is
rejected by the current poller as unsupported if inserted by another caller. Pause and resume use
`payload=NULL`; message uses `{"text": <string>}`. `StateDB.insert_session_control()` creates a
UUID4-hex id, a current epoch timestamp, and leaves `applied_at` and `result` null.

Exact addressing and queue semantics:

- The CLI accepts a session, invocation, or play id, or a short prefix.
- Prefix search is ordered by `sessions`, then `invocations`, then `plays`. Two matches in the
  first matching table are rejected as ambiguous; a full-length id skips the prefix ambiguity
  check.
- A missing state database, unknown id, non-`running` session, or invocation kind outside
  `{"flow", "play"}` fails without inserting a row.
  **Amended by ADR-0108:** the `message` verb also accepts the `agent` kind, so the
  invocation-kind half of this rule no longer holds for it. `pause` and `resume` are
  unchanged. This marker is here rather than only in the header because a reader who
  reaches this rule by search or cross-reference never passes the header.
- The insert is bounded by `_DB_BUSY_TIMEOUT_S = 10.0`; timeout reports a busy database. The value
  mirrors the status surface and prevents an unbounded CLI hang; no empirical rationale for ten
  seconds is recorded in source.
- Success means only “queued.” The message says application is expected within roughly two
  seconds, but the writer does not wait for application.
- The poller wakes every `_CONTROL_POLL_INTERVAL = 2.0` seconds. This is the control latency floor
  when the event loop is healthy; the source records no measured rationale for the exact value.
- Pending rows are read oldest-first by `(created_at, id)`. The id tie-break makes rapid enqueues
  deterministic.
- A transient list failure is retried on the next tick and does not fail the run.
- If a successful effect cannot be terminally stamped, the poller stops that tick so a later
  control cannot overtake the unstamped row.

Terminal `result` values are `applied` or `rejected:<reason>`. `applying` is not one of them:
it is a claim, written to say a consumer has taken the row and not yet reported an outcome, and
a row still carrying it is a row whose result nobody knows. The poller records a
compact control log in session `node_metadata`, but `session_controls` remains the authoritative
request/application row.

**This list is no longer closed — ADR-0108 extends it, and a reader checking equality against
the three values above will miss rows.** The current stored forms, taken from the code rather
than from this list:

| form | written by |
|---|---|
| `applying` | a claimant that named no owner |
| `applying:<owner>` | a claimant that named one, so a second consumer can tell "someone else holds this" from "I hold this" |
| `applied` | an ordinary successful apply |
| `rejected:no-pending-ops`, `rejected:unsupported-verb:<verb>`, `rejected:error:<exc>` | the flow poller |
| `rejected: <sentence>` | run teardown, prose after the colon rather than a token |
| `<applied\|abandoned>: resolved by <who> after the claim '<prior>' was taken and never reported back` | `li o ctl resolve`, a person closing a control whose claimant never came back |

Two consequences for anyone reading this column. **Match by prefix, not equality**: every
consumer of the claim check in the tree uses `startswith("applying")` for exactly this reason,
and equality would stop matching the claims that identify who holds them. And `abandoned` is a
terminal outcome that this ADR never contemplated, reachable only through a human resolution.

Unrelated despite the name: `lionhub/src/lionhub/state/lifecycle/` carries its own `result` with the values
`applied`, `rejected`, and `conflict`. That is the session-status transition service and it never
touches `session_controls`; the shared field name is a coincidence and the vocabularies are not
the same one.

Why this way: a database row lets a separate CLI process address a live flow without a process-wide
handle registry. Restricting insertion to running flow/play sessions prevents controls from sitting
pending forever against runners with no consumer.

Code anchors: `lionagi/cli/orchestrate/_control.py`; `lionagi/cli/orchestrate/flow.py`
(`_control_poll_loop`, `_apply_session_control`); `lionhub/src/lionhub/state/db.py` (session-control methods);
`lionhub/src/lionhub/state/schema.sql`.

### D2 — Pause and resume are idempotent operation-boundary effects

The executor contract is:

```python
# lionagi/operations/flow.py
class DependencyAwareExecutor:
    def pause(self) -> None: ...
    def resume(self) -> None: ...

    async def _execute_operation(
        self, operation: Operation, limiter: CapacityLimiter
    ): ...
```

`pause()` installs an unset `ConcurrencyEvent` only when no pause event exists. `resume()` sets the
current event and clears the reference; calling resume while unpaused is a no-op. Before a ready
operation enters the concurrency limiter, `_execute_operation()` loops while a pause event exists,
emits `NodePaused`, and waits for that particular event.

Exact semantics:

- **Pause twice:** both controls apply; the second call retains the same gate. There is no nested
  pause count.
- **Resume twice:** the first releases and clears the gate; the second is a no-op.
- **Resume followed by pause:** a fresh event is installed, so operations reaching the boundary
  after the later pause wait on the new gate.
- **Operation already past the boundary:** it continues through `operation.invoke()`; pause never
  cancels or interrupts its provider/tool activity.
- **Operation waiting on dependencies:** it encounters the gate only after edge checks and
  dependency completion.
- **Skipped or already-terminal operation:** it completes its executor bookkeeping without waiting
  on the pause gate.
- **Run exits while paused:** the poller dies with the executor; queued future controls have no
  consumer. The current code has no terminal cancel-on-pause behavior.
- **Poller crash after effect but before stamp:** pause/resume are safe to reapply. `_finalize_applied`
  retries the terminal stamp twice, then leaves the row pending for a later tick.

The latency bound is cooperative, not real-time: control-poll delay plus time until an operation
reaches the boundary. A long provider call can finish after pause acknowledgement because it was
already in flight.

Why this way: an operation boundary has clear state and does not require provider-specific
cancellation guarantees. The tradeoff is latency; immediate preemption would need compensating
semantics for tools, partial provider streams, and branch persistence that the current executor
does not define.

### D3 — Operator messages use at-most-once context steering

The persisted input is:

```json
{"verb": "message", "payload": {"text": "operator correction"}}
```

The applied workspace entry is:

```python
{"ts": time.time(), "text": payload.get("text", "")}
```

Unrendered entries become one instruction prefix:

```text
[OPERATOR STEER]
A human operator sent these live corrections while this flow is running.
Attend to them before continuing. Most recent last.
- <UTC timestamp>: <text>
[/OPERATOR STEER]

<original instruction>
```

The apply sequence differs deliberately from pause/resume:

1. If the row already has `result='applying'`, leave it untouched.
2. Stamp `result='applying'` while `applied_at` remains null.
3. Confirm that at least one Operation in the current graph still has `PENDING` status.
4. Append the entry to `executor.context.content["operator_messages"]`.
5. Finalize the row as `applied`.

Exact semantics:

- **No pending operation:** finalize as `rejected:no-pending-ops`; completed/in-flight operations
  are not rewritten.
- **Unknown verb:** finalize as `rejected:unsupported-verb:<verb>`.
- **Apply exception:** finalize as `rejected:error:<message>` truncated to 500 characters. A failure
  to finalize returns the unstamped sentinel and stops later controls for the tick.
- **Crash before `applying`:** the next poll may try normally.
- **Crash after `applying`:** the row remains visibly mid-apply and is never reapplied
  automatically. This chooses at-most-once delivery over possible duplication; it can lose a
  message whose effect had not landed.
- **Rendering:** `_prepare_operation()` copies shared context and renders pending entries at
  dependency-render time. `_render_pending_operator_steers()` checks the canonical shared queue
  again immediately before `operation.invoke()` to close the window where a message arrives after
  preparation.
- **Consume once:** rendered entries receive `rendered_into_op=<operation-id>` and are skipped by
  later operations. The `operator_messages` key is removed from the per-operation context so raw
  control JSON is not separately sent to the model.
- **Several pending messages:** they are rendered together in stored order, with the most recent
  last.
- **Empty text:** the current payload accessor produces an empty list item; the CLI requires a text
  argument but the poller itself does not reject an empty string.

Why this way: context steering changes the next usable instruction without mutating graph topology.
Stamp-before-apply is the honest crash choice for a non-idempotent append. Operation-node injection
was not taken because it would require graph placement, dependencies, branch selection, and
checkpoint replay semantics that do not exist.

Code anchor: `lionagi/operations/flow.py` (`_render_operator_messages`,
`_render_pending_operator_steers`); `lionagi/cli/orchestrate/flow.py`
(`_apply_session_control`).

### D4 — Checkpoints are full JSON snapshots replaced atomically

The writer is a run-local dataclass:

```python
# lionagi/cli/orchestrate/_checkpoint.py
CHECKPOINT_VERSION = 2

@dataclass
class CheckpointWriter:
    path: Path
    session_id: str
    prompt: str
    plan: list[dict]
    config: dict[str, Any]
    max_spawn: int | None = None
    flow_context: dict[str, Any] = field(default_factory=dict)
    ops: dict[str, dict[str, Any]] = field(default_factory=dict)
    spawned: list[dict] = field(default_factory=list)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    _seq: int = field(default=0, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]: ...
    async def record(
        self,
        agent_id: str,
        *,
        status: str,
        response: Any,
        flow_context: dict[str, Any] | None = None,
    ) -> None: ...
    async def record_spawned(
        self,
        node_id: str,
        *,
        status: str,
        response: Any,
        flow_context: dict[str, Any] | None = None,
        operation: str | None = None,
        assignee: str | None = None,
        instruction: str | None = None,
        parent_id: str | None = None,
        spawn_id: str | None = None,
        context: Any | None = None,
    ) -> None: ...
```

Wire shape:

```json
{
  "version": 2,
  "session_id": "...",
  "prompt": "...",
  "plan": [{"agent_id": "...", "dep_indices": [], "assignee": "..."}],
  "flow_context": {},
  "ops": {
    "planned-agent-id": {
      "agent_id": "planned-agent-id",
      "status": "completed|failed",
      "response": "..."
    }
  },
  "spawned": [
    {
      "node_id": "operation-uuid",
      "status": "completed|failed",
      "response": "...",
      "operation": "...",
      "assignee": "...",
      "instruction": "...",
      "parent_id": "...",
      "spawn_id": "...",
      "context": null
    }
  ],
  "config": {"model_spec": "...", "reactive_spec": "...", "max_ops": 0},
  "max_spawn": 20
}
```

Exact persistence semantics:

- A writer is created only when checkpoint configuration is provided. Fresh and resumed CLI flows
  construct one; unit seams that omit configuration do not.
- `flush()` writes an initial snapshot before execution.
- Planned nodes key `ops` by stable agent id. Spawned nodes use their operation UUID in a separate
  list so a cloned branch name cannot overwrite a planned entry.
- Re-recording a spawned node replaces the matching list entry; otherwise it appends.
- Completion observers schedule writes, and `_execute_dag()` awaits all scheduled checkpoint tasks
  before returning.
- The `asyncio.Lock` serializes full snapshots. Each write uses a unique
  `checkpoint.<sequence>.tmp`, serializes with `json.dumps(..., default=str)`, then calls
  `os.replace(tmp, checkpoint.json)`. A reader therefore sees the old or new complete JSON file,
  not a partially overwritten target.
- The latest operation completion replaces the shared `flow_context` snapshot. It is an
  accumulation, not per-operation history.
- Serialization failures leave the previous target in place; the current caller suppresses some
  checkpoint task exceptions at drain time, so checkpoint freshness is not guaranteed when a
  write fails.
- `lionhub/src/lionhub/orchestration/flow/checkpoint.py::load_checkpoint` uses
  `lionhub/src/lionhub/orchestration/flow/checkpoint_version.py::load_legacy_checkpoint_json` to read single-file snapshots.
  An explicit top-level `version` must be the integer 1 or 2. An omitted `version` retains legacy
  parsing. An unsupported value or duplicate top-level `version` key raises
  `lionhub/src/lionhub/orchestration/flow/checkpoint_version.py::UnsupportedCheckpointVersionError`, which the flow loader wraps
  as `lionhub/src/lionhub/orchestration/flow/checkpoint.py::UnsupportedFlowCheckpointVersionError`
  before graph construction.

`CHECKPOINT_VERSION = 2` (`lionhub/src/lionhub/orchestration/flow/checkpoint_version.py::CHECKPOINT_VERSION`) is the current shape: 2 adds
the spawn-reconstruction fields resume reads (`operation`, `assignee`, `instruction`, `parent_id`,
`spawn_id`, and the later `context`) that `record_spawned` writes
(`lionhub/src/lionhub/orchestration/flow/checkpoint.py::CheckpointWriter.record_spawned`). No rationale beyond initial format versioning is
recorded.

Why this way: full snapshots are simple to inspect and avoid a partial event-log replay protocol.
Atomic replacement protects readers from torn target files. The cost is write amplification after
every completion and the lack of fsync-level durability or schema migration enforcement.

### D5 — Resume replays the original plan and refuses unfaithful topology

Resolution and replay contracts are:

```python
async def resolve_checkpoint_target(target: str) -> tuple[RunDir, dict[str, Any]]: ...

def _apply_checkpoint_precompletion(
    env: OrchestrationEnv,
    plan_result: _PlanResult,
    dag_state: _DagState,
    checkpoint_ops: dict[str, dict],
    *,
    allow_degraded_context: bool,
    retry_failed: bool = False,
    checkpoint_spawned: list[dict] | None = None,
) -> None: ...

async def _resume_flow(
    target: str,
    *,
    allow_degraded_context: bool = False,
    retry_failed: bool = False,
    dry_run: bool = False,
    show_graph: bool = False,
    notify: str | None = None,
) -> tuple[str, str]: ...
```

Exact resolution semantics:

- An exact run directory is preferred. Otherwise `_find_run_dir_by_id()` resolves an unambiguous
  prefix of the run id; more than one directory matching the prefix raises `AmbiguousIdError`
  (`lionhub/src/lionhub/orchestration/flow/checkpoint.py::_find_run_dir_by_id`).
- If no run directory checkpoint is found, the target is resolved through session/invocation/play
  storage, then through the session's `node_metadata.run_id`.
- Missing target, missing backing session, missing run id, or missing `checkpoint.json` raises
  `FlowResumeError`.
- `dry_run`, `show_graph`, and an explicit notify override come from the new invocation. Model,
  prompt, playbook, operation cap, reactive policy, and other execution settings come from the
  checkpoint.

Exact replay semantics:

- The persisted `plan` is reconstructed directly; the planner is not called.
- An empty plan is rejected.
- Previously completed nodes are pre-marked `COMPLETED` with their response. Previously failed
  nodes are not: a checkpoint that records one refuses the resume, because replaying a failed node
  as terminal skips it and everything downstream, so resuming would finish nothing
  (`lionagi/cli/orchestrate/flow.py:1519-1527@ee589cb2`). `--retry-failed` runs the failed nodes again
  instead, which resume does not do silently because it re-executes whatever side effects the first
  attempt already had.
  **Amended by Amendment 1:** this pre-marking is from the recorded `status` alone — the settled
  node is not checked against what it produced — and Amendment 1 records that as today's behaviour
  while filing the settle check as delta row 2.
- Pending nodes run normally and receive restored shared result context.
- If any pending node requested `inherit_context`, resume refuses because predecessor conversation
  messages are not restored. `--allow-degraded-context` permits those named nodes to run with an
  empty branch while retaining result context.
- A checkpoint `spawned` list whose entries can all be rebuilt is reconstructed into the fresh
  graph rather than refused as a whole. Refusal is whole-resume, not per-entry:
  `_reconstruct_spawned_nodes` (`lionagi/cli/orchestrate/flow.py:1229-1237@ee589cb2`) runs before any spawned node is
  added by reconstruction, and each of its six checks raises `FlowResumeError` for the whole resume when any single
  entry fails: (1) the entry must carry `operation` (`CHECKPOINT_VERSION` 2+; a pre-2 entry carries
  nothing to rebuild from, `lionagi/cli/orchestrate/flow.py:1255-1263@ee589cb2`); (2) its `status` must be
  `completed` or `failed` (`lionagi/cli/orchestrate/flow.py:1265-1273@ee589cb2`); (3) an entry with an `assignee`
  must also carry `spawn_id` (`lionagi/cli/orchestrate/flow.py:1275-1285@ee589cb2`); (4) under `--retry-failed`, a
  failed entry naming no assignee must not record the class of the worker that asked for it, or,
  for an escalation retry, the class it ran at (`lionagi/cli/orchestrate/flow.py:1290-1306@ee589cb2`,
  ADR-0133); (5) under `--retry-failed`, a failed entry asked for by a worker that read no
  settings files must not be rebuilt on a branch that reads them
  (`lionagi/cli/orchestrate/flow.py:1308-1351@ee589cb2`); (6) a `parent_id` must itself
  be checkpointed terminal or another entry in the same list
  (`lionagi/cli/orchestrate/flow.py:1353-1376@ee589cb2`). One failing entry refuses the resume, naming that
  entry's node, and no entry is rebuilt. The rule is therefore "no spawned entry is replayed unless
  every spawned entry is soundly rebuilt".
  **Amended by Amendment 1:** that is what the code does today, and Amendment 1 records it as such
  rather than as a target; a resume does not yet check a replayed node against the result it
  recorded.
- A resumed run writes its own checkpoint and records `resumed_from=<original-session-id>`.

Reactive growth itself is bounded by the live executor:

```python
async def flow(
    session: Session,
    graph: Graph,
    *,
    reactive: bool = False,
    spawn_type: type | None = None,
    node_builder: Any = None,
    max_spawn: int = 50,
    executor_ref: dict[str, Any] | None = None,
    ...,
) -> dict[str, Any]: ...
```

The CLI parses `--reactive off` as disabled, `all`/truthy spellings as all roles, and any other
comma-separated value as an allowed role set. When `--max-ops N` is positive, initial planned
nodes and spawns share the cap: `max_spawn=max(0, N-len(plan))`. Without a cap the CLI uses a
conservative default of 20 spawned nodes to bound cost; the generic executor default remains 50.
The CLI source explains the 20-node value only as a conservative guard against costly uncapped
fan-out; no measured tuning record exists. Plans above 200 assignments are truncated to 200 as a
runaway-planner defense; the numeric threshold likewise has no recorded empirical rationale.

Spawn attempts reject and record `builder_error`, `null_child`, `cycle`,
`max_spawn_exceeded`, `duplicate`, or `inherit_context` (ADR-0023 Amendment 3). Accepted nodes
receive a branch clone, an optional dependency edge from the emitter, and a `NodeSpawned` signal.
These live semantics are recoverable only to the
extent the version-2 checkpoint records them: `record_spawned` stamps the reconstruction fields
above (`lionhub/src/lionhub/orchestration/flow/checkpoint.py::CheckpointWriter.record_spawned`), and a spawned entry that lacks them refuses the
resume (see Amendment 1).

Why this way: replaying a stable planner output avoids paying for or drifting through a second
plan. Refusal is preferable to silently dropping spawned work or conversational inheritance. The
explicit degraded flag makes the one supported fidelity loss visible to the caller.

## Amendment 1 (2026-10-16) — what a recorded `completed` node is worth to a resume

**What the code does today.** A resume trusts a recorded `completed` status by itself. The planned
path reads the checkpoint entry and pre-marks on the stored status with no other check:

```python
# lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_apply_checkpoint_precompletion
entry = checkpoint_ops.get(agent_id)
if entry and entry.get("status") == "completed":
    node.execution.status = EventStatus.COMPLETED
    node.execution.response = entry.get("response")
```

The spawned path pre-marks the same way, from `entry["status"] == "completed"`
(`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_reconstruct_spawned_nodes`). The executor then admits an already-completed
operation and stores its response as that node's result (`lionagi/operations/flow.py::DependencyAwareExecutor.__init__`), and
dependents read the stored value into their own context (`lionagi/operations/flow.py::DependencyAwareExecutor._prepare_operation`).
Nothing on the replay path reads, re-checks, or hashes the result a dependent consumes. The line numbers are at `ee589cb22c388b2dc3cfa7ceb877670170b68277`.

**Why that is a gap.** A `completed` string in a JSON file is a claim about work rather than the
work itself. A checkpoint can be edited, can be left behind by a run whose artifacts were cleaned
up, or can name a node whose result never landed, and each of those replays as finished. The
recorded `response` is no better a settlement: a value that only round-tripped through serialization
proves nothing about whether the node's output still exists, and a resume must not derive a node's
state by reading the thing the check was supposed to be about. The one check a resume could make
against the artifact set a node declared, it does not make.

**The cases a resume does not answer today.**

- **A node that declared an artifact contract.** Its recorded `status` is replayed with no check of
  the declared set, and resume does not even use the contract the first run persisted: `_build_dag`
  re-folds each leg's profile or role `artifact_defaults` from the live roles at resume
  (`lionagi/cli/orchestrate/flow.py:1092-1103@ee589cb2`), so removing a role's `artifact_defaults` between runs
  loses that leg's contract. The persisted record exists — `artifact_contract_json` is the column
  ADR-0064 D3 has a flow write
  (`docs/adr/ADR-0064-cli-execution-outcome-and-completion-record.md:412`; declared at
  `lionhub/src/lionhub/state/schema.sql:193`). Two stages fill it: `_build_dag` resolves planned role declarations and persists them
  before execution (`lionagi/cli/orchestrate/flow.py:1102-1103@ee589cb2`, `lionagi/cli/orchestrate/flow.py:1197-1208@ee589cb2`). Spawned instructions use the
  cached role declarations before injection, but `_execute_dag` appends their entries to the
  session contract only after the DAG finishes (`lionagi/cli/orchestrate/flow.py:2858@ee589cb2`, `lionagi/cli/orchestrate/flow.py:2860-2872@ee589cb2`).
  Resume does not read either persisted set. The column is also nullable — the schema records that a NULL contract means verification
  is skipped (`lionhub/src/lionhub/state/schema.sql:192`) — so an absent or unreadable record is not evidence
  that the declared set is still present. Delta row 2 covers both the read and the check.
- **A node that declared no artifact contract.** There is nothing independent to check, so it keeps
  today's status replay like any other completed node. The settle-check delta rows cover only nodes
  that declare artifacts; giving a contract-less completion an independent recorded identity is
  delta row 6.
- **Where the declared artifacts would be looked for.** The artifact root a resume reads is not the
  original run's. `resolve_checkpoint_target` returns the original run's `RunDir` with its
  `artifact_root` (`resolve_checkpoint_target` → `_find_run_dir_by_id`,
  `lionagi/cli/orchestrate/_checkpoint.py:188@ee589cb2`), but `_resume_flow` keeps only the checkpoint dict
  and drops the run dir (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_resume_flow`), and `_run_flow` allocates a run
  again through `allocate_run`, whose root is chosen from `--save`: without `--save` the resumed
  run's `artifact_root` is a fresh directory, and with `--save` it is the path `--save` names. The
  path the resume passes comes from the replayed config, which carries the original `save_dir`
  (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_run_flow`); `allocate_run` uses `save_dir` as the artifact root when
  it is given and falls back to a fresh `<state_root>/artifacts` when it is not
  (`lionagi/cli/_runs.py:631-634@ee589cb2`). Either way the root is not read from the original `RunDir` the
  resolver returned, so without `--save` every completed node's declared artifacts are absent from
  the new root, and with a `--save` naming a directory other than the original run's they are absent
  there too. Delta row 9 covers threading the original root. The line numbers are at `ee589cb22c388b2dc3cfa7ceb877670170b68277`.
- **What the live verifier proves.** Presence and a non-zero size, not content: it reads
  `(size := os.path.getsize(full)) > 0` (`lionhub/src/lionhub/state/artifact_verifier.py::verify_artifact_contract`), and the currency check
  beside it compares mtime and size and says itself that this "narrows, but doesn't close" the
  window a rewrite preserving both leaves (`stale_artifact_markers`,
  `lionhub/src/lionhub/state/artifact_verifier.py::stale_artifact_markers`). A byte-level check is delta row 7.
- **A declared artifact above the hash size limit.** `compute_hash` refuses a payload above
  `MAX_HASH_INPUT_BYTES = 10 * 1024 * 1024` by default (`lionagi/ln/_hash.py::MAX_HASH_INPUT_BYTES`, `lionagi/ln/_hash.py::compute_hash`), and
  ADR-0050 records that a caller hashing larger content either opts out with `max_bytes=None` or
  streams a file through `hash_file()` rather than reading it whole
  (`docs/adr/ADR-0050-foundational-utility-and-typed-adaptation-strata.md:886-889`).

**Builder notes for the rows.** A check that re-reads the declared set would read it through the
same verifier a live run uses (`verify_artifact_contract`, `lionhub/src/lionhub/state/artifact_verifier.py::verify_artifact_contract`),
against the contract the run persisted rather than one re-derived from the live roles. The rows
build on decisions this ADR already carries: D4 keys planned nodes by stable `agent_id`
(`CheckpointWriter.record`, `lionagi/cli/orchestrate/_checkpoint.py:80@ee589cb2`) and spawned nodes in a
separate list keyed by node id (`record_spawned`, `lionagi/cli/orchestrate/_checkpoint.py:100@ee589cb2`), and
a leg's declared entries are namespaced under that leg's own id — the planned `agent_id`
(`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_build_dag`), and for a reactively spawned leg its `spawn_id`, which
`role_node_builder` stamps (`lionhub/src/lionhub/orchestration/patterns.py::role_node_builder.build`), which the checkpoint stores
beside `node_id` (`CheckpointWriter.record_spawned`, `lionagi/cli/orchestrate/_checkpoint.py:136@ee589cb2`),
and which is the key a spawned leg's artifact directory is built from
(`env.run.agent_artifact_dir(spawn_id)`, `lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_execute_dag._spawn_branch_setup`; the contract
entries likewise use it at `lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_execute_dag._decorate_spawn_instruction` and `lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_execute_dag`). A resume that looked up a spawned leg's artifacts
under its node id would find no directory at all. The line numbers are at `ee589cb22c388b2dc3cfa7ceb877670170b68277`.

The identity delta row 6 asks for is a digest recorded in the checkpoint entry when the node
completes: **field** `result_digest`, beside the entry's `status` and `response` — in a planned
entry written by `CheckpointWriter.record` (`lionhub/src/lionhub/orchestration/flow/checkpoint.py::CheckpointWriter.record`) and in a
spawned entry written by `record_spawned`
(`lionhub/src/lionhub/orchestration/flow/checkpoint.py::CheckpointWriter.record_spawned`). It would be taken with the
BLAKE-family hash the tree already uses for recorded content — `blake2b`
(`lionagi/cli/orchestrate/_manifest.py:333@72461356`; ADR-0110 D1 records a "BLAKE-family content hash",
`docs/adr/ADR-0110-deterministic-manifest-fanout.md:119`) — not `compute_hash`'s SHA-256 default
(`lionagi/ln/_hash.py::compute_hash`). A digest kept in the same file as the entry it describes lives
inside that file's trust boundary: it detects an accidental change — an artifact overwritten or
truncated with the checkpoint not following — and not a deliberate edit, which can rewrite the
digest to match.

**Spawned replay today, and the `--retry-failed` trade.** A checkpoint `spawned` list whose entries
can all be rebuilt is reconstructed into the fresh graph rather than refused as a whole:
`_reconstruct_spawned_nodes` (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_reconstruct_spawned_nodes`) runs before any spawned node is added by reconstruction,
and each of its six checks refuses the whole resume, not just the failing entry, when any single
entry fails — `operation` present (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_reconstruct_spawned_nodes`, raise at `1258`), `status`
in `completed|failed` (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_reconstruct_spawned_nodes`, raise at `1269`), `assignee` paired with a `spawn_id` (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_reconstruct_spawned_nodes`,
raise at `1279`), under `--retry-failed` no failed entry naming no assignee that records the class of
the worker that asked for it (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_reconstruct_spawned_nodes`, raise at `1299`; ADR-0133), under `--retry-failed` no
failed entry asked for by a worker that read no settings files that would run again on a branch that
reads them (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_reconstruct_spawned_nodes`, raise at `1343`), and a `parent_id` that is
itself checkpointed terminal or another entry in the same list (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_reconstruct_spawned_nodes`, raise at `1370`). One
failing entry means no entry is rebuilt and the resume
fails. One live behaviour already trades recorded spawns away: with `--retry-failed`, the resume
drops every recorded spawn descended from a re-running (formerly failed) parent
(`_drop_spawns_under_rerun_parents`, `lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_drop_spawns_under_rerun_parents`, called at `1537`),
which D5's rule that refusal is preferable to silently dropping spawned work disfavours. The line numbers are at `ee589cb22c388b2dc3cfa7ceb877670170b68277`.

**Rejected paths, kept with their reasons.** Three ways of settling a node were weighed, and each
losing one is what a shorter version of this amendment would have decided.

**Trust a done node by its recorded status.** This is the cheapest replay and what the code does
today. It lost because a `completed` string in a JSON file is a claim about work rather than the
work itself: a checkpoint can be edited, be left behind by a writer whose artifacts were cleaned
up, or name a node whose result never landed, and every one of those replays as finished. A record
that cannot be shown to be wrong is not a record a recovery can stand on.

**Trust a done node by its stored response.** Reading the recorded response and calling it the
result is the natural middle ground, and it lost because a value that only round-tripped through
serialization proves nothing about whether the node's output still exists. The response is evidence
of what the node returned, and a resume that settles a node from it has decided from the thing the
decision was supposed to check.

**Infer a node's state from whatever the checkpoint does contain.** A checkpoint is one atomically
replaced file rather than a log, so there is no gap across which to infer; an entry that cannot be
checked is named rather than completed by presumption, which is what delta rows 2 and 6 exist to
provide.

## Amendment 2 (2026-10-26) — Journaled flow checkpoints

**Status:** Proposed. This amendment specifies version 3; it does not assert that version 3 is implemented in the current release.

**Revision (2026-10-28):** Nested context changes use a strict JSON Patch subset instead of replacing the affected top-level value. Capture compares synchronously against an immutable, structurally shared baseline; discovery can still cost O(total context), and the event-loop latency requirement remains an implementation gate.

**Scope:** Flow checkpoint storage, acknowledgement, loading, compaction, diagnostics and format migration. It supersedes D4's full-snapshot-per-outcome rule for version 3. Version 2 remains a supported single-file input and an explicitly selectable output. The separate rules for failed-operation retry, topology reconstruction, inherited conversation and output/artifact settlement remain unchanged.

**Source:** `path:line` references in this amendment, including line numbers in this record, refer to development-line commit `c325f4ef`.

### Context

Replacing the entire checkpoint on every outcome repeatedly writes the plan, configuration, previous responses and accumulated shared context. A base plus nested-delta journal is intended to reduce cumulative writes, but its actual byte count, crash correctness and event-loop latency remain subject to the verification requirements below.

On development commit `2dec6259f405bf6e1c42ffe67889d4347aac4242`, a separate real-writer fixture appending an 8,192-byte ASCII value to a nested list and recording an 8,192-byte ASCII response for each operation wrote **330,862,090 bytes** cumulatively at 200 operations. The 25/50/100-operation readings were 5,352,515, 20,991,815 and 83,131,040 bytes; the full context and outcomes reloaded at each point. This is a version-2 baseline, not a version-3 measurement.

Atomic replacement of a JSON file protects the file's visibility. Introducing a journal also requires an ordered fold, an explicit acknowledgement boundary, exact context transitions, file identity preserved from creation, coherent reading of multiple files and a recovery report. Small journal writes do not imply cheap context change detection; CPU cost and callback latency need separate treatment.

### Decision

#### 1. Versioned base and ordered journal

Version 3 consists of `checkpoint.json`, a complete base snapshot, and `checkpoint.json.journal`, an append-only UTF-8 JSON-lines journal. Both are owned by one writer for the run. Concurrent writers to the same checkpoint are unsupported and must be prevented by the owning run lifecycle.

The base retains the snapshot fields: `session_id`, `prompt`, `plan`, `config`, `max_spawn` when present, `flow_context`, `ops` and `spawned`. It adds `version: 3`, a unique `generation` of 32 lowercase hexadecimal characters, and `journal_seq: 0`. Each new base publication uses a fresh generation and incorporates all transitions compacted into it. Its journal starts at sequence 1.

Each journal record contains:

| Field | Contract |
|---|---|
| `version` | Integer 3. |
| `generation` | The base generation to which the record applies. |
| `seq` | Integer in `1..2**63-1`, contiguous in writer order within the generation; booleans and floating-point values are invalid. |
| `kind` | `op` or `spawned`. |
| `entry` | Complete terminal outcome for the corresponding stable identity. |
| `flow_context` | Optional object containing exactly `patch`, an ordered array of the operations defined below. Omission means no context change; an empty patch is a no-op. |

A planned entry retains its stable `agent_id`, terminal `status` and `response`. A spawned entry retains its `node_id`, terminal `status`, `response`, reconstruction data and all currently supported extension fields. In particular, `operation`, `assignee`, `instruction`, `parent_id`, `spawn_id`, `context`, `emitter_workload` and `emitter_contains_user_settings` retain their existing meaning and optionality. Changing storage must not erase a field used to reject an unfaithful resume.

Records use UTF-8 compact JSON with `ensure_ascii=True`, separators `(",", ":")`, `allow_nan=False`, and one trailing LF. Their top-level members are exactly those listed above; unknown members are refused. Before interpreting a v3 base or complete journal record, the loader rejects duplicate decoded JSON object member names at every depth, including escaped spellings of the same name. It must not silently retain one of the values. The loader validates the entire record before applying any of it. Supported terminal statuses are `completed` and `failed`; required identity, outcome and container fields must have their declared types. Unknown versions or record kinds are incompatibility errors, not no-ops.

`patch` is a strict subset of [RFC 6902 JSON Patch](https://www.rfc-editor.org/rfc/rfc6902) using [RFC 6901 JSON Pointers](https://www.rfc-editor.org/rfc/rfc6901). Only these exact operation objects are allowed; unknown fields and `move`, `copy`, and `test` are refused:

- `{"op":"add","path":<pointer>,"value":<normalized JSON>}` creates an absent object member, inserts at an array index at most its current length, or appends with the array token `-`. Unlike RFC 6902's general object-add rule, this subset refuses to replace an existing object member via `add`.
- `{"op":"remove","path":<pointer>}` removes an existing object member or array element.
- `{"op":"replace","path":<pointer>,"value":<normalized JSON>}` replaces an existing object member or array element. The empty pointer `""` may replace the root only with an object, including `{}` for an empty context; root `add` and root `remove` are refused because the context root already exists and must remain an object.

Each pointer is empty for the root or starts with `/`; decode `~1` to `/` and `~0` to `~`, and reject any other or incomplete `~` escape. Decode once so `~01` becomes `~1`, not `/`. Array index tokens are canonical nonnegative decimal integers (`0` or a nonzero digit followed by digits): no leading zeros, sign, or whitespace. `-` appends only for a final `add` to an array; an object member literally named `-` is addressed as an object key. Every intermediate path must exist and have the required container type; `remove` and `replace` require the final target to exist. A splice of k inserted items is k ordered `add` operations in one record; removals are ordered `remove` operations. Apply operations in order against a private candidate, so a later operation observes earlier operations in the same patch. Validate the entire outcome and patch before publishing any part: one record is one visibility unit.

For example, appending `"x"` to the existing list at `context["nested"]["entries"]` produces this complete line (the displayed JSON is followed by LF on disk):

```json
{"version":3,"generation":"0123456789abcdef0123456789abcdef","seq":1,"kind":"op","entry":{"agent_id":"op-0","status":"completed","response":"ok"},"flow_context":{"patch":[{"op":"add","path":"/nested/entries/-","value":"x"}]}}
```

For a single `add` of one nested member or array element, let `E` be the UTF-8 byte length of compact JSON encoding of the complete required `entry`, `U` that of the compact JSON encoding of the added `value`, and `P` that of the compact JSON encoding of the pointer **string**, including its quotes and JSON escapes. All three use the `ensure_ascii=True` rule above. With the fixed fields, generation and sequence limits above, the full UTF-8 line including LF must be at most `E + U + P + 256` bytes. The bound includes outcome and path overhead; it does not include the previous container, siblings, accumulated results or context. A base publication or compaction is counted separately in cumulative writes. This is an encoded-record bound, not an O(changed-bytes) discovery or CPU claim.

Planned outcomes are upserted by stable id; spawned outcomes are upserted by node id in their separate collection. A repeated identity explicitly replaces its previous state and does not add a duplicate logical entry. This is a recoverable state checkpoint, not an immutable history of every revision of an outcome.

#### 2. Ordered admission and acknowledgement

`record()` and `record_spawned()` share one total order assigned when the checkpoint writer admits their completion data, before asynchronous preparation can reorder them. That order need not be provider wall-clock finish order. No later admitted transition may overtake an earlier one in persistence. A rejected input that writes no bytes need not consume a journal sequence. Before a sequence would exceed `2**63-1`, publish a new base and start a fresh generation at sequence 1 under the same compaction and acknowledgement rules.

Successful return from either method delivers the **checkpoint acknowledgement** made at the final verification in section 3. At that point, under the publication threat model of section 3, the recorded outcome and context transition, together with all earlier acknowledged transitions, can be reconstructed after immediate process termination using the base and valid journal prefix. A change by a process with the writer's UID that the final verification could not observe is outside that guarantee. Later explicitly recorded updates may supersede the same identity. A transition that reached disk before its acknowledgement was delivered may also be recovered. Acknowledgement loss does not justify discarding a complete record.

Queuing a checkpoint task, receiving an executor completion signal, or printing execution progress is not a checkpoint acknowledgement. User-visible progress must distinguish execution completion from checkpoint persistence when these differ. Final run persistence status must inspect pending checkpoint results and report any error; it must not discard exceptions returned by task gathering or imply that failed persistence succeeded.

Once a filesystem operation starts, cancellation must not release writer ownership while an I/O worker can still mutate the checkpoint. The writer waits for the operation's outcome, reconciles its state, and only then releases ownership. This requirement does not introduce deadline or graceful-stop semantics.

An exception after a write or replacement may mean that bytes were committed. The writer must distinguish a known failure before publication from an uncertain outcome. On an uncertain append, flush, fsync, close, replacement or post-replacement error, it must stop accepting further writes or reload and reconcile the durable prefix under exclusive ownership. It must not blindly reuse a sequence, append behind an unrepaired torn suffix, restore an old generation after a possibly successful replacement, or acknowledge later transitions while its state disagrees with disk.

#### 3. Persistence boundary, file identity and platform claims

**Version 2 baseline.** Successful return from `record()` or `record_spawned()` means the writer has validated and serialized the entire state, written and closed its temporary file, and completed `os.replace` of the checkpoint (`lionhub/src/lionhub/orchestration/flow/checkpoint.py::CheckpointWriter.record`, `lionhub/src/lionhub/orchestration/flow/checkpoint.py::CheckpointWriter.record_spawned`, `lionhub/src/lionhub/orchestration/flow/checkpoint.py::CheckpointWriter._write_locked`). No explicit file fsync, directory fsync or hardware flush is issued: `git show c325f4ef:lionagi/cli/orchestrate/_checkpoint.py | grep -c fsync` prints `0`. On the supported filesystem's atomic-replace boundary, a reader sees the previous or next complete JSON file, never the unfinished temporary file. After successful return, a new process can recover the acknowledged snapshot even if the writing process terminates immediately, provided the operating system and filesystem remain running and the checkpoint is not externally changed. During a subsequent incomplete temporary write or failed replacement, the preceding published snapshot remains readable. This does not promise recovery after host crash or power loss.

**Version 3 preserves that process-termination guarantee.** Recovery at each acknowledged prefix must yield the same logical outcome/context state that a successful v2 full-snapshot write of that prefix would have made recoverable. Later recorded outcome and context updates may supersede earlier values under the existing rules; immutable history is not required. Switching formats must not introduce an interval in which a later append, compaction or failed persistence attempt loses an acknowledged outcome or context update except through those explicit supersessions. The physical representation and visibility boundary change as follows:

| Property | Version 2 | Required version 3 behaviour |
|---|---|---|
| Ordinary successful commit | Complete full-file replacement. | Complete validated journal transition, including LF, buffer flush and file fsync before acknowledgement; an oversized transition uses base publication. |
| Atomic visibility | The single target contains the old or new complete JSON snapshot. | The journal-aware loader returns the logical state before or after a whole outcome/context transition. It never applies half a transition or combines an old base with a reset journal. A raw base-only read no longer means current checkpoint state. |
| Process termination after acknowledgement | The replaced snapshot is recoverable while the operating system/filesystem remains running. | The coherent base plus valid journal prefix recovers the same logical state, including across every later compaction step. A partially appended later record cannot damage the acknowledged prefix. |
| Compaction/publication | Every completion replaces the full file. | A synchronized complete new base atomically replaces the old base before the old journal is retired. Either side of that swap retains all previously acknowledged transitions. |
| Explicit synchronization | No file or directory fsync. | Mandatory file fsync and directory synchronization where supported; known unsupported directory sync is documented separately from an unexpected failure. |
| Non-finite values and serialization failure | Non-finite rejection before publication; failed serialization leaves the prior target. | Retain rejection before transition publication and preserve the last acknowledged state; validate finite values during replay as well. |
| Host crash or power loss | Not guaranteed. | Not guaranteed by this amendment. More synchronization calls alone do not establish such a guarantee. |

The required guarantee is recovery after **process termination**, on each qualified local filesystem/platform combination. Host crash, power loss, remote filesystems, media failure and external deletion/rollback of checkpoint files are outside this recovery guarantee. Additional guarantees must be documented and tested independently. This exclusion does not permit future payload writes to a substituted file: the identity requirements below apply even when external replacement has already made an older checkpoint unreachable.

For a journal acknowledgement, the implementation writes the entire encoded record including LF through the owned journal handle, handles short writes, flushes application buffers and completes file fsync before reporting success. Closing a retained journal handle after each append is not required. Any close performed as part of a transition must complete without an unreported error; a later close failure must be surfaced without silently changing the already acknowledged state. The journal's directory entry must have been established by initialization or the preceding compaction. Re-creating an unexpectedly missing journal is not an ordinary append: it requires recovery/reconciliation first.

**Identity originates at creation.** File creation must return the open handle and its handle-derived identity as one owned result. Capture identity from that handle, never by reopening or statting the newly published path to establish what was created. Temporary files must be created exclusively without following an existing link. Retain the active journal handle for appends; if the platform requires reopening, compare the safely reopened handle's identity with the original creation identity before writing any response or context bytes. A pathname check followed by an unchecked open is insufficient. Missing, substituted or unexpected file identities cause an explicit persistence error, not silent adoption or truncation of the new occupant.

Apply the same ownership rule to the base, each temporary file, each new journal generation, and the containing directory. Publication must install the object validated and synchronized through its creation handle. Use a verified directory handle and a protected staging namespace or equivalent platform mechanism that prevents temporary-source substitution during publication; directory-relative rename alone does not prevent replacement of the source leaf. Directory synchronization must refer to the directory whose entries changed. Cleanup must not unlink a different object merely because it now occupies the temporary name. Path-based metadata may verify a name-to-object binding, but must never reset the expected identity to the current occupant or create a check/use gap before payload writes.

The publication threat model is other UIDs and stale or concurrent writers of this program. A process holding the writer's UID can alter the published files directly, so preventing its substitution is outside this requirement; detecting it is not. A private staging directory created by the run inside the destination directory (same filesystem, mode 0700), with the temporary created exclusively and without following links relative to its handle, renamed relative to the staging directory handle into the verified destination directory handle, satisfies the prevention requirement. The staging directory is created exclusively: an existing entry at its name is refused, and its identity is taken from that creation, never from a later lookup of the name. After the rename the published object's identity is compared with the creation handle's; a mismatch is an uncertain publication error, is never acknowledged, and no later payload is written to the substitute. The writer neither removes nor restores the occupant, and the error names the published name as uncertain. The writer's tests for this requirement: the staging directory is mode 0700 and owned by the run; a pre-existing entry at the staging name is refused; a same-UID swap of the temporary between fsync and rename is detected by the identity comparison and the transition is not acknowledged; a pre-existing link at the temporary name is refused.

A retained handle alone cannot establish that a reader can find the checkpoint. After all required writes, flushes, closes, replacements and synchronization for an append or base publication, including compaction and journal reset, perform the final verification under the publication threat model above. Keep exclusive writer ownership and protect the published names from changes by other UIDs and stale or concurrent writers throughout verification. With those conditions in force, check the published directory against its retained identity and the published base and journal against the creation identities of the resulting generation, then repeat the complete check. Both passes must find every binding intact and unchanged. The end of the second successful pass is the acknowledgement point. An earlier check cannot substitute for either pass.

Refuse any observed substitution, including a change by a process with the writer's UID. The checks cannot prevent such a process from changing a name and restoring it between observations or from changing a name after its last observation during the final pass. The contract accepts that window because a process with the same UID can already alter the files directly. A same-UID write to a file's contents that leaves every checked identity unchanged is likewise not observable by these checks and is outside the guarantee. External destruction after acknowledgement, including during delivery to the caller, remains outside the recovery guarantee.

Loss of a required name fails persistence by default. Recovery is optional. A platform without a qualifying operation fails persistence on a missing name. The only permitted recovery of an absent file name publishes the very same file from its retained creation handle into a vacant name in the verified directory, atomically refusing any occupant. Keep the original identity, repeat all required synchronization and start both verification passes again. A copy, a fresh file or a lookup of the published name cannot supply that identity. Never adopt, write to, remove or replace a substitute. A changed directory or file identity, a failed recovery or an inability to verify leaves the transition unacknowledged. Report the affected name and any uncertainty about publication, then stop writing until reconciliation under section 2.

For a base publication:

1. Construct the complete normalized snapshot under writer ownership.
2. Create an owned temporary file in the destination directory using the identity rules above; complete all writes, flush and fsync. Retain its identity and the ownership needed for publication, whether or not the platform requires closing its write handle before replacement.
3. Atomically replace the base with that same synchronized object, without allowing temporary-source substitution during the handover. Any required close must complete or be handled as an uncertain publication error.
4. Complete parent-directory synchronization where the platform supports it.
5. Only then retire the old journal by atomically replacing it with an empty file whose creation identity, flush, fsync, required closes, replacement and directory synchronization follow the same rules. Adopt the new journal's original creation handle/identity for later appends; do not derive its identity from a post-publication reopen.
6. Establish the new generation and sequence baseline consistently before accepting the next transition.

Known lack of directory-sync support must be a documented platform capability; it must not be conflated with an unexpected I/O failure. Unexpected synchronization or cleanup failures propagate with their actual publication state. The implementation must never claim host-crash durability from a best-effort directory-sync attempt. If directory creation is required, the supported path-creation behaviour must be included in platform qualification; syncing a child directory does not establish synchronization of all its ancestors.

Before base replacement, recovery uses the previous base and journal. After base replacement, the new base already contains all compacted outcomes, so a surviving old-generation journal is redundant. The old journal must never be reset before publication of the complete new base. Temporary files are not selected as recovery bases merely because they exist.

#### 4. Immutable normalized context and exact deltas

The writer must use an immutable captured representation for each outcome, its associated context transition, and the next comparison baseline. The same captured value must drive serialization and baseline advancement. It must not serialize one version and later copy a newer live object as though that version had been persisted. At the completion boundary, the event-loop thread synchronously compares the live context against the frozen baseline and freezes the next captured representation, with no `await` between the live read and the completed freeze. Mutation from another thread during that capture is unsupported. Public `Note` and its existing alias behavior do not change.

The representation is JSON data. Preserve the existing string fallback for supported non-JSON objects, applied once during normalization; the persisted contract is that normalized string, not restoration of Python object identity. Reject non-finite numeric values and non-finite numeric keys before conversion can hide them, and reject serialization failures without publishing a partial transition. Normalize JSON-compatible object keys to strings consistently with snapshot encoding and reject collisions between distinct input keys.

Delta comparison must respect the normalized stored representation, including scalar type differences such as integer `1`, floating-point `1.0` and boolean `true`. Custom Python equality is not a serialization contract. A one-element nested append or a new nested object member produces an `add` at that path; replacement and deletion use the corresponding operations. A full context replacement may use root `replace`. It is not necessary to encode an unchanged enclosing list or object in a nested delta.

Passing no context means no context update. Passing an empty context means remove every previous key. An explicit JSON null value is a stored value, not a deletion marker. Non-copyable values use the same normalization rule as other values; there is no silent shallow-copy fallback.

Redundant identical context snapshots may be coalesced or omitted. Every distinct completed operation or spawn must retain its outcome, and every acknowledged prefix must recover its associated context state. Coalescing must not remove a transition needed to meet that rule. A physical batch may share an fsync only if all its records remain ordered and each acknowledgement waits for the durability boundary covering its record.

Context validation, normalization, comparison and freezing needed for a stable completion snapshot run synchronously on the event-loop thread at that boundary. Serialization of the frozen representation, compaction and filesystem work run off the event-loop thread. The complete admission-to-acknowledgement path, including synchronous capture and completion hooks, must meet the latency bound below. Passing live mutable references to a thread is not sufficient isolation.

**Detection cost.** The normal delta path retains a persistent normalized baseline rather than serializing it again at every completion. Normalize each current value once per admitted snapshot and reuse that immutable representation for comparison, delta encoding and the next baseline. Build the next baseline by sharing unchanged immutable subtrees, materializing changed paths and removing deleted nodes; do not deep-copy or re-encode all unchanged baseline subtrees. A persistent vector may replace its affected tail chunk and ancestor spine on append. Cached digests may accelerate comparison only with an exact equality safeguard, so collisions cannot suppress a real change.

This bounds redundant work, not the discovery cost of arbitrary mutable input. Without complete nested-mutation tracking or immutable context versions, current values must still be examined and change detection can remain O(total context) per completion. Do not claim O(changed bytes) CPU cost merely because the journal contains only a delta. Any optimization must preserve nested mutation, deletion, normalized scalar types, non-finite rejection and the immutable capture rule above. Initialization, compaction and explicitly requested full replacement may process the full state.

Synchronous discovery may increase callback lag even when journal writes are small. The p99 lag requirement is satisfied only by the measured complete workload. Record detection/normalization CPU time, acknowledgement latency, queue growth and allocations separately as total context increases with fixed changes. A separate fixture may disable append/fsync to isolate detection; acceptance measurements must use real persistence. No per-record service-time threshold is implied by a callback-lag threshold. If the full workload misses the bound, report the measurements and do not activate v3; a versioned ownership boundary is a separate decision.

#### 5. Bounded compaction

Default compaction limits are 128 appended records and 8,388,608 encoded journal bytes. They bound different costs: record count bounds replay steps, and bytes bound the journal's storage footprint. Both limits are configurable positive values.

Compact when the record count reaches its limit. If a prospective append would exceed the byte limit, compact the preceding state before that append and encode the append against the resulting generation. If one transition alone exceeds the byte limit, commit it through a new base containing that transition, using the same publication and acknowledgement rules, without first growing the journal beyond the limit. Explicit flush may also compact.

Replace, rather than accumulate, obsolete journals after the new base's publication boundary. An interrupted journal reset must be completed or reconciled before any append to the new generation. Base contents, generation changes, journal reset and in-memory state must remain consistent even when an operation reports an error after replacement.

These limits do not bound the complete base size or the size of an admitted context value. Large state can still require large snapshots and temporary memory. Full snapshots at fixed intervals can make total bytes over arbitrary run lengths non-linear even when individual nested updates are small. The measurable contract is the workload bound below.

#### 6. Coherent replay and recovery reporting

Every v3 reader must reconstruct state through the journal-aware loader. Parsing the base alone is not a complete checkpoint read. The loader must capture a coherent base/journal pair while compaction may be active: for example, verify the base generation before and after journal capture and retry if it changes. Missing/replaced-file races require the same treatment. Bounded retries must end with a typed error if a coherent view cannot be obtained; they must not return an apparently clean older base with a newer reset journal. A missing v3 journal is a recovery error after bounded race handling, not permission to assume that no deltas existed.

Within a coherent view, apply only complete, validated records matching the base generation, beginning at sequence 1 and continuing contiguously. Validate finite values on reads as well as writes. Validate an entire transition before mutating either outcome or context. Ignore and count complete stale-generation records; never apply them to a newer base. Do not sort, guess missing records, or continue after a current-generation discontinuity.

An unterminated final append is omitted and reported. A truncation exactly after a record's LF leaves a complete record and is recoverable even if the original caller never received an acknowledgement. A complete malformed record, including a duplicate object member at any depth, unsupported version/kind, invalid sequence or invalid transition produces a typed recovery refusal before graph execution, with the valid prefix available for diagnosis. A duplicate member in the v3 base likewise produces a typed refusal before graph execution; no journal prefix is available without a valid base. A malformed record does not become safe merely because it contains a newline. Sequence gaps and duplicate sequence numbers must not be silently skipped.

The loader returns recovered state plus a versioned report under the stable field name `checkpoint_recovery`, separate from checkpoint application state. Its shape is:

| Field | Meaning |
|---|---|
| `report_version` | Integer 1. |
| `source_version` | Input checkpoint format version. |
| `generation` | V3 base generation, or null for a legacy snapshot. |
| `base_sequence`, `last_applied_sequence` | Sequence watermark in the base and last journal transition applied; zero for a fresh v3 base. |
| `applied_records`, `valid_prefix_bytes` | Applied transition count and byte offset through which the journal was validated. |
| `ignored` | Counts for `torn_final_record` and `stale_generation_record`. |
| `problem` | Null, or a reason code with line/byte offset and expected/actual sequence where relevant. Reason codes include `torn_final_record`, `invalid_record`, `invalid_sequence`, `unsupported_version`, `unsupported_kind`, `missing_journal`, `identity_mismatch`, and `incoherent_view`. |
| `disposition` | `clean`, `recovered_prefix`, or `refused`. |

Unavailable values are null rather than fabricated. A discarded tail or stale-generation records yield `recovered_prefix`; a fatal validation/coherence problem yields `refused`. The report is not written back as part of the logical flow context or copied as if it were a current outcome.

Resume surfaces any non-clean report before graph execution: a concise CLI diagnostic through the standard logging surface, the same structured report in machine-readable results and resumed-run metadata, and a typed error for refusal. Studio preflight and the detached execution path use the same loader and preserve the report in their result/error or invocation metadata. Diagnostics identify positions and reasons without copying prompts, responses or context values. Keeping an unread diagnostic dictionary is insufficient.

#### 7. Compatibility and rollout

Version dispatch is explicit. Continue reading v2 single-file snapshots, and preserve already supported older snapshot inputs subject to their existing reconstruction limitations and legacy parsing semantics. Dispatch must not let duplicate version members disguise a v3 base as a legacy snapshot; an ambiguous version declaration is refused. Unknown versions fail with a typed compatibility error before graph construction. They must not be treated as legacy merely because their version is not 3.

The initial library compatibility transition retains constructor output default 2 and requires explicit `version=3` for journal output. Once all common readers, diagnostics and acceptance checks support v3, the normal CLI flow constructor explicitly selects version 3. This makes v3 the normal format for new CLI flows without silently changing an existing library caller's output format. An explicitly selected v2 writer remains available during this transition.

Resume of a v2 checkpoint requires no manual editing. Load its complete state, preserve outcome identities and all reconstruction/configuration fields, and write a v3 initial base and journal into the resumed run. Leave the source checkpoint untouched. A second resume must retain the same state. Loading or upgrading v3 must not silently downgrade it to a base-only v2 file.

All readers, including MCP run detail and Studio preflight, must be updated before v3 output is enabled for them. A reader must reconstruct journaled spawns rather than report the base alone as current; when it cannot load the unit, it must not silently present partial v3 state as complete. Existing base-only binaries cannot correctly consume v3; version stamping does not make them compatible. Documentation must identify the base and journal as one checkpoint unit for movement or backup, captured coherently. These rules change checkpoint storage, not the topology or settlement decisions of D5 and Amendment 1.

### Verification requirements

The implementation is complete only when these observable contracts hold:

1. **Bytes and fidelity.** For 200 operations, each adding an 8,192-byte ASCII response and an 8,192-byte ASCII nested context item, cumulative encoded checkpoint bytes are below 10,000,000 and the entire recovered normalized state matches the expected state. This workload bound does not apply to arbitrary values whose JSON encoding is larger. Run once without a compaction before operation 200 and once with the default limits, counting initialization, all journal bytes, every temporary snapshot and every compaction. Count actual successful bytes across all filesystem write methods, including partial writes and retries, and require a positive control showing the counter observes real writes. Do not substitute final file size or a counter that excludes retries for cumulative writes. Pin identical plan/configuration/payload fixtures for comparison; name both the version-2 full rewrite and an ideal structural delta as baselines.
2. **Event-loop latency.** With 100 concurrent completions, each carrying a 65,536-byte response and adding 65,536 context bytes, callback lag p99 during active checkpoint work is below 25 ms. Include the actual completion hooks, context capture, normalization, acknowledgements and drain. Record sampling cadence, sample count, repetitions, filesystem/platform and workload shape; a single callback that runs while I/O is paused is not this measurement. Run the measured workload with both identity checks enabled on every acknowledgement, including each append. Include their work in the same callback lag measurement through the final drain and verify that both checks ran for every acknowledgement.
3. **Termination and error recovery.** Inject process termination immediately before and after each append write/short write, LF completion, flush, fsync, close, in-memory advance, temporary-base write/flush/fsync/close, base replacement, directory sync, journal replacement, cleanup and acknowledgement boundary. Repeat for initialization, append and compaction. Load in a new process and recover every previously acknowledged transition. Separately inject recoverable I/O errors at those seams and attempt a subsequent write: it must either be recoverable or be refused until reconciliation.
4. **Order and exactness.** Mix concurrent planned/spawned outcomes, repeated stable identities, cancellation, compaction and concurrent loading. Verify admission order, no missing distinct outcomes, no duplicate logical entries and exact context at every acknowledged prefix. Exercise nested mutation during persistence, scalar type changes, key deletion, null/empty context, normalized non-JSON values, numeric-key collisions and non-finite values on both reads and writes.
5. **Recovery and migration surfaces.** Exercise torn JSON before LF, exact LF completion, malformed complete records, duplicate JSON object names in v3 bases and complete journal lines at the outer, operation and nested-value levels, including names equal after JSON unescaping, sequence gaps/duplicates, stale generations, interrupted reset, oversized records, missing journals and unknown versions. Check valid distinct-name controls and legacy input compatibility. Across readers, verify typed refusal and the same valid-prefix report for a duplicate-key journal line; a rejected base has no valid journal prefix. Verify CLI and Studio diagnostics/refusals. Round-trip v2 through v3 and a second resume, preserving failed/planned/spawned outcomes and every supported reconstruction field.
6. **Identity substitution.** Pause immediately after file creation returns and before the writer adopts its identity; substitute a different regular file and, where supported, a symlink. Repeat between publication and first append, between later appends, after compaction/reset, and at temporary-source publication, directory resolution and cleanup. Assert that substituted targets receive zero response/context bytes, unrelated sentinels are neither truncated nor unlinked, publication installs the synchronized created object, and every successful acknowledgement remains recoverable through the published checkpoint. Assert typed failure when identity or reachability cannot be maintained; a mismatch must not reset the pin to the substituted file. For both an append and a compacting publication, unlink a required name after file fsync and before final verification and require failure with recovery disabled. Repeat with a replacement and require failure even with recovery enabled. Leave a changed binding in place between the two passes, including a same-UID replacement of a name already checked on the first pass, and require refusal. Try to adopt the replacement and check that the transition is unacknowledged and the occupant untouched. Where recovery is supported, test successful publication of the original file into a vacant name, an intervening occupant, failure of the repeated synchronization and failure of the final verification. Only the first case may succeed. Delay delivery after a successful verification and distinguish subsequent external destruction from loss before acknowledgement.
7. **Detection scaling and durability equivalence.** With increasing total context and fixed changed data, record detection CPU, allocations, acknowledgement latency and queue growth, using both unchanged values and nested mutations. Confirm unchanged baseline values are not repeatedly deep-copied or reserialized. Keep the full p99 workload with real I/O as a separate acceptance requirement. For equivalent v2/v3 state fixtures, terminate the writer after acknowledgement and before/after the next write and every compaction boundary; the v3 loader must preserve every acknowledged logical state recoverable under the stated v2 process-termination assumptions. Neither fixture establishes power-loss durability.
8. **Nested delta and baseline sharing.** Hold the new item and outcome fixed while increasing an enclosing list or object from 1,000 to 10,000 to 100,000 entries. A one-item append or absent-member insertion must meet the encoded-line inequality above and must not include unchanged container contents. Record copied nodes/chunks and verify unchanged subtree identity is retained in the next frozen baseline. Mutating the live nested value after capture must not change an earlier frozen version. Exercise root replacement, empty and null values, object keys containing `/` and `~`, empty keys, array insertion/removal, canonical index validation, missing and existing targets, sequential operations on one record and a malformed late operation that leaves both outcome and context unapplied. Test non-ASCII and control-character escaping separately without applying the ASCII workload's 10 MB ceiling. Compare recovered state with the expected normalized state. Report full discovery and capture work separately from journal bytes and structural sharing.

### Alternatives considered

**Full snapshots in a background thread.** This simplifies recovery and removes direct filesystem blocking from the event loop, but still rewrites every previous response/context on every completion. It does not meet the cumulative-byte requirement.

**An unbounded append-only journal.** This minimizes compaction work but allows storage and replay cost to grow indefinitely and retains superseded values. Count and byte limits are required.

**Count-only compaction with permissive recovery.** This is compact to implement, but a few large records defeat its storage bound, and skipping arbitrary broken records can fabricate a state that never existed. Bounded compaction and contiguous validated replay are selected instead.

**A transactional embedded database.** This can provide mature transaction and recovery machinery, but changes checkpoint portability, dependency and inspection properties beyond this format amendment. A small versioned snapshot/journal protocol is sufficient only with the explicit publication, ownership and recovery contracts above.

### Consequences and implementation fences

The writer may batch ordered records and omit identical normalized context. Capture and comparison follow the synchronous boundary above; serialization and I/O are off-loop. It may not drop a completed outcome, compare mutable live state against a later baseline, continue after uncertain publication without reconciliation, derive creation identity from a reopened path, write payload to a substituted file, silently lose extension fields, or treat base-only parsing as v3 recovery.

The proposed format aims to reduce bytes for the specified workload and bound journal replay between compactions; the actual byte reduction remains subject to the measured acceptance gate. It preserves the v2 process-termination recovery boundary while changing atomic visibility from one file to the loader's coherent logical state and adding explicit file synchronization. It introduces handle-based file ownership, cached immutable context representations, stricter format validation, explicit error propagation and a visible recovery report. It does not promise power-loss durability, O(delta) detection for untracked mutable context, arbitrary Python-object restoration, immutable outcome history, artifact verification, or exactly-once external effects.

When integrating this amendment, mark the earlier D4 as the v2 description and update its summary row and related statements consistently. In `docs/adr/ADR-0069-reactive-flow-steering-and-recovery.md`, the full-snapshot decision at line 47, absence-of-fsync statement at line 59, D4 at line 289, single-file argument at line 651, consequences at line 663, version-dispatch delta at line 688, and rejected journal alternative at line 723 must point to this amendment for v3. D4 records the shipped single-file version guard. Journal-aware version dispatch and the supported-reader rollout are pending under this amendment. The journal alternative becomes the selected v3 design, while Amendment 1's independent output/artifact settlement questions remain unchanged.

## Amendment 3 (2026-10-26) — resumable graceful flow deadlines

**Status:** Accepted (2026-11-29).

This amendment addresses #2833 by making explicit flow and playbook deadlines graceful and distinct from task failure, preserving completed work for checkpoint resume, and retaining the already shipped unset `--timeout` default provided by `add_common_cli_args`.

**Relation to the existing decisions.** D4 describes version-2 full snapshots; D5 specifies
faithful graph reconstruction, explicit failed-operation retry and inherited-context refusal.
Amendment 1's independent output/artifact settlement requirements remain unchanged.
Amendment 2, *Journaled flow checkpoints*, is Proposed and specifies version 3; its presence
does not establish that journal storage has shipped. This amendment changes logical checkpoint
state and execution admission. The state fields below belong in v2 snapshots and in v3 bases
and journal entries when Amendment 2 is implemented; they do not introduce another storage
version or implement the journal.

### Decision

1. **Admission, drain and required phases.** An explicit flow or playbook deadline closes
   admission to every new assignment, including planner retries, reactive/team/escalation
   followups and requested synthesis. Assignments already invoked finish; then checkpoint
   persistence settles and the run exits. The deadline sets no time bound on an invoked call:
   a call that never returns keeps the run open until it is ended by external cancellation,
   which stays a separate outcome from the deadline. [Bound on the wait in items 1 and 8](#bound-on-the-wait-in-items-1-and-8)
   limits this drain when a grace period applies. Capacity waiters recheck admission
   after acquiring capacity. No later phase may reopen expired admission or rerun
   still-pending worker nodes.
   Requested synthesis counts as required work: if withheld, the run is interrupted even when
   every worker finished. Resume recomputes withheld synthesis from checkpointed worker results;
   it does not record a false completed synthesis result. With no required work withheld, a
   naturally finished run remains completed. Interruption keeps `timed_out`,
   `run.timed_out.deadline`, `LionTimeoutError` and exit 124. Task failure, external cancellation
   and checkpoint-write failure retain their own outcomes. Report a resumable checkpoint only
   after the final persistence boundary succeeds.

2. **Deferred spawned intent.** A spawned entry may additionally have `status="pending"` and
   `response=null`, meaning recorded but never invoked. A withheld planned assignment remains
   absent from `ops`. Retain late followup intent rather than dropping it. Pending entries run
   without `--retry-failed`; failed entries run only with that explicit flag. Execution-sensitive
   routing, workload and settings-containment checks apply to every entry that will run:
   pending entries unconditionally, failed entries when retried. A pending entry must not fall
   back to an orchestrator branch with greater authority. Retain the recorded provenance through
   further deferral and whole-entry replacement. Refuse missing or incompatible provenance,
   response-bearing pending entries and unfaithful reconstruction before admitting graph work.

3. **Planned identity and promotion.** Optional `plan[].node_id` associates a plan entry with
   its operation UUID. Strip this metadata before constructing `TaskAssignment`; remap recorded
   planned references to the rebuilt graph and refresh the association on every later checkpoint.
   Do not infer a missing association from a display name. Explicit-deadline checkpoints record
   these witnesses from their initial snapshot. In **any** run, including fresh untimed runs and
   legacy resumes, promote the plan before the first snapshot or journal state carrying a splice
   witness. Promotion and refreshed references must be coherent at the publication boundary;
   no intermediate unguarded splice state may be published. An ordinary untimed run without
   splice/deferred recovery requirements may retain the legacy v2 shape.

4. **Every retry state preserves the splice.** Optional `spawned[].escalated_from` identifies
   the logical emitting operation; `parent_id` identifies its placement anchor. Preserve these
   remapped fields for **pending, completed and failed** retries, including pending→failed→retry
   across multiple resumes. Replacing a whole spawned entry must never erase them. Ordinary
   spawned nodes do not receive a splice witness. Reconstruct successor edges, conditions and
   labels with `Graph.splice_after`, and restore the executor's replacement chain **before any
   operation is admitted**. Further escalation must choose the same final anchor as uninterrupted
   execution. Runtime metadata read by later checkpoint callbacks must retain the remapped
   emitting/anchor references. Ordinary spawned-parent terminal checks remain; a recorded retry
   may have a pending earlier retry as its placement anchor, but its logical emitter must have a
   sound checkpointed emission and the entire replacement chain must be reconstructible.

5. **V2 refusal guards.** The old v2 spawned reader refuses pending. Its plan loader strips only
   `agent_id` and `dep_indices`; `TaskAssignment` inherits `extra="forbid"` from
   `lionagi/protocols/flow_requests.py::_EmissionModel`, so `plan[].node_id` also causes refusal. Preserve
   this extra-field policy as a v2 compatibility guard: the guarded reader strips
   `plan[].node_id` before construction (item 3), and no reader relaxes the model policy for
   checkpoint-loaded assignments, which would be a contract change. Never emit a splice witness
   in v2 without a planned UUID
   witness or pending spawned entry in the same snapshot. Promote planned UUIDs before the first
   splice publication in any run, and before the final pending entry can stop being pending.
   Writer refusal is for invalid input/state, not a substitute for promoting valid untimed work.
   A guarded-v2 reader refuses an unguarded splice rather than interpreting it as an ordinary edge.

6. **V3 interoperability follows Amendment 2.** A reader supporting only guarded v2 must reject
   v3 before graph construction; it must not parse its base as a complete checkpoint. A
   v3-capable reader uses Amendment 2's coherent base-plus-journal loader, preserving these fields
   through complete-entry upserts, compaction and v2→v3→second-resume migration. Its `spawned`
   entry validation admits deferred pending state in addition to completed/failed outcomes;
   pending is recorded intent, not a terminal outcome. Planned UUID promotion belongs in the
   complete base state and must be published coherently before a journal transition needing it;
   no new journal record kind is introduced here. The explicit version dispatch, supported-reader
   rollout, acknowledgement, identity and recovery-report requirements remain Amendment 2's.

7. **Required synthesis is the synthesis the run's own gate selects** (added 2026-11-29). Item 1's
   "requested synthesis" means every synthesis pass an uninterrupted run would make. A planned run
   makes one when it has at least one worker result and either `--with-synthesis` was given or it
   spawned any operation, where `n_spawned` counts restored spawns as well as new ones
   (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_run_flow_inner`). A run without the flag
   that spawned an operation therefore has required synthesis once any worker has a result. A
   pending spawned entry (item 2) counts toward `n_spawned`, because the uninterrupted run would
   have run it. A run with no worker result has no required synthesis, whatever it spawned, so no
   synthesis is withheld from it. Withholding required synthesis interrupts the run, and resume
   evaluates the same gate over the checkpointed results.

8. **A deadline before the first plan exists** (added 2026-11-29). Planning makes one planner
   call and, only when that call returns an empty assignment list, one retry
   (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_run_flow_inner`). Under item 1 a planner
   call not yet invoked at the deadline is not made, and one already in flight finishes, as any
   invoked assignment does. [Bound on the wait in items 1 and 8](#bound-on-the-wait-in-items-1-and-8)
   also limits the wait for either planner call and the first save.
   A call's returned list is the one `plan()`
   (`lionhub/src/lionhub/orchestration/patterns.py`) gives back after it drops every assignment
   whose assignee is not a listed role, so a reply naming only unknown roles counts as empty. What
   the planner calls that ran returned decides the outcome:
   - One returned a non-empty assignment list whose dependencies normalize without a cycle. The
     checkpoint records that plan with every assignment withheld (absent from `ops`, item 2), and
     the run is interrupted and resumable.
   - The first call returned an empty list and the retry was not made, or no planner call was
     made. No plan exists. The run ends
     `timed_out` with exit 124 and reports that it left no resumable checkpoint. It writes no
     checkpoint that claims a plan, and it does not record the withheld call as pending intent: a
     planner call is not an assignment, and resume never plans (D5). Running the task again
     starts a new run.
   - A call raised a plan-time error, or the retry also returned an empty list, which raises
     one. A returned list that `plan()` cannot validate never reaches the first case: more
     assignments than `--max-ops` raises inside `plan()`, and a dependency cycle raises when the
     returned list is normalized, each as a plan-time error. The run keeps that error's own
     failure outcome, as it does without a deadline.

   Exit 124 alone does not say whether a run left a resumable checkpoint. A resume of a run from
   the second case is refused with the existing `no_checkpoint` or `empty_checkpoint` reason,
   whichever the run left (`lionhub/src/lionhub/serve/daemon/services/run_resume.py`), and starts
   nothing. Which of the two reasons such a run leaves, and the channel that carries its
   no-resumable-checkpoint report, are fixed by the change that implements this item.

9. **Written graphs (Amendment 4, checkpoint version 4)** (added 2026-11-29). Item 1 applies: the
   deadline closes admission to every node not yet invoked, invoked nodes finish, persistence
   settles, and the run ends `timed_out` with exit 124. Resume runs the nodes with no recorded
   outcome, after the graph digest check of Amendment 4 G4. Items 2 to 5 and item 8 do not arise,
   because a written graph has no planner, no spawned operations and no splice: its plan exists
   before any deadline can fall. A version 4 writer never
   writes `plan[].node_id`, a pending spawned entry or `escalated_from`, and a version 4 reader
   refuses a checkpoint that carries any of them. Item 7 does not apply: the synthesis gate in
   `_run_flow_inner` requires a planned run, so a written graph makes no synthesis call even when
   `--with-synthesis` is given.

Authority: items 1 to 9 may be implemented now that this amendment is accepted. Item 9 applies to
Amendment 4's version 4 writer and reader:
`lionhub/src/lionhub/orchestration/flow/checkpoint.py::CheckpointWriter.to_dict` writes
version 4 when the run's config carries a `graph` record, and
`lionhub/src/lionhub/orchestration/flow/checkpoint_version.py::_refuse_graph_version_mismatch`
refuses a checkpoint whose version and `graph` record disagree. Until item 9 is implemented, a
written-graph run keeps its current deadline behavior and its reader checks only that pairing;
item 9's drain rule and its three reader refusals land in the change that implements item 9.

Binaries released before the single-file version guard used plain `json.loads` and ignored
`version`. A base-only read by those binaries omits pending records stored only in the journal.
The current single-file reader rejects v3 before graph construction. Amendment 2 requires every
common reader to recover a coherent base and journal before v3 output is enabled.

### Verification requirements

Use event-gated A/B/C admission and actual CLI/Session/Invocation results. Cover late spawn/team
intent; failed retry R still gating B under `--retry-failed`; pending→failed→retry across
generations; multiple restored retries followed by another escalation with the same final anchor
as uninterrupted execution; and callback metadata retained through a second resume. Verify
restricted pending routing/workload/settings without a retry flag and across two deferrals.
Inspect every intermediate checkpoint from fresh untimed and legacy-resumed retry execution,
not just the final file. None may contain an unguarded or lost splice witness. Exercise synthesis
after all workers finish and with workers still pending; neither may reopen expired admission.
Test old-v2 refusal, guarded-v2 rejection of v3, and, when available, journal-aware v3 roundtrips
preserving pending/completed/failed retry metadata through replacement and compaction. Retain
whole-resume refusal and failure reporting; neither storage format settles Amendment 1's separate
artifact/output questions by recorded status alone.

### Bound on the wait in items 1 and 8

**Accepted (2026-12-14).** This change to items 1 and 8 limits the wait for a
call or save in two parts. Until implemented, an invoked planner or worker can
still keep the run open until external cancellation. The admission deadline, the
planner's one permitted retry and the synthesis rule in item 7 stay the same.

1. **Bound the call.** This resolves the unbounded wait for a model already running
   when a flow or playbook reaches its deadline, including the planner, workers and
   final synthesis. Stop waiting at `B` and record why the wait ended. This part
   can ship without part two.
2. **Hold unsafe replay.** This completes the interruption and checkpoint rules for
   a call in flight, from the planning write through setup, first flush and final
   publication. An uncertain outcome blocks resume until an operator releases it.

Both parts run on the event loop (stage 1). Process supervision (stage 2) remains
outside this decision.

#### One grace period

Keep the current clock start after live setup. For a timed flow or playbook, let `D` be
the absolute monotonic deadline, `G` the grace period and `B = D + G` the cutoff for
awaiting a result. At `D` close admission to all new assignments, including a planner retry
and synthesis. Before `B` allow work already invoked to settle and save its result. At
`B` stop waiting for a result. A phase change, retry, sibling call, save, cleanup or
restart grants no more time. A reply first observed at or after `B` is late. This rule
takes precedence. With positive grace, a reply at `D` can be saved but cannot reopen
admission. With zero grace, `B = D` and a reply at `D` is late. Untimed runs keep
their existing behavior.
Written graphs under item 9 (checkpoint versions 4 and 5) take the same bound.

Standalone provider defaults stay unchanged. In a timed run, earlier provider and
stream limits still apply. Receiving another chunk can renew the idle window.
Neither progress nor a wait for capacity can move `B`.

Record the phase, operation, attempt number and observed outcome, including an
unknown result. If a limit ended the wait, record which one (provider limit, run
timeout, first output, idle or `B`). Preserve an earlier failure even if cleanup
runs past `B`. Record an external stop separately. Neither a timeout nor an
external stop proves that nothing executed.

#### Choosing the grace period

Leave the default `G` unset until the measurements are published in this section.
Until the default is published, a timed run imposes `B` only when the caller
explicitly supplies a finite, nonnegative grace period. The unbounded wait for
an invoked model is resolved once timed runs enforce the measured cutoff by default.

Measure elapsed time from `D` until work already admitted settles, including the last
required save and provider cleanup, without imposing the cutoff. Include
successful long calls, worker setup, large saves and the slowest supported stores.
For each workload and store publish the sample count, distribution and fraction
of successful runs each candidate would interrupt. Report failures and calls still
outstanding separately.

Require at least 1,000 successful runs in each workload and store group before
calculating its percentile. For any group below that minimum, including one with
no successes, publish the counts of successes, failures and outstanding calls and
keep measuring. Until every required group qualifies, leave the default
unpublished and apply the explicit-grace rule above to all groups, including those
with no successes.

Use the largest 99th percentile across those groups of successful runs. In each
group of `n` runs take observation `ceil(0.99 × n)` in ascending order, counting
from one. The single default is the smallest whole number of seconds strictly
above that value because a reply at `B` is late. A caller may shorten it down to
zero. Reject negative and nonfinite values before starting work and, once the
default is published, reject any longer value too.

#### Outcomes and recovery

In the table, **T** means `timed_out`, `run.timed_out.deadline`, `LionTimeoutError` and
exit 124. **F** means `failed` and exit 1 for a known operation or storage failure. **H**
means T with a visible hold that blocks resume by default. H is shorthand here. It
adds no terminal status. A normal completion exits 0.

With part one alone, read H as T and omit the holds and releases in the table.
Record unresolved attempts and never retry them automatically. Only offer an
explicit resume from a verified checkpoint under the external cancellation rules
below, with a warning that it can repeat an effect. Part two requires a release
before that resume. In both parts a known failure stays F.

| Where admission closes | Returns within grace | Still unsettled at the bound | Replay |
|---|---|---|---|
| Planning phase write | T. Never call the planner. | T. The phase is advisory. Ignore a late change. | No plan. Report no checkpoint and allow a new run. |
| Planner, including its one allowed retry | Valid nonempty plan goes to setup and first save. First empty with retry withheld gives T. Invalid plan, cycle, excess assignments or a second empty gives F. | H if the call cannot be accounted for. If confirmed stopped without a usable result, T. | A release cannot supply a missing plan. Resume never calls the planner. |
| Building the DAG or setting up workers | Finish the minimum safe preparation to save a valid plan. Start no worker. A preparation error gives F. | T if setup is known stopped and no writer or external action remains. Otherwise H. | No checkpoint claim from a plan in memory. Preserve verified earlier input on a resumed run. |
| First checkpoint flush | Acknowledged plan gives T. No worker outcomes. A reported write failure gives F. | H if publication is uncertain. T if definitely never published and the writer cannot return. | Only an acknowledged complete plan can resume with zero completed workers. |
| Worker, reactive child, team round or retry | Keep each completion or failure. Save never-invoked intent under A3. Failure gives F. With required work left, T. Otherwise finish normally. | H for an invoked call with unknown effects, including a version 5 agent. Stricter than external cancellation because the provider or a tool may already have acted. | A hold blocks automatic restart, including under H9. After operator release use the external cancellation rules. Missing evidence of completion alone cannot authorize a second call. |
| Result save or final publication | Use the actual outcome once committed. Saving past the deadline alone does not make a finished run time out. | H if a result or save is unresolved. A known failure gives F and holds unsafe replay. | A release still requires a verified checkpoint. Never silently fall back to an older snapshot. |
| Synthesis | If required and withheld, T. If invoked and successful, finish once saved. An error gives F. | H for an invoked synthesis with no known result. | Recompute withheld synthesis from saved workers. Require release before repeating an unresolved call. Keep item 7's selection rule including restored spawns. |

Preserve a known failure and external cancellation, including 130 for SIGINT and 143
for system cancellation. Today, after either interruption a planned worker with no
recorded outcome can run again from the saved plan. Completed work stays completed and
a recorded failure requires `--retry-failed`. A version 4 graph reruns unfinished nodes
after the digest check. Under H9 an unended `started` agent runs from its start with a
new execution number. Only an unended command becomes `uncertain`. Keep those rules for
external interruption. At `B` an automatic deadline could otherwise cause the same
external effect twice. As explained under “Mid-provider cancellation”, providers and
tools offer no general way to undo it. Never convert an invoked operation with an unknown
result to pending work.

#### Releasing a hold (part two)

By default an unattended run ends and reports the hold without waiting or retrying,
so the next scheduled play can start a separate run under the usual admission rules.
For scheduled runs, part two adds `resume_hold` to the saved schedule run, the
single-run response shown by `li schedule run ID --json` and the run manifest.

Report the boolean `resume_hold` in the CLI result, daemon response and run manifest.
Use the same value on the session, invocation and any checkpoint. Ordinary T has
`false` and H has `true`. A known failure keeps F even when replay is unsafe and the
field is true. Print the affected operation or write and the risk without payloads.
Refuse direct and indirect resume by default, including `--retry-failed`. No timeout,
later reply or automatic path can release a hold. Without a plan, keep item 8's
no-checkpoint report and never invent a plan to carry the field.

An operator runs `li o flow --resume RUN_OR_SESSION_ID --release-hold OPERATION`,
naming the held operation exactly as reported, including its attempt. For several holds,
require the flag once per held operation. Refuse missing, unknown or stale names
before starting work. No automatic caller may supply this flag. The daemon never
sets it on its own.

Use the identity authenticated by the entry point. For a foreground CLI release,
record the OS user running the command. Store it in the run's existing record,
with no new file or table. The local OS account is the authorization
boundary. Running the CLI against the run's state already requires write access
to its records. A release grants no additional access. If the CLI cannot open
that state for writing, refuse the release before doing any work.

On a daemon route, accept a release only from an authenticated caller with
operator permission. Refuse all other callers before doing any work. Record
the authenticated caller. Never take the operator's identity from an argument
or request field.

Before proceeding, print a warning that repeating the named operation may repeat its
external effects. Under exclusive ownership, verify the current holds and durably
record on the lineage which operations the operator released, who released them
and when. Refuse to proceed if that record cannot be confirmed. Preserve the original
outcome and hold in the history. A release applies only to the named holds on this
attempt and cannot authorize a later one.

Then resume under the same rules as after external cancellation. Keep completed
workers. A release cannot bypass checkpoint validation, the source digest check,
the execution lease, H9's command group and repair rules or a separate requirement
for `--retry-failed`.

#### Stage 1. The run's own event loop

Arm a monotonic timer on the run's loop before the first planning phase write. Cover
resume setup, calls, saves and final publication. At the first opportunity at or after
`B`, decide once to stop waiting for outstanding work and request cancellation,
leaving the effects of an unresolved call unknown and subject to a hold in part two.
Check the clock on each return too. Close the writer to late results under its lock.
Do not wait for a provider to acknowledge cancellation before deciding. Never let a late
reply, save or cleanup replace the decision or admit new work.

For a live command group, begin H3 cancellation at `B` unless its own deadline or a
cancellation did so first. Send SIGTERM, then SIGKILL after one second under the same
identity checks, pipe limits and group accounting. Keep the existing cleanup clock if
termination has begun. Do not abandon the group or extend the wait for its result.
Use H9 if launch or group identity is uncertain. Cleanup cannot lift a hold.

Write the decision using the ordinary serialized checkpoint write and terminal reports.
Keep confirmed outcomes, source digests and counters. Refuse a missing or conflicting
decision on a run known to have reached the bound. If the final write fails, report
the persistence failure and what was actually saved. Never promise a resumable
checkpoint on that path.

In part two, persist the hold in that same checkpoint before offering any recovery.
Without a plan, use the run manifest. Check the recorded holds and explicit releases
on the run and its resume chain before treating any generation as runnable.

This bounds the wait for an awaited call or save while the loop runs. It gives no
elapsed-time guarantee while the loop or writer is blocked. A synchronous replacement,
an outstanding writer holding the lock, final recording, process cleanup or a task
that resists cancellation at shutdown can delay exit. Measure decision time and exit
time separately.

A crash before the decision is durable leaves only the previously written records.
Stage 1 provides at-least-once delivery for an invoked graph call. On a graph
with no record before invocation, resume reruns a call that started but whose
result was never saved. This can repeat an external effect even when the caller
does not know whether it occurred. For each crash, only calls that had started
without a durably saved result at that instant are subject to replay, each at
most once per resume.

The same risk exists after any process termination. Stage 1 leaves that replay
window unchanged. A version 5 command group already has a `started` record and
follows H9. Operations that cannot tolerate a repeat need the durable reservation
described for stage 2.

Stage 1 adds no separate reservation or recovery entry. It cannot make an old
reader understand an optional field. Do not offer part two on a store where a
reader can bypass a hold. Test actual refusal before enabling it.

#### Process boundaries and a possible second stage

In the foreground CLI, `_run_orch_command` runs the flow in the CLI process. A
watchdog thread calling an immediate process exit would kill the caller along with the
run. It could skip the last checkpoint and leave a command group live. It also depends
on the thread being scheduled. A detached CLI launch already creates a child, but its
submitting process returns.

For a daemon launch, including flow resume, `launches._spawn_detached` uses
`spawn_and_wait` to run the CLI as a child. Killing the daemon from a watchdog would
drop unrelated work. Killing only the child has the same lost-write and live-group
risks as in the foreground. The daemon parent could supervise that child if it knew
the run's actual deadline, outstanding effects and durable result. A child exit
code alone cannot convey that information.

Open stage 2 as a separate amendment only with measurements of how often a loop or
writer blocks past a deadline, for how long and on which surface. It would consider
a parent process for the foreground CLI and the existing parent for daemon launches.
The parent could enforce an independent deadline, reserve a lineage durably before
launch and accept only a fully acknowledged checkpoint generation. It would need
a recovery entry that prevents old readers from replaying a held generation, rules
for a lost acknowledgement or supervisor restart and a reader rollout. None of
those changes is part of stage 1.

#### A command withheld before invocation on graph version 2

H9 requires a version 5 checkpoint to record `started` before a command can run. The
start hook can save that transition and return after admission closes. If the sole launch
owner still holds the execution lease and can prove it never passed the command to the
launcher, it must revoke that launch and withdraw the start. The absence of a recorded
process group alone proves nothing. A launched command may have stopped reporting
between launch and the group write.

Under the writer lock, verify the same command identity, execution number and owner.
In one synchronized replacement restore its exact pre-start entry, or remove the new
entry if none existed. Restore only the changes attributable to that start, including
the execution and repair counts, inputs, loop decision and any unissued item event.
Retain unrelated completions. The restored checkpoint is itself the record of withdrawal
once the file and its directory are both synchronized. Emit no command
result, failure or successful item event. A command withheld on its first attempt is
again unstarted. A previous failure keeps its outcome and still requires explicit
retry. A withheld repair consumes no attempt.

If proof is missing, keep H9's handling of an unended start. If withdrawal at the
bound cannot be confirmed, record the uncertainty. In part two hold replay for
operator release. Never manufacture `group_gone` or clear a genuinely uncertain
command. Keep the source digest, execution lease, retry and repair rules in H9.
The withdrawal adds no pending command status to version 5.

#### Boundary tests

Run part one alone. Use a silent call and one that keeps producing output. Check
the same cutoff across attempts and phases, the recorded cause for each earlier
limit and for `B`, and the distinct external stop. Check that standalone calls
keep their defaults. Repeat with part two and verify refusal and explicit release.
End a scheduled play with a hold. Check that the scheduler starts the next
eligible occurrence without retrying or releasing the held attempt.

Exercise every row immediately before, at and after each boundary. At `D` save a
reply with positive grace and reject the same reply with zero grace. Block one worker
as a sibling finishes. Stop the writer before replacement, lose its acknowledgement
just after replacement and block the event loop through `B`. Restart the owner and
attempt recovery through the CLI, daemon and earlier readers. For stage 1 check the
decision and actual exit times, including the absence of a bound on a blocked loop or
writer. Check one terminal outcome, no late overwrite, no duplicate effect and no
promised resume on uncertainty. Separately, crash before the hold is durable.
Check for replay without a prior record and H9 handling with a recorded command
start. Crash with two graph calls in flight and one result already saved from a
third call, then resume and count one rerun of each unfinished call and none of
the third. Test the operator boundary separately. Deny the foreground OS account
write access to the run's state and check that the CLI refuses the release before
any work, leaving the hold intact.

| Resume of a held worker | Expected behavior |
|---|---|
| Without the flag, with `--retry-failed` alone, from the daemon without an explicit release, or with a stale or wrong name | Refuse before launch. Leave the hold in place. |
| Daemon release without operator permission, then with permission, both naming a different user in the request | Refuse the first before any work. For the second, record only the authenticated operator. Never record the supplied identity. |
| With `--release-hold OPERATION` naming the current hold | Print the repeat-effect warning and record the operation, operator and time on the lineage before resuming. Keep completed siblings. Verify that the record survives restart. |
| Release write fails, or a later attempt holds the same operation | Refuse before launch. No previous release applies. |

For a command, cross `D` in its start hook, repeat during a repair and on an explicit
retry, and interrupt each side of withdrawal. Compare a real launch interrupted before
the group write. Only a proven withdrawal may restore the prior state.

## Amendment 4 (2026-11-23) — a flow can run a written graph with no planner

**Status**: Accepted (2026-11-29). Implemented by #4773, which added the graph loader,
`li o flow --graph`, `flow.submit(graph=...)` and the version 4 checkpoint writer and reader.
The checkpoint codec later moved into `lionhub` in #4785.

Issue #4542 asks for a graph of agent legs, each with a profile, a prompt and `needs`, run with "no planner, no reactive growth, and the same job record". A resume already runs a fixed plan: it rebuilds the assignments, `agent_ids` and `dep_indices` from the checkpoint and goes straight to `_build_dag` (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py`, the resume branch of `_run_flow_inner`; D5). A written graph enters at the same point. Nothing in D1-D5 or Amendments 1-3 changes.

### G1. Input

`li o flow --graph FILE` and `flow.submit(graph="<absolute path>")`. The file is UTF-8 JSON with one top-level key, `nodes`, a list of objects:

- `id`: a string, unique in the graph. It becomes the node's `agent_id`.
- `agent`: a profile name. It becomes `TaskAssignment.assignee` and is resolved by the roster `_build_dag` already uses.
- `prompt`: a non-empty string. It becomes `TaskAssignment.task`.
- `needs`: a list of ids, which may be empty. It becomes `dep_indices`, by each named node's position.
- `exit_criteria`: optional, a string, carried as a planned assignment carries it.

`play.submit` refuses a `graph` argument and names `flow.submit` in the refusal: a playbook's plan comes from its prompt.

Any other key on a node, or at the top level, is refused. The file is read under the rules of ADR-0048 Amendment 1 H2: rules 1 to 5 (an absolute path; one open with `O_NOFOLLOW` and `fstat` on that descriptor; a regular file; at most 256 KiB, a larger file refused and never truncated; UTF-8 JSON whose top level is an object, with `NaN` and the infinities refused and a name repeated inside any object refused), and rule 6 (the accepted bytes written as a new file, created exclusively with owner-only mode, its sha256, the path as given and the resolved path in the run record; the run reads only the copy). `flow.submit` and `li o flow --graph` parse with the same loader, so one file gets one answer on both paths. YAML is not accepted: it would need a second loader for repeated names, anchors and merge entries. It can come later as its own addition. There is no inline graph object (fork b). `play.submit` does not take `graph`: it refuses it and names `flow.submit`, because a playbook's plan comes from its prompt.

### G2. What `needs` gives a node

Exactly what a planned assignment's dependencies give it today, by the same code:

- The node does not start until every node it names has finished (`lionagi/operations/flow.py`, the wait on each predecessor's completion event).
- Its context gains each named node's result, keyed `<operation id>_result` (`lionagi/operations/flow.py::DependencyAwareExecutor._prepare_operation`). A named node that failed, or was skipped, contributes no result.
- Its artifact instructions name each named node's artifact directory, as "step N (<id>): <dir>/" (`_build_dag`).

Only the nodes a node names are passed to it. A node two steps up is not passed unless it is named too. A graph that wants a node to see more names more. One path reaches past `needs`, in every flow and not only a written one: a result that is a mapping carrying a `context` key is merged into the run's shared context, which every node that starts after it receives (`flow.py`, the `response_context` merge and the shared-context merge in `_prepare_operation`).

### G3. Refusals

Each refusal names the node by `id` (or by position when the id is the fault) and the rule it broke:

1. an empty `nodes` list;
2. a repeated `id`;
3. an `id` that is not a safe path component. Today `RunDir.agent_artifact_dir` refuses one through `validate_path_component` (`lionhub/src/lionhub/orchestration/runs.py`), but only when the leg is built, after the job record exists;
4. a `needs` entry that names no node, or names the node itself;
5. a cycle, naming the ids on it;
6. an `agent` that resolves to no profile;
7. more than 200 nodes. The planner path truncates a plan at 200 with a warning (`flow.py`, "truncating to 200"). A written graph is never truncated;
8. more nodes than `--max-ops`, when that is set;
9. `--graph` together with an option that makes or changes the plan or its run: `-p`, `-f`, `--resume`, `--with-synthesis`, `--bare`, or `--reactive` other than off.

On the MCP path every refusal happens in `flow.submit` before a job record or job directory exists, so a refused graph leaves nothing to clean up and nothing on `job.list`. `li o flow --graph` refuses at the same points before the first leg starts. `dry_run` runs the same checks and prints the same refusals. A graph that passes them prints through the existing dry-run plan printer, with each profile resolved, and nothing is built.

### G4. Run and resume

The planner is never called. Reactive growth is off. `_synthesize` is not run (fork a): the flow's result is each node's output, and a graph that wants a summary writes a node for it. There is no flag to turn synthesis back on.

The checkpoint holds the plan as it holds any plan. Its `config` records the run's settings, and a resume passes them back as the run's keyword arguments (D5; the `**config` call in the resume path of `flow.py`). A written graph's checkpoint config carries `with_synthesis: false` and reactive off, as any run's config carries those settings, so a resume makes no synthesis call and grows nothing. It also carries one new field, `graph`, holding `sha256` (the digest of the copy in the job directory), `path` (as given) and `resolved`. That field is what says the run is a written graph. A resume reads the plan from the checkpoint and never from the file. It hashes the copy and refuses on a mismatch with `graph.sha256`, as H2 rule 6 requires of every resume, so an edit to the file after submit reaches no run.

The checkpoint version. A written graph's checkpoint is written as version 4, and every other checkpoint stays at version 2, so nothing a released reader can resume today changes. Version 3 is not used: Amendment 2 specifies it as the journaled format, and it stays refused until that amendment is implemented, which also decides how a journaled written-graph run is versioned. Both writer values live in one module, `lionhub/src/lionhub/orchestration/flow/checkpoint_version.py`: `CHECKPOINT_VERSION = 2` stays, `GRAPH_CHECKPOINT_VERSION = 4` is added, the supported set becomes {1, 2, 4}, and the import-time assertion there covers both writer values. The other readers of a checkpoint take the set from that module, so they accept 4 with no change of their own: the run detail reader (`lionhub/src/lionhub/serve/mcp/_run_detail.py`, through `load_legacy_checkpoint_json`) and the daemon's resume service (`lionhub/src/lionhub/serve/daemon/services/run_resume.py`, through `lionhub/src/lionhub/orchestration/flow/checkpoint.py::resolve_checkpoint_target`).

Version and field agree at read, both ways, in `load_legacy_checkpoint_json`: a version 4 checkpoint whose `config` has no `graph` field refuses, and a version 1 or 2 checkpoint whose `config` carries one refuses. Without this the version would only be a label, and a hand-edited version 2 checkpoint with a `graph` field would resume with no digest check.

Older readers: 0.37.0 and 0.38.0 refuse a version 4 checkpoint by their version check, which accepts only 1 and 2. A release from before that check fails on the unknown `graph` keyword instead. Neither resumes the run.

The job record, `job.wait`, `job.output` and the terminal notice are flow's, unchanged. The model-source check in `flow.submit` counts `graph` as a source.

### G5. Limits

- `needs` orders nodes and passes results. It does not gate on success: a node runs when a node it names failed during the run, without that node's result. A node is skipped only when its edges are skipped, which happens when every node it names was skipped or failed before the run reached it (a resume of an earlier failure).
- The job's terminal status is the one flow gives today: `completed` when the run returns, changed only by an exception that leaves the run or by the timeout (`flow.py`, `_terminal_status`). A graph in which one node failed and the others ran ends `completed`, and each node's own status is in the checkpoint's `ops`. The implementation pins this with a test.
- A node's profile resolves as `agent.submit`'s does, from the op's cwd. What the project-profile trust text (#4725) decides for project profiles applies to graph nodes too.
- The topology is fixed at submit. Operator messages (D3) still steer a running node, and pause and resume (D2) still apply, but no node is added.
- A profile is resolved at submit for the refusal and again when its leg starts. A profile edited between the two runs as edited.
- This is not a 1.0 condition. It is additive.

### G6. Tests the implementation carries

- Each refusal in G3 on the MCP path, asserting no job directory and no job record exist after it, the unsafe id and the 201-node graph included.
- `dry_run` prints the same refusal text as a real submit for each G3 case, and the resolved plan for a valid graph.
- One file gets the same answer from `flow.submit` and `li o flow --graph`, a repeated name included.
- A three-node graph (a, b needs a, c needs b) runs with no planner call, and c's context holds b's result and not a's.
- A node whose named dependency failed during the run starts without that result, and the job ends `completed` with the failed node's status in the checkpoint.
- No synthesis call is made under `--graph`, and none on its resume.
- A resume after an interruption runs the remaining nodes from the checkpoint after the graph file has been changed on disk. A resume whose copy no longer matches `graph.sha256` refuses.
- A written graph's checkpoint is version 4. A planned run's checkpoint stays version 2.
- A version 4 checkpoint with no `graph` field refuses, and so do a version 2 and a version 1 checkpoint that carry one. A version 3 checkpoint refuses with or without one.
- The run detail reader returns detail for a version 4 checkpoint with its `graph` field, not `unsupported_checkpoint_version`.
- The import-time assertion fails when either writer value is outside the supported set.
- An unknown key on a node, and at the top level, is refused.

## Amendment 5 (2026-12-02): a written graph node waits on a node that completed

**Status**: Accepted (2026-12-02).

Serves #5209 row L01: "A dependent node stays unexecuted when any required predecessor fails. The
terminal result names each skipped node and the failed predecessor."

ADR-0023 Amendment 1 closes the edge from a failed predecessor in the executor that runs a written
graph. This replaces the second and third sentences of the first G5 bullet ("It does not gate on
success: ... a resume of an earlier failure"), the whole second G5 bullet ("The job's terminal
status is the one flow gives today: ... The implementation pins this with a test.") and the fifth
G6 bullet.

- `needs` orders nodes, passes results and gates on failure. A node runs when at least one node it
  names completed, without the result of any named node that failed. A node none of whose named
  nodes completed is skipped: its result has reason code `upstream_failed` and names the failed
  nodes it traces back to, and it is not written to the checkpoint's `ops`. On a join that runs on
  any open path, a predecessor whose sibling path is open is not required; a node with no open
  path is.
- A graph in which a node failed ends `failed`, where the replaced G5 bullet said `completed`. The
  run names each failed node in its failed-operation evidence
  (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_execute_dag`), and the run's teardown
  turns a `completed` run that carries such evidence into `failed` with reason
  `run.failed.exception` and a summary naming the failed nodes
  (`lionhub/src/lionhub/orchestration/runs.py`, the node-failure backstop). That is the status flow
  returns and the run's record carries. A run whose record was never started has no teardown to
  read that evidence and stays `completed`. Each node's own status is in the checkpoint's `ops`,
  and a resume of that checkpoint still refuses unless `--retry-failed` is passed (D5).
- The fifth G6 bullet becomes: a node whose only named dependency failed during the run does not
  run, is absent from the checkpoint's `ops` and is skipped with reason code `upstream_failed`
  naming that dependency, and the job ends `failed` naming the failed node, whose status is in
  the checkpoint.

## Amendment 6 (2026-12-06): written graph version 2, composition, commands and bounded repair

**Status**: Accepted (2026-12-06).

Serves #5209 rows L09 (a parent invokes a separately written child and consumes its output), L10
(a child graph over a list of items with dependencies between items), L11 (an approved command
reports its exit status and bounded output, and a command over its deadline ends with a timeout),
L12 (a bounded repair loop behind a check), L13 (a workspace per child instance and a named list of
what it kept), L14 (a nested run resumes at its first unfinished node), L17 (model, effort and
workload per node) and L19 (one terminal notice per item and a manifest of every item).

Nothing in D1-D5 or Amendments 1-5 changes for a file without `version`. Such a file is read by
the Amendment 4 loader, gets the G3 refusals, runs with the Amendment 5 join and writes a version 4
checkpoint, exactly as now. Everything below applies only to a file whose top level holds
`"version": 2`.

### H1. The version 2 file

The file is read under the same ADR-0048 Amendment 1 H2 rules 1-6 as Amendment 4. Its top level
holds exactly `version` (the integer 2), `nodes` and, optionally, `output`: the id of one node whose
result is the graph's result. A file that another file invokes must declare `output`, and every
node of that file must be the output node or one it depends on, so no work of a child is left
running after its result is taken. `version: 1` is refused, since it was an unknown key before.

Every node holds `id`, `needs` and exactly one of `agent`, `command` or `flow`; the one present is
the node's kind, and a node with none or more than one is refused. `prompt` (required),
`exit_criteria`, `model`, `effort` and `workload` belong to an agent node only. A key of another
kind, or any key not listed in H1-H5, is refused. Ids are local to their file.

### H2. What `needs` means in version 2

In a version 2 file `needs` is an all-success prerequisite. A node starts when every node it names
has completed, and a node one of whose named nodes failed, was cancelled, was skipped or is
`uncertain` (H9) does not start: it is skipped with reason code `upstream_failed`, naming the
failed nodes it traces back to,
as Amendment 5 names them. This differs from Amendment 5 on purpose. The executor's join runs a node
on any open incoming path
(`lionagi/operations/flow.py::DependencyAwareExecutor._check_edge_conditions`), which L10's
"an item with an unmet prerequisite cannot start" does not allow.

A node receives the results of the nodes it names, as G2 says, and its scope's `inputs`: a command
in `FLOW_INPUT_FILE` (H3), an agent node in its context under the key `inputs`, beside the
`<id>_result` keys G2 gives. The shared-context merge of a
result that is a dict carrying `context` does not apply in version 2: such a result is ordinary
data, received only by the nodes that name it. Each child scope has its own data, so siblings do
not see each other's results by the order they finished in.

A failed node keeps its full result in the run's record. Today a failed operation's result is
replaced by an error mapping (`lionagi/operations/flow.py::DependencyAwareExecutor`, the `FAILED`
branch of its execution); a command's failure envelope (H3) and a child's outcome list (H4) are kept
instead.

### H3. Command nodes

`command` is an object: `argv`, a non-empty list of literal strings, and `deadline_seconds`, an
integer from 1 to 3600. There is no shell, no string form, no environment field, no cwd field and
no substitution of any kind: `$`, braces, quotes and backticks in an argument are passed as they
are.

Approval is the host's, never the graph's. The global settings file (`~/.lionagi/settings.yaml`,
never a project file) lists `flow_commands`, each entry an `argv` whose first element is an
absolute path, an optional `network: true`, an optional `max_deadline_seconds` and an optional
`env`, a map of variable names to literal strings that the host sets for that command. A node's
`argv` must equal one entry's `argv` exactly, and its deadline must not exceed that entry's
maximum; the graph itself still sets no variable. At submit the executable must resolve to a
regular file, and the plan records its resolved path and the sha256 of its content. Before every
launch, a resume's included, the path is resolved and the file hashed again; a different path or
digest fails the node with reason `command.changed` and the command does not start. Where the
executable lives and who can write it are the host's choice when it approves the entry, so a
toolchain under the user's home is as usable as a program under `/usr/bin`.

The plan records the matched entry whole (`argv`, `network`, `max_deadline_seconds`, `env`)
beside the executable's path and digest, and every launch uses that record. The settings file is
read again before each launch only to withdraw: when it no longer holds an entry equal to the
recorded one, the node fails with reason `command.withdrawn` and does not start. A change to the
settings file during the run, by an agent node or anything else, never widens what a command may
do. The scheduler's
`LIONAGI_SCHEDULER_COMMAND_ALLOWLIST` is not this approval: it holds bare names resolved through
`PATH`
(`lionhub/src/lionhub/orchestration/schedule/action_validation.py::_validate_command_allowlisted`).
An approved argv that runs code from the workspace (a test runner, an interpreter with a script)
approves running that code.

A command reads its data from one read-only JSON file whose path is in `FLOW_INPUT_FILE`:
`{"inputs": <the scope's inputs>, "results": {<node id>: <result>}}` for the nodes it names. Each
execution gets a fresh input file outside every write root of the command, and a fresh owner-only
`HOME` and `TMPDIR`. Its environment is built, never inherited:
`PATH` set to `/usr/bin:/bin:/usr/sbin:/sbin`, a locale, a private `HOME` and `TMPDIR`,
`FLOW_INPUT_FILE` and `FLOW_OUTPUT_DIR`, then the entry's `env`, which may replace `PATH` and the
locale and add variables. lionagi then adds `LIONAGI_INTERNAL_PROCESS_GROUP_TOKEN`, its only
variable of its own, a token for that execution by which it tells the command's processes from any
other before it signals what is left of the group. An entry whose `env` names `HOME`, `TMPDIR`,
`FLOW_INPUT_FILE`, `FLOW_OUTPUT_DIR` or `LIONAGI_INTERNAL_PROCESS_GROUP_TOKEN` is refused. No
variable of the flow's own environment reaches it, so no
credential, `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR` or loader variable
does unless the host wrote it into the entry.

It runs under the macOS Seatbelt policy lionagi builds for API tools
(`lionhub/src/lionhub/tools/_seatbelt.py::SeatbeltPolicy`): writes only under its scope's
workspace (H6), its own output directory and its private temporary directory, network only for
an entry with `network: true`, and no read of any sign-in path a confined child may not read
(`lionhub/src/lionhub/agent/child_sandbox.py::_subscription_account_credentials` names them, and
the policy's `deny_read` takes them). On a host where that policy cannot be built a command node
is refused at submit.

Its working directory is its scope's workspace (H6). It starts in a new session and is ended as the
scheduler ends a command
(`lionhub/src/lionhub/orchestration/scheduler/subprocess.py::spawn_and_wait` and `GroupEnd`): at the
deadline or on cancellation the process group gets SIGTERM, then SIGKILL after one second. Both
pipes are drained at once; each stream keeps its last 65,536 bytes, and `stdout_omitted` and
`stderr_omitted` count the bytes read before them. Once the leader has exited or the
group has been ended, the pipes are read for at most one more second and then closed; a stream
still open then is reported cut. A process that left the group with a pipe open therefore holds
the node at most one second past its end. The command's only open descriptors are standard input
from `/dev/null` and the two pipes: the lease file and every other descriptor of the run are
opened close-on-exec. The process group id, the leader's pid and the leader's start time as the
operating system reports it are known only once the command has started, so they are written to
the node's entry in the write after its `started` transition, before the command's output is read.
A run that ends between those two writes leaves the node `started` with no group recorded (H9).

The result is a mapping: `status` (`completed`, `failed`, `timed_out` or `uncertain`), `exit_code`
and `signal` (each an integer or null), `elapsed_seconds`, `deadline_seconds`, `stdout` and
`stderr` (base64 of the kept bytes), `stdout_omitted` and `stderr_omitted` (bytes read and not
kept), `stdout_cut` and `stderr_cut`, and `group_gone`: true only when no process holds the group
id, false when the group was ended and still had members, and null when a resume could not look:
no group was recorded, or a live process holds the recorded id and cannot be shown to be the
command's (H9). Exit 0
completes the node; any
other exit, a signal, a timeout or a launch failure fails it, and the result is kept (H2).

### H4. Flow nodes: one child or one child per item

`flow` is the absolute path of another version 2 file. With `inputs`, an object, the child runs once
with those inputs. With `items`, a list of objects each holding `id`, `needs` (ids of other items in
the same list) and `inputs`, the child runs once per item. `inputs` and `items` are exclusive; with
neither the child runs once with empty inputs. An empty `items` list completes with no runs. Item
`needs` are all-success, as in H2: an item whose prerequisite failed does not start, and items that
do not depend on it go on. An item that needs another item only waits for it; it does not receive
that item's output, and one that needs a repaired item waits for that item's loop node (H5).
`inputs`, `items`, `seed` (H6) and `remediate` (H5) belong to a flow node only.

Every child file is read and copied at submit under ADR-0048 Amendment 1 H2 rule 6, each with its
own sha256, path as
given and resolved path in the run record; the run and its resume read only the copies. A file
included again by itself, directly or through another file, is refused. Nesting is at most 8 deep.
The child runs inside the parent's executor and checkpoint as a scope of its own; it is not a
separate job.

A flow node's result is a mapping from item id (`"_"` for a single run) to that run's status,
reason, output node result or null, the failed nodes it traces back to, its artifacts and its
workspace state (H6). The flow node completes when every item completed and fails otherwise, and
its result is kept either way (H2).

Items are literal. They cannot come from a file given at submit or from an earlier node's result:
the number of runs, their ids and their dependencies are fixed at submit.

### H5. Bounded repair

A flow node may carry `remediate`: `{"flow": <absolute path>, "max_attempts": N}`, N a positive
integer, and optionally `"reject_exit_codes"`, a non-empty list of integers from 1 to 255
(default `[1]`). The checked child's `output` must be a command node, and its exit status is the
verdict: 0 passes, a listed code rejects, and anything else (another code, a signal, a timeout, a
launch failure, `uncertain`) is a check error that ends the loop as a failure. A test runner that
exits 101 or 2 on a failing test is usable by listing that code. A rejection is the check's
verdict, read by the loop: it does not fail the flow node and skips nothing under H2. With `items`,
each item runs its own loop, and exhaustion or failure is that item's.

The run is the check G0, then at most N pairs of a repair run R1..RN and a check G1..GN, all
reserved at submit. G0 passing starts no repair. A check that rejects starts the next repair, which
must complete before its check starts; a repair that fails ends the loop as a failure. A check that
passes ends the loop as completed and marks every later phase `not_selected`. A check error leaves
every later phase `pending`: its nodes are skipped with reason code `upstream_failed` (H2), and
`pending` is the phase's state in the trace, so both words describe the same phases. When GN
rejects, the item fails with reason `loop.exhausted`, `max_attempts`, `repairs_started` and every
check's result.
With N = 2 and every check rejecting, exactly two repairs run and the result reports exhaustion,
which is how this amendment reads L12's first check ("a gate failing twice" cannot also show that
two repairs were used up: the second repair still needs its check). A rejected check that a later
pass follows stays in the trace and does not fail the node.

The repairs and checks of one item share that item's workspace, so a repair's change is what the
next check reads. Each check runs with the item's inputs. Repair Rk runs with the inputs
`{"item": <the item's inputs>, "attempt": k, "max_attempts": N, "check": <the result of check
G(k-1)>}`, so it receives the rejecting check's exit status and kept output. Rk's `check` input is
read from the checkpoint when Rk starts and written with its `started` transition, so a repair
that runs again receives the same bytes. A check's output command that rejected is recorded
`completed` with its H3 result whole: the rejection is the check's verdict, not a failure of the
node. When GN rejects, the item's failed list names GN's output node.

Every phase works in the item's workspace. A flow node inside the checked or the repair file gives
each of its own items the scope `<item scope>/<phase>.<node id>/<item id>`, so the same flow node
run in two phases never shares an item scope between them.

Two nodes of the item's own carry the loop beside its phases:

- Selector `select-R<k>` needs the output node of check G(k-1) and reads that check's result from
  the checkpoint. It is a gate: after a pass it rejects with reason code `not_selected`, so Rk and
  every later phase are skipped under that code; after a rejection under the loop's codes it lets
  Rk start. On any other recorded result, or none, it fails, so Rk and every later phase are
  skipped and read `pending`: a repair changes the workspace, so it starts only on a rejection the
  selector read. The nodes of Rk that need nothing in their file need it.
- The loop node `loop` needs what the item waits for and every node of the loop, and runs once
  each of them has ended, whatever it ended with (operation metadata `runs_on_any_outcome`, read
  by `lionagi/operations/flow.py::DependencyAwareExecutor._check_edge_conditions`). It is the
  only place the item's status, reason, output, failed list and trace are computed: the flow
  node's report takes the item's row from its result, and an item that needs this one waits for
  it (H4). The trace holds `max_attempts`, `repairs_started` (the repairs any node of which
  started) and, for each phase, its state (`passed`, `rejected` or `error` for a check,
  `completed` or `failed` for a repair, `not_selected`, `pending`), its attempt, the highest
  execution number its nodes recorded and, for a check that ended, its result. A loop whose first
  check never started, because what the item waits for did not complete, is skipped
  `upstream_failed`. The loop node completes when the item completed and fails otherwise, its
  result kept (H2).

Neither has a worker, an output directory or artifacts, and neither is ever named in a failed
list. Their ids sit beside the phase segments `G<k>` and `R<k>` in the item's scope, where no node
of a file can be, so they cannot collide with one.

### H6. Workspaces and artifacts

Each scope gets a fresh directory owned by the run with owner-only mode under the run directory:
the top-level graph one, and each run of a child (each item, or the single run) its own. Each node
of a scope gets its own output directory. Two items never share a workspace, so each reads back
its own file at the same relative path. The workspace's device and inode are recorded when it is
made; a node about to start in a workspace whose identity differs fails its item with reason
`workspace.replaced`. An agent node's working directory is its scope's workspace, and its context
names its output directory under the key `output_dir`.

A workspace starts empty unless its flow node names a `seed`: the absolute path of a directory
whose contents are copied into each of that node's item workspaces when the workspace is made,
before any node of it starts, so every check and repair of an item works on one tree. At submit
the seed is walked without following links and refused unless every entry is a directory or a
regular file with one link; its files are listed with size and sha256, at most 16,384 files and
1 GiB. Its size times the number of item workspaces it seeds may not exceed
`max_seed_total_bytes`, a host setting in `~/.lionagi/settings.yaml` (default 8 GiB), since a run
removes no workspace; the refusal shows the multiplication. The copy reads each file through a
descriptor opened without following links and checks it
against that list; a difference fails the item with reason `seed.changed`. A seed is chosen over
a first node that copies files in because the checked child runs again for every check, so such a
node would overwrite each repair's change unless every setup were written to be idempotent.
Every run of the graph, a resume included, keeps the listing in its own run directory as
`seed-listings/<sha256>.json`, named by the sha256 of its bytes and created exclusively with
owner-only mode, and the flow node's plan entry carries the seed's path and that sha256 instead of
the listing. A resume reads the listing from the directory of the run it resumes and is refused
when it is missing, does not match that sha256 or lists another seed.

Workspaces are
never deleted by the run: every item reports `workspace: retained, cleanup: not_requested`, and an
item that never started reports `workspace: not_created`. No git worktree or cleanup option is
provided. A workspace lives in the run directory, `<LIONAGI_HOME>/runs/<run id>`
(`lionagi/_paths.py::RUNS_ROOT`), and goes only when that directory is removed. No lionagi command
removes a run directory today (`li state prune` deletes database rows only), so removing one is the
user's own act.

After a node ends, the supervisor copies each regular file of its output directory into the run's
artifact store, outside every child's write roots, recording its path, size and sha256 and the node
that made it, before any dependent starts. Artifacts come from output directories only; a file
left in the workspace is not one, and neither is an agent node's response file: the run writes
the response into the node's output directory after the graph ends, named for the last segment
of the node's id (`w.md` for `F/x/w`), so collection skips that name after checking it like any
other entry, and a node run again on resume, which finds the earlier run's response file there,
lists the same artifacts. A command node's output directory is its own, so a file of that name
there is an artifact. The run never writes through what a node left under the response file's
name: it creates a new owner-only file in the directory, exclusively and without following a link,
and renames it over the name, so a link there is replaced and a FIFO is never opened. It reaches
that directory from the run's artifact directory one segment of the node's id at a time, each
opened from the one above without following a link, so a segment a node replaced with a link or a
file is refused, never followed. A response that cannot be put in place is logged, and the run
goes on.
Collection is flat: a subdirectory, a symlink, a device, a FIFO,
a socket or a file with more than one link is not copied and fails the node with reason
`artifact.collection`, its result kept beside the reason; a node whose own work failed keeps its
own reason, and what it left is still listed. Each file is opened without following links and
without blocking, checked on the open descriptor (a regular file with one link) and read from
that descriptor. Every node of a version 2 file is collected, one outside any item too, and such
a node's artifacts are listed on its checkpoint entry only. The limits, 1,024 files and 256 MiB,
hold per item for the nodes of an item and per node for a node outside any item; past them the
node fails with `artifact.limit`, and its item's manifest row, or its own entry, says the list is
incomplete. The limits count each node's latest execution: a node run again on resume collects
into a new execution directory and the store keeps the earlier ones, so the store can hold more
than the limits for one item across its executions.

Agent nodes keep the containment their profile gives them. A profile that declares `read_roots` or
`read_only` is refused when its worker is built, as today
(`lionhub/src/lionhub/serve/cli/orchestrate/_orchestration.py::build_worker_branch`); in a version 2
file that refusal moves to submit. A profile or node setting whose worker can write only its working
directory cannot be an agent node in a version 2 file, because the node's output directory is
outside that directory; it is refused at submit too.

### H7. Model, effort and workload per node

An agent node may set `model`, `effort` and `workload`. The node's value comes first in the one
order that #5412 set
(`lionhub/src/lionhub/serve/cli/orchestrate/_orchestration.py::_resolve_worker_model_spec` and
`_worker_effort_sources`): node, then the run's worker routing, the pack role, the profile and the
orchestration default. An effort suffix on the node's model counts as the node's effort unless the
node also sets `effort`. A node value never widens the profile's account, tool or sandbox limits,
and a profile cannot refuse one (H11). A worker is confined light when its profile's workload
or its node's is light, and heavy otherwise: a node that lowers a heavy profile to light counts
as light and is confined light, and a node that raises a light profile to heavy counts as heavy
and stays confined light. A node that sets `confinement` is refused.
A model the node names and the account is known not to serve is refused at submit; one whose
availability is unknown is recorded as unknown, and a node that names no model records that its
model was not checked. The checkpoint and the node's status record the requested, resolved and sent
model, effort, workload and confinement and which layer gave each.

### H8. Notices and the manifest

Every item of a flow node gets exactly one terminal event per execution, failed, cancelled and
skipped items included, written to the checkpoint with the item's terminal state. Its payload is
the run's terminal notice payload
(`lionhub/src/lionhub/state/lifecycle/notify_settings.py::build_terminal_notice_payload`) with an
`item` member: the scope path, the item id, the execution number, the manifest revision and a stable
event id. The caller's `correlation_id` is kept as given. Nothing in a graph names a recipient or a
notifier command. A `li o flow --graph` run has no notifier: its events are written to the
checkpoint's event outbox as `not_configured` and none is sent.

A run with a notifier sends each event through it, by a second sender built from the same resolved
adapter as the run's own terminal notice and kept out of the run's terminal-callback registry, since
an item is not a terminal entity of the run. An exec adapter gets the event's payload on stdin,
which carries the event id as `item.event_id`; a `--notify` adapter also finds the id in its
environment as `LIONAGI_NOTIFY_EVENT_ID`, beside the payload, status and invocation id the run's own
notice gives it. An event is recorded `pending` and sent without holding its flow node. The events
a flow node's controller writes, or a resume sends again, are sent at the same time, one adapter
process per event. A send is tried at most 3 times, pausing 1 s after the first failed attempt and
4 s after the second, every attempt under the same event id; a receiver that must not act twice
deduplicates on it. An attempt is delivered when the adapter exits 0, and fails when it exits
otherwise, outlives its 10 s budget or cannot be started. The checkpoint records `delivered` with
the attempts it took, or `failed` with the attempts and the last attempt's reason and exit code. A
failed delivery changes no item's or run's status. A python adapter is never called for an item
event: each event is recorded `not_sent`, reason `item_delivery_needs_exec_adapter`, and a run
with items and a python adapter is warned once when it starts.

Before its own terminal notice the run waits for its item events' sends for at most 35 s, the 3
attempts' 10 s budgets and the two pauses
(`lionhub/src/lionhub/serve/cli/orchestrate/_item_notify.py::ITEM_DELIVERY_WAIT_SECONDS`). A send
still running then is ended with its adapter's process group, and a run cut short ends its sends
at once. An event whose send was ended this way, or by a cancellation during the wait, keeps the
record last written, never `delivered`. A cancelled run writes each item it cut, one with a node
started and not ended, as `cancelled`, with its event under that execution's own number; an item
none of whose nodes started is left as it was.

A resume whose notifier sends, before any node starts, sends every event in the outbox not
recorded `delivered`, whatever it was recorded as (`not_configured`, `not_sent`, `pending` or
`failed`), each under its own id, and waits for those sends as above, so a cancelled item's event
goes out before the item's next execution starts. A resume with no notifier, or a python adapter,
changes no record. A resume makes no new event for an execution that has one. An item's first
execution is its nodes' latest execution. After that, an item whose nodes are at the executions its
latest event recorded is still in that execution, and one with a node run since is in the next, or
in its nodes' latest when that is higher, so each run of an item gets its own event even when a
node run again leaves the item's latest node number where it was.

The run directory holds `child-flows.json` (`schema_version` 1), rewritten atomically after each
item's state changes, with every item listed from the start as `pending`. Each row has the scope
path, item id, execution number, status and reason, output or null, the failed nodes it traces back
to, its artifacts with size and sha256, its workspace state and, for a repaired item, the loop
trace. The file is a view of the checkpoint and is rebuilt from it when its write fails.

### H9. Checkpoint version 5 and resume

A version 2 file writes checkpoint version 5, whatever kinds of node it holds. The supported set in
`lionhub/src/lionhub/orchestration/flow/checkpoint_version.py` becomes {1, 2, 4, 5}; the reader
refuses a version 5 checkpoint without the version 2 graph record and a version 4 checkpoint with
one. Releases that read only {1, 2, 4} refuse version 5 by their version check.

The checkpoint is one file for the whole run. It names the copied sources, each as its path as
given, its resolved path and its sha256. Each source is copied once into the run directory under
its sha256, created exclusively with owner-only mode; a resume reads only those copies, hashes
each again and refuses on a mismatch or a missing copy. The checkpoint holds the expanded plan
with a stable identity for every node (parent scope, flow node id, item id, phase, local id), the
settings each agent node resolved, every node's outcome, the loop decisions and counters, each
item's workspace and artifacts, and the event outbox. A node's `started` transition
is written before the node starts, whether it is an agent node, a command or a repair or check
phase, and its end is written before any dependent of it starts. The writer replaces the file
whole, as `lionhub/src/lionhub/orchestration/flow/checkpoint.py::CheckpointWriter` does now, and
fsyncs the file and its directory before the node or the dependent is released. Writes are
serialized: each transition changes the one in-memory record and the whole record is written
under the writer's own lock, as `CheckpointWriter._write_locked` is called now, so two items that
end together cannot lose either transition.

A resume reads the plan and the copies, never the original files. It restores every completed
node's result into its scope and starts the first unfinished nodes, which receive the same results
they would have received uninterrupted. An agent node found `started` and not ended runs again
from its start, with a new execution number; nothing of the interrupted attempt is reused. For a
command found `started` and not ended, the resume first ends the process group recorded with that
transition (SIGTERM, then SIGKILL after one second), and only when a live process has the recorded
leader pid and the recorded start time: by the time of a resume a group id can belong to an
unrelated group (after a reboot, a long gap or reuse of the id). When that cannot be shown, nothing
is signalled, and the result's `group_gone` is true when no live process holds the recorded group
id and null when one does; with no group recorded it is null. Either way the command is then
recorded `uncertain`. An `uncertain` command blocks its dependents as a failure does (H2), is a
check error in a repair loop (H5), fails its item and writes the item's terminal event (H8).

`--retry-failed` reruns, with a new execution number for each item it reopens, the nodes that ended
`failed` or `timed_out` outside a repair loop, an `uncertain` command whose `group_gone` is true,
and the nodes skipped because of them. An `uncertain` command whose `group_gone` is null or false
is not reopened, since a copy may still be running; it stays `uncertain` and its dependents stay
skipped. Every resume looks at the recorded group again: when no live process holds the recorded
group id, `group_gone` becomes true and the command can be reopened. The refusal names the node
and the group id and says this. Inside a repair loop it reruns only a check that ended in error;
the loop goes on from that check's verdict, with the repairs already started still counted. A loop
that ended `loop.exhausted` or on a failed repair is final: `--retry-failed` does not reopen it,
leaves its repairs and its loop node as they ended and warns once for the item. A check that
rejected gave a verdict and is never rerun. `--retry-failed` never reopens a `not_selected` phase,
never resets the repair count and never reruns a repair that ended `failed`, `timed_out` or
`uncertain`.

A repair interrupted while it ran has not ended. An agent repair found `started` runs again as
any agent node does (above), as the same attempt k and with the inputs written at its start;
`repairs_started` does not grow. A command repair found `started` is recorded `uncertain` as any
command is, and that ends its loop as a failed repair.

The execution lease is an exclusive, non-blocking `flock` on a lock file in the run directory,
taken before a run or a resume writes anything and held for the life of its process, as an engine
checkpoint holds its lock
(`lionhub/src/lionhub/orchestration/engines/checkpoint.py::StageCheckpoint._take_lock`). A second
run or resume of the same run is refused while it is held. The operating system releases it when
the holding process ends, however it ends, so a crashed run never blocks its own resume and there
is no stale lease to clear.

### H10. Refusals

Each names the rule, the file and the node or item. On the MCP path all happen in `flow.submit`
before a job record exists, `li o flow --graph` refuses at the same points before any leg starts,
and `dry_run` prints the same text.

1. A file without `version`: the G3 refusals, unchanged.
2. Version and shape: `version` other than the integer 2; an unknown key; a key of another kind; a
   node with no kind or two; malformed `inputs`, `items`, `output` or `remediate`.
3. Sources: an ADR-0048 Amendment 1 H2 refusal for any file; a child without `version: 2` or
   without `output`; an
   include cycle; nesting deeper than 8; more than 200 distinct files or 4 MiB of them.
4. Graph: an empty `nodes`; a repeated or unsafe id; an unknown, self or cyclic need in a file or
   among items; work in a child that the output node does not depend on.
5. Size: more than 200 expanded nodes in all, every item, phase and scope controller counted, or
   more than `--max-ops`. The refusal shows the multiplication. Nothing is truncated. A flow node
   counts one for its controller plus, for each of its runs, the nodes its file expands to: two
   nodes beside a flow node whose two-node file runs as three items count 2 + 1 + 3 × 2 = 9. With
   `remediate`, each run counts (N + 1) × the checked file's nodes + N × the repair file's nodes +
   N selectors + 1 loop node: a one-node check and a one-node repair with N = 2, run once, count
   1 + (3 × 1 + 2 × 1 + 2 + 1) = 9.
6. Agent nodes: a profile that resolves to nothing from the op's cwd; a model the node names and
   the account is known not to serve; an effort or workload the provider does not take; a
   `confinement` key; `read_roots` or `read_only`; a worker that can write only its working
   directory (H6).
7. Command nodes: an argv no `flow_commands` entry equals; an executable that is not absolute or
   not a regular file; an entry whose `env` is not a map of strings or names a variable H3 reserves;
   a missing or out-of-range deadline; a host that cannot build the Seatbelt policy.
8. Repair: a checked child whose output is not a command node; `max_attempts` not a positive
   integer; `reject_exit_codes` empty or holding anything but integers from 1 to 255.
9. Flags: the G3 item 9 flags, unchanged.

10. Seeds: a `seed` that is not an absolute path to a directory; an entry that is not a directory
    or a regular file with one link; more than 16,384 files or 1 GiB; its bytes times the number of
    item workspaces it seeds over `max_seed_total_bytes`, the refusal showing the multiplication.

A timeout, a cancellation, a launch failure, an executable changed since submit
(`command.changed`), an approval withdrawn since submit (`command.withdrawn`), a replaced workspace
(`workspace.replaced`), a seed changed since submit (`seed.changed`), an artifact collection
failure (`artifact.collection`) and an uncertain command are run outcomes. They are recorded on the
node; they cannot be refused before the record exists.

### H11. What this does not promise

- A process that leaves the command's process group (`setsid`) is outside it and is not ended or
  seen; `group_gone` speaks for the group only.
- Seatbelt is the only command sandbox; other hosts refuse command nodes.
- A command may read any file the user can read apart from the sign-in paths H3 denies; the policy
  bounds its writes, its network and those reads only.
- Items and topology are fixed at submit. A runtime list of items is a separate decision.
- A notice is written once per item execution. Delivery to a receiver is at least once for an
  event recorded `delivered`; one left `pending` or `failed` is sent again only by a resume.
- A command's own side effects are not undone or deduplicated by a resume.
- A repair run again after an interruption works on the workspace the interrupted attempt left;
  nothing that attempt changed is undone.
- Workspaces are kept; deleting them is not part of this amendment.
- The executable is checked by path and digest before each launch, and the resolved path that
  check read is the path launched. A file put at that path in the moment between the check and
  the exec still runs.
- A command runs under its resolved path, so a program that reads its behaviour from the name it
  was started under (a virtual environment's `python` link, a multi-call binary) does not see the
  approved name; approve a wrapper script instead.
- Items are kept apart by their working directories. An agent node whose profile runs without a
  filesystem sandbox can write outside its workspace, into another item's included.
- A profile cannot refuse a node's `model`, `effort` or `workload` (H7). A node at light also
  confines its worker light; a node at heavy moves only the admission class, so a light profile's
  sandbox stays. A profile that holds its model against a node is a separate decision.

### H12. Tests the implementation carries

- Every Amendment 4 G6 test passes unchanged on a file without `version`, and its checkpoint stays
  version 4.
- Each H10 refusal on the MCP path leaves no job record or directory, and `dry_run` and
  `li o flow --graph` give the same text.
- L09: a parent runs a child with inputs and receives its output; a failing child node is named in
  the parent's result and the dependent of the flow node is skipped.
- L10: three items give three distinguishable results; with item c needing a and b, a failing and b
  completing, c never starts while an independent item d completes.
- L11: exit 0 and exit 3 keep their code and both streams; output past the cap reports the omitted
  bytes; a command that sleeps past its deadline ends `timed_out`; one that ignores SIGTERM is
  killed. An argument holding `$HOME`, backticks or `;` reaches the program unchanged. A variable
  set in the flow's environment, a credential and `GIT_DIR` included, is absent in the command.
- L12: N = 2 with every check rejecting runs R1 and R2 and fails `loop.exhausted`, naming G2's
  output node; G1 passing runs no R2; G0 passing runs no repair; exit 2 on a check and a failed
  repair end the loop as failures. Each repair receives its attempt and the result of the check
  before it, as written with its start. The item's row on the flow node's report is its loop
  node's result, and a selector's rejection is not a gate rejection of the run. An item that needs
  a repaired item starts once that item's check passes, at once or after a repair, and is skipped
  `upstream_failed` when that item's loop is exhausted.
- L12 end to end, with no stubbed exit code: a seed holds a failing test file; the host approves an
  interpreter running it in the item workspace; G0 runs the test and it fails; R1 is a command
  that edits that file; G1 runs the same test and it passes, and the node completes with one
  repair. R1's inputs carry `attempt` 1 and G0's result. A check whose runner exits 101, with
  `reject_exit_codes: [101]`, starts a repair; without it, the loop ends on a check error.
- `--retry-failed`: a check error is rerun and the loop goes on; an exhausted loop and a loop
  ended by a failed repair are not reopened, with one warning for the item; a command repair
  interrupted while it ran is recorded `uncertain` and its loop is not reopened. An agent repair
  interrupted while it ran runs again as the same attempt with the inputs written at its start,
  and `repairs_started` stays 1.
- L13: two concurrent items write different content to `out.txt` and each reads its own back; each
  item's manifest row lists its artifacts with sha256 and `cleanup: not_requested`.
- L14: a run stopped after R1 and resumed twice runs G1 once and never R1 again; a resumed node
  receives the results it would have received uninterrupted.
- The lease: a run whose process is killed while it holds the lease resumes at once, with nothing
  cleared by hand; a second resume while the first holds the lease is refused.
- Checkpoint order: a run killed after an agent node's `started` write and before its end resumes
  that node with a new execution number; two items whose ends are written at once both appear in
  the checkpoint.
- `command.changed`: an executable replaced between submit and launch fails its node and does not
  start. An entry's `env` reaches the command, and its `PATH` finds a program outside `/usr/bin`.
- L17: two nodes with different `model` and `effort` send different values to the provider, and the
  status shows what each sent.
- L19: every item, a failed and a skipped one included, has one event and one manifest row; a
  resume makes no new event for a finished item.
- L19 delivery: a resume sends again, under the same id, only an event not recorded as delivered;
  a failed delivery changes no status; an item a cancellation cut is written `cancelled`, and its
  event is sent before the item runs again.
- Commands at the edges: a run killed while a command runs is resumed with that group ended and
  the command `uncertain`, its dependents skipped and its item's event written; a recorded group
  id that now belongs to another live process is not signalled, and the command is recorded
  `uncertain` with `group_gone` null; `--retry-failed` does not reopen an `uncertain` command whose
  recorded group id a live process still holds, and its refusal names the node and the group id;
  the same checkpoint resumed once that process has ended reopens it; looking at the recorded
  group again never signals it; a process that
  leaves the group holding a pipe does not hold the node more than one second past its end, and
  the stream is reported cut; a command reading a sign-in file is denied; an entry removed from
  the settings file before launch fails its node `command.withdrawn`.
- Workspaces: an agent node runs in its scope's workspace; a subdirectory, a symlink or a
  hard-linked file in an output directory fails the collection; a seed file changed after submit
  fails its item `seed.changed`; a seed whose bytes times its items exceed `max_seed_total_bytes`
  is refused with the multiplication shown.
- A version 5 checkpoint is refused by a reader that supports only {1, 2, 4}.

Seatbelt exists only on macOS. The arms that start a command node (L11, the L12 arms,
`--retry-failed`, L13, L14, `command.changed` and the commands at the edges) cannot run on the
hosted Linux job; there a command node is refused at
submit, and that refusal is the Linux arm. Their acceptance is a named macOS run reported by test
name. The other arms use agent nodes on a scripted provider and run on every host.

### H13. Order of implementation

Four steps, the third in three pull requests, each pull request carrying its H12 arms. Each leaves a
version 2 file fail-closed for what it has not built: a node kind or key the installed release does
not run is refused at submit, naming it and saying this release does not run it, so nothing is
partly run.

1. The version 2 loader, H1 and H2 for agent nodes, H7, checkpoint version 5 with the lease (H9),
   and refusal groups 1 to 6 and 9. Rows L17, and L14 for agent graphs. `command` and `flow` are
   refused as not built.
2. Command nodes (H3), refusal group 7 and their H11 limits. Row L11. `flow` is still refused.
3. Flow nodes, in three pull requests, in this order:
   1. Flow nodes with inputs or items (H4), each scope's workspace and each node's output
      directory (H6), and refusal groups 3 to 5 for the files flow nodes run. Rows L09 and L10, and
      L14 for nested runs. `seed` and `remediate` are refused as not built, and each item reports
      no artifacts.
   2. Seeds and refusal group 10, artifacts (H6), each item's event in the checkpoint's outbox and
      the manifest (H8), a configured notifier's events recorded `not_sent`. Rows L13 and L19.
      `remediate` is still refused.
   3. Item delivery through the run's notifier (H8): retries under the event id, and a resume
      sending again the events not recorded as delivered. Row L19 delivery. It lands before
      step 4.
4. Bounded repair (H5) and refusal group 8. Row L12.

## Amendment 7 (2026-12-12) — Write an agent's dependencies as an assignment

**Status** Proposed. ADR-0114 Amendment 2 assigns one-off edges to the
written graph. Extend Amendment 4 G1 and Amendment 6 H1 for ordinary
agent nodes in a JSON graph, with or without `"version": 2`. The shared
loader for `li o flow --graph` and `flow.submit(graph=...)` translates
`assign` to `needs`. Execution continues to use only `needs`.

### J1. Name a result once

An agent node takes exactly one of `needs` and `assign`, by key presence.
Other fields, including the profile and the settings allowed by the file
version, keep their existing rules. No other node kind takes `assign`.

```json
{
  "nodes": [
    {"id": "look", "agent": "reader", "prompt": "Find the cause.", "assign": "-> findings"},
    {"id": "fix", "agent": "writer", "prompt": "Prepare a fix.", "assign": "findings -> code"},
    {"id": "check", "agent": "reader", "prompt": "Review both.", "assign": "code, findings -> verdict"}
  ]
}
```

Provided the profiles resolve, the example has the same plan as replacing
the three `assign` fields with `"needs": []`, `"needs": ["look"]` and
`"needs": ["fix", "look"]` respectively. The last step receives the same
predecessor results under the same keys as the explicit graph. `verdict`
can be unused. A version 2 top-level `output` still names a node ID.

An assignment is one string containing exactly one ASCII `->`. The right
side is one name. The left side is empty for a root, otherwise one or more
names separated by commas. Allow ASCII spaces and tabs around names and
the arrow. Each name matches `[A-Za-z_][A-Za-z0-9_]*` in full. Match case
exactly. No empty component, repeated input or second output.

### J2. Resolve inside the file

First collect the output names and their producing node IDs across the
file. Each output has one producer. Then resolve each input to a producer
in the same file, including a later declaration. Remove `assign` from
the validation copy and set `needs` to those IDs in input order. Explicit
`needs` still takes IDs, including IDs of producers. The two namespaces
are independent. An input never falls back to a node ID, a parent file,
a scope input, a model response field or a name left by another run.

A name stands for the whole predecessor result under G2 or H2. There is
no substitution in prompts, evaluation, additional context key or change
to result identity. Amendment 5 still permits an open path at a join in
an unversioned file. H2 still requires every named node to complete in
version 2. Use the existing validation, expansion, planner-free execution,
checkpoint and resume paths. Preserve the original accepted bytes and
their digest under G1 or H9. Loading the saved copy repeats the same
translation. Equal plans need not have the same source digest.

### J3. Refusals and checks

Keep the existing file and graph limits and duplicate JSON key refusal.
Identify the offending node or its position and the failed rule. Reject
a malformed assignment, both `needs` and `assign` on one node even if
one is null, a second producer or an unbound input. Reject a self
dependency, missing node or cycle across any mix of edge spellings under
the ordinary graph checks. Keep G3's timing, including no job or directory for a refused
submission. `play.submit` and saved workflow definitions are unchanged.

Pin CLI and MCP agreement for both file versions. Compare the example,
a forward reference and a mixed graph with their explicit equivalents,
including dry-run order, dependency indices, worker instructions and
results. Make the planner fail if called. Fail one arm of a join and
check each version's rule. Check copy digests, replay after editing the
original, isolated files with reused names, all refusals above, a command
and a flow node carrying `assign`, and existing valid and invalid files
without it.

## Consequences

- A separate CLI process can steer a live flow through the database without an in-process handle
  registry.
- Pause is safe at operation boundaries but can lag behind long in-flight calls.
- Context steering is at-most-once; a crash in the `applying` window may lose a message and leaves a
  visible row requiring diagnosis.
- Full checkpoint snapshots are inspectable and atomically visible, but are not a transactional log
  and do not guarantee fsync-level persistence.
- Amendment 1 records that a recorded `completed` node is replayed from its stored `status` alone:
  a checkpoint whose declared artifacts were lost or changed still replays as finished. The check
  that would narrow this is delta rows 2, 6, 7, 8, and 9, and it is not shipped.
- Resume is planner-free and preserves completed outcomes, but a checkpoint that records a failed
  node refuses the resume (`_apply_checkpoint_precompletion` raises `FlowResumeError`,
  `lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_apply_checkpoint_precompletion`) unless `--retry-failed` re-runs those entries as
  pending (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_apply_checkpoint_precompletion` for a planned node, `lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_reconstruct_spawned_nodes` for a
  spawned one). It rebuilds a checkpoint's spawn entries when all of them can be soundly rebuilt
  and refuses the whole resume on any entry that cannot, and requires an explicit flag to lose
  inherited conversation state.
- Contributors extending control must understand verb-specific apply/stamp ordering; treating a
  message like idempotent pause/resume would introduce duplicate steering.
- Reversing D1-D3 requires a new control transport and compatibility for pending rows. D4's JSON
  format can be versioned, while D5's refusal rules may be relaxed only when the missing state is
  actually persisted and replayed.

## Current-vs-ideal delta

| # | Delta | Size | Issue |
|---|---|---|---|
| 1 | Add a terminal reactive-flow cancel control; acceptance: after acknowledgement, no new operation starts and the run persists a cancelled terminal state. | M | (filled at issue-open time) |
| 2 | Verify a replayed node's declared artifact set from the contract the run persisted, before pre-marking it `COMPLETED`, and refuse rather than trust when it cannot be proven; acceptance: a resumed run never marks a node that declared artifacts completed from a record whose declared set is missing or empty (presence and non-empty size, not content), it reads the persisted `artifact_contract_json` column rather than re-deriving the contract from the live roles, and a reactively spawned node's contract is persisted when that node completes rather than only after `run_dag`, where the spawned-entry extension is written today (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_execute_dag`). Depends on delta 9 — without the original run's artifact root every declared path resolves against a root that never held the artifact, so presence cannot be checked until row 9 lands. | M | #2015 |
| 3 | Persist predecessor conversation state needed by `inherit_context`; acceptance: eligible resumed operations receive the same inherited conversation without requiring degraded mode. | L | #2015 |
| 4 | Single-file checkpoint version compatibility is implemented. Integer versions 1 and 2 and unversioned legacy snapshots proceed to the normal resume checks. An unsupported or duplicate top-level `version` raises `lionhub/src/lionhub/orchestration/flow/checkpoint.py::UnsupportedFlowCheckpointVersionError` before graph construction. Amendment 2 tracks journal-aware v3 dispatch and rollout. A written-graph run's checkpoint is read at version 4 only beside its `graph` record, and version 3 stays refused (Amendment 4). | S | #4252 |
| 5 | Add operator recovery for controls stranded in `applying`; acceptance: status distinguishes definitely-applied, definitely-not-applied, and indeterminate messages without automatic duplicate injection. | M | (filled at issue-open time) |
| 6 | Give a completed node's settlement an independent recorded result identity, for the nodes delta 2's artifact check cannot cover; acceptance: a checkpoint records a `result_digest` beside the entry's `status` and `response` when the node completes, so a completed node that declared no artifact contract is re-checked from that digest instead of being trusted from its recorded `status`. The bytes hashed are the node's own recorded result — the `<id>.md` file `_record_result` writes into the node's artifact directory once the DAG finishes (`lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_execute_dag._record_result`), which today lands only after `run_dag`, not at node completion. | L | (filled at issue-open time) |
| 7 | Make the artifact check byte-level with a per-artifact completion digest, and recompute the dependent closure when a value a consumer already read must be re-produced; acceptance: a checkpoint records a completion digest per declared artifact, so a result whose bytes changed under a preserved path, size, and mtime is detected, and a dependent of a re-run producer is never left reading a stale value. Depends on delta 2 — the digest is compared against artifacts row 2 has already shown are present; the size-and-mtime check alone narrows the window rather than closing it. | L | (filled at issue-open time) |
| 8 | Route a producer result whose recorded value is missing or changed to exactly one outcome by whether a dependent already consumed it, describing the behaviour before delta 7's byte-level check lands; acceptance: when a dependent consumed the producer's result, resume refuses and names the producer and the consumer that read it, and never re-runs that producer, while a producer no dependent consumed may run again — a resume over a consumed-and-changed producer result raises a typed refusal naming both, and no run re-executes a producer a dependent has read. The recomputation that would let such a producer re-run is delta 7. | M | (filled at issue-open time) |
| 9 | Thread the original run's `artifact_root` through a resume so a settled node's declared artifacts are read from the run that produced them, not from the fresh root a resumed run is given; acceptance: resuming a run without `--save` still resolves every completed node's declared artifacts against the original run's artifact root. | M | (filled at issue-open time) |
| 10 | Bound the wait for an invoked model (part one). Timed flows and playbooks enforce the measured default even on a silent or continuously streaming provider, and record the phase, operation, attempt, cause and observed outcome. | M | [Unbounded model call](https://github.com/ohdearquant/lionagi/issues/5752) |
| 11 | Hold unsafe replay after a flow deadline (part two). Each phase reports its checkpoint outcome, and an unresolved call or write blocks resume until an operator explicitly releases it. | L | [Recovery after a deadline](https://github.com/ohdearquant/lionagi/issues/5719) |

## Alternatives considered

### Process-local runner handle registry

A registry could map run ids to executor objects and make pause/resume direct method calls. It
would buy lower latency and simpler stamping, but a separate `li` process could not reach it
without another IPC service, and a restart would erase every handle. It lost because the shipped
control surface is explicitly cross-process.

### Mid-provider cancellation

Cancelling the coroutine immediately would buy faster stop/pause response. It lost because provider
calls and tool actions may have external side effects and no uniform compensation contract. The
operation boundary is the implemented point where “has not started” is unambiguous.
The only exception is the cancellation request at `B` under [Bound on the wait in items 1 and 8](#bound-on-the-wait-in-items-1-and-8).

### Operation-node message injection

A message could become a first-class graph node with its own branch and dependencies. That would
buy topology-level observability and targeted placement. It lost because the current design has no
contract for where to attach the node, how to replay it, or how it should inherit context. Context
mode meets the steering need without pretending those questions are solved.

### Apply message then stamp

This ordering would avoid messages stranded in `applying`. It lost because a crash after append but
before stamp would cause the next poll to append the same instruction again. The chosen
stamp-then-apply order accepts a visible at-most-once loss window instead of silent duplication.

### Incremental checkpoint event log

Appending one event per completion would reduce full-file write amplification and could support
more exact replay. It lost for the current implementation because it needs log framing,
compaction, corruption recovery, schema migration, and a deterministic fold. A full JSON snapshot
is much smaller operational machinery for current flow sizes.

### Replan on resume

Calling the planner again could reconstruct a complete graph without storing as much topology. It
lost because planner output is not deterministic: dependencies, roles, and node count could change,
invalidating completed results and provenance.

### Silently skip unsupported spawned nodes or inherited conversation

This would maximize the number of checkpoints that appear resumable. It lost because the resulting
run is not faithful. The code rebuilds a checkpoint's spawn entries when every entry passes the four
soundness checks, refuses the whole resume on any entry that does not, and requires an explicit
degraded flag for inherited conversation.

### Use the durable task queue as the live-control channel

Controls could be tiny queue jobs, buying one generic transport. It lost because task admission
and executor-local steering have different ownership and terminal semantics. A worker claiming a
pause job would still need the live executor reference this design already exposes directly to the
poller.

## Notes

The schema reserves `stop`, but reservation is not implementation. Current public vocabulary is
only `pause | resume | message`. Checkpoint recovery is a reactive-flow feature and must not be
described as durable task persistence.
