# ADR-0108: Agent-run steering at the turn-end boundary

- **Status**: Accepted (2026-08-02, PR #2773); Amendment 1 (2026-08-02) — the
  claim condition binds every consumer of a claimed row, not only the agent drain;
  Amendment 2 (2026-10-16) — a control command's run-id prefix reaches the `T`;
  Amendment 3 (2026-12-03): a completion marker continues a run at the turn-end boundary
- **Kind**: Aspirational
- **Area**: scheduling-control-plane
- **Date**: 2026-08-01
- **Relations**: extends ADR-0069

## Proposed amendment 4 (2026-12-13) for delivery from an inbox

**Proposed.** Existing control admission and claim rules remain in force.
An operator can follow an inbox for a named running session. The watcher delivers
a wake prompt in source order, resumes after interruption, exposes a heartbeat and
keeps a short, separately editable loop note. Delivery means the live recipient
durably accepted that prompt once. Showing it to the model, acting on it and
reporting the outcome are later steps. Amendment 1 still governs a consumer that
vanishes while applying a control.

### Source and destination

Bind the watch to an authorized source, its generation, a recipient and a stable
destination identity. Resolve the name at setup. On each new admission, require
the same live destination, scope and eligible consumer. A name reused by another
session cannot inherit mail or a note. ADR-0143 lets a resumed session reuse a
row, so its name or row alone cannot prove which launch is receiving. For a changed
launch, explicitly bind new deliveries to that launch. Never redirect an unresolved
handoff to a new launch.

A team inbox supplies ordinary messages addressed to the member or
broadcast to the team. Keep lifecycle signals out of the feed. Read a
snapshot in append order under the existing lock and release it before
handing anything off. Keep the message ID. The coordinator's consuming
read drops IDs and marks mail read before handing it to a round. Neither
that operation nor a human's read mark can stand in for delivery.
Preserve both existing behaviors. Delivery acts with the operator's
authority, so admit a message only when its authenticated author may
steer the recipient under the existing control admission rules; record
the author on the receipt, and refuse a message whose author cannot be
established. A refused message is recorded with its reason and does not
block the messages ordered after it.

Every reader must supply stable, non-reused IDs and replay in source order
from a durable position. Require a finite replay window in records and a
durable oldest position that can only advance within one generation. Refuse
setup without these bounds. For a team file, the reader can expose a bounded
suffix of the append log without changing the file or human read marks.
Use an explicit initial position or the oldest retained record for a new
watch. A reset, gap or unavailable saved position stops new deliveries with
a visible reason. Never jump to the newest item.
Treat message text as data. Only operator configuration chooses the reader,
destination and delivery command. Bound each record, batch and command duration.
Reject invalid input before invoking delivery and omit message bodies and
command output from diagnostics.
Run the delivery command as an argument vector without a shell under the
operator's own authority. Pass message text and the rendered prompt only
through standard input or a file the watcher owns. Neither belongs in an
argument or environment variable. Bound the command's output and never
deliver it to the session.

### One acceptance per message

Use the source identity including generation, message ID and destination identity
as the key. Render the prompt deterministically from the immutable source
record, bound destination and pinned template revision. Exclude mutable read
marks, the clock, heartbeat and pending count. Persist this revision, the key,
position and prompt fingerprint before handoff. Retrying must use the same
bytes even if the template changes. A changed record cannot replace a pending
one.

Hold a renewable lease per destination. A takeover increases a durable lease
number. Guard every pending write and cursor advance with the current number
and position. A successor must resolve the stored handoff before selecting
the next record. A stale command in flight can only repeat that handoff.
For each source, select the oldest outstanding message first.

1. Look up a prior receipt under the same authority. Return it for the same key
   and prompt even if the session has since ended. Different content for a used
   key is a conflict. No duplicate enqueue or redirection.
2. For a new key, check the live recipient and commit the prompt and receipt
   together. For an eligible local consumer, the existing message control is the
   handoff. Reuse the per-verb admission checks and turn boundaries of Decisions
   2 and 4. A new random control ID on each retry cannot satisfy this rule. An
   external recipient must implement the same durable, queryable receipt contract.
   A successful command exit alone is insufficient.
   The recipient claims the key atomically in that commit: a commit that finds a
   receipt already stored for the key writes nothing and answers as step 1 does,
   so overlapping handoffs of one key are accepted once.
3. Advance the saved source position only after a matching receipt. On a lost
   reply, look up that key or repeat the same handoff. Persist a failed attempt
   and retry with bounded backoff, keeping successors behind it. An uncertain
   downstream effect remains visible through the existing claim and resolution
   rules. It never triggers another wake. A refusal under the author rule is
   that key's receipt: it records the reason, satisfies this step, and is never
   retried, so the saved position advances past it.
4. Advance a durable cutoff at the recipient only past positions both outside
   the source replay window and covered by the saved cursor. Reject older
   handoffs even from a delayed command. Then prune receipts below the cutoff.
   A pending receipt survives until resolved. If the window overtakes a pending
   position, look up that receipt before reporting a gap. Never assume acceptance.
   Bound stored receipts per source and destination to the window size plus
   one pending receipt. Stop new admissions if cleanup cannot keep this bound.
   No ordering across unrelated sources is implied.

The CLI reports the bound target, last receipt, pending position, failure state
and heartbeat without embedding the prompt. Heartbeat advances during idle and
backoff periods. A monitor can distinguish a stale watcher from a live watcher
waiting to retry. A heartbeat never acknowledges mail.

### Loop note

The session or an authorized operator can read and replace its loop note
through the same CLI.
Use a bounded text value and a revision check to reject stale writes. A note
update cannot move the cursor, change a receipt or trigger delivery.

### Failure examples and acceptance checks

Take messages A, B and C for one destination. Mark A read and crash before
acceptance. Reading only unread mail on restart produces B, C. Reverse those
two writes and lose the reply after A is accepted. Retrying without a durable
recipient receipt produces A, A, B, C. With an atomic receipt, the second
handoff of A instead finds the first acceptance.

A finite model enumerated every sequence of zero through four choices followed
by a successful drain. Each choice interrupts before acceptance, rejects the
handoff, loses the reply after acceptance, interrupts before the cursor save or
completes that save. Across 781 sequences, read-first lost mail in 606 and
save-after without a receipt repeated mail in 658. All 781 receipt sequences
accepted A, B and C once in order. These counts describe the model. They assume
one ordered reader, stable retention and atomic recipient storage.

Before implementation is accepted, repeat both failures with a restart on SQLite
and PostgreSQL and a fake outside recipient. Include two competing watchers,
a stale lease, template changes, a delayed command after pruning, duplicate
and conflicting IDs, a human read during a handoff, a broadcast, a
failed command, a missing source position, a dead or replaced session, a late
claim result, a stale heartbeat and simultaneous note edits. Show failure and
recovery through the CLI. Verify that ordinary steering and team rounds still
work with no watcher configured.
Verify that shell syntax and argument-like tokens in a message arrive as
text without changing the command, its arguments or its environment. A
member who may post to the team inbox but may not steer the recipient
posts a message: no wake prompt is delivered, a refusal receipt exists, and
the next admitted message is delivered in order.

## Amendment 3 (2026-12-03): a completion marker continues a run at the turn-end boundary

A CLI-provider run ends when the provider's turn ends, which is when the model answers without a
tool call. A model that reports a step part-way through a task ends the run there, and `li agent`
cannot tell that end from a finished task. `resume_on_timeout` resumes only after a timeout, and
the API route's continuations do not apply to CLI providers.

A run may now declare a completion marker: a file under its working directory and a line of text
the file holds until the work is done, for example a report that reads `STATUS: PENDING` until it
is written. The turn-end loop of Decision 4 gains a second continuation source beside queued
steers.

**Configuration.** `li agent` takes the profile key
`completion_marker: {file, text, max_continuations}`, or the flags `--completion-file`,
`--completion-marker` and `--max-continuations`. `file` is a relative path with no `..`
component. `text` is one non-empty line of at most 200 characters. Neither holds a control,
format or surrogate character or a line or paragraph separator. `max_continuations` is 0 to 5;
a larger value is refused, and so is a value given without `file`. Naming `file` without
`max_continuations` means 1, and 0 means check only: the terminal state below applies and no
continuation runs. The flow and fanout parsers do not take these settings, as they do not take
`resume_on_timeout`.

**Check.** After each turn that ends normally, and after the steers queued at that boundary have
drained, the marker counts as present when the file is missing, when it resolves outside the
run's working directory, or when its first 1 MiB, read as UTF-8 with errors replaced, contains
`text`. Otherwise it counts as cleared. The record names which of these held (see Record).
The path is resolved, symbolic links included, and compared with the working directory before
the file is opened.
Where the platform opens a file relative to a directory descriptor (Linux and macOS), the open
walks the resolved path from a descriptor of the working directory one component at a time and
follows no link. The resolved path holds no link, so a link met on the walk, or a file where a
directory was, was put there after the comparison, and the file counts as `missing`. A parent
directory replaced by a link to somewhere outside the working directory is caught that way. The
check opens the directory at the working directory's resolved path before it resolves the marker
path, and the walk starts from that descriptor, so a directory put at the working directory's
path, or above it, after that open is never read. That open is by path and follows links, so a
directory or a link put at that path, or above it, between the resolve and the open is the one
read. The walk does not catch a directory on the path that is moved out of the working directory
while the walk holds its descriptor: the file is read from where that directory now is. Where the
platform has no such open (Windows), the resolved path is opened as one path, so a parent
directory replaced between the comparison and the open is not caught, and a process that can
write under the working directory can make the check read a file outside it. Either read
decides only whether the run continues: no byte of the file reaches the model, the record or
the notice. The record names its state, `present` or `cleared`, as it would for a file under
the working directory, so that state and the number of continuations tell whether the file's
first 1 MiB contains `text`.

**Continuation.** While the marker is present, continuations remain and the run's deadline has
time left, the run takes one more turn: `branch.operate()` on the same branch with the same
operate arguments, in the same run directory and run record. The turn goes through the same chat
model endpoint, so its command line comes from the same builder as the first turn's, with the
same workload, sandbox, MCP configuration, account and working directory. Nothing is passed again
by hand. The prompt is fixed and names only the operator's inputs: "The task is not finished:
{file} is missing" or "... {file} still contains \"{text}\"", then "Continue the task now. Do
not stop to report progress; reply only when {file} no longer contains \"{text}\"." Steers
queued during a continuation drain before the next check, so a queued steer always runs before a
continuation.

**Deadline.** Continuations share the run's one deadline. Each takes what is left of the share
the run's first attempt was given, with no floor, so the window reserved for a resume after a
timeout stays reserved. A continuation that times out makes the run `timed_out`, and
`resume_on_timeout` resumes once as before; the resumed attempt carries the continuations that
remain. With no timeout set, the count alone bounds continuations.

**Terminal state.** When the marker clears, the completion gate of ADR-0064 decides the status as
for any run. When the last allowed continuation ends normally with the marker still present, the
run is `completed_empty` with reason `run.completed_empty.marker_present`, so every reader that
treats `completed_empty` as unsuccessful (exit code 1, the scheduler's `failed`) treats this end
the same way. A file that is missing at the end, and a file that resolves outside the working
directory, end in the same terminal state as a marker that is present, each recorded with its own
`final_state` value. The terminal notice and the exit path name the reason and `final_state`, so
a caller can tell this end from `run.completed_empty.no_evidence` without opening run.json.

**Record.** run.json gains
`completion_marker: {file, text, max_continuations, continuations: [{n, started_at, ended_at, state_before}], final_state}`.
`final_state` takes one of four values, or null: `cleared`; `present`, the file holds `text`;
`missing`, no readable regular file is at the path; `outside`, the resolved path lay outside the
run's working directory at the comparison before the open, so the file is not read (Check names
the case that comparison does not catch). It is null when the run ends before a check decides
it, by a timeout, a failure or a cancel. `missing` and `outside` count as present. Each
`state_before` is one of the last three, since a cleared marker starts no continuation.

**Tests.** A stand-in provider records its command line on each invocation. The test projects
each command line onto its containment flags and asserts that the projection is the same for the
first turn, every continuation and a resume after a timeout, and that it contains
`--ignore-user-config` for a profile with no MCP file. It runs once more with a profile that
names an MCP file. In that case the direct agent path today emits neither `--ignore-user-config`
nor a per-server disable. There the projection is recorded as the control, equal across turns,
and this change does not alter it. A marker file that is a symbolic link to a path outside the
working directory ends the run with `final_state` `outside` and the `marker_present` reason.

## Amendment 2 (2026-10-16) — a control command's run-id prefix reaches the `T`

Decision 1 resolves a run id exactly, then by an unambiguous prefix of any length.
For the commands that act on the answer, `li o ctl pause`, `resume` and `msg`, that
is too wide. Before the `T` that follows the date a run id is all digits, so `2` or
`2026` queued a control on whichever single recorded run started with it. These
commands now take a run-id prefix only once it reaches the `T` (`YYYYMMDDT` and
beyond). Such a prefix cannot begin a hexadecimal key, so within the run-id space
it can collide only with other run ids, which the run-id search already refuses as
ambiguous; it can also begin a self-chosen session, invocation, play or branch id,
and a string that begins both spaces is refused as ambiguous rather than resolved
to either. An eight-digit date is still read as a printed hexadecimal prefix of
a session, invocation or play, never as a run-id prefix — and when a recorded run
id also begins with those eight digits the string is refused as ambiguous rather
than resolved. This amendment is scoped to the run-id prefix rule of the commands
that queue a control against a live run. `li o ctl status`, `li wait` and
checkpoint resolution are left outside that rule and keep the prefix of any
length, but they share the resolver's ambiguity refusal: a string that begins
both a recorded run id and another id is refused there too, rather than resolved
to one of them. Status acts on nothing, so it is inert. `li wait` blocks on an
answer. Checkpoint resolution is not inert — `li o flow --resume` re-executes
what it resolves, so a short run-id prefix there carries the same hazard these
commands had, and reading a bare date as one can resolve a lone run directory. That path is deliberately not changed
here: it resolves a persisted checkpoint rather than a live control queue, it
lives in different code, and narrowing it is its own decision rather than a side
effect of this amendment.

The branch-id fallback now refuses a prefix that also begins a recorded run id, as
the entity search already did under Decision 1; before, a branch hit returned
without the check.

## Context

ADR-0069 gave flow and playbook runs a live control plane: `li o ctl pause|resume|msg`
writes a `session_controls` row from a separate process, and the run's own control
poller consumes it, rendering operator messages into an operation's context immediately
before its next provider call. Agent runs (`li agent`, and every surface that spawns
one) had no equivalent. An operator who learned mid-run that the instruction was wrong
had exactly one lever: kill the run and resubmit with a new prompt, discarding the
leg's accumulated context.

The structural difference that forced a different seam: a flow executes many operations
with provider-call boundaries between them, so a steer can land "before the next op."
An agent run is a single `branch.operate()` call. For CLI-backed engines the whole leg
is one long provider conversation. There is no interior boundary at this layer, and
pretending otherwise (injecting into a running subprocess conversation) would be
engine-specific and fragile.

The cost of that missing lever was measured during this ADR's own authoring. A leg was
already running when a new constraint arrived for it. Nothing could deliver the
constraint to the running turn, so the only available response was to let the turn
finish, check its output against a requirement it had never been told about, and spend a
second full run correcting the difference. A one-sentence redirect cost an entire
additional leg.

That is the shape of the problem generally. The information that would change a leg's
course usually arrives while the leg is running, because that is when someone is
watching it. An operator holding new information and a running agent has three options
today: interrupt and lose the turn's accumulated work, wait and pay for a second run, or
say nothing. Steering at the turn-end boundary adds the fourth, and it is the one an
operator reaches for first.

It also explains why the receipt matters more than it looks. An operator who cannot tell
"queued, will apply when this turn ends" from "lost" will not use the feature, because
waiting in silence is indistinguishable from the option they already had.

## Decision

Extend the ADR-0069 transport — not a new mechanism — to agent-kind sessions, with the
steer landing as a warm continuation turn at the run's next turn boundary.

1. **Transport unchanged; run-id addressing is new.** `li o ctl msg <id> "text"`
   enqueues a `session_controls` row with verb `message`. No schema change. Id
   resolution for session, invocation, play, and their prefixes is the generic
   resolver ADR-0069 already uses — that resolver has no `runs` table and never
   did. A run id (`LIONAGI_HOME/runs/{run_id}/`, allocated in `cli/_runs.py`) is
   a separate id space, mirrored onto a session only through the nullable
   `sessions.run_id` column. It is also the handle an operator is most likely to
   hold for an agent leg — `li agent` prints it back, and the job surface this
   gate serves takes `run_ids` — so this work adds a run-id fallback consulted
   after the generic sweep comes up empty, the same shape as the pre-existing
   branch-id fallback (`status._resolve_session_by_branch_id`): exact id first,
   then an unambiguous prefix, with a colliding prefix refused rather than
   picked. `sessions.run_id` carries no uniqueness constraint and
   `StateDB.get_sessions_for_run` already documents why: "one run can persist
   more than one session." The fallback follows that existing contract and
   returns the most recently updated one rather than an arbitrary row.

   Because the fallback runs only after the generic sweep misses, the two id
   spaces are consulted in order rather than together. Ordering them is not the
   same as keeping them apart. A prefix that matches both an entity primary key
   and a `sessions.run_id` is genuinely ambiguous, and resolving it by
   precedence answers a question the input does not settle. Callers of this
   unscoped resolver act on that answer — `li o ctl` queues a control, `li wait`
   blocks on a run, checkpointing writes against it — which is the
   same reason sessions, invocations and plays are searched together rather than
   one after another. So a cross-space collision is refused, naming both
   candidates, instead of resolving to the primary key.

   A full-length run id cannot collide, and the reason is the alphabet rather
   than the length: run ids are `YYYYMMDDTHHMMSS-hex6` (`_new_run_id`,
   `cli/_runs.py`), so they carry a `T` and a `-` at fixed positions that a
   hexadecimal primary key can never hold there. Length alone would not be
   enough — a pure-hex string of the same width could still prefix-match a
   longer hex key. Those non-hex characters remain part of the contract, and
   changing the run-id format to pure hex would widen the set of colliding
   prefixes. What stays exposed is therefore the short prefix: a run id opens
   with a date, and every digit of a date is valid hex, so a date-length prefix
   can fit a UUID as well.

   The refusal lives in `status._resolve_any_target`, the unscoped resolver, and
   not inside the generic `resolve_entity`. That is deliberate: putting it in
   the generic resolver would change what a prefix collision means for callers
   that pass explicit `tables=` and never consult the run-id space at all,
   including `monitor.py`, `kill.py`, and `status.py`'s per-kind resolvers.
   Ambiguity *within* the run-id space was already refused rather than picked;
   this makes ambiguity *across* the two spaces behave the same way, without
   touching the callers that only ever search one.

2. **Per-verb consumer gate.** The enqueue gate becomes verb-aware
   (`_CONSUMER_KINDS_BY_VERB`): `message` is consumable by `flow`, `play`, and `agent`
   kinds; `pause` and `resume` remain `flow`/`play` only and are refused for agent
   kind with an explanatory message. A single `operate()` has no pause seam, and a
   refusal that says so beats a queued row nobody will read. Kinds with no consumer
   for the requested verb are refused for the same reason as before: a queued control
   nobody reads would sit pending forever.

3. **Agent-kind is not sufficient — the session must be owned by a run.**
   `invocation_kind="agent"` does not imply a lionagi runner exists. Both
   transcript mirrors write agent-kind sessions: `claude_mirror` stamps
   `agent_name="claude-code"` and `codex_mirror` stamps `agent_name="codex"`,
   and a mirrored session sits at `status="running"` for as long as the
   external tool is live. Nothing drains those rows, so widening the gate on
   kind alone would accept steers that can never be delivered — reintroducing,
   at enqueue, exactly the never-lands outcome this design exists to prevent.
   The discriminator is `run_id`: the agent runner stamps one on every session
   it creates, and neither mirror does. Agent-kind `message` controls
   therefore additionally require a non-null `run_id`, and fail closed without
   one. This was found by an acceptance run whose steer was enqueued against a
   mirrored session rather than the leg under test; the run is what turned an
   invisible exposure into a refusal plus a regression test.

4. **Turn-end drain in the agent runner.** When the in-flight `operate()` returns and
   the run would otherwise finalize, the runner drains pending `message` controls:
   each batch is stamped `applying:<run id>` (same crash-recovery stamp order as the
   flow poller), joined in arrival order into one continuation `operate()` turn on the
   same warm branch — framed as a live correction from the operator who started the run,
   not a claim of override authority over the original instruction — then stamped
   applied. Steers enqueued during a
   continuation are caught by the next drain iteration. Continuation turns persist
   through the same stream/snapshot directories, so the run record remains one run
   with more turns.

   The claim names the leg because more than one leg can be alive on a branch, and a
   bare `applying` cannot distinguish "someone else is mid-apply" from "I am". The
   stamp is a compare-and-set on an unclaimed row, so two drains reading the same
   pending row cannot both send it; the loser leaves it alone. `claimed_at` is stamped
   with it. The terminal write back to `applied` carries the same claim string as a
   condition, so it lands only while this leg still holds the row.

   That condition is a compare-and-set between cooperating consumers and **not an
   authorization boundary**, and the difference is worth stating because the two read
   alike. What it rules out is a consumer writing an outcome onto a row whose state it
   has not re-read: a claim that has moved on since the write was decided causes the
   write to land nowhere instead of overwriting. What it cannot rule out is a consumer
   that means to, since the claim lives in a column every reader can see and anything
   able to call the method is equally able to write the row directly. Nothing reachable
   from a shared database can do better, and the honest scope of the guarantee is the
   accidental case rather than the adversarial one.

   **The condition binds every consumer of a claimed row, and originally it did not.**
   The paragraph above describes the protocol the agent drain follows; the flow poller
   did not follow it. Its finalize calls on the already-claimed path carried no
   condition, which is `WHERE id = :id` with no predicate on the outcome, so a poller
   returning late overwrote whatever the row had come to hold. The ordering that
   exposes this is the one `ctl resolve` is built for rather than an exotic race: the
   verb exists for a claimant that has not reported back, so the case it serves is a
   slow claimant, which is exactly the state a person resolves by hand. Claim, resolve,
   claimant wakes and stamps over the resolution. The reject paths were the worse half,
   turning a delivery a person recorded as applied into one the record says never
   arrived.

   Two things follow, and both are now the design. **The claim is returned by the code
   that writes it** rather than rebuilt by callers: a guard only guards while the
   expression that produces it and the expression that stored it agree, and two copies
   of a string are what stop agreeing. **A guarded write that lands nowhere says so**:
   the drain reports the refusal instead of discarding it, because a receipt for a
   write that did not happen is the same defect as the overwrite, one level up.

   **What this guarantees, and what it does not.** The guarantee is about the record
   only: a row's outcome is written by whoever still holds the claim, and no writer
   silently replaces an outcome it does not own. It is not a guarantee about the
   effect. The effect and the record are not written together, and on the agent drain
   the effect comes first: the operator message is handed to the branch, the
   continuation turn runs, and the finalize happens after it returns. A hand
   resolution landing inside that window is refused nothing — it owns the row, so it
   wins — and the result is a row reading `abandoned` for a message that was already
   delivered to the model. The drain reports that disagreement rather than hiding it,
   which is all it can do from where it stands; the delivery cannot be recalled. The
   flow poller has the same shape, with the delivery written into executor context
   before its own finalize.

   Closing that gap means fencing the effect against the claim, so a delivery whose
   claim has been revoked cannot land. That is a larger change than this decision
   makes, it belongs to the transport rather than to either consumer, and it is
   deliberately out of scope here rather than absent by oversight.

5. **Receipt visibility without mid-turn delivery.** The runner's 60-second heartbeat
   reports a queued steer ("lands at end of current turn") so the operator knows it
   was received while the turn is still executing. The heartbeat is armed
   unconditionally, not only when `--timeout` is set: a leg spawned without a
   timeout is exactly the case where a turn can run long enough for the receipt
   to matter, and a receipt that silently depended on an unrelated flag would
   read as "received" everywhere it fires and as nothing at all — not "lost",
   just absent — everywhere it doesn't. The added cost is one sleeping
   coroutine per leg, negligible next to the provider call it watches. No
   attempt is made to deliver mid-turn; true mid-turn injection requires
   engine-level stdin support and is a separate future decision.

## Pinned edge semantics

**Terminal race — a steer is never silently swallowed.** Two ends own it:

- Enqueue carries the running-status condition inside the insert statement rather than
  in a caller-side check before it. A read followed by an insert is two statements and
  a run can terminalize between them; evaluated by the insert itself, the condition
  admits a control only against a session that is still running at the moment the row
  is written, and a control aimed at a run that has already stopped inserts nothing and
  is refused, pointing at `li agent -r`.
- **On PostgreSQL the condition additionally locks the session row, because evaluating
  it is not on its own enough there.** SQLite serialises writers, so a condition in the
  statement is decisive. PostgreSQL runs two clients at once and evaluates the condition
  against a READ COMMITTED snapshot, so an admission can pass while another transaction
  is terminalizing the same session and commit after that run's sweep has already looked
  — leaving a committed, pending, consumerless row, which is the outcome the condition
  exists to prevent. Measured on PostgreSQL 16 through this method: the unlocked form
  admits, the terminalizing transaction's sweep sees zero rows, and one row is pending
  once the admission commits. Taking `FOR UPDATE` on the session row in the insert's
  source makes a concurrent terminal transition wait for the admission instead of
  passing it, which restores the property the SQLite path has by construction. The wait
  is bounded by a single-statement insert.
- The remaining window (enqueued while running, run reaches terminal before the drain
  sees it) is closed consumer-side: run teardown finalizes the pending controls for its
  session that no consumer ever claimed as `rejected: run reached terminal status
  before the steer could land — use \`li agent -r\`` (claimed rows are the bullet
  below). Teardown already runs on every terminal path. The
  tombstone runs after that teardown, not before it, which is what normally leaves the
  two ends with no gap between them: a control that got in was admitted while the
  session still read running and is therefore committed before the terminal transition
  and visible to the sweep, and a control arriving after it is refused at the writer.
  Teardown can also fail and return the status it was asked for without having written
  it, so the sweep re-reads the stored session and declines a non-terminal one rather
  than trusting the call order. The tombstone is skipped when auto-resume keeps the run
  alive, because the resumed leg's own drain will consume the steer.
- **A claimed row is never resolved by anything but its claimant.** The tombstone
  finalizes only rows no consumer ever claimed, and that condition rides the write
  rather than being read off the pending-row snapshot. The distinction is the whole
  guarantee: another leg sitting at its own turn boundary can claim a row and hand the
  steer to the model between the sweep's read and its write, and an unconditional write
  would then record a delivered message as never delivered while the claimant's own
  guarded finalize correctly refused, leaving the false outcome as the one that
  survived. A claimed row belongs to the leg named
  in its claim, which may be another leg still inside its provider call or one that died
  between the claim and the apply, and `rejected` would assert that the message was not
  delivered, which nothing at teardown knows. The row stays visible as claimed. Nothing
  auto-resolves it on a timer either, because a timer would record the same guess with a
  delay. The status surface renders the owner and the claim's age so the operator who
  finds the wedge can decide dead-versus-slow there, and `li o ctl resolve <control-id>
  --as applied|abandoned [--by <who>]` is how they then close it. That verb exists because
  the design requires a human to end this state, and a state nothing in the product can
  end is not a degraded state but an abandoned row. It refuses anything that is not a
  claimed row, so it can neither overwrite an outcome a consumer recorded itself nor
  stand in for the teardown sweep. It records who resolved it, defaulting to the account
  running the command rather than to a placeholder, because an operator action that
  leaves no operator identity recreates one level up the dead end it is closing. It keeps
  the claim it replaces verbatim, since the record of who held a message and who then
  decided about it is the reason the row was kept standing at all. And it reports nothing
  when its own conditional write matches no rows, which is what happens on PostgreSQL if
  the claimant reports back between the resolver's read and its write: the compare-and-set
  refuses correctly, and returning the composed result anyway would hand the operator a
  receipt for a write that never landed. Locking the row on that read instead was tried
  and removed, because the UPDATE takes the same row lock a moment later and the lock
  therefore changed no outcome.

  **Why the verb is not on the MCP surface**, where it is catalogued as unavailable with
  a reason rather than simply omitted. Every other control verb reports something the
  system can observe: a queue read, a status, an enqueue. This one records a finding
  about a delivery the system explicitly cannot determine — that is the whole reason the
  row was left standing. A machine caller reaching for it would not be reporting that
  finding, it would be manufacturing it, because it holds exactly the knowledge the row
  is waiting for, which is none. The verb would still write, the row would still close,
  and the resulting record would read the same as one a person stood behind. The cost of
  the omission is that an agent noticing a wedged control must surface it to a person
  instead of clearing it, which is the intended cost: an operator's judgement is the
  input, and a surface that accepts a substitute for it produces confident rows nobody
  checked. It is catalogued rather than hidden so a caller that goes looking finds the
  reason instead of an absence it has to interpret.
- **Forced-consumer honesty.** The tombstone's failure path logs, but that log has no
  forced consumer and is not the guarantee. The guarantee is state-shaped and computed
  at read time: the status surface renders an unclaimed pending control on a terminal
  run as "never landed — use `li agent -r`" (text and `--json` views), derived from row
  status plus session status at query time. It therefore holds even when the tombstone
  write itself failed, and its consumer is the operator's own status query — exactly
  the process that runs when someone cares whether a steer landed. A claimed row on a
  terminal run is not folded into that rendering: its consumer took it and did not
  report back, so whether the message reached the model is the one thing nobody knows,
  and printing "never landed" there would be the same fabricated negative the tombstone
  declines to write.

**Timeout budget — same wall clock, no extension.** Continuation turns spend whatever
remains of the run's original `--timeout`, measured from leg start. The budget preamble
the agent saw at spawn stays true, and steering cannot keep a leg alive indefinitely: a
drain that reaches the deadline stops without consuming, leaving the remaining rows to
the terminal tombstone. A steer arriving near the deadline runs its continuation with
the remaining budget under normal timeout semantics; its row still stamps applied, so
the attempt is visible.

The deadline gates when new provider work may **start**, and it is checked again after
the queue read and before anything is claimed, because that read is I/O and can cross
the deadline on its own. Recording the outcome of work already performed is exempt from
it, and the reason is the same one that governs the claim protocol above: a finalize
skipped to honour the clock would leave a message that was delivered on record as
undelivered, which is a worse artifact than a write that lands a moment late. The write
is not unguarded for being unclocked — it carries this leg's claim as its condition, so
a late finalize closes the row this leg still holds and lands nowhere if the claim has
moved on. That is the cooperative bound described above and not a stronger one; what it
buys here is that a write decided before the deadline cannot be applied to a row whose
state changed after it. What the deadline therefore bounds is the leg's provider work,
not its bookkeeping; a run that ends a fraction past its budget having written one
terminal row is the intended behaviour, not a violation of it.

## Considered and rejected

- **A new steer channel for agent runs** (dedicated table, file drop, or message-bus
  pattern): rejected — one transport with two consumers is strictly less machinery
  than two transports, and `ctl status` observability comes free.
- **Extending the run's timeout to cover continuations**: rejected — it makes the
  spawn-time budget statement false and gives the steer surface an unbounded
  keep-alive property.
- **pause/resume for agent kind**: rejected in this ADR — no honest seam exists inside
  a single `operate()`. Revisit only with engine-level support.
- **Mid-turn injection via engine stdin**: deferred, not rejected — it is
  engine-specific (per-engine input protocol), and turn-end delivery already converts
  the motivating failure (kill + cold resubmit) into a warm redirect.

## Consequences

- Operators steer running agent legs with the same verb and id resolution they use for
  flows, addressed by session, invocation, play, branch, or run id; the redirect lands
  with context intact instead of after a kill.
- A steer's fate is always observable as exactly one of: refused at enqueue, applied,
  rejected by tombstone, pending-on-terminal rendered as never-landed, or claimed by a
  named leg that never reported back. The last one is the honest name for the case the
  other four cannot cover, and it is deliberately not resolved for the operator: it
  carries the owner and the claim's age so they can find out which it was, and
  `li o ctl resolve --as applied|abandoned` puts their answer on the record. That is the
  whole of what this design can truthfully offer when the consumer of a non-idempotent
  message disappeared mid-apply, and the operator verb is the part that keeps it a
  degraded state rather than an abandoned one.
- Agent-kind `message` semantics ("continuation at next boundary") differ from flow
  semantics ("context render before next op"). The gate refusals and the enqueue
  acknowledgment text ("lands as a continuation turn" vs. "applies within ~2s while
  the flow is live") both carry the distinction; `li o ctl status`'s pending/applied/
  rejected/never-landed rendering does not restate it and does not need to, since it
  reports outcome, not delivery mechanism. Documentation of `li o ctl` must state the
  distinction too.
- The drain adds up to one `list_pending_session_controls` read per turn boundary and
  one per heartbeat tick — negligible against a provider call. The heartbeat itself
  now runs for the life of every leg, timeout or not, for the same reason.
