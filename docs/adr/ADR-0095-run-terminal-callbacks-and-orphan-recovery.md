# ADR-0095: Run-terminal callbacks and orphan recovery

> **Proposed amendment:** The immediate named-consumer delivery changes in this document remain subject to sign-off and are not implemented by this decision. The pre-existing ADR and its separately proposed Linux correction retain their own statuses.
>
> **Proposed partial amendment:** [Commit-ordered consumer enrollment](#proposed-partial-amendment-commit-ordered-consumer-enrollment) changes baseline storage and retention coordination for standalone v1. It is pending sign-off.
>
> **Amendment (accepted 2026-11-29):** [Identity-unverified dispositions launch no scheduler follow-up](#amendment-identity-unverified-dispositions-launch-no-scheduler-follow-up) keeps scheduler follow-ups from launching on an operator's disposition of an unverifiable run; reporting consumers still receive it.
>
> **Proposed amendment:** [Naming the file behind a terminal callback, and a bounded project search](#proposed-amendment-naming-the-file-behind-a-terminal-callback-and-a-bounded-project-search) adds a read that names which settings file supplied the effective `notify.on_terminal`, and a search root that, when set, keeps a run from taking a parent directory's project settings. It is proposed and not yet accepted.

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: partial — the v1 callback envelope, post-commit registry,
  reconciliation store/query, settings adapters, and bootstrap wiring are shipped; D4's unified
  orphan-classification/recovery target and ADR-0123's v2 canonical-Run source cutover remain open
- **Area**: scheduling-control-plane
- **Date**: 2026-07-12
- **Relations**: supersedes ADR-0060 (run supervision — its outbox-coupled callback and
  two-stage orphan design are replaced by D1/D3/D4 here); builds on ADR-0057 (lifecycle
  transitions), ADR-0035 (terminal-status integrity floor), ADR-0059 (dispatch outbox),
  ADR-0064 (run outcome records), ADR-0071 (task-worker leases); prospectively amended by
  ADR-0123 (canonical Run identity); proposed Linux identity correction coordinated with
  ADR-0104 Amendment 5

> **Proposed correction:** The Linux identity changes to D4 and D5 in this document
> remain subject to sign-off. The rest of this accepted ADR remains standing.

## Proposed ADR-0123 boundary

The callback remains a post-commit lifecycle projection and never becomes terminal authority.
ADR-0124 freezes callback mode per Invocation before its first Run: legacy-v1 mode permits one
Run and selects the Invocation event, while canonical-v2 mode permits many Runs, suppresses the
aggregate Invocation event, and emits each Run fact. Both never emit publicly for the same Run.
Orphan recovery finalizes Run only through
ADR-0058 `LifecycleService`; callback failure cannot rewrite or reopen it.

## Context

LionAGI has one authoritative state boundary: a successful guarded lifecycle transition
writes the entity status and its `status_transitions` audit row in a single transaction,
under compare-and-set guards, the terminal floor, controlled reason vocabularies, and audit
history. That boundary is the only place that observes terminal outcomes from sessions,
invocations, plays, and schedule runs without wiring every command teardown independently.

It is not a safe place to perform callback I/O. The transaction is open inside the lifecycle
service until the context exits; a shell command, network call, or user callback there would
lengthen the lock, couple state integrity to external code, and make callback failure
ambiguous with transition failure.

The existing seams are incomplete. `SESSION_END` is emitted only by shared session teardown;
scheduler bookkeeping, invocation-only launches, task-worker rows, and direct engine-run
bookkeeping do not all pass through it. Flow/play's `--notify` is flow-only, shell-specific,
and builds its own payload. The dispatch outbox has strong delivery machinery, but its
delivery loop is a Studio scheduler tick and its notify template is already a concrete
transport; making it the callback seam would make plain CLI behavior depend on an optional
daemon and put fleet transport policy inside LionAGI.

There is a related liveness gap. CLI sessions record PID and process-creation time; Studio
launches, scheduler fire rows, and engine-run rows do not consistently record an executor
identity. Each existing reaper implements a partial predicate. Resume is equally non-uniform:
flows have checkpoints, agents have branch continuation, task workers have lease requeue, and
the other surfaces have no replay state.

Terms used below:

- A **terminal event** is the immutable fact represented by one applied
  nonterminal-to-terminal lifecycle transition and its audit-row ID.
- A **callback** is a best-effort push of that fact to a registered in-process handler after
  the transaction commits.
- An **orphan** is a persisted nonterminal execution whose executor identity is positively
  dead, or a verified spawn attempt whose identity acquisition was not recorded and whose
  spawn grace has expired. The latter describes a spawn-protocol loss, not proof of death.
  Unknown liveness is not positive evidence of death.
- A **resume** creates or claims a new attempt. It never reopens a terminal row.

## Decision

### D1 — One post-commit terminal-callback registry on the lifecycle boundary

A process-wide `TerminalCallbackRegistry` is injected into the lifecycle service. The service
constructs a terminal event only when all of the following hold: the transition outcome is
`applied`; `previous_status != current_status` (a same-status reason append is not a new
terminal event); the destination is terminal under the registered lifecycle policy; and the
entity is an execution entity (`session`, `invocation`, `schedule_run`, or `play`). During
ADR-0123 dual-write, a fifth condition applies: the immutable projection decision staged in the
owner transaction must select this exact transition. A `suppress` or `attention` decision emits
nothing.

The audit append stays inside the guarded transaction. Registry emission occurs only after
the transaction has exited successfully, using the committed `status_transitions.id` as
`event_id`. The registry never runs handler code while the transaction is open.

ADR-0058's injected `TerminalProjectionParticipant` owns that fifth decision mechanically. It
validates an exact Run or Invocation terminal-callback binding reference (ID plus expected version)
supplied by the canonical application path and stages the decision beside transition audit. It does not infer Run correlation from
`sessions.run_id`, a many-to-many RunSession traversal, recency, or filesystem state. Standalone
or unbound transitions—including a post-cutover Invocation that creates no Run—retain the
four-condition v1 behavior. Once an entity enters a
canonical dual-write binding, missing/stale/ambiguous correlation fails closed to attention/no
emit; it never falls back to the standalone default.

Handlers are process-local, named, idempotently registered, and may filter by entity kind
and/or entity ID. They are invoked concurrently from an immutable envelope under one total
ten-second deadline. The shipped compatibility behavior is intentionally precise:

- an ordinary handler exception (including an adapter's surfaced launch/exit failure) is logged
  and swallowed;
- a handler cancellation is re-raised inside the AnyIO task group and is not logged as an ordinary
  exception; it follows task-group cancellation semantics rather than an isolation guarantee;
- cancellation of the task emitting the event propagates to its caller;
- budget expiry silently requests cancellation of remaining async handler work, with no timeout
  log; a handler that does not yield can delay cancellation and return beyond the budget;
- synchronous handlers are offloaded with `abandon_on_cancel=True`, so expiry/cancellation may
  return while their worker thread continues; its later result is unobserved and cannot be claimed
  as delivered, failed, or torn down.

The shared budget bounds waiting for yielding handlers, but a non-yielding async handler can
delay the transition caller's return beyond it. Synchronous handlers abandoned at expiry may
outlive return; their later work cannot roll back, overwrite, or recategorize the terminal write.
This corrects D1's earlier hard wall-time claim. ADR-0120 names the compatibility profile;
the proposed immediate-consumer operation likewise has a cooperative deadline and cancellation
cleanup may extend beyond it.

Legacy process-local callback push is best effort and has no at-least-once guarantee. An opted-in named consumer retains eligible owed events and offers at-least-once attempts under the registered-consumer contract below, subject to a running consumer and available capacity; it does not promise exactly-once effects. The committed transition audit is the durable reconciliation source, and its consumption contract is **set-based, not cursor-based**. A positional cursor over
`(created_at, id)` cannot be made safe here: the transition timestamp is captured before the
transaction begins while commit happens at context exit, so a slow transaction can commit a
row whose `created_at` sorts *behind* a cursor another consumer already acknowledged, and the
audit ID is a random UUID with no commit ordering. A strict greater-than cursor would skip
that row permanently — losing exactly the commit-then-crash window reconciliation exists to
cover.

Delivery acknowledgement is durable state in `terminal_deliveries`, keyed by `(transition_id, consumer)`. The named consumer writes it after an observed successful or explicitly not-applicable attempt, whether triggered immediately after commit or by reconciliation. Registration may insert the baselines specified below; those rows are not evidence of delivery. Legacy callback push writes no acknowledgement. ACK insertion remains idempotent through `INSERT ... ON CONFLICT DO NOTHING`. Reconciliation selects committed eligible transitions without an acknowledgement for the active consumer. Neither ACK uniqueness nor an ACK-state check exclusively claims an external effect.

**ADR-0123 target acknowledgement amendment.** Source selection introduces a logical
`terminal_fact_id` distinct from a wire version and, for bound Runs, potentially distinct from the
selected source transition. The target delivery row is
`(terminal_fact_id, consumer, source_transition_id, acked_at)` with primary key
`(terminal_fact_id, consumer)`. Reconciliation enumerates only staged projection decisions whose
closed kind is `emit` and whose wire profile is `legacy_v1` or `canonical_run_v2`, then anti-joins
on fact ID. Suppression and attention records are never deliverable facts.

Compatibility is deterministic:

- a standalone/unbound v1 transition has implicit `terminal_fact_id=transition_id`;
- a bound v1 envelope may add optional `terminal_fact_id`; if a v1 client acknowledges only its
  `event_id`, the server resolves that source transition through the immutable staged decision and
  acknowledges its fact ID;
- v2 carries `terminal_fact_id` explicitly and acknowledgements use it directly;
- no wire schema/version component participates in deduplication identity.

Migration is dual-read/dual-write, not an in-place semantic flip. First add nullable fact/source
columns and backfill every existing delivery with `terminal_fact_id=transition_id`. During the
compatibility epoch, ack writes populate both the legacy transition lookup and the fact-keyed row;
reconciliation unions legacy terminal transitions lacking a decision (implicit legacy-v1 fact ID)
with new `TerminalProjectionEmitDecision` rows and anti-joins on
`COALESCE(fact_id, transition_id)`. After all
new terminal writes stage decisions and every existing ack is backfilled, enforce the fact-key
uniqueness/primary key and remove the legacy write. SQLite uses ADR-0118's preapproved rebuild;
PostgreSQL uses its authored migration plan. No live diff authors this change.

Retention never expires an unacknowledged event out of an active consumer's reconciliation
set: an event remains in that set until the consumer acknowledges it, however old it gets —
a consumer offline longer than any horizon still recovers every missed terminal event on
return. What expires is the other side: acknowledged delivery rows past the retention
horizon (default ninety days) — but a delivery row is prunable **only once its transition
row has left the reconciliation-queryable set** (pruned together with it, or after it).
The reconciliation query is an anti-join of transition rows against delivery rows, so
removing an ack whose transition row is still queryable would resurrect that event into
the consumer's unacknowledged set and redeliver work processed long ago, past any
consumer-side dedup state. Age alone is therefore never a sufficient pruning condition
for a delivery row. Under the target schema, pruning requires both the selected projection decision
and its source transition to have left the reconciliation-queryable set; during dual-read it uses
the stricter legacy-or-target relation. The source fact's own lifecycle bounds it. Consumer registrations end only by
explicit retirement — a recorded action taken by the registration's owner or a deployment
operator, never a side effect of inactivity. A registered consumer that merely stops
querying remains active and its unacknowledged set is retained indefinitely, regardless of
how far past any horizon its silence extends. Releasing a retired consumer's outstanding
unacked set happens atomically with the retirement itself (one transaction), so there is no
window in which the identity is retired while its set is still owed, or remains active after
its obligation is released. The retired registration row and acknowledgements remain subject
to the retention and explicit-reactivation rules below. Registering as a reconciliation consumer is what creates the retention obligation;
an anonymous ad-hoc query gets the plain audit history with no completeness guarantee.

Because membership in the unacknowledged set does not depend on any ordering, a
late-committing older row is simply still in the set the next time the consumer queries.
For standalone v1, consumers deduplicate on `event_id` because it is the implicit fact ID. Bound
v1 and v2 consumers deduplicate on `terminal_fact_id`; a legacy bound client may present only its
`event_id`, and the server resolves it through the immutable staged decision before writing the
fact-keyed acknowledgement. Independent attempts by a named consumer may deliver the same fact, including an immediate attempt followed by a crash before acknowledgement. For a committed `durable=true` eligible event whose active consumer route is confirmed, legacy global push is not a second delivery route; an indeterminate mode read follows the best-effort fallback below. The audit row is never mutated; acknowledgement lives entirely in the deliveries table, preserving audit immutability.

`SESSION_END` remains supported but is not bridged into the registry; a bridge would create a
loop and a second authority. Persistent direct engine runs are covered through their
signal-session terminal transition. The `--no-persist` engine may publish an envelope marked
`durable=false` with no reconciliation guarantee. Existing flow invocation-finalization error
handling can also emit a synthetic non-durable envelope, and an explicitly requested `--notify`
can use its no-session direct fallback. `durable=false` envelopes dispatch through the existing
legacy emit unchanged, even when the named consumer is active: global best effort applies unless
a matching scoped override replaces it. Suppressing inherited-global wrappers for committed
`durable=true` events must not change non-durable registrations. These envelopes are not
committed transition facts and do not acknowledge or replay through the durable subscription.

### D2 — A minimal versioned envelope owned by LionAGI; transport policy stays outside

LionAGI guarantees a small, transport-neutral envelope:

```json
{
  "schema": "lionagi.run-terminal",
  "schema_version": 1,
  "event_id": "<status_transitions.id or synthetic id>",
  "terminal_fact_id": "<optional; present for a bound Run projection>",
  "durable": true,
  "entity": {"kind": "session|invocation|schedule_run|play|ephemeral_run", "id": "..."},
  "previous_status": "running",
  "terminal_status": "completed|failed|timed_out|aborted|cancelled|...",
  "reason_code": "run.failed.orphaned_parent",
  "occurred_at": 0.0,
  "correlation": {
    "invocation_id": null,
    "session_id": null,
    "schedule_run_id": null,
    "run_id": null
  },
  "artifacts": []
}
```

Guaranteed semantic fields: schema/version, event ID, durability, entity kind/ID, previous
and terminal status, canonical reason code, and transition time. Correlation keys are stable
but nullable. `artifacts` is always a list and may be empty; known entries are
`{"kind": "run_dir|artifact_root|checkpoint", "location": "..."}`. LionAGI performs no
filesystem discovery or surface-specific joins inside the transaction to populate optional
fields. Concrete notification payloads and transports (mail, chat, fleet inboxes) belong to
the external run wrapper, not to this envelope.

`terminal_fact_id` is an additive optional v1 field under the version rules below. It is omitted
for unbound v1 pushes, whose fact ID is deterministically the event/transition ID, and present for
bound v1 projections. Its omission never causes a bound server acknowledgement to guess: the
staged decision provides the exact event-to-fact mapping.

**Version evolution rules.** Within `schema_version: 1`, the guaranteed fields' names,
types, semantics, and requiredness are immutable. New *optional* fields may be added without
a version bump; consumers MUST ignore fields they do not recognize. Any removal, type
change, semantic change, requiredness change, or change to the correlation-key set requires
incrementing `schema_version`. A consumer receiving a version it does not support MUST NOT
process the envelope as if it were v1; it logs and drops (or dead-letters) it, and can always
fall back to the reconciliation query, whose row shape is governed by the schema, not the
envelope.

ADR-0123's canonical source is therefore a v2 envelope, not a v1 optional-field trick. Version 2
sets `entity.kind="run"`/`entity.id=run_id`, uses the canonical Run transition ID as `event_id` and
the Run binding's separately minted version-independent `terminal_fact_id`, and retains typed nullable legacy correlation. No generic
v2-to-v1 adapter exists because v1 cannot represent a canonical Run without inventing a unique
legacy entity. Required consumers must advertise v2 support before a Run enters the canonical
callback cohort. Source selection, rollout, reconciliation identity, and duplicate prevention are
normative in ADR-0124.

### D3 — Direct in-process delivery; two bootstrap points; `--notify` becomes scoped sugar

For committed lifecycle transitions, legacy delivery invokes Python or external-executable handlers through the process-local registry after commit, bounded per D1. Non-durable envelopes need not have a committed transition. Executable adapters receive the v1 JSON envelope and own their transport; LionAGI observes launch, timeout, and exit outcome.

Common CLI startup and Studio startup continue to register legacy candidates without requiring an asynchronous store read at registration. After a committed `durable=true` eligible event exists, the producer reads the store's named-consumer registration asynchronously before selecting its route. For an active identity, the committing process offers the exact event to the shared consumer operation immediately after commit, outside the legacy registry's override selection, subject to mode read, admission and the shared budget. It does not require a running Studio daemon or an interprocess wake transport. An inactive or absent identity selects the legacy route. A typed compatibility-mode refusal is also a definite legacy route, not an indeterminate failure. If that durable event's mode read fails indeterminately, report the uncertainty and invoke legacy best effort subject to existing scoped override selection: a matching override replaces inherited-global delivery, with no extra global invocation. Neither fallback nor an override acknowledges or satisfies the durable subscription. If an active registration actually exists, the event remains owed in either case and recovery may deliver the global notification. The fallback adds at most one legacy attempt to the attempts made by the durable path; the durable path's repeat rules remain unchanged. Arbitrary external effects are not bounded. The legacy bootstrap snapshot may differ from settings read by a later durable attempt. Configuration for legacy handlers is:

- **Settings key**: `notify.on_terminal` (the key the current flow-only prototype already
  resolves). Accepted shapes: a string (compatibility form) or a mapping `{enabled: bool,
  adapter: {kind: "exec", argv: [...]} | {kind: "python", ref: "module:callable"},
  filter: {kinds: [...], ids: [...]}}`. The absent key and `enabled: false` are both the
  explicit disabled state; the default is disabled. The string form is converted to an
  argv array by POSIX word-splitting (`shlex.split`) with no shell interpretation of any
  kind; a string that fails to split, or whose intent requires shell features (pipes,
  redirection, `&&`, variable expansion), warns with a migration diagnostic naming the
  argv form and resolves to disabled for legacy push. A resolution producing an empty argv — an empty or whitespace-only string, an explicit empty `argv` array, or the same through a per-run override or `--notify` — is invalid by the same rule. Legacy push logs the key-naming diagnostic and resolves to disabled before launch; when enabled is true or absent, the durable global subscription records invalid configuration as failure and leaves the event owed; a valid explicit `enabled: false` wins over unused malformed fields. No
  configuration shape reaches a shell.
- **Legacy precedence**: per-run override > project `.lionagi/settings.yaml` > global `~/.lionagi/settings.yaml` > disabled. Existing `--notify` and programmatic overrides replace the legacy settings handler in their run scope. They do not replace, suppress, or acknowledge an opted-in durable global subscription.
- **Resolution and validation**: legacy handlers retain bootstrap snapshot resolution and warning/disabled behavior for invalid configuration. The durable subscription reads current global settings on every immediate or replay attempt, rather than the bootstrap handler snapshot. This changes long-running CLI behavior: a later explicit disable or filter mismatch acknowledges the event as not applicable, even if the notifier was configured when the process started; re-enabling it does not revive that ACK. A load/YAML error or malformed configured global structure is failure and leaves the event owed. Validate the raw settings root, `notify` and `on_terminal` containers before interpreting missing values: a genuinely absent or explicitly null `on_terminal` is deliberate silence. A valid boolean `enabled: false` takes precedence over malformed unused adapter/filter fields and is not applicable, with an irreversible ACK. A non-boolean `enabled` is invalid and remains owed; with `enabled: true` or absent, malformed adapter/filter fields are invalid and remain owed. A malformed present `notify` container is invalid. Current resolver behavior is not sufficient for every malformed container and must be repaired in implementation. Configuration or delivery failure never changes source lifecycle status or history.
- **Exec adapter safety**: `argv` is an array executed without a shell; the envelope is
  passed on stdin; LionAGI interprets only launch, the shared timeout budget, and exit code.

Programmatic handlers remain explicit. Flow/play `--notify` retains its scoped legacy payload, no-shell adapter, target invocation-or-session selection, `finally` unregistration, and existing explicitly requested no-session direct fallback. No new per-command notification flag is required. A legacy scoped override continues to select among legacy registry callbacks; it does not suppress the independent named-consumer call, which is not inserted into that override-filtered registry.

In durable mode, classify notification provenance from the raw global and nearest project files, not the merged settings object. The global subscription resolves only current global settings at each attempt. An explicit `--notify` or programmatic per-run notifier is a separate best-effort subscription. A project `notify.on_terminal` string or mapping containing its own `adapter` key declares a separate project subscription; resolve that project declaration on its own, without borrowing missing adapter fields from global settings. A malformed or incomplete declared adapter is a project configuration rejection, not evidence of an inherited-global subscription and not permission to send the global adapter as a second legacy push. An explicit project `enabled: false` disables that separate project subscription; it cannot silence the durable global subscription. To limit global deliveries use the global kind/ID filters, or explicitly retire the global consumer. A project declaration containing only `enabled` and/or `filter`, but no adapter, creates no independent subscription; it neither disables nor filters the global subscription, and does not cause a second inherited-global push. An absent project declaration likewise creates none. This is a deliberate change from the legacy deep-merge behavior in durable mode: partial project adapter or filter inheritance no longer modifies the global subscription. In unenrolled legacy mode the existing merge and precedence remain unchanged.

The independent project and per-run subscriptions cannot suppress or acknowledge global work. Where an explicit per-run override and a project notifier both apply to the same legacy run scope, existing per-run-over-project precedence still selects the legacy notifier; this does not affect the global subscription. For a committed `durable=true` event whose active consumer route is confirmed, an inherited-global scoped wrapper is not a second subscription and must not invoke the same global notifier through legacy push; its non-durable registration and the indeterminate-mode fallback remain unchanged. Two separately configured subscriptions may notify the same destination; no cross-subscription deduplication is promised.

The dispatch outbox is not used by this v1 contract. The committed eligible transition plus active registration and acknowledgement anti-join retain the outstanding obligation. The producer offers an immediate attempt subject to mode read, admission and the shared budget; Studio performs bounded recovery passes. Recovery after the producer exits requires a subsequent consumer execution. Persisted intent, durable retry schedules, persisted or version-snapshot filters and destinations, and owner-scoped delivery remain separate decisions.

### D4 — No `orphaned` status; canonical orphan reasons, one classifier, one coordinator

No persisted `orphaned` status is added. Canonical reasons carry the fact on the sanctioned
vocabularies: execution entities ending in `failed` use `run.failed.orphaned_parent`; plays
ending in `blocked` use `play.blocked.runner_orphaned`; task-worker lease recovery keeps
`run.queued.lease_expired` and `run.failed.lease_attempts_exhausted`; a verified spawn
attempt whose identity acquisition was never durably recorded terminalizes after spawn grace
with `run.failed.spawn_identity_lost` under the handshake below. This records a protocol loss,
not positive evidence that the process died. Studio and CLI project
`display_status="orphaned"` (and health `ORPHANED`) when a row is nonterminal with positive
orphan evidence or terminal with a canonical orphan reason. Downstream state machines stop waiting on `failed`/`blocked`;
operators still see "orphaned".

`display_status` for a **nonterminal** row is a live, non-replayable advisory projection and
is never a recovery source: it consumes the OS process table, marker presence, and elapsed
grace at read time, and the same stored row may legitimately project differently as those
observations change. No decision may be made from it. Recovery decisions are made only by
the coordinator through guarded transitions, and every terminalizing transition persists the
classification evidence it acted on — observed PID and create-time (or their absence),
marker state, lease state, elapsed grace against the configured threshold, and the
classifier policy version — in the transition row's evidence payload. Terminal decisions are
therefore replayable from persisted bytes even though the live advisory is not. Time-source
rules: persisted stamps use the coordinator's wall clock; grace elapse is measured against
persisted `updated_at`/activity stamps, never against a remembered in-process instant, so a
coordinator restart cannot shrink a grace window.

One pure ownership classifier and one `reconcile_orphans()` coordinator replace the current
per-reaper predicates. Existing startup and periodic Studio reaper triggers call the
coordinator; `li kill --all-stale` and monitor/status read paths reuse the classifier.
Read paths derive health without mutating; mutation happens only in the coordinator or the
manual sweep, always through guarded transitions with `expected_statuses` and, where the
schema supplies it, `expected_updated_at`.

The classifier consumes a normalized descriptor: entity kind/ID; `started_at` and
`updated_at`/last-activity; executor PID and process-creation time; expected
invocation/session marker when available; owner/lease identity and lease expiry when
applicable; linked child-session status/activity. Positive-evidence rules apply: unknown or
inaccessible identity is never classified dead solely because a wall-clock threshold elapsed.
The proposed Linux correction below governs identity comparisons and legacy rows.

Identity coverage is completed without a new PID column on every table: CLI sessions keep
writing `pid`/`pid_create_time` into `sessions.node_metadata`; `spawn_and_wait()` gains an
`on_spawn` identity callback so Studio on-demand launches and scheduler fires persist child
process identity into their linked invocation's `node_metadata`; direct engine runs write
current identity into the signal session's `node_metadata`, and reconciliation folds a
terminal signal session onto the same-ID engine-run row. Task-worker executions retain lease
identity as their ownership proof.

**Spawn handshake.** Identity acquisition is a durable, ordered protocol, not a best-effort
callback:

1. *Intent*: before the child process is created, the supervisor persists a spawn-attempt
   record (attempt ID, argv summary, log path) on the linked invocation and commits it. A
   spawn with no committed intent must not proceed.
2. *Identity acquisition*: immediately after process creation returns — before any await
   point in the supervisor — the child's PID and process identity are written to the intent
   record and committed. This commit is the identity point. From the part-2 cutover, the Linux
   identity must meet the durable-identity requirements below. In phase 1 the recorded identity
   is PID plus creation time, compared under the Linux correction (epoch disagreement held
   unknown); creation time alone does not exclude PID reuse.
3. *Child registration*: on surfaces whose child runs LionAGI bootstrap code, the child
   additionally writes its own marker row carrying the attempt ID, durably linking marker to
   invocation. Marker-less surfaces (bare `command` children) rely solely on step 2.

Restart behavior is defined per incomplete phase: intent committed but no identity and the
surface is marker-capable — look up the child's marker by attempt ID and adopt its identity
only when the applicable identity requirements are met. A verified committed intent with no
identity acquisition record, and no marker where one is applicable, waits out the spawn
grace and then terminalizes with `run.failed.spawn_identity_lost`, preserving the intent
log path for manual audit. This is an attempt-specific spawn-protocol outcome, not a finding
that the child died: a child lost between process creation and the step-2 commit may still
be alive and discoverable through the intent. Absence of a complete identity on an imported
or legacy row does not establish the committed intent or the incomplete phase and cannot by
itself invoke this rule. Linux identity at adoption and liveness classification must satisfy
the correction below; creation-time comparison alone does not exclude PID reuse.

**Proposed Linux identity correction (ADR-0104 Amendment 5 part 1).** A process-creation
epoch comparison alone does not exclude Linux PID reuse, and an epoch-start or epoch-boot
disagreement alone does not establish that the recorded execution died. The classifier and
every consumer preserve an explicit unknown for a live PID with that disagreement. A session
marker, command-line shape, a live numeric PID or current boot observation alone does not
prove process birth; at the part-2 cutover none alone authorizes a recovery signal.

Phase 1 retains existing positive legacy matches, including a marker-only match when creation
time is missing, and does not rescue an epoch mismatch with a marker. Other existing behavior,
including handling of missing PID fields and non-degraded or unreadable imported manifests, is
unchanged in this phase. Each doctor and stale-sweep pass prints counts by reason for Linux
rows held unknown on epoch-start or epoch-boot disagreement, using the observation that
decided the verdict, and applies no automatic disposition to those rows. A release may claim
containment only once both doctor and stale sweep print these counts. The pending stale-sweep
change supplies its counts; doctor reporting is pending its phase-1 change and is not yet
enforced.

At the part-2 durable-identity cutover, a persisted legacy Linux row lacking a complete
identity tuple is unverifiable: it grants no recovery-signal or automatic-cancellation
authority. Each doctor and stale-sweep pass lists such rows and prints their count. Explicit
operator reconciliation and a process completing its own run remain separate actions. These
provisions do not change the macOS or Windows identity rules. The missing identity of a legacy
row is not the independent committed spawn-intent and incomplete-phase evidence required by
the spawn handshake above, and must not be treated as such.

This correction replaces D4's Linux creation-time-only claims for the classifier and spawn
handshake. The first release's bounded guarantee is containment of the demonstrated
epoch-disagreement false cancellation in updated readers, with stored epoch units unchanged.
The stricter cutover policy is not claimed until its authoritative readers and reporting
passes enforce it. This amendment does not assert that D4's unified classifier or coordinator
has shipped. ADR-0104 Amendment 5 part 2 will specify the durable identity object.

### D5 — Orphan detection ships now; resume stays explicit and per-surface

This slice ships detection and an explicit recovery contract, not universal or automatic
resume. The status/monitor response for an orphan names one recovery capability:

| Surface | Capability | V1 action |
|---|---|---|
| Flow / play-backed flow with a valid checkpoint | `checkpoint_resume` | Existing flow resume path; new attempt linked by `resumed_from`; the failed source row is never reopened; reactive-spawned checkpoints remain refused |
| Agent with persisted branch snapshot/stream | `branch_continue` | Explicit agent resume; labeled continuation, not replay; new execution attempt |
| Task-worker leased schedule run | `lease_requeue` | Existing automatic bounded requeue; fail after the attempt limit |
| Fanout | `rerun_only` | No resume frontier; new fanout from original inputs |
| Direct engine run | `rerun_only` | No checkpoint contract; new engine run |
| Studio compiled workflow | `rerun_only` | StateDB persistence but no checkpoint/replay contract |
| Direct schedule fire / schedule-run wrapper | `child_dependent` | If the child resolves to a supported flow checkpoint, expose the child recovery; otherwise rerun as a new schedule attempt |
| Studio on-demand launch: `agent`, `flow`, `fanout`, `play`, `flow_yaml`, `engine` | Same as the equivalent CLI surface above | The launch's invocation carries the child identity from the spawn handshake; recovery is the child surface's row (flow checkpoint, agent branch continuation, rerun) |
| Studio on-demand launch: `command` (no LionAGI child root) | `pid_liveness_only` | No marker or resume; liveness uses the platform identity requirements, and a verified incomplete spawn follows the handshake; a dead or protocol-lost action can be rerun |
| Invocation umbrella | `children_only` | Recover eligible child roots; fold the new attempt separately |

The launch kinds named here are the closed set accepted by the Studio launches service;
verification item 4 iterates exactly this table's surface inventory, so the promised
capability and the tested coverage cannot drift apart.

Automatic flow re-arm is deferred until replay can prove idempotency boundaries, attempt
limits, budget inheritance, and behavior for side-effecting completed nodes. The known
failure this avoids: a checkpoint records an operation as incomplete while its external side
effect committed; automatic resume would execute it twice. An operator or external fleet
wrapper makes the resume decision against the recovery projection.

## Consequences

### Positive

- Every execution surface gains wake-on-terminal semantics from one seam — the guarded
  lifecycle transition — with zero per-command flag proliferation.
- Callback failure is structurally incapable of corrupting or blocking the terminal write.
- External wrappers get a versioned envelope plus a durable reconciliation query, so fleet
  transport policy (retry, dedup, routing) lives outside LionAGI.
- Orphan handling collapses five partial predicates into one classifier with
  positive-evidence rules, and every surface gets honest, named recovery semantics.
- The Studio daemon remains optional for plain CLI use.

### Costs and accepted limits

- Best-effort push: a process that dies between commit and emission delivers no callback;
  consumers that need certainty must reconcile from the audit projection.
- The shared ten-second budget bounds waiting for yielding handlers; a non-yielding async
  handler may delay the transition caller beyond it, and abandoned synchronous work may outlive
  the return.
- `display_status="orphaned"` is a projection, not a persisted status; raw-SQL consumers see
  `failed`/`blocked` plus reason codes.
- Resume remains manual for every surface except task-worker lease requeue.
- `--no-persist` engine runs get non-durable envelopes with no reconciliation guarantee.

## Current-vs-ideal delta

| Capability | Current | Target in this ADR | Size |
|---|---|---|---:|
| Terminal source | Flow direct notify plus partial `SESSION_END`; other surfaces none | Post-commit registry driven by applied lifecycle terminal transitions | M |
| Durable callback fact | Status audit exists, no terminal-event reader | Anti-join reconciliation over `status_transitions` plus `terminal_deliveries` ack table | M |
| Settings-level handler | Flow-only `notify.on_terminal` string command | Same key, generic: exec/python adapter shapes, precedence, legacy snapshot resolution, explicit disabled state; durable global attempts resolve current settings | S |
| Payload | Flow-specific environment payload | Versioned minimal terminal envelope; legacy adapter preserves old payload | S |
| Delivery | Flow shell hook, 10 s, swallowed failures | Direct bounded registry; executable/python adapter only, no shell; external retry | M |
| Flow `--notify` | Direct teardown call | Scoped sugar over the registry, same legacy payload/timeout | S |
| Session liveness | PID/create-time on CLI sessions, several predicates | Shared conservative identity classifier used by all reaper/read paths | M |
| Studio/scheduler child identity | Child PID not persisted on invocation/schedule run | `spawn_and_wait(on_spawn=...)` persists identity on the linked invocation | M |
| Engine identity | Engine-run rows and signal session omit PID | Signal session records identity; reconciler folds the engine row | S |
| Persisted orphan state | No status; mixed failed/blocked reasons | Canonical orphan reasons plus derived display status | S |
| Reaper coverage | Sessions, invocations, plays, leases, outbox separate; gaps | One coordinator/classifier, surface-specific recovery/folding | M |
| Flow/agent recovery | Manual paths not tied to orphan projection | Capability and exact command/target exposed in status response | S |
| Universal auto-resume | None | Explicitly deferred pending idempotency and checkpoint contracts | L (deferred) |

## Verification plan

1. Fault-inject process death after commit and before handler emission: the terminal row and
   audit row exist; reconciliation returns the same `event_id`.
1a. Late-older-commit interleaving: transaction A captures its timestamp, stalls; B captures
   a later timestamp, commits, and is reconciled and acknowledged; A then commits. A's event
   MUST appear in the consumer's next unacknowledged set (this is the case a positional
   cursor loses).
1b. Immediate-attempt-then-crash: after enrollment, the committing process performs the notification effect and exits before consumer acknowledgement. A fresh consumer process redelivers the same `event_id`. A durable sink that atomically deduplicates with its effect applies one effect; a non-idempotent sink may apply two. Assert raw attempts, sink effects, and acknowledgement rows separately.
1b-i. Offline-longer-than-horizon: a registered consumer stops querying for longer than the
   retention horizon while terminal events accumulate; on return, every unacknowledged
   event is still in its reconciliation set (retention expires acks only alongside their
   transition rows, and consumers only by explicit retirement — never unacked events for
   a registered consumer; inactivity alone retires nothing).
1b-ii. Parallel acknowledgment: two workers of the same consumer ack the same event
   concurrently; exactly one delivery row exists and neither write errors.
1b-iii. Ack pruning never resurrects: acknowledge a set of terminal events, prune every
   delivery row eligible under the retention policy (transition rows still queryable),
   run reconciliation for that consumer, and assert zero redelivered events — pruning
   eligibility must have excluded every ack whose transition row remains in the
   reconciliation-queryable set.
1b-iv. Consumer retirement atomicity: retire an active consumer holding a nonempty
unacknowledged set; assert its registration changes from active to retired and its retention
obligation ends atomically, with neither intermediate state observable. The registration row
and existing acknowledgements remain for explicit reactivation and subsequent pruning policy.
1b-v. Fact-ID migration: backfill existing `(transition_id, consumer)` acknowledgements, dual-read
and dual-write one standalone v1, bound v1, and canonical v2 fact, retry each wire delivery, and
prove one `(terminal_fact_id, consumer)` row per logical fact with no resurrection after pruning.
Acking a bound v1 `event_id` must resolve through its staged decision; suppressed/attention
decisions must never appear in reconciliation.
1c. Settings contract: string form, mapping form, invalid legacy value (warns, disabled, run unaffected), per-run override replacing the legacy settings handler in its scope, and explicit `enabled: false`. Durable invalid configuration leaves the event owed; explicit disabled is acknowledged not applicable. No-shell path: string, mapping and `--notify` never construct a shell. Shell-feature strings and every empty argv form produce a key-naming diagnostic before launch; legacy push resolves them disabled and durable mode treats them as invalid when enabled is true or absent. Explicit `enabled: false` takes precedence over unused malformed fields.
1d. Spawn handshake per incomplete phase: crash before intent commit (no row, no leak
   beyond the OS process); crash between spawn and identity commit on a marker-capable
   surface (restart adopts identity from the child marker only if the applicable identity
   requirements are satisfied); same on a marker-less surface
   (row terminalizes with `run.failed.spawn_identity_lost` only after spawn grace, log path
   retained); PID reuse injected at adoption and at classification (identity requirements
   checked, with Linux epoch disagreements held unknown as specified in D4).
2. Concurrent terminal transitions plus a same-status reason append: only the winning
   transition emits; no handler runs under the transaction.
3. One hanging async handler that yields (for example, awaiting an infinite AnyIO sleep), one
   hanging sync, one failing, and one successful handler registered: the successful handler is
   not starved, waiting for yielding handlers follows the shared budget, async work is cancelled
   silently, sync work is recorded as abandoned/unknown and may continue, only the ordinary
   failure logs, and persisted status remains unchanged. A separate controlled non-yielding
   coroutine overruns the budget before yielding, demonstrating that caller return may be delayed
   beyond it. Separate fixtures cover handler cancellation and emitter cancellation propagation.
4. Every surface's terminal path (agent, flow/play, fanout, engine, Studio launch, compiled
   workflow, scheduler fire, worker lease) with Studio present and absent: expected entity
   event and correlation fields.
5. Flow `--notify` compatibility: legacy env payload unchanged; the old direct call does not
   also fire.
6. PID reuse (same PID, different create time), access denied, missing marker, live marker,
   clock skew both directions, heartbeat racing the reaper: unknown/live observations do not
   establish death or by themselves authorize terminalization; the independently evidenced
   incomplete-spawn protocol outcome in D4 remains distinct. CAS losers never stamp `ended_at`.
7. Studio killed after child spawn, before and after marker persistence: on restart, live
   linked work does not fail solely because identity is unknown; a verified incomplete spawn
   transitions only after grace with canonical protocol evidence. An incomplete legacy identity
   alone never supplies that evidence.
8. Recovery projection per surface: resume always creates a new attempt and retains the
   source terminal row; reactive-spawned checkpoints remain refused.

## Amendment: registered terminal reconciliation consumers

- **Status**: Accepted
- **Date**: 2026-10-28

This original accepted amendment adds a reconciliation consumer to standalone v1. The proposed immediate-consumer amendment below qualifies D1 and D3 while retaining ADR-0124 fact-ID source selection and v2 dual-read as separate work. For the v1 named consumer, immediate and reconciliation triggers offer at-least-once attempts for eligible owed events while a consumer runs with available capacity, not exactly-once effects. Independent processes may attempt the same fact. Standalone v1 deduplicates on `event_id=transition_id`; `(transition_id, consumer)` makes ACKs idempotent. Live settings and process-local retries do not implement ADR-0120 D5's persisted intent, durable retries and backoff, or filters and destinations persisted or resolved from a versioned snapshot.

### Stored eligibility and upgrade

State schema version 6 adds nullable `status_transitions.delivery_eligible` and
`terminal_consumers(name, registered_at, retired_at)`. An execution entity's applied write is
eligible when its target is terminal under its policy, its previous status differs from that
target, and the write is a transition rather than initial history. Initialization and
same-status writes are ineligible. Each history writer computes the same decision at write
time; native push reads the committed value, and replay selects only TRUE. An operator's
force-transition from running to terminal is eligible and emits after commit using that same
transition ID. A NULL-to-failed reaper transition is eligible, unlike an initial terminal row.
No handler runs inside the status transaction.

The v5-to-v6 migration uses the frozen v5 execution-kind and terminal-status mapping. It marks
TRUE where the predecessor is non-NULL and differs from the terminal target, including old
operator transitions; it marks FALSE for non-execution rows, nonterminal targets and equal
predecessor/target rows. Terminal execution rows with NULL predecessor remain NULL because
initialization and reaper history cannot be distinguished. Replay excludes NULL, so this
under-delivers old ambiguous reaper rows that the original push already attempted. No later
heuristic classifies them. Classification, its completion marker, migration time, and the
initial NULL count commit atomically with the v6 schema version. Reopening never reclassifies.

An old process that was already open may write another NULL after the migration; it is not
reclassified or owed. Registration and reconciliation report the initial NULL count and the
current count, and the difference reports post-migration NULL rows exactly only while no
`status_transitions` rows have been deleted. After upgrade, restart every lionagi process that
opens the store, including Studio daemons, schedulers, and long-running CLI processes.

### Registration and retention

Registration creates the retention obligation; inactivity does not retire a consumer. In one
transaction, `start="now"` registers the identity and acknowledges the eligible history in
its registration snapshot, while `start="all"` registers without acknowledging that history.
A transition not visible in the registration snapshot remains owed even if its timestamp was
captured earlier. Registering an already active identity returns the existing registration.

Enrollment must commit before execution advertised as covered begins, including Studio startup reapers and scheduler activity. A post-commit notification must never first register `start="now"` for its own event. Attaching to an active identity does not create a new cutoff. Baseline acknowledgements are not delivery evidence; no notification guarantee is implied for pre-enrollment events. Upgrade and restart every producer before enrolling the consumer: an old producer can still send legacy push and cannot participate in the single-route contract. If an old producer runs after enrollment, its legacy push plus later replay can duplicate the same notification; an already-enrolled, retained TRUE-eligible, unacknowledged event remains owed, so this mixed-version case does not lose that obligation. This claim does not cover an event committed before enrollment: `start="now"` can baseline it without delivery. Nor does it cover an old pre-v6 writer's NULL-eligibility rows, which the stored-eligibility rules above exclude.
Retirement is explicit and changes `retired_at` in one statement, atomically ending service
and its retention obligation; it does not delete acknowledgement rows. Retired-consumer
acknowledgements become eligible for pruning under the retention rule; actual pruning is a
separate decision.

Explicit reactivation resumes the same identity and retains
its acknowledgements; `start="now"` baselines currently unacknowledged eligible history and
`start="all"` leaves it owed. A late acknowledgement after retirement is accepted
idempotently because it records an already completed delivery. Immediately before calling a
handler, a reconciler re-reads the consumer's active status in its own short statement; that
check is the attempt's start. Retirement stops new attempts whose checks occur after it commits
and does not cancel attempts already started. An attempt that passed its check may finish and
acknowledge after retirement. No lock is held across the handler and no exclusive claim is
created; each reconciler has at most one batch of in-flight attempts plus the bounded abandoned
workers described below.

### Daemon delivery and bounded traversal

`LIONAGI_STUDIO_TERMINAL_RECONCILE` remains off by default. Enabling it enrolls an absent `notify.settings.on_terminal` identity before covered startup work, attaches to an existing active identity, and runs bounded startup and periodic recovery passes. A retired identity is not reactivated by the switch; explicit operator reactivation chooses its baseline. An active registration selects durable routing in every participating producer, regardless of that producer's Studio environment flag. A disabled switch does not retire an existing registration or restore legacy global push; retirement and reactivation remain explicit.

When the consumer's active route is confirmed, each participating CLI or Studio producer submits the exact `durable=true` committed eligible event to the shared consumer operation immediately after commit. These confirmed-route events use the consumer only; `durable=false` fallback, `--no-persist`, and other non-durable envelopes use unchanged legacy emit without ACK or replay: global best effort unless a matching scoped override replaces it. This bypasses older traversal ordering, not eligibility, active-consumer, ACK or capacity checks. Immediate and replay attempts share process-local admission keyed by store, consumer and event, outcome handling, stored-eligibility and ACK checks before effects, and abandoned-worker bounds. Unavailable capacity or a failed attempt leaves an eligible event owed while the registration is active. After the active route is confirmed, admission, preparation and ACK failures do not fall back to inherited-global legacy push. An indeterminate mode-read failure instead reports uncertainty and uses legacy best effort subject to existing scoped override selection: a matching override replaces inherited-global delivery, with no extra global invocation and no durable ACK. Only an actually active registration creates an obligation; if active the event remains owed in either case, and recovery may deliver the global notification. The fallback adds at most one legacy attempt to the attempts made by the durable path; durable repeat rules remain unchanged and arbitrary external effects are not bounded. The fallback may use a different bootstrap settings snapshot than the later durable attempt. A typed compatibility-mode refusal selects the definite legacy route under the same scoped override selection without an uncertainty diagnosis. None of these post-commit outcomes rewrites the transition. For committed durable events whose active route is confirmed, legacy global settings delivery, including inherited-global scoped wrappers, is suppressed; independent project/per-run and programmatic callbacks retain their own dispatch rules. Upgrade all producers before enrollment.

In durable mode, create a run-bound recorder unconditionally at run start when a run directory exists, even if notifications are disabled at bootstrap; create no outcome file until an attempt is actually recorded. Pass the recorder to an immediate global attempt only for that run's own terminal entity. One serialized recorder owns the per-run `notify_outcome.json` and records separate `run` and `global` subscription results, including observed exec success, failure and configuration rejection, while keeping backward-compatible top-level fields for existing readers. The selected project-own-adapter subscription is recorded as `run`. Aggregate `ok` is false if any recorded subscription fails. Aggregate `exit_code`, stderr and reason come from the first failure in fixed `run`, then `global` order, independent of completion order. Global stderr uses `notify_stderr.global.log` with mode 0600. A run subscription's result cannot acknowledge the global subscription. Replay has no run handle and writes no per-run outcome; legacy-mode recorder behavior remains unchanged. Python handlers retain existing outcome-file behavior unless separately specified.

Only observed adapter success or explicit not-applicability acknowledges an attempt. Exec success requires exit zero; nonzero exit, timeout and spawn failure fail. Python normal return succeeds except explicit `False`; exception, cancellation, timeout and `False` fail, subject to the tracked synchronous late-completion rule below. Invalid configured settings fail. Explicit disabled settings and nonmatching filters are not applicable and are counted separately. Registry return is never success evidence.

Immediate dispatch shares one existing ten-second post-commit caller budget with other callback work; preparation, admission, adapter and ACK do not each receive a new serial ten-second allowance. This is a cooperative deadline, not a hard wall-time guarantee for synchronous work or cancellation cleanup. Cancellation during an ACK may occur before commit or after an ambiguous commit: never infer either outcome from the cancellation alone. Preserve the original caller cancellation, track any still-running operation under bounded ownership, and resolve the durable ledger before deciding that the event is owed or starting a retry. If the ACK did not commit, a subsequent attempt may repeat an already completed effect; if it did commit, the ACK check suppresses an ordinary retry. Notification I/O and ACK writes occur after the source transaction and cannot change source status or history. A committed, retained TRUE-eligible event without an ACK remains owed while its registration remains active; baseline or not-applicable ACKs and NULL-eligibility rows are not owed. Effect-before-ACK death may repeat an effect. There is no delivery-time guarantee while no consumer runs.

An existing flow invocation-finalization exception may produce a synthetic `durable=false` envelope without a committed transition ID. It uses unchanged legacy emit even with active enrollment: global best effort unless a matching scoped override replaces it; it cannot be ACKed or replayed. Do not manufacture a durable ID or claim that this fallback satisfies the global subscription. An exception is not itself proof the transaction did not commit: if commit outcome is ambiguous, inspect persisted state and eligibility where possible and reconcile a real committed event; otherwise report the uncertainty. The best-effort synthetic notice may duplicate a later recovered committed event.

A rotating `(created_at, transition_id)` keyset traverses the
unacknowledged set, wrapping to discover late commits; the cursor is process-local scheduling
state, never a durable acknowledgement or a watermark. A bounded process-local retry map is a
best-effort brake, evicting the least recently attempted entry when full. Retry delays and
attempt counts are lost on restart or eviction. A pass reports locally observed rows past ten
failed attempts; this is not a durable count. A traversal ends when the cursor wraps. A row
due when reached is attempted in that traversal; a cooling row is skipped and attempted in
the first traversal reaching it after backoff expires. Backoff is capped at one hour, so under
a running process and finite backlog every pending eligible row is attempted again within one
cap plus one traversal, as long as its consumer is not saturated. A consumer whose abandoned
workers stay at the bound described below attempts nothing until one of them ends, and no path
reaps a worker that never ends: it holds its slot until the process exits. There is no claim of
strict global oldest-first order, exact doubling, or progress under unbounded arrivals.

A timed-out synchronous Python hook fails without an immediate acknowledgement. While its
abandoned worker remains active, another attempt for the same consumer and transition is not
started in that process. A later normal completion other than explicit `False` is acknowledged; an exception or explicit
`False` records failure. Outstanding abandoned workers are bounded per consumer by the batch
size; at the bound, a pass starts no further attempts for that consumer and reports saturation.
Replacing the SQLite store file while the daemon runs is unsupported; late acknowledgements may
be lost or refused.
For a private in-memory SQLite store whose owning event loop has stopped, a later successful
result is retained in process and acknowledged on that store's next pass on the original loop;
the connection is not reused across event loops.

### Scope and configuration

Immediate and replay paths consider committed, retained TRUE-eligible events owed to the active global subscription regardless of whether any session, project, or unambiguous context exists; actual delivery remains subject to configuration, admission and observed handler outcome. Session and play links and invocation/schedule-run sessions may be inspected only to attach optional context and diagnostic counts. Separately count missing session, unavailable or NULL project, ambiguous project, and context-read failure; do not select an arbitrary project. None of those labels is a not-applicable outcome, an ACK, or a reason to suppress the global attempt. A context-only read failure is reported but does not by itself block global delivery; actual eligibility, registration, configuration and ACK failures retain their separate handling. Apply configured global kind and ID filters to the event itself.

The durable global subscription is independent of project-only and per-run best-effort subscriptions. Their overrides cannot suppress or satisfy it. The explicitly requested no-session `--notify` direct fallback remains best effort and cannot establish or acknowledge a durable global delivery. Two explicitly configured subscriptions may notify the same destination; there is no cross-subscription deduplication guarantee.

Notification destinations and filters are read from current global settings at each attempt, not frozen at source commit. A settings change may redirect or disable a later retry. Disabled settings ACK the owed event as not-applicable: this is an intentional drop, not deferred delivery. Re-enabling settings does not revive an already ACKed event. Persisted intent, durable retries and backoff, and filters and destinations persisted or resolved from a versioned snapshot, as specified by ADR-0120 D5, remain outside this v1 slice. All processes serving one identity must share the same logical global configuration and security domain.
Compatibility-mode stores are never migrated by this feature and durable consumer APIs refuse
them with a typed mode error. That known mode selects the legacy route without reporting
indeterminate mode; an eligible committed event receives one legacy global best-effort attempt
subject to existing scoped override selection. Their transition writers use stored eligibility if the foreign
schema and profile admit it, or compute the push decision in memory if the column is absent;
that push is best-effort and has no replay guarantee. Consumer APIs also refuse an unmigrated
read-only store with a typed error naming its schema version. Owner-scoped compatibility
consumers and persisted notification intent are separate follow-ups.

## Proposed amendment: immediate named-consumer delivery for standalone v1

- **Status**: Proposed — pending architectural approval; no implementation sign-off.
- **Date**: 2026-10-29

When accepted, this amendment qualifies D1/D3 and the registered-consumer text for the
standalone v1 settings subscription; all other decisions remain standing under their existing
statuses. The named consumer owns both post-commit exact-event attempts in the
committing process and bounded recovery attempts. Legacy registry push remains best effort for
other subscriptions. This proposal does not implement ADR-0124 or ADR-0120 D5.

### Planned operator interface and configuration

> Durable terminal reconciliation is off by default. Enabling the Studio switch enrolls an
> absent global subscription or attaches to an active one and runs recovery passes. It does
> not reactivate a retired subscription; use explicit reactivation below. An already active
> subscription continues to select durable producer routing after the switch is turned off until
> explicitly retired.
> Inspect consumers with `li state terminal-consumer list` (or `list --machine`); the
> listing includes name, registered_at, retired_at, and owed count. Command help names `list`
> so operators can inspect before making changes. `li state terminal-consumer retire <name>`
> retires the named consumer and ends its retention obligation; existing acknowledgements are
> retained and later producers can use legacy routing. Reactivate with
> `li state terminal-consumer reactivate <name> --start now` or `--start all`; `--start` is
> required, `now` baselines currently owed history, and `all` leaves it owed. Both mutations
> show the owed count and the changes; either accepts `--dry-run`, which performs no writes.
> These commands and their help are planned implementation, not currently shipped.
> The global subscription is independent of project or per-run notifications. Project
> `enabled: false` and `--notify` cannot suppress or satisfy the global subscription. Use
> global kind/ID filters to limit global deliveries, or retire the consumer explicitly. If two
> subscriptions target the same destination, that destination may receive both notifications.
> While global notifications are explicitly disabled, processing an owed event acknowledges it
> as not applicable even if unused adapter/filter fields are malformed; that ACK is irreversible,
> and re-enabling notifications does not replay the acknowledged event. Upgrade all producers before
> enrollment. Delivery can repeat after a crash or mixed-version rollout; use an idempotent
> receiver keyed by event ID where duplicate effects matter.

This is proposed user-facing configuration/help text for implementation, not a claim that
the help or product behavior has already changed. The off-by-default switch controls new
enrollment and daemon passes; disabling a switch alone does not retire an existing subscription.

### Verification required with implementation

The following six fixture families are required with the implementation, not a claim that any
was run for this draft. Use actual routing and composition roots and real temporary stores;
substitute only the notifier and explicit fault seams. Real-process and backend tests require
their own authorized environment. Update the comment beside
`apps/studio/backend/src/lionagi_studio/config.py`'s `LIONAGI_STUDIO_TERMINAL_RECONCILE` switch and the user-facing
command/help surfaces when the implementation lands; the current comment describes the old
push/replay duplication and is not evidence that this amendment is already implemented.

1. **Routing and latency:** CLI and Studio, enrolled and unenrolled, actual settings bootstrap,
   inherited-global wrapper and operator force-transition; producer exact-event dispatch without
   waiting for a backlog, no second ordinary replay, and old behavior when not enrolled. Measure
   warm no-op p95 commit-to-handler entry overhead against legacy, proposed <=50 ms on local
   SQLite and PostgreSQL; report actual results.
2. **Enrollment and commit boundaries:** `now` baselines without effects, `all` leaves owed,
   active reattachment never re-baselines, and an older-timestamp late commit remains owed.
   Before-source-commit failure leaves no event; a producer crash after covered commit recovers
   through actual Studio startup. Include startup-reaper ordering, mixed old/new producers,
   and independently exercise transactional schedules on SQLite and PostgreSQL.
3. **Outcomes and policy:** Python return/False/error/cancellation, exec zero/nonzero/spawn
   failure/timeout, invalid versus disabled and filtered settings, absent/ambiguous context,
   live settings changes between immediate attempt and replay, and exact ACK/reason counts.
   Independent project/per-run subscriptions cannot suppress or satisfy durable global work;
   inherited-global wrappers must not send twice. Verify same-destination distinct subscriptions,
   intentional disabled ACK/drop and no revival on re-enable, source state integrity, and typed
   refusal for compatibility and unmigrated stores. Cover a session-less invocation, play with
   no linked session, schedule run with no invocation, a linked session with NULL project, and
   an invocation with ambiguous projects: for each eligible case, with an active consumer,
   enabled and matching valid global configuration, available capacity and a successful fake
   sink, global delivery occurs; absent/unknown/ambiguous context increments diagnostics and
   never itself ACKs. Test raw
   project declarations: absent, filter-only, disabled-only, full adapter, partial/invalid
   adapter and explicit per-run override; global, legacy precedence, destination count and
   serialized run/global outcomes must match the classifier above; a selected project-own-adapter
   subscription occupies the `run` result. For `durable=false` fallback
   before source commit, with no scoped override, assert one legacy global attempt and no ACK;
   for `--no-persist` with no override, one legacy global attempt and no ACK. Using identical
   registrations in legacy and durable modes, verify non-durable events: no scope gives one
   global attempt; `--notify` gives one scoped attempt and zero global; an inherited-global
   wrapper gives one wrapper attempt, zero bare-global attempts and its run outcome; a project
   override gives one project attempt and zero global. Contrast committed `durable=true`
   eligible events with active enrollment: global consumer delivery remains independent of
   explicit scoped/project subscriptions, and inherited-global wrappers do not send a second
   global notification. An ambiguous commit may produce up to two attempts and
   one durable ACK; no synthetic event may ACK a committed identity. Exercise the five global
   settings controls: false plus malformed adapter, false plus malformed filter, non-boolean
   enabled, true plus malformed adapter, and absent enabled plus malformed filter; the first two
   ACK not applicable, and the remaining three stay owed. Test both subscription completion
   orders and each mixed success/failure combination, deterministic run-first failure fields,
   0600 global stderr, and legacy/MCP consumers of backward-compatible top-level fields.
   Bootstrap disabled then enable exec and test success and failure; in a separate run,
   bootstrap enabled then disable before an attempt and assert not-applicable with no outcome file. Create the recorder at run start, write no file
   without an attempt, and never attach it to another run's terminal entity or a replay.
4. **Effect and ACK failure:** an actual producer exits after effect and before ACK, then actual
   recovery retries the same event ID. A durable idempotent sink applies one effect while a
   non-idempotent control may apply two. Verify ACK transaction failure leaves debt owed and
   an ambiguous response after committed ACK is resolved by rereading the ledger. Cancel the
   immediate attempt while ACK is blocked before and after database commit: re-raise caller
   cancellation, preserve source status, settle/observe any still-running operation under its
   admission owner, and use the ledger to decide whether a retry is owed. Assert deadline and
   cancellation behavior rather than claiming an unconditional hard wall-time bound.
5. **Concurrency and retirement:** race exact-event and replay admission in one process and
   in independent processes. Same-process admission rechecks ACK and prevents avoidable
   overlap; cross-process repeats are permitted. Retirement before admission blocks a new
   attempt; retirement after admission permits completion/late ACK. Switch-off does not
   silently retire or restore legacy routing; reactivation honors its explicit baseline choice.
   Exercise proposed `li state terminal-consumer list` and `list --machine`, validating name,
   registered_at, retired_at and owed count; help must point to list for inspection. Exercise
   `retire <name>` and `reactivate <name> --start now` / `--start all`, with and without
   `--dry-run`: verify both mutations show owed count and changes, dry-run performs no writes,
   and reactivation rejects missing `--start`. At bootstrap, allow synchronous legacy
   registration but select active/inactive/unknown routing for committed `durable=true` events
   only after the async store check; verify the switch enrolls absent, attaches active, and does
   not reactivate retired. Prove an override-filtered legacy callback cannot suppress the global
   consumer. For an indeterminate mode read, exercise both absent and active registrations:
   with no matching override assert one legacy global attempt; with a matching scoped override
   assert one scoped attempt and zero global attempts. Each reports uncertainty and the fallback
   makes no ACK. If registered, the event remains owed in either case and recovery delivers the
   global notification. In a separate no-override control, configure a fake sink that applies
   one effect per invocation, no other subscription to that destination, and one successful
   recovery whose ACK commits; assert exactly two invocations and one durable ACK. Include a
   changed durable setting versus the legacy bootstrap snapshot and preserve programmatic
   callbacks. For a committed eligible compatibility event, assert typed refusal selects the
   definite legacy route with no uncertainty: test one global attempt without an override and
   one scoped attempt with zero global attempts when an override matches. Non-durable emit keeps
   its existing routing.
6. **Bounds and fairness:** timed-out sync work has no immediate ACK or same-process duplicate;
   late success ACKs and late failure remains owed. At abandoned-worker capacity both triggers
   report saturation; release restores progress. Check cooling fairness, cursor wrap, older
   late commits, restart/backoff reset without erasing debt, and one shared post-commit budget.

## Proposed partial amendment: commit-ordered consumer enrollment

**Status:** Proposed.

This amends D1's acknowledgment storage paragraph and the accepted **Registration and
retention** and **Daemon delivery and bounded traversal** rules for standalone v1 named
consumers. It also narrows the acknowledgment
representation and enrollment references in the **Proposed amendment: immediate
named-consumer delivery for standalone v1**. A durable resolver-pruned disposition
also qualifies the daemon's global replay rule. Ordinary missing or ambiguous
context keeps its existing behavior. The rest of ADR-0095 keeps its own status.

### Commit boundary

Today, new now-registration and now-reactivation insert one physical acknowledgment per
eligible transition in their transaction. The operator paths also count pending transitions
(`lionhub/src/lionhub/state/lifecycle/deliveries.py::register_consumer`,
`lionhub/src/lionhub/state/lifecycle/deliveries.py::change_consumer`). On SQLite the transaction reserves
the database writer (`lionhub/src/lionhub/state/db.py::StateDB._tx`). At one million eligible rows, a
three-trial SQLite fixture measured median holds of 944 ms for fresh registration and
1,239 ms for now-reactivation. A concurrent terminal write took 1,229 ms during reactivation
compared with 2.13 ms uncontended. This is synthetic measurement and does not establish a
production budget or PostgreSQL timings. The source relationships below refer to
`45fd503ecf2af299d48b762cd895a2b8e650ced5`.

Store a singleton, increasing enrollment epoch per native store. Stamp each eligible
transition with the current epoch in the transaction that writes the transition. A consumer
stores a nullable baseline epoch. Now-enrollment covers epochs through the current epoch
and advances the store epoch in the same transaction that publishes the consumer change
and cutoff. An event already in that cut is satisfied for that consumer. An eligible event
outside it stays owed unless its actual acknowledgment exists. An epoch is an enrollment
boundary shared by events on the same side of a cut. The existing traversal key of
`(created_at, transition_id)` remains process-local. An event's timestamp, identifier, and
allocation order are unsafe as a commit boundary
(`lionhub/src/lionhub/state/lifecycle/service.py::SQLAlchemyLifecycleService.append_history_in_transaction`,
`lionhub/src/lionhub/state/lifecycle/deliveries.py::reconcile_unacknowledged`).

- **SQLite.** The eligible writer reads and stamps the epoch under its existing writer
  reservation. Enrollment uses the same reservation to read the cut, advance the epoch and
  publish it atomically. A waiting writer reads the new epoch after enrollment commits.
- **PostgreSQL.** Use READ COMMITTED for the whole transaction. Before taking any
  application table or row lock, acquire the fixed, database-local transaction lock for
  enrollment and retention using `pg_advisory_xact_lock_shared` or `pg_advisory_xact_lock`.
  The key is separate from the migration key. A transaction uses one mode throughout.

  | Transaction | Lock before application work | Work after the lock is granted |
  | --- | --- | --- |
  | Producer for an eligible entity kind | Shared | Read the epoch in a subsequent statement, then take entity locks. Stamp the history when the transition is eligible. |
  | Physical acknowledgment | Shared | Check the registration and write the acknowledgment. |
  | Already-active attachment | Shared | Read the consumer row and confirm it is active under the same fence used by prune's exclusive debt check. Keep its cutoff and registration time. |
  | Now registration or reactivation | Exclusive | Recheck registration state, then lock or create the row. Read reporting counts and epoch after the wait, publish the cutoff and advance the epoch in the same transaction. |
  | All registration or reactivation | Exclusive | Recheck registration state, then lock or create the row. Compute exact reporting after the wait. Keep the previous cutoff on reactivation and the epoch unchanged. |
  | Retirement, including retirement without reporting | Exclusive | Lock and update the consumer row. Read any pre-change count after the wait. Keep the epoch unchanged. |
  | Retention | Exclusive | Lock `terminal_consumers` in SHARE mode, then `terminal_deliveries` in SHARE ROW EXCLUSIVE mode. Take any existing absorption table locks ahead of entity locks. Lock candidates in stable kind and ID order, recheck state, links, archive coverage and debt, and apply the eligible deletions and detachments. This includes explicit, age and CLI pruning, mirror absorption, and schedule deletion via StateDB, the lifecycle adapter or Studio. |

  The fence covers the entire outer write. Choose the mode when opening the
  transaction. Read the grant from transaction-local state associated with the
  active connection and cleared at transaction end. On PostgreSQL record the
  mode after the database grants the transaction lock. On SQLite
  record the writer reservation after `BEGIN IMMEDIATE` succeeds
  (`lionhub/src/lionhub/state/db.py::_install_begin_immediate`). A pooled connection or a
  deferred read transaction does not supply that proof. The entry helper
  checks the recorded mode and refuses a shared-to-exclusive request before it
  attempts another lock. History writers and nested helpers verify the proof
  already held by the outer transaction.

  The prune table locks conflict with the ROW EXCLUSIVE locks of registration
  and acknowledgment DML. No participant waits on the fence while holding a
  later lock. Ordinary writers can still take entity and dependency locks in
  a different order, including message, progression and session writes in
  `lionhub/src/lionhub/state/db.py::StateDB.insert_messages`. Apply the confirmed-rollback
  retry below if these operations contend.

  Each query after the lock is granted starts with a new READ COMMITTED snapshot.
  Enrollment's exclusive lock keeps producers, ACKs and retention from changing its
  eligible inputs between those statements. Read any unclassified-history diagnostic
  from a single statement snapshot. A producer holding the shared lock before the cut can
  commit into that cut. One acquiring it afterward stamps the new epoch, even with an
  earlier timestamp. Rollback contributes no event. The current registration transaction
  uses REPEATABLE READ (`lionhub/src/lionhub/state/lifecycle/deliveries.py::_registration_transaction`).
  Replace that transaction mode as a unit.

  Set the path's lock timeout before taking the fence or any entity lock. Keep the
  entire operation within the caller's budget. A lock timeout or deadlock aborts
  the transaction. For PostgreSQL `55P03`, `40P01` or `40001`, retry only after confirmed
  rollback, with a fresh transaction and a bounded delay. Allow at most three attempts
  total within the original caller deadline. Report retryable contention on exhaustion.
  A retry repeats the database unit using the same immutable archive when one
  was staged. Resolve an uncertain commit by its receipt before reapplying any
  deletion. Never repeat a callback. No lock spans callback execution.
  See [PostgreSQL lock modes and deadlocks](https://www.postgresql.org/docs/16/explicit-locking.html)
  and [READ COMMITTED snapshots](https://www.postgresql.org/docs/16/transaction-iso.html#XACT-READ-COMMITTED).
- **Ingress.** `lionhub/src/lionhub/state/lifecycle/service.py::SQLAlchemyLifecycleService._transition`
  takes shared mode at the start of its outer transaction, before the locked
  entity read, for any kind that can produce eligible history. The write-time
  eligibility check still needs the previous status
  (`lionhub/src/lionhub/state/terminal_eligibility.py::is_delivery_eligible`).
  `lionhub/src/lionhub/state/db.py::StateDB.transaction` declares the mode at entry for
  caller-owned writes. `lionhub/src/lionhub/state/db.py::StateDB._create_session_in_tx`
  verifies it; its callers, `lionhub/src/lionhub/state/db.py::StateDB.create_session` and
  `lionhub/src/lionhub/serve/cli/state.py::_import_one_run`, enter with shared
  mode before insert or message locks. Creation history remains ineligible.
  The same entry order applies to
  `lionhub/src/lionhub/state/db.py::StateDB.create_schedule_run_and_advance` and
  `lionhub/src/lionhub/state/db.py::StateDB.tombstone_and_replace_schedule_run`.
  Studio's `lionhub/src/lionhub/serve/daemon/services/admin.py::transition_sessions` opens its
  own outer transaction with shared mode before its session reads and
  updates. Its raw writer and
  `lionhub/src/lionhub/state/lifecycle/service.py::SQLAlchemyLifecycleService.append_history_in_transaction`
  verify the existing grant for eligible history and fail closed if it is
  missing. They do not acquire a grant after locking application rows.
  Creation for a schedule run, invocation or play remains inherently
  ineligible, including via `lionhub/src/lionhub/state/db.py::StateDB.create_schedule_run`,
  `lionhub/src/lionhub/state/db.py::StateDB.create_invocation` and
  `lionhub/src/lionhub/state/db.py::StateDB.create_play`. The composite writers above
  retain their entry requirement. Schedule-definition, show, team and
  dispatch history needs no producer grant. Standalone dispatch initialization remains ineligible
  (`lionhub/src/lionhub/orchestration/dispatch/outbox.py::enqueue_dispatch`).
  Keep the history classification migration separate from these writes
  (`lionhub/src/lionhub/state/db.py::StateDB._classify_terminal_delivery_history_once`).

### Consumer state, readers and operator reporting

The logical baseline suppresses debt and does not create acknowledgment rows. Preserve
existing physical rows and the physical write/readback path for actual and not-applicable
outcomes while their transition survives. A baseline alone is insufficient
evidence that a particular callback completed or that an ambiguous physical ACK committed.
An active registration preserves its existing cutoff and registration time. Fresh
`start="all"` has no cutoff. Reactivation with `start="all"` preserves the previous cutoff and
surviving acknowledgments and replays only retained replayable history. `start="now"` advances the
cutoff. Retirement ends the obligation atomically. Unacknowledged history owed only to
retired consumers becomes eligible for pruning. To preserve the debt, keep the consumer
registered and active and leave the events unacknowledged. Inactivity alone does not retire
a consumer. An active consumer retains eligible transitions outside its cut without a
physical ACK, regardless of age, once all retention paths apply the linked-entity guard below.

When accepted, the following statements supersede the corresponding promises above for
standalone v1 named consumers:

- Registration and retention says `start="all"` “registers without acknowledging that
  history.” A fresh registration leaves retained replayable history owed.
- Registration and retention says `start="all"` “leaves it owed.” Reactivation leaves
  only retained replayable, unacknowledged history outside the prior cutoff owed.
  History released at retirement may have been removed or excluded from replay by
  the resolver-pruned disposition.
- Registration and retention says retirement is “atomically ending service and its
  retention obligation” and that “A late acknowledgement after retirement is accepted
  idempotently.” Retirement makes that consumer's outstanding history prunable when no
  other retention obligation protects it. A late accepted outcome creates a physical ACK
  only while the transition survives. A verified admitted outcome after pruning records
  the distinct settlement described below.
- The planned operator interface says retire “ends its retention obligation” and
  `--start all` “leaves it owed.” The retire help and documentation must explain that
  previously owed history can be pruned. The reactivation help must promise retained
  replayable history only. The implementation's changelog entry must state that
  `start="all"` reactivation replays retained replayable history only. The
  retire documentation must describe keeping the registration active and
  leaving events unacknowledged to preserve them.
- The base enrollment test says “`all` leaves owed,” and the concurrency test says
  “retirement after admission permits completion/late ACK.” Verify retained replayable debt for `all`, both retention cases below
  and both settlement paths for an admitted completion.

| Reader or writer | Rule |
| --- | --- |
| `lionhub/src/lionhub/state/lifecycle/deliveries.py::_check_schema`, `lionhub/src/lionhub/state/lifecycle/deliveries.py::register_consumer`, `lionhub/src/lionhub/state/lifecycle/deliveries.py::change_consumer`, `lionhub/src/lionhub/state/lifecycle/deliveries.py::retire_consumer` | Validate the native epoch shape and classification metadata. Read and update the cutoff with the registration. The simple retirement path only changes state. |
| `lionhub/src/lionhub/state/lifecycle/deliveries.py::_unacknowledged_count`, `lionhub/src/lionhub/state/lifecycle/deliveries.py::get_owed_transition`, `lionhub/src/lionhub/state/lifecycle/deliveries.py::reconcile_unacknowledged` | Use one logical predicate: eligible, without the resolver-pruned disposition, outside the cutoff, and no physical row for this consumer. The two delivery readers require an active registration. Exact and paged reads apply the same cutoff. |
| `lionhub/src/lionhub/state/lifecycle/consumer_inspection.py::list_consumers`, `lionhub/src/lionhub/state/lifecycle/consumer_inspection.py::preview_consumer_change` | Count retained candidates with the logical predicate in the existing read snapshot. Retired consumers owe zero but their candidates still use the cutoff. The CLI and machine listing both use `lionhub/src/lionhub/serve/cli/state.py::_terminal_consumer_list_data`. Keep their existing SQLite support boundary. The listing exposes persisted settled-after-prune attempts and a separate store-wide resolver-pruned transition count. |
| `lionhub/src/lionhub/state/lifecycle/deliveries.py::ack_delivery`, `lionhub/src/lionhub/state/lifecycle/deliveries.py::is_acknowledged`, `lionhub/src/lionhub/state/lifecycle/reconciler.py::_keeper_ack` | Keep physical ACK readback distinct from settlement after prune. Normal and keeper completions validate schema, the registered identity and the admission. Carry the same admission through `lionhub/src/lionhub/state/lifecycle/reconciler.py::_acknowledge_late`, `lionhub/src/lionhub/state/lifecycle/reconciler.py::_finish_late_result` and `lionhub/src/lionhub/state/lifecycle/reconciler.py::_drain_deferred`. |
| `lionhub/src/lionhub/state/lifecycle/reconciler.py::_consumer_is_active`, `lionhub/src/lionhub/state/lifecycle/reconciler.py::TerminalReconciler._attempt_one`, `lionhub/src/lionhub/state/lifecycle/reconciler.py::TerminalReconciler.run_pass`, `lionhub/src/lionhub/orchestration/scheduler/terminal_reconciliation.py::run_terminal_reconciliation` | Immediately before the effect, one statement returns registration activity and this event's debt separately. Exact attempts report `not_owed` for a settled event. Replay keeps its existing stop and cursor rewind when the registration is inactive. An active registration with a settled event skips it, clears any previous backoff and continues from the advanced cursor without an attempt, failure or ACK. A prepare failure or timeout follows the same activity and debt check before it can count as failed. |
| `lionhub/src/lionhub/state/db.py::StateDB.delete_imported_session`, `lionhub/src/lionhub/state/codex_mirror.py::absorb_orchestrated_session`, `lionhub/src/lionhub/state/codex_mirror.py::absorb_orchestrated_backfill`, `lionhub/src/lionhub/serve/mirror.py::_mirror_one_codex`, `lionhub/src/lionhub/serve/mirror.py::_absorb_backfill` | Apply retention to the imported session and its dependencies. Report debt deferral separately, keep both per-file IDs pending when needed, and keep the backfill retryable. |
| `lionhub/src/lionhub/serve/cli/state.py::_prune` and its `retained_tables`, `lionhub/src/lionhub/orchestration/scheduler/db_maintenance.py::_prune_session_chunk`, `lionhub/src/lionhub/orchestration/scheduler/db_maintenance.py::_prune_run_chunk` | Protect the complete resolving links: `plays.session_id`, invocation-to-sessions, and schedule-run-to-invocation-to-sessions. Archive history for removed entities. If their own entity survives, disposition history that loses its last resolver under the retention policy. |
| `lionhub/src/lionhub/state/db.py::StateDB.delete_schedule`, `lionhub/src/lionhub/state/lifecycle/schedules.py::ScheduleLifecycleAdapter.transition` to `deleted`, and `lionhub/src/lionhub/serve/daemon/services/schedules.py::delete_schedule` | Take the retention locks, lock the parent schedule, then check debt for all child schedule runs. Report a refused cascade separately from a missing schedule. |

Continue returning exact transaction-snapshot integers for the existing operator mutation.
For now-reactivation, one pre-change logical debt count gives both `candidate_before` and
`baselined`. The consumer was retired, so its `owed_before` is zero. After activation its
`owed_after` is zero at that cut. The post-baseline count is removed. Retire reports its
snapshot's pre-change debt as before. Start-all reports the remaining logical debt. An actual
ACK committed after the cutoff report snapshot does not revise that result. Fresh
now-registration and active registration keep their existing eligibility diagnostics.

Keep the exact pre-counts for operator mutations in their transaction. Read the
active attachment row in shared mode under the same PostgreSQL fence whose
exclusive mode protects the prune debt check. The attachment check reads
only. On SQLite it still takes the writer reservation. An already-active row
found in the first transaction establishes no cutoff or enrollment mutation.
If an absent or retired row may be created or reactivated,
end the read transaction and recheck state in a fresh exclusive transaction.
If another writer activated it in the meantime, return the existing active
registration without changing its cutoff or the epoch. Only the exclusive
transaction can publish a new cutoff and advance the epoch. It
serializes against producers, retention, and competing enrollment. Per-pass
catalog reflection and unclassified-history diagnostics run outside the
exclusive transaction. Operator mutations may keep their state-change-specific
counts in the snapshot that reports the result.

An attachment result describes that transaction's snapshot. It does not
authorize later delivery. Before serving a page, read active state and
apply the current cutoff and debt together. If retirement made the
registration inactive, stop and rewind. If it has reactivated, the current
cutoff governs even when the in-memory replay cursor was set earlier. The
final effect admission still performs its own active-and-owed check.

After `prepare` raises or times out, reread settlement and activity before
recording a prepare failure. An inactive replay stops and rewinds to its
previous cursor. An active settled event skips without an ACK or failure and
drops any backoff. An exact attempt returns `not_owed` for a settled event,
including when the enclosing preparation budget expires before the effect
starts. Keep this separate from invoke or ACK errors and preserve direct task
cancellation. A still-owed prepare failure uses the existing outcome and
bounded retry. Recovery of a detached effect keeps its existing admission.

### Settlement after pruning

Record a durable admission ID for each effect in the transaction that verifies active
registration and exact debt. On PostgreSQL this transaction uses the shared fence. On
SQLite it uses the writer reservation. Commit admission before running the effect.
Store the attempt's consumer, transition ID, and admission and settlement state in
`terminal_delivery_attempts` without a foreign key to the transition. This leaves the
attempt record available if the transition is removed. A pruning transaction marks
outstanding admissions to a removed transition as pruned under the same fence.
Index outstanding admissions by transition ID so pruning visits the attempts
associated with the affected transitions. A rollback of the prune rolls back its marks.

When an admitted attempt returns an acknowledgment-eligible outcome, settle it under
the fence. If the transition survives, write the physical ACK and record that commit on
the attempt in the same transaction. Later pruning leaves that outcome available for
ambiguous-write readback and does not reclassify it as settlement after prune.
If the transition is gone and the same admission has a prune mark, record
`settled_after_prune` on the attempt and increment the consumer's persisted count once
in the same transaction. A missing transition alone proves neither admission nor
delivery. Without the matching admission and prune mark, the missing-row case records
no settlement. Retrying the same admission is idempotent. After an ambiguous commit,
read back the admission's settlement state separately from `is_acknowledged`.
A transient settlement write failure retries persistence with the same admission
and accepted outcome. It never re-runs the effect.

Exact, replay, late, deferred and keeper paths report `settled_after_prune` separately
from succeeded physical ACKs and failures. A confirmed settlement does not increment
failures or enter delivery backoff. Consumer inspection exposes the persisted count in
human and machine listing on SQLite. The daemon reports the same persisted total for its
consumer on either backend through
`lionhub/src/lionhub/orchestration/scheduler/terminal_reconciliation.py::run_terminal_reconciliation`.
The total survives attempt-record cleanup. The same operator surfaces also expose
a separate store-wide persisted count of resolver-pruned transitions, even
with zero consumer rows. Show it separately in human output and in a
top-level machine field. It counts each newly marked transition once, even
if its history is later archived. It is independent of consumer registration
and admitted-attempt settlement. Keep pending admissions available while
their owners can still settle them, including detached effects. The handler wait budget
does not prove an effect has ended. Reclaim unresolved records only after the owner is
known to have stopped and can no longer settle. Compact completed records after the
retry and readback lifetime has elapsed. The persisted counter measures settled
attempts and does not count every transition removed during retirement.

### Native upgrade and maintenance

Add the epoch row, a per-transition epoch, a consumer cutoff, the admission and settlement
storage, a nullable `status_transitions.resolver_pruned_at`, a store-wide durable
`terminal_resolver_pruned_total` counter in the enrollment state row, and an
index for eligible epoch lookups.
Set the timestamp and increment the counter in the same retention transaction,
counting only rows whose timestamp was previously unset. The enrollment migration
ships at the next schema version, allocated and recorded here at implementation.
If the ADR-0141 preservation change ships in the same release, both changes share
one version and one offline cutover. Otherwise each takes its own version in
implementation order. Store history that predates the native migration at epoch
zero if it is eligible. Preserve all existing acknowledgments and initialize
consumer cutoffs as absent.
Ineligible and unclassified rows remain distinct and have no epoch-based eligibility.
In the native migration, backfill eligible history to epoch zero and validate a constraint
that requires a non-null epoch whenever `delivery_eligible IS TRUE`. Both native schema
builders and the migration enforce it
(`lionhub/src/lionhub/state/schema.sql`, `lionhub/src/lionhub/state/schema_meta.py`).
In `lionhub/src/lionhub/state/db.py::StateDB._apply_schema`, after
`lionhub/src/lionhub/state/db.py::StateDB._classify_terminal_delivery_history_once`, backfill
the eligible rows before enforcing the constraint. On migrated SQLite stores,
install and validate INSERT and UPDATE triggers that reject eligible rows
without an epoch before stamping the new version. PostgreSQL validates the
native check constraint. New eligible writers supply the current epoch
explicitly. An implicit zero default would acknowledge late writes incorrectly. Readers and
enrollment operate only against the validated schema. Keep compatibility-mode refusal.

Require an offline, coordinated cutover for the native store. Quiesce and close handles in
every old producer, consumer, daemon and client using the store, and stop old instances from
reopening it during the migration. The open-time version check cannot exclude a handle that
is already open (`lionhub/src/lionhub/state/db.py::StateDB._open`). Fresh native writable
opens compare versions. True read-only SQLite file opens skip the general
open-time check because they perform no writes
(`lionhub/src/lionhub/state/db.py::read_only_open_supported`). Debt counts, consumer lists
and previews, and exact and paged replay must check the supported schema
version in the same read snapshot that supplies the result
(`lionhub/src/lionhub/state/lifecycle/deliveries.py::_check_schema`,
`lionhub/src/lionhub/state/lifecycle/consumer_inspection.py::list_consumers`). Refuse an
unsupported version through the existing schema and compatibility error
paths before interpreting eligibility, the cutoff or the resolver disposition.
A newer version uses the existing `SchemaTooNewError` contract. Binaries
shipped before this check can still open old or newer stores read-only and
produce inexact debt or replay reports. Do not use those reports to make
enrollment, replay or retention decisions. Migrate and verify the constraints
and version with no old handles present, then start the upgraded processes and enable cutoffs.
If the operator cannot fence off old instances, defer migration. Future fact-backed sources
need equivalent commit ordering before joining this baseline.

Routine pruning protects the current and resolving rows of each eligible
transition owed to an active consumer. A registered consumer that stops
reconciling still holds that protection.

At the enrollment proposal on 2026-11-14, `notify.settings.on_terminal`
still used project-gated preparation. It acknowledged events with no session
or ambiguous project, falling short of the context-independent delivery rule
in Scope and configuration.

Since 2026-11-15, the global settings consumer prepares its callback from the
committed transition. It checks for missing sessions and ambiguous projects
after the ACK decision.

PR #4396 added the physical-ACK guard for sessions on `dev/lionagi`.
Issue #4402 tracks the full linked-entity guard.
Apply it to explicit and age session pruning, CLI session pruning, run
pruning, mirror absorption, and schedule cascades. Resolve the entire deletion
set against `plays.session_id`, invocation sessions, and the schedule run's
invocation and its sessions. Use the consumer's resolution rule. For the
project-gated settings consumer at that cutover, a session with a null
project could not resolve an invocation or a schedule run through that
invocation. Multiple distinct projects made the context ambiguous. Global
replay reports these cases as post-acknowledgment diagnostics
(`lionhub/src/lionhub/orchestration/scheduler/terminal_reconciliation.py::_global_context_diagnostics`).
Stabilize every surviving link used to prove resolution through the write
boundary. Serialize link creation, reparenting, detachment and project changes
with that check, or retain affected candidates whose survival cannot be
proved. This includes `lionhub/src/lionhub/state/db.py::StateDB.attach_session_invocation`,
`lionhub/src/lionhub/state/db.py::StateDB.update_session`,
`lionhub/src/lionhub/state/db.py::StateDB.set_session_provenance`,
`lionhub/src/lionhub/state/db.py::StateDB.update_play` and
`lionhub/src/lionhub/state/db.py::StateDB.update_schedule_run`.
Use the same debt and resolver checks for detachments through those writers.

Keep existing terminal-state and worker-ownership guards. The CLI's
`lionhub/src/lionhub/serve/cli/state.py::_prune` currently selects on age and
worker ownership and protects every session linked by `retained_tables`,
including plays. Add the terminal-state predicate to its preview and apply
selection. Preserve its existing protection for those explicit references.
The resolver disposition below applies when the path can actually remove the
last resolver.

Keep a parent's last resolver while that parent is still nonterminal and can
emit its terminal transition. Once the parent is terminal, use its committed
history and the debt rule before removing the resolver. Keep the parent or
the links it uses stable through that decision. If a schedule cascade would
remove an owed child or a last resolver protected by this rule, refuse the
delete for the entire schedule and report the refusal separately from a
missing schedule. Keep the schedule row locked from the child check through
delete. The schema's schedule-run cascade otherwise removes those runs with
the parent schedule (`lionhub/src/lionhub/state/schema.sql`). Refuse the entire delete
if a surviving dependency would prevent it. Report the dependency refusal
through the same result boundary before a partial deletion or receipt.

When no active consumer owes the affected history, apply the following
retention rules under the same fence:

1. **Own entity removed.** Write the own-history audit archive and receipt
   in the same StateDB transaction that deletes the physical ACK children,
   their transition rows, and the entity. The manifest lists the actual
   removed transition and ACK rows. This is new for every path in the table.
   Store the archived history and its manifest receipt under a durable
   deletion identity in the state database. Read back that identity after
   uncertain commit before repeating a deletion. A CLI preview uses the
   eligibility rules without publishing archives or receipts.
   The ordinary external ZIP is optional. StateDB owns the database write
   and has no dependency on LionHub's ZIP code. Without a ZIP, key the
   receipt by store and the StateDB own-history archive's durable identity
   and digest. Each removal path's deletion and detachment rules for other
   rows still apply under the retention fence and dependency checks. These
   rules can delete orphaned messages and progressions, detach surviving
   soft links, and retain rows protected by surviving references. The
   own-history archive covers only the removed transitions and ACKs.
   Mark outstanding admissions to removed transitions as pruned. A subsequent
   `start="all"` owes no removed transition, while an admitted effect can
   still record `settled_after_prune` when it completes.
2. **Own entity survives, last resolver removed.** Keep the transition as
   audit history. Set `resolver_pruned_at` on that transition's existing
   primary key and increment the store total under the same retention fence.
   One transition record settles replayable debt for every present and
   future consumer. Exclude it from consumer counts, exact and paged replay,
   and final admission. Neither a new `start="all"` registration nor
   reactivation makes it owed again. Like rule 1's removed transitions, the
   disposition is a retention outcome for a transition that no active consumer
   owes and that a later `start="all"` registration cannot receive regardless of
   its preparation, distinct from the context labels in Scope and configuration
   for retained events owed to an active subscription. The disposition itself
   creates no ACK, no failure and no `no_session` attempt. An already-admitted
   effect that completes while its
   transition survives keeps the physical ACK behavior above. An active
   consumer's owed transition retains its resolver, so the disposition only
   arises once no active consumer owes it. A transition can retain an earlier
   physical ACK when it acquires a disposition. A completion admitted before
   pruning can also write a physical ACK to a transition that now has a
   disposition. The ACK records the consumer's completed effect and the
   disposition records the loss of a resolver. Count each fact once in its
   own measure.

| Entity removal path | History behavior before this amendment |
| --- | --- |
| `lionhub/src/lionhub/orchestration/scheduler/db_maintenance.py::_prune_session_chunk`, shared by explicit `lionhub/src/lionhub/orchestration/scheduler/db_maintenance.py::prune_terminal_sessions_by_id` and age-based `lionhub/src/lionhub/orchestration/scheduler/db_maintenance.py::prune_old_data` | Deletes session transitions with no ACK children. An ACK referencing a transition prevents its deletion and rolls back the chunk. The optional ZIP covers other session dependencies. Add ACK deletion before transition deletion, with the own-history archive and receipt. |
| `lionhub/src/lionhub/state/db.py::StateDB.delete_imported_session` | Deletes the imported session's ACKs and transitions without an own-history archive or receipt. Add both for mirror absorption. |
| `lionhub/src/lionhub/serve/cli/state.py::_prune` and `lionhub/src/lionhub/orchestration/scheduler/db_maintenance.py::_prune_run_chunk` | Delete sessions or runs and leave their own transition history in the store. Add ACK and transition cleanup together with the archive and receipt. For run pruning, removing the run's own transitions and ACKs is new behavior. |
| `lionhub/src/lionhub/state/db.py::StateDB.delete_schedule` and `lionhub/src/lionhub/state/lifecycle/schedules.py::ScheduleLifecycleAdapter.transition` to `deleted` | Both delete the schedule and cascade its runs. Studio's `lionhub/src/lionhub/serve/daemon/services/schedules.py::delete_schedule` delegates to StateDB. Polymorphic history has no entity foreign key, so the cascade leaves the schedule and run history behind. Archive and receipt the previous history and ACKs for the schedule and every deleted run. |

Keep the new `deleted` audit event in the live schedule history. It records
the deletion and remains the row that prevents reuse of the definition's ID
(`lionhub/src/lionhub/state/lifecycle/schedules.py::ScheduleLifecycleAdapter.record_change`,
`lionhub/src/lionhub/state/lifecycle/schedules.py::ScheduleLifecycleAdapter.assert_id_available`).

ACKs reference transitions without a cascade in
`lionhub/src/lionhub/state/schema.sql`. Neither foreign-key entity cascades nor consumer
retirement remove ACKs implicitly. Dispatch retention removes outbox rows,
and `lionhub/src/lionhub/orchestration/scheduler/retention_archive.py::read_archive_chunk`
only decodes a ZIP. Those paths remove no own lifecycle history.

When configured, prepare the external ZIP in a separate read unit. Capture
the candidate rows and every potentially deleted dependent row or detached
preimage together from a stable read snapshot.
Close it before writing, sealing or verifying the archive. During filesystem
work the chunk holds neither the fence nor the retention table locks.
Then open the delete transaction, take the exclusive fence and the listed
locks, lock candidates in stable order and recheck terminal state, worker
protection, debt, row contents and dependent membership. The locked recheck
alone cannot authorize later broad deletes or detachments under PostgreSQL
READ COMMITTED. Restrict each write to covered primary keys and matching
locked preimages. Protect surviving dependency links through commit, using
key-conflicting locks for foreign-key dependents and fencing soft-link
writers. A message or progression that becomes unreferenced after the
snapshot stays if it lacks archive coverage. If an uncovered dependent
prevents an entity delete, retain the root with its dependencies. Verify that
the actual changed keys match the manifest before committing. The same write
unit records the removed rows and detachments as an authoritative manifest
receipt, keyed by store, immutable archive identity and digest. The archive
may be a superset of that manifest. Retained rows neither count as removed
nor belong to the restorable subset.

A retry after a confirmed `55P03`, `40P01` or `40001` rollback repeats the
database unit only. Reacquire locks and revalidate row preimages and dependent
membership against the same staged archive before writing.
A crash between archive and commit leaves no committed deletion receipt.
On restart reconcile by the archive identity and digest against the store's
receipt, after confirming any old transaction has ended. No receipt means
zero deletions from that archive. A committed receipt can be read or exported
again without deletion or accounting twice. The sealed ZIP and its candidate
inventory remain immutable. A missing or mismatched external archive for a
receipt that names it is a recovery error. This order also makes
the reverse entity locking against `insert_messages` retryable.

Mirror reconciliation can add eligible events to imported sessions through
`lionhub/src/lionhub/state/_mirror_common.py::reconcile_status`. Absorption checks debt
and dependencies before detaching or deleting any row. In
`lionhub/src/lionhub/state/db.py::StateDB.delete_imported_session`, a debt deferral is
distinct from deleted, absent or ineligible. Persist both candidate session
IDs for a debt-deferred rollout before leaving it pending, including a
pre-header ID derived from the file stem. While pending, exclude the rollout
from ordinary import and status reconciliation. Retry the explicit IDs
before the file-age gate and independently of the one-time backfill latch,
including on the next invocation of one-pass mirror mode. Close the pending
record only when absorption or a definitive ineligible or absent result
resolves it. A pending backfill does not latch completion. Existing failure
and worker-protection outcomes retain their own handling.

### Consequences of commit-ordered enrollment

- **Exclusive work delays writes and acknowledgments.** Archive I/O is outside
  the exclusive section. The section covers the bounded chunk's locked
  recheck and destructive SQL, including its receipt. Shared scheduler
  pruning defaults to 100 candidate roots
  (`lionhub/src/lionhub/orchestration/scheduler/settings.py`).
  Dependency cardinality, indexed reference checks and exact reporting count
  queries still affect hold time. Keep the remaining SQL and each retry within
  the original operation deadline, measure the holder duration and report it.
  Whole-store CLI pruning needs its own bounded units. The commit order itself
  establishes no fixed wall-time bound.
- **Producer budgets also apply while waiting on the fence.** At the source pin,
  cancel and quarantine use 5 s
  (`lionhub/src/lionhub/state/lifecycle/service.py::SQLAlchemyLifecycleService.guarded_cancel_session`,
  `lionhub/src/lionhub/state/lifecycle/service.py::SQLAlchemyLifecycleService.guarded_quarantine_disposition`).
  Import absorption uses a 250 ms PostgreSQL lock timeout and its proposed
  retry budget permits at most three attempts, subject to the original deadline
  (`lionhub/src/lionhub/state/db.py::StateDB.delete_imported_session`). The Studio
  readiness probe defaults to 1,000 ms for its SQLite read
  (`lionhub/src/lionhub/serve/daemon/services/admin.py::store_probe`). The reconciliation
  budget defaults to 10 s and is checked across pages
  (`lionhub/src/lionhub/state/lifecycle/reconciler.py::TerminalReconciler.run_pass`,
  `lionhub/src/lionhub/orchestration/scheduler/settings.py`).
  Moving external archive I/O shortens the retention write window on both
  backends. The already-active attachment path uses a shared fence on
  PostgreSQL, while SQLite still serializes the check with its writer
  reservation. Verify measured holds against those budgets on both backends.
- **A newly owed backdated event can miss the current pass.** Its key precedes
  the current cursor. The next traversal reads it after an empty page resets
  the cursor. This delays it by one pass when there is enough budget to wrap.
  A budget or capacity stop can postpone that wrap.

- **Migration requires an offline cutover.** The operator must stop old clients that
  can read or write the store and verify the upgrade before restarting participants.
  Availability during the upgrade depends on the deployment's ability to coordinate
  the shutdown and restart.
  A resumed run's availability, deferred launch or flow preflight may today
  open SQLite read-only before triggering an effect. Such a read proves the
  row exists or is terminal, but supplies no writer compatibility proof
  (`lionhub/src/lionhub/serve/daemon/services/run_resume.py::resume_availability`,
  `lionhub/src/lionhub/serve/daemon/services/run_resume_worker.py::_wait_for_terminal`,
  `lionhub/src/lionhub/serve/cli/orchestrate/flow.py::_validate_flow_invocation`).
  When supported clients use these reads as effect gates, check the schema
  version before reporting readiness or starting work. The offline stop
  covers older clients that cannot perform that check.

### Verification required with implementation

1. In SQLite and PostgreSQL, run backdated writes on both sides of the fence, including a
   producer holding its lock when enrollment starts, a producer arriving after enrollment,
   and a rollback. Use real transactions and deterministic barriers. Include the direct
   Studio writer and verify that an unstamped eligible write fails.
2. Verify exact and paged debt, list and preview, prior physical ACKs and zero physical
   baseline rows. Verify actual late ACK and ambiguous-write readback, both start modes,
   retired and active re-registration, competing transitions and enrollment, and logical
   ACK distinction. Add a concurrent same-consumer enrollment arm and preserve actual
   PostgreSQL ACK conflict coverage. Pause exact and replay preparation, retire and
   reactivate with `now`, and verify that final admission skips the covered event.
   Verify that an owed event ahead of the cursor can proceed in the same pass,
   and a backdated owed event proceeds on the traversal after an empty page
   resets the cursor. Use an explicit pass budget in that test. Cover a
   concurrent physical ACK separately. Repeat with a prepare exception and
   timeout in exact and replay paths, with expired backoff, with inactive
   registration, and with a still-owed event. Assert the settled and inactive
   paths create no attempt, failure or ACK, settled replay clears backoff, and
   inactive replay rewinds. Caller cancellation still propagates.
   On both backends, admit and hold an effect, retire on another connection, prune the
   transition, then complete the effect. Verify a durable `settled_after_prune` outcome,
   one increment in operator inspection or metrics, no FK error or physical ACK, and no
   failure or backoff. Retry the same admission and check the count stays unchanged.
   Use a missing-row control with no admission. Also finish an admitted attempt while
   its transition survives and verify the normal physical ACK.
3. Migrate an existing database with active and retired identities, physical ACKs and
   eligibility classes. Verify rollback, refusal on fresh older writable opens,
   and a coordinated restart that closes every old handle. Exercise a shipped
   older SQLite read-only reader against the migrated fixture and record its
   cutoff-blind output as an inexact legacy observation. Verify current
   inspection and replay refuse both a newer unsupported version and an
   unmigrated older store before returning a count, preview or candidate.
   Ordinary read-only inspection may still open those fixtures. Check resume
   availability, deferred resume launch and invocation flow preflight separately
   against both fixtures. Each must refuse before reporting ready or starting
   a process.
   Cover classification
   before epoch backfill and verify eligible INSERT and UPDATE without epochs
   are rejected on migrated SQLite and PostgreSQL. Include SQLite private and
   shared-memory stores, the raw keeper and the runner's PostgreSQL fixture.
4. Exercise the prune cases from #4393 before and after applying a cutoff. Confirm owed-only,
   mixed and retired behavior, physical child deletion and no dangling ACKs. Run the CLI,
   explicit session and age paths, including removal of a schedule run and of the last
   session resolving an owed play, invocation or schedule run. Race fresh and existing
   `all` enrollment, retirement and ACK against prune. Verify that import absorption
   defers without changing any row and can retry after debt clears.
   Check that an idle active registration retains its debt. In each remover
   exercise removal of an entity with history, keeping its archive and
   removing own history and ACK children. Compare both sets with the archive
   manifest. Reactivate with `all` and verify removed history contributes no
   debt. Verify a previously admitted, late completion records
   `settled_after_prune`.
   Exercise the surviving-entity case where applicable. Verify the marked
   audit row and one resolver-pruned count. Neither the reactivated consumer
   nor a consumer first registered with `all` after pruning sees an attempt,
   ACK, failure or `no_session`. For each consumer, assert their owed count,
   exact selection, paged replay, and inspection or preview all exclude the
   transition. Also check its store-wide disposition total with zero consumer
   rows. A prior admitted completion on a surviving transition writes its
   ordinary physical ACK without changing the disposition total. Include
   active debt controls that retain the resolving rows for each case.
   Include a terminal invocation with a qualifying project-bearing session and a
   second session without a project. While retention relies on the old link,
   use `StateDB.attach_session_invocation` on a second connection to attempt to
   reparent the qualifying project-bearing session to a different invocation.
   With active debt, assert the last-resolver move is refused and the old
   invocation keeps its qualifying resolver. With no active debt, let the
   session move and check the debt and resolver state after both transactions
   commit. The old invocation's surviving history must have the disposition
   that excludes it from future debt.
   Keep the last resolver for a nonterminal parent with no terminal event,
   then exercise terminal completion and the subsequent debt check.
5. Run fresh now-registration, now-reactivation, operator retire, active attachment and
   uncontended terminal writes at 10,000, 100,000 and 1,000,000 rows. Repeat the SQLite
   witness with a live PostgreSQL comparison. Include old ACK-heavy history and nonempty
   unclassified history. Report holder and terminal write timing, which exact scans remain
   under the fence, and the unchanged write-time eligibility classification.
6. On PostgreSQL, hold each fence mode across real transactions. Verify that the cutoff
   observes a producer committed before the exclusive grant and excludes later writes,
   including rollback and backdated controls. Check same-consumer races, a bounded
   lock timeout followed by a fresh attempt, and terminal retry exhaustion without
   changes to epoch, cutoff, history or ACK.

7. Verify a schedule cascade is refused through StateDB, the typed lifecycle
   adapter, and the Studio route when any child run has owed history, and that
   all three report it separately from absence. Add a running-child witness
   with no terminal history and a separate surviving dependent-reference
   fixture. Neither may leave any partial deletion or receipt. Acknowledge
   the last owed transition, resolve the fixture dependencies, then delete
   and verify the archive and settled outcomes.
8. Run the mirror per-file and backfill callers with debt on a duplicate
   imported session. Assert that `orchestrated` and `backfilled` remain
   unlatched for pending work and that the deferred session stays available.
   Also create deferred work after the one-time backfill has completed, with
   an earlier stem-based session ID missing originator metadata. Verify no
   import or status reconciliation touches pending rows. Settle the debt,
   age the file out of the scan window, and retry via the pending IDs in
   the periodic loop and a later one-pass invocation.
9. Exercise real PostgreSQL caller-owned transactions under a held fence.
   Cover raw `StateDB.transaction`, Studio ingress, the two session creation
   parents of `_create_session_in_tx`, cursor-claim creation and direct
   tombstone replacement. Verify they are waiting before their first entity
   or FK lock. Test rejection of shared-to-exclusive acquisition and of
   unfenced eligible ingress. Exercise unfenced, ineligible creation
   history for schedule runs, invocations, plays, and non-execution
   show, team, dispatch and schedule-definition history as controls.
   Race `insert_messages` and retention to show either safe completion or
   fresh retries after rollback.
10. Block archive publication before deletion. On another connection register
    a consumer and acknowledge one candidate while the archive is blocked.
    Verify the delete recheck leaves the newly owed candidate, the archive
    holds both, and the receipt identifies only the deletion. On both
    backends, change a progression membership and a surviving foreign-key
    link while staging or before a fresh retry. Verify that changed or
    uncovered rows are retained, or the write rolls back. A receipt's actual
    removed history and ACK keys must match committed writes. Without an
    external archive configured, look up the atomic receipt by store and
    the StateDB archive's identity and digest and match the removed
    transition and ACK keys. Exercise orphan cleanup, protection for
    surviving references and soft-link detachment on a path that performs
    them. A forced rollback must leave neither receipt nor row changes.
    Test a crash after archive sealing and before the database write, and
    after database commit and before reading or exporting the receipt.
    Restart counts zero in the first case and reads the same receipt once in
    the second. The candidate archive stays immutable. Measure both lock
    windows separately.

## Amendment: identity-unverified dispositions launch no scheduler follow-up

- **Status**: Accepted
- **Date**: 2026-11-29

### Context

A run whose operating-system process identity cannot be verified is resolved by an
operator disposition: `failed`, `aborted` or `cancelled`, with reason code
`run.failed.identity_unverified`, `run.aborted.identity_unverified` or
`run.cancelled.identity_unverified` (`lionhub/src/lionhub/state/reasons.py`, written by
`lionhub/src/lionhub/state/lifecycle/service.py::SQLAlchemyLifecycleService.guarded_quarantine_disposition`
on a session or an invocation). The disposition records the operator's decision. It says
nothing about how the process ended, and the process may still be running.

Today that terminal write is treated like any other. Every consumer receives it. The
scheduler does not see that it was a disposition: it resolves an invocation's outcome from
its child sessions' statuses and assigns its own reason codes
(`lionhub/src/lionhub/orchestration/scheduler/scheduler_state.py::resolve_invocation_terminal`),
so a disposed child session resolves as an ordinary failed, aborted or cancelled
invocation, and the schedule's `on_fail` action launches.

### Decisions

1. **Reporting consumers still receive it.** The built-in consumers below report a
   terminal event and receive a disposition exactly as they receive any other terminal
   event. The envelope's `reason_code`, defined by this record's D2, is how a reader tells
   a disposition from an observed end.
   - two consumers that share the name `notify.settings.on_terminal` in two separate
     registries, so neither replaces the other: Studio's durable settings consumer, a
     `TerminalReconciler` consumer
     (`lionhub/src/lionhub/orchestration/scheduler/terminal_reconciliation.py::run_terminal_reconciliation`,
     `lionhub/src/lionhub/state/lifecycle/settings_delivery.py`), and the in-process handler
     that the CLI and Studio startup register from the same settings in the process-local
     `TerminalCallbackRegistry`, which replaces a same-name registration in place
     (`lionhub/src/lionhub/state/lifecycle/notify_settings.py::register_settings_terminal_callback`);
   - the scoped handler `notify.settings.on_terminal.<kind>.<id>`
     (`lionhub/src/lionhub/state/lifecycle/notify_settings.py`);
   - `notify.schedule.invocation.<id>` (`lionhub/src/lionhub/orchestration/scheduler/engine.py`);
   - `notify.flow.<kind>.<id>` (`lionhub/src/lionhub/serve/cli/orchestrate/_notify.py`).

   A notifier command or Python callable the operator configured for these runs as
   configured. What it does is the operator's choice, as it is for every other terminal
   event.
2. **The scheduler's resolved outcome carries the disposition.** When the invocation row
   or any of its child sessions carries one of the three codes, `resolve_invocation_terminal`
   returns that disposition's status and reason code ahead of its existing precedence: any
   disposition outranks every ordinary child outcome. When several do, the existing order
   picks among the dispositions: `failed`, then `aborted`, then `cancelled`. So an
   invocation with one child disposed as `cancelled` and another child that failed
   ordinarily resolves as `cancelled` with `run.cancelled.identity_unverified`. The evidence
   references are collected as today.
3. **Scheduler chaining never launches from it.** The check lives in `_chain_selection`
   (`lionhub/src/lionhub/orchestration/scheduler/engine.py`), the one function that both
   selection sites call: `SchedulerEngine._fire_inner` and
   `SchedulerEngine._reconcile_dispatched_orphans`. A caller added later inherits it.
   `_chain_selection` takes only the schedule, the success flag and the chain depth today,
   so the implementing change adds the resolved reason code to its arguments.
   When the resolved reason code is one of the three codes, the selection is `none` and no
   follow-up launches. The schedule run records
   `{"kind": "chain_decision", "v": 1, "ref": "none"}` under ADR-0141 D1. That ADR's
   three-value set is kept, and no new value is added. The schedule run's terminal status,
   its reason code, which is the disposition's, and its signal are written as today, so the
   row itself says why nothing followed.

   The scheduler reads the child rows once per path. On the fire path it reads them when
   the leader process exits, which
   `lionhub/src/lionhub/orchestration/scheduler/subprocess.py::spawn_and_wait` reports by
   returning the exit code. On startup recovery it reads them once every child session is
   terminal. Selection, the schedule run's terminal write and the follow-up launch then
   happen in one call with no second read of the child rows: `_fire_inner` resolves,
   selects, writes and calls `_fire`, in that order, and `_reconcile_dispatched_orphans`
   resolves, selects, writes and calls `_tracked_fire`, in that order. A disposition written
   before that read selects `none`. A disposition written after it, including one that lands
   between selection and launch, does not revoke the follow-up selected from the outcome the
   scheduler observed; it still reaches the reporting consumers in Decision 1.
4. **Programmatic registrations are not classified.**
   `TerminalCallbackRegistry.register` (`lionhub/src/lionhub/state/lifecycle/callbacks.py`)
   takes a name, a handler and optional kind and id filters. It records no effect class,
   so the registry cannot tell a reporting handler from one that launches work. The
   registry keeps delivering every terminal event, dispositions included. A registered
   handler that launches work filters on `reason_code` itself. The public runtime
   reference states this in the change that implements this amendment. This amendment adds no classification
   field. Withholding dispositions from every programmatic handler was rejected: it would
   silence reporting handlers, and it would leave their durable obligations unsettled.
5. **What it does not change.** The terminal write and its audit history, the
   reconciliation obligations, the epoch fence on quarantine state, and the actor
   recorded on a disposition stay as they are.

### Verify by

1. For each of the three dispositions, written on a child session and separately on the
   invocation row, on a schedule with an `on_fail` action, on the normal fire path and on
   the startup reconciliation path, no follow-up run is created. The schedule run's
   `chain_decision` is `none`, and its reason code is the disposition's.
2. Control: the same schedule with an ordinary failure reason launches its `on_fail`
   follow-up on both paths.
3. A disposition written after the scheduler's read leaves the follow-up it selected in
   place, and the disposition event still reaches the consumers in Decision 1.
4. Each built-in consumer in Decision 1, counting the two named
   `notify.settings.on_terminal` separately, receives the disposition event once on its
   own delivery path, carrying the disposition's reason code.
5. A handler registered through `TerminalCallbackRegistry.register` receives the
   disposition event with its reason code.
6. `li monitor run` resolves a disposed schedule run without waiting for a follow-up, as
   it does for any `none` decision.

## Proposed amendment: naming the file behind a terminal callback, and a bounded project search

- **Status**: Proposed
- **Date**: 2026-12-02

### Context

The project settings layer is the nearest `.lionagi/settings.yaml` found by walking up from
the run's directory. The walk stops only at the account home's own `.lionagi`
(`lionagi/_settings.py`). `LIONAGI_HOME` selects the global layer and the run store, and it
does not bound the walk. A replaced `HOME` does not bound it either. So a run started in a
scratch directory below a folder that holds `.lionagi/settings.yaml` takes that folder's
`notify.on_terminal`, even with a `HOME` and a `LIONAGI_HOME` of its own. Measured on
`4403b9ee`: with `HOME` and `LIONAGI_HOME` pointed at a fresh directory and a marker command
in `parent/.lionagi/settings.yaml`, `load_settings(project_dir="parent/plain/work")` returns
the marker. From a directory with no such ancestor it returns nothing.

Nothing tells the operator this before the run. The legacy handler resolves
`notify.on_terminal` from the merged settings object (`resolve_notify_config`), and the merge
keeps no record of which file each value came from. The merge also concatenates lists: with
`adapter.argv: [global-notifier, --from-global]` in the global file and
`adapter.argv: [--from-project]` in the project file, the legacy handler resolves to
`(global-notifier, --from-global, --from-project)`, one command built from two files
(measured on `4403b9ee`). `classify_notify_provenance` resolves the raw layers separately, but
nothing calls it yet.

The walk is also written twice. `load_settings` tests each candidate with `Path.is_file()`.
`find_project_settings_file` and `load_project_settings_layer` test it with
`_layer_entry_present`. The two disagree on a dangling settings link. Measured on `4403b9ee`,
with `child/.lionagi/settings.yaml` a link to a missing file and a marker command in
`parent/.lionagi/settings.yaml`: from `child/work`, `load_settings` skips the link and returns
the parent's marker, `find_project_settings_file` names the link, and
`load_project_settings_layer` raises `FileNotFoundError`. A read that explains a run's
settings is only true if it walks the way the run walks.

### Decisions

1. **One walk.** `load_settings`, `find_project_settings_file` and
   `load_project_settings_layer` find the project file through one function. It keeps the
   test `find_project_settings_file` applies today: an entry at the nearest
   `.lionagi/settings.yaml` that is present but is not a readable file, a dangling link
   included, is the project file. `find_project_settings_file` returns that path and does not
   raise; `load_settings` and `load_project_settings_layer` both raise the read failure. None
   of the three reads a farther file. So `load_settings` raises where it now reads the
   parent's file. The walk still ends with no project file at the account home's own
   `.lionagi`; the account home is the one the password database names for the process's
   user, never `HOME`, and the two are compared as one directory, so a link or another
   spelling of it is resolved. The walk also ends with no project file at the global
   settings file `user_settings_path()` names, compared as one file in the same way, so with
   `HOME` and `LIONAGI_HOME` inside the run's directory the global file is not read a second
   time as the project layer. The trust check of ADR-0088 Amendment 2 is unchanged.
2. **A search root.** When `LIONAGI_PROJECT_SEARCH_ROOT` names a directory, the walk examines
   the run's directory and its parents up to and including that directory, and nothing above
   it. A `.lionagi/settings.yaml` inside the root is read as today, so a test can still place
   one there. Under a root, the walk starts from the run's directory with its links resolved
   and goes up through the parents of that resolved path, and the root is compared with its
   links resolved too. A directory reached through a link is therefore judged by where it
   is, not by the name it was reached by. A run whose resolved directory is not inside the
   resolved root has no project layer. A `.lionagi/settings.yaml` the walk finds inside the
   root whose path resolves outside it, through a link at the file or at its `.lionagi`
   directory, is a read failure that names both paths. It is not skipped: as with the
   dangling link of Decision 1, it ends the search and nothing farther is read. Without a
   root the walk is today's, over the run's directory made absolute with its links kept as
   written: a relative path such as `.` starts from the working directory, and a `..`
   removes the name before it as text, without reading the filesystem, so `link/..` is the
   directory that holds `link` wherever `link` points. The value must be an absolute path
   to an existing directory. Any other value raises a `ConfigurationError` naming the
   variable and the value at the first settings read, instead of falling back to an
   unbounded walk.
   Unset or empty means today's walk.

   The root bounds every reader of the project layer, not only `notify.on_terminal`. The walk
   is shared, and a parent folder's hooks or agent settings reach a scratch run the same way
   its callback does. Child processes inherit the variable with the rest of the environment,
   so the agents a scratch run starts stay inside the same root. The global layer is
   untouched: `LIONAGI_HOME` already selects it, and `SettingsLocationError` already refuses
   to fall back to `~/.lionagi`.

   The documented isolated run mode is `HOME`, `LIONAGI_HOME` and
   `LIONAGI_PROJECT_SEARCH_ROOT` all pointed into one scratch directory. The settings
   reference and `docs/internals/ci.md` say so in the change that implements this amendment.
3. **A read that names the source.** `explain_notify_settings(project_dir=None)` in
   `lionhub/src/lionhub/state/lifecycle/notify_settings.py` returns the following without
   starting any process:
   - the global settings path, and whether it exists;
   - the project settings path the walk found, or none, and where it resolves when it is a
     link; the search root in force and whether the run's directory was inside it, or, when
     the variable is unset or empty, that the search is unbounded;
   - the effective legacy `notify.on_terminal`, and for each part of it the file that
     supplied it. The parts are the whole value when it is a string, and otherwise `enabled`,
     `adapter.kind`, `adapter.ref` and each element of a list (`adapter.argv`,
     `filter.kinds`, `filter.ids`), so a list built from two files shows which elements came
     from which;
   - the legacy resolution, a handler or the rejection reason, equal to what
     `resolve_notify_config` returns for the same directory;
   - the durable classification that `classify_notify_provenance` gives the same two raw
     layers;
   - that a per-run `--notify`, or a notifier a program registers for one run, replaces the
     settings value for that run, and, when `LIONAGI_MCP_NOTIFY_COMMAND` is set, that it
     replaces the settings adapter for runs the MCP server starts.

   The read and `load_settings` share one merge. It merges the layers in order and records,
   for each part, the file the part came from, following the merge's own rules: mappings
   merge key by key, two lists concatenate, and anything else replaces. `load_settings`
   returns the merged value and drops the record; the read keeps both. There is no second
   attribution pass: the read takes each value and the file it came from out of that one
   call, so the value it shows is the value the run uses, and a test holds the record to
   that value under each of those rules.

   `li doctor --notify-settings [--project-dir DIR] [--json]` prints the read and runs in
   place of the ordinary checks, as `--probe-anthropic-account` does. It exits 0 when the
   read completes, whatever the settings say, and 1 when a settings file cannot be read or
   `LIONAGI_PROJECT_SEARCH_ROOT` is invalid, naming the file or the variable and the error.
   Values are printed as the files hold them, arguments included; a notifier keeps a secret
   in its environment, not in its arguments.
4. **What it does not change.** Legacy precedence (per-run override, then project, then
   global) and the legacy merge, list concatenation included, stay as they are. Durable mode
   keeps the rules of this record's own D3 above; its "nearest project file" now means the
   nearest one the walk of Decision 2 reaches. The search root is opt-in: unset, a run still
   takes a parent directory's project settings as it does today.
   `LIONAGI_MCP_NOTIFY_COMMAND` keeps its meaning.

### Consequences

- A launcher that starts runs in scratch directories is expected to set
  `LIONAGI_PROJECT_SEARCH_ROOT`. Without it such a run still takes whatever project settings
  sit above its scratch directory, and the read says the search is unbounded.
- `load_settings` raises where it used to pass over an unreadable nearest project file to a
  farther one: a dangling link, a directory at that path, and under a root a link that
  leads out of it. The error names the file, so the fix is to repair or remove that entry.

### Verify by

1. A marker command in `parent/.lionagi/settings.yaml`, and a run in a scratch directory below
   `parent` with `HOME`, `LIONAGI_HOME` and `LIONAGI_PROJECT_SEARCH_ROOT` in that scratch
   directory and `LIONAGI_MCP_NOTIFY_COMMAND` unset: the run ends and the marker never
   fires, through the CLI handler and through the MCP server's terminal hook.
   `explain_notify_settings` names no project file, names the root in force and says the
   run's directory was inside it.
2. Control: the same run without `LIONAGI_PROJECT_SEARCH_ROOT` fires the marker once, and
   `explain_notify_settings` names `parent/.lionagi/settings.yaml` as the source of
   `notify.on_terminal` and says the search is unbounded.
3. A `.lionagi/settings.yaml` at the search root itself is read.
4. A run directory outside the root has no project layer, and the read says so.
5. A relative, missing or non-directory root makes `load_settings` raise `ConfigurationError`
   naming the variable; the read reports it as its error, and `li doctor --notify-settings`
   exits 1.
6. A dangling link at the nearest `.lionagi/settings.yaml`, with a marker command in a
   farther one: all three readers name the link and stop there. `find_project_settings_file`
   returns it, the two loaders raise reading it, none of them reads the farther file, and
   the marker never fires.
7. The global file supplies `adapter.kind` and two `argv` elements and the project file one
   more: the read attributes each element to its file, and its resolution equals
   `resolve_notify_config`'s. For each merge rule (nested mappings, a list in both files, a
   value one file replaces with another shape) the read's value equals `load_settings`'s and
   every part of it has a file. Mutation: a read that works out the files in a pass of its
   own, one that replaces lists instead of joining them, fails this item.
8. The read starts no process: a marker command configured in both layers never runs.
9. A run directory reached through a link, whose lexical parents lie inside the root and
   hold a `.lionagi/settings.yaml` there, and whose resolved parents lie outside it: no
   project layer. Control: one whose name lies outside the root but which resolves inside it
   reads the project file inside the root.
10. A `.lionagi/settings.yaml` inside the root that links to a file outside it carrying a
    marker command: the marker never fires, `load_settings` raises naming both paths, and
    no farther file is read.
11. The isolated mode with the run's directory inside the scratch directory, and a marker
    command in the global file there: no project file is found, the merged `argv` holds
    the marker once, and the CLI handler and the MCP server's terminal hook each resolve
    it once. Control: a project file below the scratch directory that is not the global
    file is still read.
12. A relative run directory (`.`, and `a/b`) below a folder that holds
    `.lionagi/settings.yaml`, with no root set: the read and `load_settings` both take that
    folder's file, as they do for the same directory given as an absolute path.
