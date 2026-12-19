# ADR-0073: Fixed workflow-definition execution

- **Status**: Accepted; Amendment 1 (2026-11-29) Accepted; Amendment 2 (2026-11-29) Accepted
- **Kind**: Retrospective
- **Area**: scheduling-control-plane
- **Date**: 2026-07-09
- **Relations**: supersedes v0-0102, v0-0103

## Amendment 1 (2026-11-29) — immutable workflow revisions and declared input and output binding

**Status: Accepted (2026-11-29).** Origin: #3116 and #3117. This amendment decides delta 2 and delta 6 of the
delta table below. Deltas 1, 3, 4 and 5 are unchanged, and so is every decision for a version 1
spec that A2 does not name.

A definition today is one mutable row. `update_workflow_def` rewrites `spec_json` in place
(`lionhub/src/lionhub/state/db.py`), and a run records only `workflow_def_id`,
`workflow_def_name` and `early_graph` (`apps/studio/backend/src/lionagi_studio/services/workflow_run.py`,
`run_workflow_def`). An edit therefore makes the exact definition of every earlier run
unrecoverable (D1, D6). D1 also validates `inputs` and `outputs` as string lists that the compiler
never reads. An engine node takes its main input from the first truthy `*_result` key in the flow
context, else from every primitive value joined (`workflow_compile.py`, `_derive_engine_input`), so
with two predecessors its input depends on dictionary insertion order.

### A1 — revisions

The choice left open under "Promote `workflow_defs` versus widen `definitions`" is made for
promoting `workflow_defs`. The `definitions` table admits only agent and playbook kinds with
file-oriented fields, and a workflow definition is a database-current JSON graph.

- `workflow_defs` keeps one row per logical definition and gains `namespace` (default `''`),
  `head_revision_id` and `deleted_at`. Uniqueness moves from `name` to `(namespace, name)` and
  holds among rows whose `deleted_at` is null. A create under a deleted name makes a new
  definition id, and the deleted definition's revisions stay readable under its own id.
- Nothing in this amendment sets `namespace`: every row holds `''` and the column is reserved, so
  no caller supplies one.
- A new `workflow_revisions` table holds `id`, `workflow_def_id`, `revision` (1, 2, ... per
  definition), `spec_json`, `content_hash`, `source_kind`, `source_session_id`,
  `source_playbook_name`, `source_plan_hash`, `message` and `created_at`, unique on
  `(workflow_def_id, revision)`. A revision row is never updated, and never deleted while a run
  refers to it.
- `content_hash` is SHA-256 over one canonical JSON encoding of the validated spec: sorted keys, no
  insignificant whitespace, UTF-8, a number with an integral value written as an integer (`1.0` as
  `1`), and any other number in its shortest round-trip form. Validation adds and fills nothing, so
  the hash covers the spec exactly as saved; defaults stay in their declarations and apply at
  binding. The encoding is written once in code and pinned by a test. Specs equal after this
  encoding hash the same; any changed value hashes differently.
- Create writes revision 1. Update appends revision N+1 and moves head in one transaction. An update
  may carry `expected_revision`. The rules apply in order: an `expected_revision` that is not
  head's revision, behind head or beyond it, is answered 409 and nothing is written; then an update
  whose `content_hash` equals head's appends nothing and returns head with its revision. Of two
  concurrent saves carrying the same `expected_revision`, at most one appends, and when both change
  the spec the other is answered 409: never two rows with one revision and never a lost update. An
  update without `expected_revision` skips the first rule; when its hash differs from head's it
  appends, and its response keeps its shape.
  Concurrent saves without it each append in turn, and no two rows share a revision.
- A read without a revision or a hash returns head, in today's response shape plus `revision` and
  `content_hash`. A read by revision or by hash is explicit and returns that revision unchanged. A
  read by hash is scoped to one definition and returns the newest revision with that hash: after an
  edit from A to B and back to A, one hash names two revisions, because the no-op above compares
  with head only.
- Delete sets `deleted_at` and hides the definition from lists and name lookup. It removes no
  revision and hides none: under a deleted definition's id, every revision stays readable by
  revision and by hash, and a read that names neither returns its head, as for a definition that
  is not deleted. Every revision read goes through the same routes and checks as a definition
  read today, and `deleted_at` is not one of those checks.
- A run resolves one frozen revision before it compiles, and records `workflow_revision_id`,
  `workflow_revision` and `workflow_content_hash` beside `workflow_def_id` and `workflow_def_name`.
  The compiler takes that resolved revision, never a mutable row, so a run admitted on revision 2
  executes revision 2 even if head moves before compilation. Run detail returns the revision and can
  load its graph after later edits.
- Provenance records the source kind, session, playbook name and plan hash where they exist. It
  copies no prompt text, runtime input value or secret. Pinning a spec does not pin the profiles,
  models and tools it names: their resolved identities are not claimed by this amendment. A value
  saved into a spec stays in its revision; removing one is an owner operation outside this
  amendment.
- One idempotent migration writes each existing row as its revision 1 and sets head, leaving the
  row's id, its name and every current field of the read response unchanged. Sessions recorded
  before the migration keep their id and name and are unpinned: their `workflow_revision_id` is
  null, and no hash is invented for them.
- These are tables of the state store that Studio and the daemon read. The migration bumps the
  store's schema version, and the change is announced to the store's readers before it merges.

### A2 — declared inputs and outputs (spec version 2)

Here a version is the spec's schema version, its integer key `version`, and never a revision. A
version 1 spec keeps today's behaviour exactly: inputs become shared context, no output is
selected, and an engine node uses `_derive_engine_input`. A spec with `"version": 2` opts in to
binding. The key must be the integer 1 or 2: a spec without it, or with any other value such as
`0`, `3`, `2.0`, `"2"` or `true`, is refused at save, as a spec without version 1 is refused today.

- `inputs` is an object mapping a name to a declaration: `type` (string, integer, number, boolean,
  object or array), `required`, `default`, and the bounds that type takes (`max_length`,
  `minimum`, `maximum`, `max_items`, `max_depth`). A default is definition data and cannot be
  marked sensitive. A declared default must satisfy its own type and bounds, or the save is refused;
  it is never first checked at run. A required input takes no default: a declaration with both is
  refused at save. An input marked `sensitive` is refused until a resolver for secret references
  exists.
- A placeholder keeps the narrow form `{identifier}`. Braces around anything else stay literal.
  There are no expressions, attribute access, filters, includes or evaluation. At save, every
  placeholder must name a declared input that is required or carries a default, so every
  placeholder has a value at binding; a placeholder naming anything else is refused, so a literal
  `{identifier}` is not representable in a version 2 template. At run, every required input must be
  supplied, and an undeclared input is refused. No input type admits null: a null value fails as
  the wrong type, for a required and an optional input alike, and never takes the default.
- The order is: validate the inputs, render the templates, then check the assembled prompt against
  its length limit, so a small template with an oversized input fails. Object and array values
  render as canonical JSON. Zero, false and the empty string are values, never absence.
- A chat node keeps `config.prompt` as its template. An engine node in a version 2 spec names its
  input with exactly one of two fields. `config.input` is a template over declared inputs under the
  same rules as `config.prompt`. `config.input_from` is the id of one authored predecessor joined to
  it by an edge, and the engine receives that node's result: a string as it is, any other value as
  canonical JSON. A node with both fields or neither, or whose `config.input_from` names no authored
  node with an edge into it, is refused at save. A predecessor that produced no value fails the run
  naming both nodes, and a predecessor whose result is null produced no value, as for an output;
  the empty string is a value. A version 2 spec never reaches
  `_derive_engine_input`.
- `outputs` is an object mapping a name to `{from_node, type, required}`, where `from_node` names
  an authored node. A run returns only declared outputs and checks their types. A missing required
  output fails the run with the node and the output named; a missing optional one is returned under
  its name with the value null. No declared output type admits null, so a node that produced null
  produced no value: a required output then fails as missing and an optional one returns null,
  and neither is a wrong-type failure.
- Every input binding failure happens before a session is created and names the field and the node,
  never the rejected value. The node is null where none applies, as for an undeclared input or a
  missing required input that no node uses. Bound values are data: they are never evaluated and never reach an edge
  expression.
- An output failure happens after the run, names the output and its node, and for a wrong type
  its declared type, and never carries the produced value.
- An engine's `config.input_from` value is held, after encoding, to the length limit of an
  assembled prompt. It and every declared output are held to 32 levels of nesting, because the
  canonical encoder and the run route's response encoder recurse once per level. Neither is limited
  in how many values it holds, and an output is not limited in length. An `input_from` value over
  a limit fails the run naming both nodes before the engine starts; an output over it fails as an
  output failure. Neither failure carries the value.
- The compiled graph receives the rendered prompts. The persisted early graph keeps the templates
  and redacted binding metadata, never the values, and no revision holds a runtime value.
- Playbook arguments come onto the same binder in steps. The playbook scan in
  `lionhub/src/lionhub/serve/cli/orchestrate/__init__.py` finds `{identifier}` placeholders and
  leaves an unmatched one literal. Existing playbooks keep that rendering and gain warnings for
  undeclared or unbound placeholders. A playbook with `strict_args: true` has undeclared and unbound
  placeholders refused, over the playbook's existing argument types (str, int, float, bool) and
  defaults. The six declaration types and their bounds are not added to playbooks here, and making
  strict the default is a later decision.

Out of scope: branching or merging of revisions, automatic semantic versions, a file watcher,
Jinja or JSONPath, a secret manager, and the planned lane's unforwarded assignment inputs (#2942).

Acceptance, in the implementing changes' tests:

- create then two saves give revisions 1, 2 and 3, each old revision readable byte for byte;
- a run admitted on revision 2 executes revision 2 when head advances before compilation, and its
  detail returns that revision and loads its graph after later edits;
- two concurrent saves carrying the same `expected_revision` against one head, each changing the
  spec, give one successor and one 409, and an `expected_revision` beyond head is a 409;
- saving the same spec twice leaves one revision;
- after saves of A, B and A again, a read by A's hash returns revision 3;
- delete then create under the same name gives a new definition id, and under each definition id
  its revisions stay readable by revision and by hash;
- a read of a deleted definition's id that names no revision and no hash returns its head;
- every row's `namespace` is `''` after create and after the migration;
- a string default on an integer input is refused at save, never at run;
- a `default: null` is refused at save;
- a spec whose `version` is absent, `0`, `3`, `2.0`, `"2"` or `true` is refused at save;
- an input declared required with a default is refused at save;
- a placeholder naming an optional input that has no default is refused at save;
- an engine node's `config.input` renders under the `config.prompt` rules; `config.input_from`
  passes a string result as it is and any other result as canonical JSON, and a predecessor that
  produced no value or null fails the run naming both nodes;
- an engine node with both `config.input` and `config.input_from`, with neither, or whose
  `config.input_from` names no node with an edge into it is refused at save;
- a node that produced null fails a required output as missing and returns null for an optional
  one, and neither is a wrong-type failure;
- specs equal after the canonical encoding hash the same (`1.0` and `1` included), and a semantic
  change hashes differently;
- the migration turns each existing row into revision 1 with its id, name and every read
  response field unchanged, and a referenced revision survives deletion of its definition;
- missing, undeclared, null, wrong-type, over-length, over-depth and unresolved-placeholder inputs
  fail before session creation, naming field and node;
- zero, false and the empty string bind; object values render as canonical JSON; an oversized input
  in a small template fails the assembled-prompt limit;
- only declared outputs are returned, and a required output of the wrong type fails naming the
  output, its node and its declared type, never the produced value;
- an `input_from` value longer than the assembled-prompt limit once encoded, or nested deeper than
  32 levels, fails the run naming both nodes and the engine never runs; an output nested deeper
  than 32 levels fails naming the output and its node; an output of more than 4096 values or longer
  than the prompt limit is returned;
- no runtime value appears in a revision or in the early graph;
- version 1 specs and existing playbooks behave as today, with playbook warnings.

### Amendment 1 addendum on revision storage and input binding

**Status: Accepted (2026-12-13).**

These rules cover create, update, preflight (`check-run`) and run. They preserve the revision
format and both workflow versions. Section 7 narrows A2's default for playbooks.

#### 1. Duplicate object names

Before building a mapping, reject repeated names within any one object, from the envelope down.
Compare decoded names exactly, even when the escapes differ or the values agree. An API given a
mapping validates that mapping.

Refuse the whole request and report the location without the value. Leave the head and history
unchanged, create no session and start no model work. This also covers scalar and size refusals.

**Check.** Send raw bytes with both `"a"` and `"\u0061"` in one object and at a nested level. A
dictionary made by the test client cannot express this case. The same name in two sibling objects
must pass. Include the expected revision and expected profiles in these probes.

#### 2. Scalar values

Require UTF-8 and Unicode scalar values in keys and strings. Decode a valid surrogate pair as
one scalar. Reject unpaired halves, NaN, either infinity and floating-point overflow. Check
defaults and supplied bindings alike. Keep code point order without case folding or normalization.

**Check.** Invalid bytes, each unpaired half, a valid pair and its literal UTF-8 equivalent,
nonfinite tokens, `1e999`, zero, negative zero and a finite fraction. Confirm no model work
follows refusal. A well-formed equivalent pair hashes identically.

#### 3. Numbers and hashes

Hash the validated, parsed spec in canonical UTF-8. Preserve integer tokens exactly, writing
their decimal value without a float conversion. Keep type and range checks. Never coerce numbers
to strings. Clients without exact integers must use the server hash and resubmit the original
tokens or refuse the edit.

For a float, encode the parsed value. Write every integral float as a decimal integer regardless
of magnitude, including `1e300`. Both `-0.0` and `0.0` encode to the single byte `0` (hex `30`).
For a nonintegral float, use the shortest round-trip digits (of those, the digits nearest the
exact binary value) and the shorter of plain and unpadded exponent forms, preferring plain on a
tie. Preserve historical hashes.

**Check.** Compare the integer tokens 9007199254740991, 9007199254740992 and 9007199254740993,
including negative counterparts. The three integers must remain distinct. Test 1 and 1.0 for
equality and separately record what an already-rounded floating input means. A digest cannot
reconstruct bits a caller lost. Compare byte sequences as well as hashes across readers.

#### 4. History and contention

Serialize writers before reading the revision and hash. SQLite begins an immediate transaction.
PostgreSQL locks the definition, then reads its head in a fresh statement. Unguarded writers
compare against the preceding writer's head. Append and move the head atomically. Index
`(workflow_def_id, content_hash, revision)` to find the newest matching revision. Migrate
in primary key order, at most 200 definitions per batch.

Keep every revision, referenced or otherwise, regardless of count, age, deletion or later edits.
There is no total growth quota. A future deployment quota needs a separate decision, must follow
conflict and no-op resolution and must keep over-quota history readable.

**Check.** A guarded stale save with an otherwise identical hash, two unguarded concurrent
changes, unchanged head at a limit, A→B→A, deletion and name reuse, read by historical hash and
runs pinned across edits. Require same behavior for each supported store.

#### 5. Run detail

Keep the response shape. For a run with a recorded revision, show this explanation.

> This run recorded the saved workflow revision. Models, profiles, tools and engine settings can change independently.

Use “verified” only after a successful digest comparison. Show other dependencies only where
recorded. Leave legacy runs unpinned. Never infer a historical revision from today's head.

**Check.** Edit a referenced engine without changing the spec, edit a separately guarded profile,
delete the definition and view a pre-migration run. Show which facts were recorded and which
comparisons actually ran.

#### 6. Size limits

The largest supported saved fixture, the approval case of
`test_pinned_profile_turns_and_transitive_gate`, measures **795 bytes** in canonical UTF-8.
Its four nodes and three edges yield `judgement` and an optional `downstream` string.

Use 1 MiB per spec if the largest fixture is at most 256 KiB. Otherwise round four times the
largest size up to a power of two. Allow twice the spec limit per request. Both limits are
inclusive.

- **2 MiB (2,097,152 bytes) per HTTP request.** Count the full body after decompression and before
  JSON parsing, including whitespace, `expected_spec`, `expected_profiles` and `inputs`. Measure the
  bytes received even for chunked requests or an absent length. Count decompressed bytes as they are
  produced and stop reading at the limit; never decompress or buffer the whole body before the
  check. Refuse excess before store or provider work.
- **1 MiB (1,048,576 bytes) per saved spec.** Check the canonical bytes before appending a revision,
  including the first. Apply the same limit to non-HTTP saves. Keep existing revisions readable.

Keep all existing limits, including 200 nodes and 400 edges. An input's `max_items` bounds its
immediate object keys or array elements. Allow up to 4,096 values including the root and up to
32 levels per input. Keys count toward the character limit. Check encoded inputs and the assembled
prompt against `MAX_SPEC_PROMPT_CHARS` (262,144 characters). Preserve the separate predecessor
and output rules in A2.

**Check.** Verify values just below, at and above both thresholds. Include a tiny template with a
very wide object, multibyte keys, extra whitespace, multiple individually valid fields and many
small nodes. A refusal must leave no partial revision, admission or echoed input. Preserve all
permitted requests and historical reads.

#### 7. Playbook binding by entry point

Currently undeclared or unbound placeholders warn and stay literal unless `strict_args: true`
makes them errors. The last column says when the entry point must force strict binding.

| Entry point | Who supplies the input | Current binding mode | Strict after the notice |
| --- | --- | --- | --- |
| Direct local `li play` or `li o flow -p` or `-f`, without `github_pr` | Local caller | CLI applies declarations, defaults and template mode. Positional text fills `{input}` or follows a prompt without placeholders. | never |
| MCP `play.submit` or `flow.submit` with playbook or file | Client or agent | Named playbooks project declared flags. CLI binds the resolved spec. | always |
| `POST /api/launches/` with `play` | Client supplying arguments, prompt or extra positionals | Scalars become CLI flags. False flags and empty prompts are omitted. | always |
| Studio Operator `launch_playbook` | Model proposing values for human approval | Checks names and placeholder coverage, rechecks version on approval, then uses the daemon. A declaration can pass coverage without a value. | always |
| Scheduled or chained play through CLI, MCP or daemon | Schedule author or event source such as a GitHub contributor | Trigger fields fill `{{name}}` in the prompt before CLI binding. Children can inherit context. Target arguments become flags. | always |
| Worker running a submitted play task | Task submitter | Stored arguments become a play command with empty trigger context. | always |
| `flow_yaml` on launch, schedule or worker | YAML author | CLI takes the prompt and defaults from the file without positional input. | always |
| `github_pr` on any path | Caller choosing the target and pull request contributors | Runner resolves the target and fetches the built-ins `pr_meta` and `pr_diff` before template binding. | always |

Give affected callers a migration notice covering declarations, defaults and testing with
`strict_args: true`. After the notice, each forwarding caller passes strict mode through the CLI
to the binder even if the flag is absent or false. The CLI also forces strict mode whenever the
resolved spec contains a non-null `github_pr`, including on a direct local run. All other direct
local runs retain today's default and honor the playbook's `strict_args` setting.

The internal `--playbook.args` option always forces strict binding, accepts at most 64 KiB of
UTF-8 JSON and rejects malformed, duplicate or conflicting arguments before model work, stays
out of public help and the MCP schema, and adds no new exposure because values already travel
in argv and a playbook argument is never a credential.
The internal `--playbook.version` option requires the Operator's approved SHA-256 for the bytes
used to project flags and run the playbook, rejects malformed versions before model work and
stays out of public help, launch requests and MCP schemas.

Before dispatch check the actual playbook and final arguments, even after schema projection or
approval. Refuse undeclared or unbound names. Keep existing types (`str`, `int`, `float`, `bool`)
and applicable built-ins. Preserve false, zero and empty values through each handoff. Render once
and check the assembled prompt before model work. Literal data can influence a model. Binding offers
no defense against prompt injection. Control model and tool permissions separately.

**Check.** Undeclared, unbound, defaulted, false and zero values in local and externally supplied
cases. Confirm that the same rejection occurs before model work across launch channels and that
model capabilities remain independently controlled.

## Amendment 2 (2026-11-29) — agent and gate nodes in a version 2 spec

**Status: Accepted (2026-11-29).** Origin: #2836, and ADR-0114 Amendment 2, which applies that ADR's D2 to D6
to version 2 nodes and leaves each new node kind to an amendment here. This amendment admits two
node kinds, `agent` and `gate`, in a version 2 spec only. A version 1 spec keeps its kinds, its
refusals and its behaviour exactly.

### What is refused today

- The storage validator, `_validate_spec` in
  `apps/studio/backend/src/lionagi_studio/services/workflow_defs.py`, refuses any `version` other
  than 1, so no version 2 spec saves until Amendment 1's
  [A2](#a2--declared-inputs-and-outputs-spec-version-2) is built. It admits the kinds in `_VALID_NODE_KINDS`
  (`input`, `chat`, `parse`, `fanout`, `engine`). It refuses every other kind at save, `agent` and
  `gate` included, naming the node and listing the valid kinds. Its config check covers chat nodes
  only.
- The definition read route in the same file, `get_workflow_def_route`, answers 422 for a stored
  definition that holds a `gate` node and directs the caller to an edge condition. The refusal is
  at load, so it also covers a row saved before `gate` left the validator's set.
- The compiler, `compile_workflow_def` in `workflow_compile.py` beside it, builds only
  `EXECUTABLE_NODE_KINDS` (`input`, `chat`, `engine`). It refuses a kind in `DROPPED_NODE_KINDS`
  (`parse`, `fanout`, `gate`) as not executable and any other kind, `agent` included, as unknown.
  Each of these refusals is a `WorkflowCompileError` carrying the node id. `build_early_graph`
  leaves out every kind the compiler does not build.
- The shared flow executor already runs gates. The graph builder's `is_gate=True` marks an
  operation. When such an operation completes with a mapping whose `gate_verdict` is `reject`
  (case and surrounding space ignored), every dependent is skipped with the reason
  `upstream_gate_reject`, transitively, even where it has another valid incoming path. Any other
  result leaves the flow as it would be without the gate. A non-gate result carrying the same key
  changes nothing. No WorkflowDef can produce a gate operation today.

### B1 — the kinds of a version 2 spec

The version 2 storage set is `input`, `chat`, `parse`, `fanout`, `engine`, `agent` and `gate`.
The version 2 executable set is `input`, `chat`, `engine`, `agent` and `gate`. `parse` and
`fanout` keep their refusal at compile in both versions. An `agent` or `gate` node in a version 1
spec is refused at save. The read route keeps refusing a version 1 definition that holds a `gate`
node, and loads a version 2 definition that holds one. The Designer's node kind list changes in
the same change as the validator's set, as the comment on `_VALID_NODE_KINDS` requires.

### B2 — an agent node

- An agent node runs one turn of one agent profile. `config.role` names the profile and
  `config.prompt` is the instruction. Both are required non-empty strings, and the prompt is a
  template under A2's rules for `config.prompt`. The config of an agent node admits only these two
  keys: any other key is refused at save.
- The profile supplies the model, the effort and the system prompt, as ADR-0114 D2 decides. A node
  never overrides them, so `config.model` and `config.effort` are refused at save under the rule
  above. A node that needs another model names another profile.
- Save checks shape only. The compiler resolves the profile by name and refuses a name with no
  profile with a `WorkflowCompileError` naming the node, as it refuses an unknown
  `engine_def_id` today. A profile that exists and cannot be read is refused the same way with a
  message that says so, so the two cases stay distinct.
- Each agent node is its own entity on its own branch, addressed by its node id. Two nodes naming
  one profile are two entities, and nothing in a version 2 spec addresses a node by profile name.
  This keeps the instance ambiguity of ADR-0114 D2 (#2929) out of a saved definition. It does not
  decide #2929 for the planner's instances.
- Predecessor results reach the node as they reach a chat node today, through the executor's
  predecessor context. This amendment adds no binding of a predecessor's value into a template:
  that is the assignment form owed as an ADR-0069 Amendment 4 amendment, and it applies to these
  kinds as that amendment writes it.
- The node's result is the turn's response, and an A2 output may name the node.
- A version 2 run executes the authored nodes and no others. The compiled turn is not given the
  spawn path, so the spawn allowance of ADR-0114 D4 does not arise. A version 2 run has no replan
  and no retry, so the refusal budget of D5 and the `fresh` flag of D6 do not arise either, and
  none of them is a config key here.

### B3 — a gate node

- A gate node is an agent node whose turn returns a verdict. It takes the same `config.role` and
  `config.prompt`, under the same closed config and the same compile-time refusals.
- The verdict belongs to the kind and not to the profile, because a profile declares no emissions
  today (`AgentProfile` in `lionhub/src/lionhub/orchestration/spawn.py` has no such field). The
  compiled turn asks for one structured verdict: `verdict`, one of `approve`,
  `approve_with_fixes` or `reject`, and `findings`, text.
- The mapping is explicit and runs one way, as ADR-0114 D3 decides. The operation is compiled with
  `is_gate=True`. A `reject` verdict puts `gate_verdict: "reject"` on the node's result, and the
  executor then skips the dependents as described above. Every other verdict is recorded under
  `verdict` and leaves `gate_verdict` absent.
- A gate fails closed. A turn that ends without a verdict, or with a value outside the set, is a
  reject for its dependents: the compiled gate puts `gate_verdict: "reject"` on its result and
  names the missing or invalid verdict there, so a run never shows that gate as approving.
- A gate whose turn fails is a veto too. Today the executor counts a failed operation as no valid
  path, so a dependent with only that incoming edge is skipped, but a dependent with a second
  valid incoming path runs past a gate that raised, timed out or was cancelled. The executor
  closes this: an operation marked `is_gate` that ends failed, for any cause, cancellation
  included, is recorded as a gate rejection with the reason `upstream_gate_reject`, exactly as
  a recorded reject is, and its dependents are skipped transitively. The node keeps its own
  failed status and error, so the failure is not reported as a verdict, and the compiled turn
  catches nothing, so a cancellation still propagates. This applies to every `is_gate`
  operation, not only those compiled from a WorkflowDef, and the implementing change updates
  the gate-reject contract in `docs/internals/core.md` with it.
- Edge conditions stay the way a definition routes. A gate vetoes its dependents and chooses no
  branch. A condition on an edge leaving a gate is evaluated like any edge condition, and a reject
  vetoes regardless of it. "Conditions as dedicated gate nodes" under Alternatives stays rejected
  for routing, and the read route's guidance stays true for a version 1 spec.

Out of scope: the assignment form, ADR-0114 D4 to D6 beyond what B2 states, instance addressing
(#2929), structured output for an agent node, and the Designer canvas beyond its kind list. The
closed config of B2 governs a saved definition; whether a role may be declared inline in a
pipeline file is a question for the assignment-form amendment and is not decided here.

Acceptance, in the implementing changes' tests:

- a version 2 spec holding an agent node and a gate node saves, loads and compiles. The same nodes
  in a version 1 spec are refused at save, and a version 1 definition holding a `gate` node is
  refused at load as today;
- an agent or gate node without `config.role` or `config.prompt`, or with `config.model`,
  `config.effort` or any other key, is refused at save;
- a node naming no profile is refused at compile with its node id, and a profile that exists but
  cannot be read is refused with a different message;
- two agent nodes naming one profile run on two branches;
- the same flow run twice: when its gate returns `reject`, every dependent is skipped with
  `upstream_gate_reject`, transitively, and when the gate returns `approve_with_fixes`, they run;
- a gate whose turn returns no verdict, or a value outside the set, vetoes its dependents and
  names the verdict problem on its result;
- a gate node whose turn raises, with a dependent that has a second valid incoming path, skips
  that dependent with `upstream_gate_reject`, and the gate node reads failed with the error it
  raised; a gate cancelled mid-turn vetoes the same way and the cancellation propagates;
- an agent node whose response contains `gate_verdict: reject` changes nothing;
- `parse` and `fanout` are refused at compile in both versions;
- version 1 specs behave as today.

## Context

Studio persists authored graphs in `workflow_defs`. Names are unique, definitions are mutable in
place, and rows have no namespace, version, or content hash. `POST /api/workflow-defs/{def_id}/run`
loads one row, compiles it, creates a fresh `Session`, registers the engine operation, persists the
run, and calls `Session.flow()` directly. There is no planner and reactive expansion is not enabled.

The storage validator admits `input`, `chat`, `parse`, `fanout`, and `engine` node kinds. The
compiler executes only `input`, `chat`, and `engine`; `parse` and `fanout` fail with a structured
compile error. Removed `gate` nodes are rejected earlier by definition create/load validation and
are redundantly listed in the compiler's dropped set.

Chat models must be provider-prefixed when specified. Coding-engine cwd is resolved under an
operator-supplied run-level `base_dir`, with raw traversal rejection, symlink resolution,
containment, and existence checks. A definition cannot choose its own containment root.

The runner persists a session, branches, messages, authored graph metadata, and per-node lifecycle
signals. The session id is the public run id used by Studio history. There is no
`li flow run`, registry-backed name/version resolution, content-hash provenance, artifact manifest,
or fixed-lane control consumer. The separate `definitions` table versions only agent and playbook
files, so the earlier accepted workflow-registry design is not current code.

This ADR answers six problems:

- **P1 — Authored graph shape must fail early.** Duplicate ids, invalid references, removed kinds,
  unsafe conditions, and cycles must not reach the executor as ambiguous runtime failures.
- **P2 — Definition nodes need a deterministic OperationGraph mapping.** Input markers, chat turns,
  and engine definitions have different compilation rules.
- **P3 — Authored edge expressions are code-like input.** They need a closed grammar without
  `eval`, calls, imports, or hidden names.
- **P4 — Model and filesystem configuration cross safety boundaries.** Model strings need provider
  identity and engine cwd cannot escape an operator-owned root.
- **P5 — Studio runs need normal persistence.** A fixed run must appear in Session history with
  branches, messages, graph metadata, and terminal state.
- **P6 — Current storage cannot supply reproducible headless identity.** Mutable unversioned rows
  and a Studio-only route cannot pin a definition for CI/headless replay.

| Concern | Decision |
|---|---|
| Definition storage and validation | D1: Persist version-1 canvas specs in unversioned `workflow_defs` and validate graph shape on create/update/load. |
| Node compilation | D2: Treat `input` as context-only, compile `chat` to `chat_and_record`, compile `engine` through an EngineDef, and reject unsupported kinds. |
| Edge semantics | D3: Compile authored edges manually, evaluate conditions with a bounded AST grammar, and reject cycles or misleading input-node gates. |
| Model, engine, and cwd safety | D4: Require provider-prefixed chat models, validate effective engine options/budgets, and contain coding cwd under run `base_dir`. |
| Run and persistence lifecycle | D5: Use a fresh Session plus request-scoped StateDB connection; session id is run id and ordinary runtime failures return `status='failed'`. |
| Public identity boundary | D6: Describe the Studio id-only, unversioned contract honestly; headless version/hash/artifact/control behavior remains delta work. |

Out of scope:

- Planner calls and reactive `SpawnRequest` growth are forbidden by the fixed lane.
- Reactive controls and checkpoint resume from ADR-0069 do not apply.
- `parse`, `fanout`, and removed `gate` nodes are not emulated or silently dropped as executable
  behavior.
- Fixed workflow queue admission is not current; ADR-0072 owns the target worker adapter.
- A versioned workflow registry, namespace, content hash, CLI runner, artifact layout, and durable
  cancel are not shipped.
- General Python expression evaluation and graph cycles are deliberately unsupported.

## Decision

### D1 — WorkflowDefs are mutable version-1 canvas rows

The table is:

```sql
-- lionagi/state/schema.sql
CREATE TABLE workflow_defs (
  id          TEXT PRIMARY KEY,
  name        TEXT NOT NULL UNIQUE,
  description TEXT,
  spec_json   JSON,
  created_at  REAL NOT NULL,
  updated_at  REAL NOT NULL
);

CREATE INDEX idx_workflow_defs_name ON workflow_defs(name);
CREATE INDEX idx_workflow_defs_updated ON workflow_defs(updated_at);
```

The HTTP models are:

```python
# apps/studio/backend/src/lionagi_studio/services/workflow_defs.py
class CreateWorkflowDefRequest(BaseModel):
    name: str
    description: str | None = None
    spec_json: dict[str, Any] | None = None

class UpdateWorkflowDefRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    spec_json: dict[str, Any] | None = None

class RunWorkflowDefRequest(BaseModel):
    inputs: dict[str, Any] | None = None
    base_dir: str | None = None
```

A valid spec has this native JSON shape:

```json
{
  "version": 1,
  "nodes": [
    {"id": "input", "kind": "input", "pos": {"x": 0, "y": 0}},
    {
      "id": "draft",
      "kind": "chat",
      "pos": {"x": 200, "y": 0},
      "config": {"prompt": "Draft the answer", "model": "openai/gpt-4.1-mini"}
    },
    {
      "id": "check",
      "kind": "engine",
      "pos": {"x": 400, "y": 0},
      "config": {"engine_def_id": "review-engine", "max_agents": 3}
    }
  ],
  "edges": [
    {"id": "e1", "from": "input", "to": "draft"},
    {"id": "e2", "from": "draft", "to": "check", "condition": "result != None"}
  ],
  "inputs": ["topic"],
  "outputs": ["check"]
}
```

Exact storage validation semantics:

- `spec_json=None` is accepted at create/update. Such a row cannot run; the runner later raises
  `WorkflowCompileError("workflow definition has no spec_json to run")`.
- Non-null spec must be an object with `version == 1`.
- A top-level `base_dir` is rejected. The containment root is a run request field.
- `nodes` and `edges` must be arrays, capped at 200 and 400 respectively. The caps bound canvas and
  compiler work; no recorded measurement explains the exact numbers.
- Every node is an object with unique non-empty string id, admitted kind, and numeric non-boolean
  `pos.x`/`pos.y`.
- Admitted storage kinds are `input | chat | parse | fanout | engine`. `gate` is not admitted.
- Chat config must be a mapping with non-empty string prompt. Optional model must be a string
  containing `/`.
- Every edge is an object with unique non-empty id; `from` and `to` must reference stored node ids.
  Optional condition must be a non-empty string.
- `inputs` and `outputs` must be arrays of strings. The current compiler does not use these lists to
  map runtime values or select returned outputs; run inputs become shared flow context.
- Definition name is trimmed and limited to 1–120 characters. Duplicate name raises
  `NameConflictError`; the create route returns HTTP 409.
- Create ids are 12 hex characters. Update mutates the same row; delete physically deletes it.
- A saved legacy `gate` node found during GET returns HTTP 422 with the offending ids rather than
  returning an unusable definition.
- Empty update fields return success without changing the row.

Why this way: a compact JSON canvas lets Studio persist and redraw authored topology without a
second file format. In-place mutation is simple, but it cannot identify the exact historical
definition used by a run.

Code anchors: `apps/studio/backend/src/lionagi_studio/services/workflow_defs.py` (`_validate_spec`, request models, routes);
`lionhub/src/lionhub/state/db.py` (workflow-def methods); `lionhub/src/lionhub/state/schema.sql`.

### D2 — Three executable kinds compile to the shared graph kernel

Compiler contract:

```python
# apps/studio/backend/src/lionagi_studio/services/workflow_compile.py
EXECUTABLE_NODE_KINDS = frozenset({"input", "chat", "engine"})
DROPPED_NODE_KINDS = frozenset({"parse", "fanout", "gate"})

async def compile_workflow_def(
    spec: dict[str, Any],
    *,
    resolve_engine_def: Callable[[str], Awaitable[dict[str, Any] | None]],
    base_dir: str | None = None,
) -> tuple[Graph, dict[str, str]]: ...

class WorkflowCompileError(Exception):
    message: str
    node_id: str | None
    edge_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {"error": self.message, "node_id": self.node_id, "edge_id": self.edge_id}
```

Compilation returns the OperationGraph and a map from authored node id to internal Operation id.

Exact node semantics:

- `parse`, `fanout`, or `gate` anywhere in the compiler input raises a node-addressed
  `WorkflowCompileError` before any node executes. Unknown kinds do the same.
- `input` creates no Operation. The run's `inputs` dict is passed uniformly as
  `Session.flow(context=inputs or {})`.
- `chat` requires `config.prompt`. It compiles to `chat_and_record`, not plain `chat`, because the
  latter does not append the turn through branch message persistence. The assistant response text
  becomes the operation result for downstream context/conditions.
- An explicit chat model creates `iModel(model=<provider/name>)` at compile time and is passed as the
  Branch `imodel` override.
- `engine` requires string `config.engine_def_id`. The runner resolves by id first, then by name.
  A miss raises a node-addressed compile error.
- Engine options are the stored EngineDef options overlaid by node `config.options`. Node
  `max_depth`/`max_agents` override stored values only when non-null.
- Effective options, kind-specific requirements, and integer budgets are revalidated at compile
  time so a WorkflowDef cannot bypass EngineDef write validation. Budgets are integers in `[1,100]`.
- Builder auto-chaining is disabled after every added node; authored edges alone establish
  dependencies.
- An empty graph is allowed if all nodes are `input` or there are no nodes. `Session.flow()` then
  returns an empty operation result rather than calling a planner.

The fixed topology invariant is structural: `run_workflow_def()` calls `session.flow(graph, ...)`
without `reactive=True`, `spawn_type`, or a reactive node builder. Authored topology is not expanded
at runtime.

Why this way: compilation adapts authored concepts to the existing dependency-aware kernel. Using
`chat_and_record` and the registered engine operation preserves normal messages and branches
without building a standalone workflow executor.

### D3 — Edges use a bounded safe-expression grammar

Conditions compile to:

```python
class StudioExprCondition(EdgeCondition):
    expr: str = Field(...)

    async def apply(self, context: Any = None, *args: Any, **kwargs: Any) -> bool: ...
```

They evaluate only against:

```python
{
    "result": <upstream operation result>,
    "context": <shared flow context>,
}
```

Allowed syntax is:

- comparisons `== != < <= > >= in not in`;
- boolean `and`, `or`, unary `not`;
- string, integer, float, boolean, and `None` literals;
- list and tuple literals composed from allowed values;
- names, non-private attribute access, and subscription/key access.

Calls, lambdas, comprehensions, formatted strings, assignment expressions, imports, private names,
and private attributes are rejected. The implementation walks the parsed AST and never calls
`eval`, `exec`, `compile`, or `__import__`.

Budgets are `_MAX_EXPR_LEN = 1000` characters and `_MAX_AST_DEPTH = 20`. They bound parser/evaluator
work and recursion; source contains no empirical rationale for the exact values.

Exact edge semantics:

- Bad syntax, disallowed AST node, excessive length, or excessive nesting becomes
  `WorkflowCompileError` carrying the authored edge id.
- A missing top-level name at evaluation raises `UnsafeExpressionError`; missing dict attribute,
  object attribute, key, or index resolves to `None`.
- Boolean evaluation short-circuits. Chained comparisons update the left operand conventionally.
- An edge whose target is `input` or another non-operation node is rejected because no internal
  target exists.
- An unconditional edge from `input` to an executable node is omitted: input data already enters
  through shared flow context.
- A conditional edge from `input` is rejected. Dropping it would make the target run
  unconditionally and silently ignore the authored gate.
- Labels become a zero- or one-element edge-label list.
- After edge creation, any graph cycle raises a graph-level compile error. Iteration must live
  inside an operation, not an authored graph cycle.
- At execution, a node with several incoming conditional edges runs when at least one incoming path
  remains valid; it is skipped only when all incoming paths fail. This is the underlying
  `DependencyAwareExecutor._check_edge_conditions()` contract.

Why this way: the grammar gives designers simple conditional routing without a Python code-execution
surface. Rejecting misleading input-node conditions is more honest than compiling a different
graph from the one authored.

Code anchors: `apps/studio/backend/src/lionagi_studio/services/workflow_compile.py` (`_parse_expr`, `_validate_node`,
`_eval_node`, `StudioExprCondition`, `compile_workflow_def`); `lionagi/operations/flow.py`
(`_check_edge_conditions`).

### D4 — Chat identity and coding cwd are validated before execution

Chat model rule:

```text
config.model omitted        → use the branch's default iModel
config.model="provider/name" → construct an explicit iModel override
config.model without "/"    → validation/compile error
```

Engine definitions are a separate store with kinds
`research | review | coding | hypothesis | planning`. Effective options admit only `test_cmd` and
`export_dir`; option values are strings that do not begin with `-` and match a conservative token
grammar. Coding requires a non-blank `test_cmd`. `max_depth` and `max_agents`, when supplied, are
integers from 1 through 100.

Engine runtime closure:

```python
def make_engine_operation(
    session: Any,
    *,
    on_branch_created: Callable[[Any], None] | None = None,
) -> Callable[..., Awaitable[Any]]: ...

async def _engine_op(
    context: dict[str, Any] | None = None,
    engine_kind: str = "",
    engine_model: str | None = None,
    engine_max_depth: int | None = None,
    engine_max_agents: int | None = None,
    engine_options: dict[str, Any] | None = None,
    engine_workspace: str | None = None,
    **_ignored: Any,
) -> Any: ...
```

The closure resolves the existing CLI engine-class registry, constructs the engine, derives a text
input from predecessor result context first and shared inputs second, and calls `engine.run()` in
the same Session. Result models are dumped to JSON; strings become `{"result": <text>}`; total
sub-agent failure becomes `{"error": ...}`.

Coding cwd contract:

```python
def _resolve_node_cwd(
    node_id: str,
    raw_cwd: Any,
    base_dir: str | None,
) -> str: ...
```

Exact cwd semantics, in order:

1. `config.cwd` must be a non-empty string.
2. Raw `..` traversal is rejected before resolution, even if a later resolution would return
   inside the root.
3. A node cwd requires run-level `base_dir`; absence is a compile error.
4. Relative cwd joins the resolved base; absolute cwd is permitted only if it resolves inside the
   base.
5. Both base and candidate resolve symlinks before `relative_to(base)` containment.
6. The resolved path must exist and be a directory.
7. Only an EngineDef whose kind is `coding` may set cwd; other kinds fail compilation.
8. The definition itself cannot contain top-level `base_dir`, so contributed content cannot choose
   its own safety root.

A coding workspace is passed as `engine.run(..., workspace=<resolved>)`. Research/review/planning
engines do not receive a cwd keyword. A node with no cwd is unaffected by whether `base_dir` was
supplied.

Why this way: provider prefixes prevent an ambiguous model string from being interpreted by a
default provider. Run-owned containment prevents a saved definition from escaping the operator's
chosen filesystem boundary, including through symlinks.

### D5 — A fixed run is a persisted Session executed in the request

The run contract is:

```python
# apps/studio/backend/src/lionagi_studio/services/workflow_run.py
async def run_workflow_def(
    def_id: str,
    inputs: dict[str, Any] | None = None,
    *,
    base_dir: str | None = None,
    _session: Any | None = None,
) -> dict[str, Any]: ...

# return shape (the annotation is plain dict[str, Any]; "completed"/"failed" is the
# observed value set, not a Literal-typed contract)
{"run_id": str(session.id), "status": "completed|failed"}
```

The route is declared `status_code=202`, but it awaits `run_workflow_def()` to completion before
returning the body. It is not a background admission response and does not return a queued handle.

Exact sequence:

1. Load WorkflowDef by id. Missing row raises `WorkflowNotFoundError` and the route returns 404.
2. Reject missing/empty spec with structured compile error.
3. Resolve EngineDefs and compile before creating a Session persistence row. Compile failure returns
   HTTP 422 with `{error,node_id,edge_id}` and creates no run session.
4. Build an `early_graph` projection from executable authored nodes/edges for Studio rendering.
5. Create a fresh `Session` (or use the private injected test seam).
6. Open a request-scoped `StateDB`, create progression/session rows with
   `invocation_kind='flow'`, `status='running'`, WorkflowDef id/name, and early graph metadata.
7. Bind observer persistence and per-branch message hooks.
8. Register the `engine` operation closure, including branch-persistence callbacks for engine
   sub-agents.
9. Execute `Session.flow(graph, context=inputs or {}, on_progress=..., on_branch_created=...)`.
10. Terminalize and close only this request-scoped DB connection.

The request-scoped connection is deliberate. CLI orchestration helpers use a process-wide shared
DB registry suitable for one-shot processes; closing that registry from one Studio request could
tear down concurrent runs.

Exact outcome semantics:

- Per-node queued/started/completed/failed signals persist through `flow_progress_signals`.
- Flow-created branch clones and engine-created sub-agent branches receive persistence hooks after
  creation; setup-time branches are hooked initially.
- If `operation_results` contains any dict with an `error` key, overall status becomes `failed`.
- An ordinary runtime exception is caught, status becomes `failed`, teardown records the exception,
  and the function returns `{run_id,status}` rather than re-raising a bare server error.
- `asyncio.CancelledError` sets status `cancelled`, tears down persistence, then re-raises; the
  annotated return type does not list cancelled because no normal body is returned on that path.
- Session id is the run id read by `/api/sessions/{id}` and Studio history; no parallel workflow-run
  identity is created.
- The result payload does not include operation outputs or an artifact path. Those remain in normal
  session/branch persistence and operation result handling.
- No control poller, checkpoint writer, queue lease, planner, or reactive node builder is started.

Why this way: the fixed lane gets standard graph execution, branches, messages, and Studio history
without another runtime. Awaiting inline keeps implementation simple but makes HTTP 202 semantically
closer to a completed execution response than deferred admission.

### D6 — Current identity is id-only and unversioned

The current source of truth is `workflow_defs`. It supports lookup by id and by name internally,
but the run route accepts only `def_id`. Session metadata records:

```json
{
  "workflow_def_id": "12hexid",
  "workflow_def_name": "daily-review",
  "early_graph": {"nodes": [], "edges": []}
}
```

It does not record definition version, content hash, namespace, original `spec_json`, or artifact
manifest. A later edit to the same row changes what future runs compile; old run metadata cannot by
itself reconstruct the exact prior definition.

The other versioned store is not a current workflow registry:

```sql
CREATE TABLE definitions (
  id         TEXT PRIMARY KEY,
  kind       TEXT NOT NULL CHECK(kind IN ('agent', 'playbook')),
  name       TEXT NOT NULL,
  path       TEXT NOT NULL,
  content    TEXT NOT NULL,
  version    INTEGER NOT NULL,
  created_at REAL NOT NULL,
  message    TEXT
);

CREATE UNIQUE INDEX idx_def_unique_version
  ON definitions(kind, name, version);
```

Exact public-boundary semantics:

- There is no `li flow run <name-or-file>` parser or binding.
- There is no stable name/version resolution for fixed runs.
- There is no content-hash comparison at run time.
- There is no standard per-run artifact directory/manifest owned by this runner.
- There is no fixed-run cancellation endpoint or `session_controls` consumer.
- None of these missing features may be inferred from the existence of the shared Session kernel.

Why this way: this section records the honest current boundary. Choosing whether to version
`workflow_defs` in place or migrate into a widened registry is a future architectural decision; the
current implementation provides evidence for neither choice as already settled.

## Consequences

- Fixed authored graphs reuse dependency execution, edge conditions, branch isolation, lifecycle
  signals, and Studio history without a second kernel.
- Unsupported nodes, unsafe expressions, cycles, ambiguous chat models, invalid engine budgets, and
  unsafe coding cwd fail before provider execution.
- `chat_and_record` and dynamic branch hooks preserve transcripts for authored and engine-created
  branches.
- The route is coupled to Studio and awaits the whole run despite HTTP 202.
- Mutable unversioned definitions prevent exact historical replay and stable headless identity.
- Input/output declarations are validated canvas metadata but not a runtime mapping/output-selection
  contract.
- Runtime failure normally becomes a returned failed status, while compile failure is an HTTP 422
  before a run id exists.
- Reversing D2-D5 into a standalone executor would be costly and would duplicate kernel semantics.
  Replacing D1/D6 with versioned identity requires schema and historical-run migration but can
  retain the compiler/runner behind a resolution adapter.

## Current-vs-ideal delta

| # | Delta | Size | Issue |
|---|---|---|---|
| 1 | Implement `li flow run <name-or-file>` over the existing compiler-runner; acceptance: fixed workflows run without a Studio daemon and never call the planner. | M | (filled at issue-open time) |
| 2 | Choose and migrate to one versioned workflow registry with namespace and content hash; acceptance: name-mode runs pin the exact version and hash while existing WorkflowDefs remain loadable or fail with an explicit migration error. | L | (filled at issue-open time) |
| 3 | Materialize a stable fixed-run artifact manifest and per-node result files; acceptance: completed and ordinary failed runs expose the same documented layout and record its path on the session. | M | (filled at issue-open time) |
| 4 | Define fixed-run cancellation and terminalization; acceptance: queued or running fixed work reaches one durable cancelled state without inheriting unsupported reactive controls. | M | (filled at issue-open time) |
| 5 | Make the run HTTP contract honest about admission versus completion; acceptance: either return immediately with a durable queued/running handle or use a completion response status and document its blocking behavior. | S | (filled at issue-open time) |
| 6 | Define runtime semantics for declared `inputs` and `outputs`; acceptance: input validation/mapping and selected output payloads are deterministic or the fields are removed from the executable spec. | M | (filled at issue-open time) |

## Alternatives considered

### A new standalone graph executor

A fixed-specific executor could directly understand WorkflowDef nodes and avoid compilation. It
would buy a closer domain model, but would duplicate dependency waits, conditional edges, branch
allocation, result assembly, and persistence integration already in `Session.flow()`. It lost
because a compiler adapter is a narrower seam.

### Send WorkflowDefs through the planner

A planner could translate unsupported nodes and repair incomplete graphs. It lost because fixed
topology and reproducibility are the lane's defining guarantees. Planner output could change the
authored graph and turn compile errors into nondeterministic behavior.

### Silently ignore unsupported nodes

Dropping `parse`, `fanout`, or legacy `gate` would allow more old definitions to run. It lost
because downstream edges and outputs would no longer mean what the canvas shows. Structured
node-addressed failure is safer.

### Python `eval` for edge conditions

`eval` would buy richer expressions with very little code. It lost because authored definitions
are external input and calls/imports/dunder access create code execution. The bounded AST grammar
covers comparisons and boolean routing without that surface.

### Conditions as dedicated gate nodes

Gate nodes could make routing visible on the canvas. They lost in the current model because
conditions already belong to edges and a gate node introduces unclear data/result semantics. Saved
legacy gates are rejected with migration guidance.

### Let a definition carry `base_dir`

This would make definitions self-contained and portable between callers. It lost because the
definition would choose its own containment root, defeating the security boundary. The operator
who invokes the run owns the root.

### Allow cwd on all engine kinds

A uniform config field would simplify the schema. It lost because only the coding engine's current
`run()` signature accepts `workspace`; forwarding it to other engines would fail at runtime. The
compiler rejects unsupported combinations early.

### Reuse the process-wide CLI DB registry

This would reduce persistence code. It lost because Studio is long-lived and concurrent; one
request's teardown could close connections used by another run. Request-scoped StateDB ownership
matches request lifetime.

### Keep Studio as the only entry permanently

One entry avoids CLI/schema migration. It lost as the target because headless and CI consumers need
daemon-free fixed execution and stable source provenance. The current route remains the honest
retrospective implementation until Delta 1 lands.

### Promote `workflow_defs` versus widen `definitions`

Both remain viable. Versioning `workflow_defs` in place preserves designer identity and JSON shape;
widening `definitions` reuses version, name, path/content history, and registry tooling. Neither is
selected because current source implements neither and migration consequences have not been
decided. Delta 2 is intentionally a decision gate, not a fabricated conclusion.

## Notes

`gate` rejection is not normally a compiler error: create/load validation excludes it before the
compiler. `parse` and `fanout` are the stored kinds that reach the compiler and receive structured
dropped-kind errors. Coding cwd is engine-kind-specific, not a universal per-node field.

2026-11-23: agent-leg graphs, nodes that are legs with a profile, a prompt and `needs`, run on
the flow lane under ADR-0069 Amendment 4. The WorkflowDef lane and its delta 1 (`li flow run`)
are unchanged by it.
