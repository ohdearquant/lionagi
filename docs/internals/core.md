# Internals Reference

Invariants, protocol contracts, and design rationale for lionagi's core
packages that don't belong inline as long-form comments. Organized by module
path. Inline comments stay short; the full contract lives here.

## `operations/`

**`flow.py`** — `run_dag()` returns `{completed_operations, operation_results,
final_context, skipped_operations, operation_branches}` always (`operation_branches`
maps each started operation's id to the id of the Branch it ran on); with `reactive=True` also
`spawned_operations` (successful-spawn count), `escalated_operations` (emitter
ids), and `dropped_spawns` (rejected spawn/inject attempts as `{reason,
assignee, emitter_id, ...}`; reasons: builder_error, null_child, cycle,
max_spawn_exceeded, duplicate, inherit_context). `spawn_branch_setup`, when
given, runs after each reactively-spawned node's branch is cloned (reactive
mode only) — the
seam for giving a spawned Branch a workspace of its own (the clone otherwise
keeps the emitter's). `on_op_complete` (reactive mode only)
runs synchronously at the tail of every node's execution — the only
race-free point for a caller's `inject()` against the task group's
convergence.

A `higher_tier` escalation retry is spliced immediately after its emitter:
the emitter points to the retry, and the retry takes over the emitter's former
outgoing edges (including their conditions, labels, and properties). Existing
dependents therefore wait for the retry and assemble context from its result,
not from the result that requested escalation. A node that escalates again is
spliced after the retry already standing in for it, so repeated retries form
one chain (emitter, retry 1, retry 2, former successors) and a dependent always
gates on the result of the node that precedes it in the graph. Other reactive
spawns retain their ordinary dependent/independent behavior.

**`flow.py`** gate-reject contract — a node opts into gate
semantics by setting `operation.metadata["is_gate"] = True` (e.g. via
`OperationGraphBuilder.add_operation(..., is_gate=True)`). Once that node
completes, its result is inspected for a top-level `"gate_verdict"` key; if
the value is the string `"reject"` (case-insensitive), every direct and
transitive dependent of the gate is short-circuited to SKIPPED instead of
running against the baseline the gate just rejected. A node that isn't
marked `is_gate`, or a completed gate whose result has no `gate_verdict` key (or any
value other than `"reject"`), changes nothing — flows with no gate nodes
stay byte-identical to before. The veto is transitive and absolute: if any
incoming edge traces back to a rejecting gate, the dependent is skipped
regardless of any other otherwise-valid incoming path, and the skip reason
propagates to that node's own dependents in turn. A rejecting result may also
carry a top-level `"gate_reason_code"` string, which the skips then carry as
their reason code; without one the code is `upstream_gate_reject`. A node
skipped so has `{"skipped": True, "reason_code", "gate_id", "gate_name"}` as its
result and `skip_reason_code`, `skip_reason_gate_id` and `skip_reason_gate_name`
in its metadata; restored already SKIPPED, it keeps the code it recorded.

A gate that fails, times out, or is cancelled also vetoes its direct and
transitive dependents with `upstream_gate_reject`, including a dependent with
another valid incoming edge. The gate retains its own terminal status and
error. Cancellation propagates to its caller.

An operation that fails, in this run or restored already FAILED, opens no path
to its dependents, and its error is not passed to them as context. A
dependent left with no valid incoming path is skipped with `upstream_failed`:
its result is `{"skipped": True, "reason_code": "upstream_failed",
"failed_operations": [{"id", "name"}, ...]}`, naming the failed operations it
traces back to, and its metadata carries `skip_reason_code` and
`skip_reason_failed_operations`. The skip propagates, so a later dependent names
the same failed operations. On a join that runs on any open path, a
predecessor whose sibling path is open is not required; a node with no open
path is. A dependent with another valid incoming path therefore still runs,
without the failed operation's result.

**`operate/step.py`** — `Step.request_operative` / `respond_operative`:
identically-constructed Operatives may share one request/response model
**type** (a process-wide cache); instances and their state stay per-call.
Never mutate a returned model class. `LIONAGI_OPERATIVE_MODEL_CACHE_SIZE=0`
restores per-call classes (disables sharing). See also `models/_build_model.py`
and `adapters/spec_adapters/pydantic_field.py` below — same cache, different layer.

## `session/`

**`signal.py`** — Signal types and per-node lifecycle projection for the
reactive bus (ADR-0033), `schema_version=1`. Payload fields per signal kind
(`RunStart`, `RunEnd`, `RunFailed`, `NodeSpawned`, `NodeQueued`, `NodeStarted`,
`NodeCompleted`, `NodeFailed`, `NodeAwaitingApproval`, `NodeEscalated`,
`NodePaused`, `GateDenied`, `MessageAdded`, `DispatchSignal` (ADR-0059)) are
enumerated in the module. Version policy: `schema_version` bumps only on
breaking field removal/rename; adding a field (with a default) is non-breaking.

- `RunEnd.total_cost_usd` is `None` (unknown) unless a provider actually
  reports a dollar cost — providers that don't (bare API endpoints) must
  never be recorded as free (`0.0`). Same for `_collect_branch_usage`: cost accumulation checks *presence*, not
  truthiness (`x or y` would silently drop an explicit `0.0`).
- `DispatchSignal` (ADR-0059): one stable envelope (`to_dict(mode="json")`)
  shared by every dispatch kind, so the transport template never churns per-kind.
- `NodeEscalated.route` is `"higher_tier"` (retry), `"give_up"` (terminal), or
  `"notify"` (soft help signal — informational only, node's own lifecycle
  unaffected). Classification rule: a soft ("fyi") help signal must not get
  pinned into the terminal "escalated" lane — only a "blocked" urgency (default,
  matching historical give_up/higher_tier behavior) or an unaccompanied signal
  (no request attached) is treated as escalated.
- `_extract_usage_dims` normalizes both provider usage shapes to "uncached
  prompt tokens" for input. Anthropic-style: `input_tokens` already excludes
  cache activity; cache reads/writes arrive separately as
  `cache_read_input_tokens` / `cache_creation_input_tokens`. OpenAI-style:
  `prompt_tokens` *includes* cached reads, split out under
  `prompt_tokens_details.cached_tokens`, so it's subtracted here. `is_valid`
  is False when an OpenAI-style report violates the token-count invariants (a
  negative prompt total, or `cached_tokens` greater than `prompt_tokens`), and
  when an Anthropic-style `cache_creation_input_tokens` cannot be a token
  count (a float, an integral one such as `200.0` included, a numeric-looking
  string, a bool, a negative, None):
  it then reads as 0 so no split can be certified against it, though the other
  Anthropic fields keep the plain `int(...)` reading they had;
  the returned numbers are still clamped into a safe, non-negative shape so a
  caller that ignores validity still gets a sane aggregate, but a billing
  consumer that checks `is_valid` can distinguish a genuine full-cache hit
  from a provider sending garbage.
- **Cache-write lifetimes.** A provider may report its cache writes split by
  lifetime, under `usage.cache_creation` (`ephemeral_5m_input_tokens` /
  `ephemeral_1h_input_tokens`), beside the `cache_creation_input_tokens` total
  those lifetimes split. One predicate reads that split for every consumer:
  `session/_usage.py::cache_write_split`, used by `session/signal.py`'s
  `_collect_branch_usage`. A split is valid when `cache_creation` is a
  mapping whose keys are a subset of the two lifetime keys, each present value
  is a non-negative int (not a bool, not a float -- including an integral one
  -- not a str, not None), an absent lifetime reads 0, and the two sum exactly
  to the report's `cache_creation_input_tokens`. No reader raises on a
  malformed split; every malformed shape is "not a valid split".

  Within one report, a split that is present but not valid is a fault: both
  lifetimes read 0 and `usage_valid` is False. An empty split map against a
  non-zero total is such a fault. A report with no `cache_creation` at all,
  or with `cache_creation: null`, claims no split, is not a fault, and reports
  both lifetimes as 0. Across
  messages, branches, and the flat-versus-whole-tree comparison, lifetimes
  that cover only part of the total because some reports did not split are not
  a fault: they read 0 and `usage_valid` is unchanged from its per-report
  conjunction. A claude_code flat split is always checked against the flat
  total it sits beside; its lifetimes are attributed to the whole-tree total
  only when the flat and `modelUsage` cache-write totals are equal (so no
  other model wrote); when the map's total is larger the flat split covers
  part of the tree only, both lifetimes read 0, and the unsplit remainder
  leaves validity unchanged. `cache_write_tokens` stays the total either way.
- `_sum_model_usage` sums per-model whole-tree token counts from a
  claude_code CLI `modelUsage` map; unlike the flat top-level `usage` field
  (top-level-loop only), each entry here already includes descendant
  subagent spend. An entry counts as valid only when it's a dict carrying
  all four expected keys with non-negative-integer values — a genuinely
  zero-usage model still reports the full shape, so a valid entry that sums
  to zero is distinct from no valid entry at all. If any entry in the map is
  malformed, the whole map is untrustworthy and `has_valid_entry` is False:
  summing only the well-shaped entries would silently undercount whatever
  the malformed entry actually spent.

**`observer.py`** — `_PAYLOAD_BYTE_CAP` bounds the JSON payload handed to a store
bound with `bind_db_persistence`, not what the store writes around it. Truncation strategy in `_sanitize_signal_payload`:
measure the *final* serialized form (not the intermediate string —
re-serializing after wrapping in a truncation-marker dict can be up to 2x
larger due to JSON escaping); if over cap, build a truncation-marker dict
with a data slice that shrinks iteratively until the whole re-serialized dict
fits. `SessionObserver.authorize` routes through `GateResult`
(`protocols/action/gate.py`), so a check that raises refuses the call (ADR-0086).

**`session.py`** — Every new graph-execution surface must delegate through
`Session.flow` or `Session.flow_stream`.
`Session.memory` is read-only: an explicitly supplied backend, or a
lazily-created shared `InMemoryStore` on first access; the only way to give a
`Session` its own store is the `memory=` constructor parameter.

**`exchange.py`** — `Exchange.run` does not reset `_stop` on entry: a
`stop()` issued before the coroutine's first turn must make `run()` return
immediately rather than clearing the signal and looping forever. Construct a
fresh `Exchange` for a new run instead of reusing a stopped one.

## `libs/`

**`path_safety.py`** — `is_protected_name`: matches protected basenames
**case-insensitively**, because default macOS/Windows volumes are
case-insensitive filesystems — a case-sensitive check can be bypassed with
`.ENV` resolving to the same file as `.env`. `resolve_workspace_path`
checks: expanduser, symlink detection pre-resolve, containment, denied names;
raises `PermissionError` on violation. Validation is check-time only (TOCTOU):
a concurrent filesystem mutation between check and later I/O (e.g. swapping a
file for a symlink) is out of scope — callers needing a stronger guarantee
must do final I/O through a root-anchored, no-follow file descriptor.

## `adapters/`

**`spec_adapters/pydantic_field.py`** — `_model_type_cache`: model classes
(unlike Operative instances) hold no request/response state and are shared
across identical constructions. Sharing contract: callers must not mutate a
returned model class (mutation is visible to every later identical
construction); `LIONAGI_OPERATIVE_MODEL_CACHE_SIZE=0` disables sharing. LRU
bounds strong references to dynamically-created base classes and generated
models.

## `models/`

**`_build_model.py`** — `build_model_type` turns `FieldModel`s into fields and
validators and hands them to the constructor of the same name in
`adapters/spec_adapters/_pydantic_model.py`. That constructor imports nothing from
`lionagi.models`, so the spec adapter works without it, and is deliberately **uncached**:
`FieldInfo` and validator inputs can be mutable. The Operative-construction
cache one layer up (`adapters/spec_adapters/pydantic_field.py`) caches only
immutable schemas, keyed by the actual base-class **object identity** plus
frozen build options — class-object identity (not a structural hash) keeps
distinct same-named/same-shaped classes separate; a prior structural-hash
implementation cross-wired their generated models.

## `ln/`

**`concurrency/utils.py`** — SIGTERM/SIGINT handling around `run_async`.
`_SIGTERM_RECEIVED` is a process-wide latch set by the SIGTERM handler the
moment the signal arrives; `SigtermInterrupt` is raised only after the worker
thread has joined, so `sigterm_received()` lets a program tell an external
SIGTERM from a cancellation of its own.
`SigtermInterrupt` deliberately subclasses `BaseException`, not
`KeyboardInterrupt` (the SIGINT/user convention) — so a bare
`except Exception:` can't silently swallow it. `run_async` installs temporary
SIGINT/SIGTERM handlers on the main thread that cancel the inner asyncio task
via `call_soon_threadsafe`: SIGINT's default raises `KeyboardInterrupt` in
`join()`, orphaning the child thread; SIGTERM's default is immediate process termination with no
unwind, so without a handler an external SIGTERM (timeout supervisor,
process-group kill) is silent. In `_runner`, if a signal latched before the
future existed, cancel immediately rather than running to completion (the
only path for SIGTERM, whose default disposition isn't callable as fallback).

**`_ssrf.py`** — `_CANONICAL_LOCAL_HOSTS`: only the exact strings
`"localhost"`, `"127.0.0.1"`, `"::1"` are accepted for `allow_local=True`.
Alternate encodings (`2130706433`, `0x7f000001`, `127.1`,
`::ffff:127.0.0.1`, etc.) are intentionally excluded to prevent
DNS-rebinding bypass.

## `protocols/`

**`context_providers.py`** — `ContextProviderRegistry`: providers register
in render order; when combined output exceeds `budget`, lowest-priority
providers are dropped first. A raising provider is warned + skipped, never
blocks the turn. `gather_writeback` (post-turn hook): providers with an
optional `writeback(branch, action_responses)` method get a chance to persist
from the turn's action responses, under the same raise-warns-skips containment.

**`messages/message.py`** — `Message._render_cached`: rendering cache keyed
by content identity + revision, served only when the stored content **is**
the current content object — an `id()`-based key alone could cross-wire two
content objects with non-overlapping lifetimes that happen to reuse the same
address.

**`generic/processor.py`** — `Processor.process`: dequeues and processes
events up to available capacity. Denied events are either terminal
(`SKIPPED`) or deferred (re-enqueued); the cycle stops when all queued events
have been deferred, to avoid busy-spin.

**`messages/instruction.py`** — `_DATA_IMAGE_RE`: only a bitmap MIME
allowlist is accepted for inline image data URIs, payload must be non-empty
base64; active-content types (HTML, JS, SVG — can carry scripts) and other
`data:` schemes are rejected by design. `InstructionContent.__init__` builds
the structure from the tracked copy, not the caller's dict — a structure
holding the caller's alias would let external mutation change rendering
without advancing the content revision. `__getstate__` excludes the private
structure (may cache a dynamically-created request-model class that can't be
serialized); `__setstate__` restores through `__setattr__` (so mutable render
inputs are re-wrapped) then rebuilds the private structure from the restored
`response_format` — keeping the copied structure would leave the renderer
reading a dict detached from the restored public field. `to_dict` includes
`response_format` only when it's a plain dict (JSON-serializable); excluded
for type/`BaseModel` references, which can't round-trip through
`to_dict` → `from_dict`.

**`action/manager.py`** — `invoke()`: every tool routed through this method (function tools, `Tool`
objects, MCP-discovered tools) passes through the same tool-pre/tool-post
hook layer; constructing `FunctionCalling` directly bypasses it entirely
(documented, tested limit). Pre hooks run before the tool's own
`preprocessor` chain and may rewrite arguments; a denial raises before the
tool is invoked. Rewritten arguments are revalidated against the tool's
declared request model inside `FunctionCalling._invoke()`, after the
spec-level chain has also had a chance to mutate them — the re-validation
step means a rewrite can never bypass the tool's declared schema, and a
tool with no `request_options` never had schema enforcement to bypass. Post
hooks run after invocation completes (success or failure) and are advisory
only — they observe final arguments/result/error and cannot change any of
them. `_resolve_plugin_tool` (ADR-0088 D3): on a registry miss, asks the
plugin registry whether a trusted, enabled, version-compatible plugin
declares the tool. Import of `lionagi.plugins` is deferred until an actual
miss (see `tests/test_import_laziness.py`); resolution and trust are
re-checked fresh on every call, never cached onto `self.registry`, so a
plugin disabled or edited mid-session stops being reachable immediately.
Raises `PluginToolCollisionError` unmodified when two enabled plugins
declare the same tool name (ADR-0088 D6) — a hard error, not a miss.

**`action/tool_hooks.py`** — Hook contract at the `ActionManager.invoke`
chokepoint: the mutation-capable layer outermost around every tool call,
deliberately separate from `lionagi.hooks.bus.HookBus` (summary-payload
audit plane) and the per-`Tool` `preprocessor`/`postprocessor` chain, which
runs innermost. A pre hook returns `None` (allow, unchanged), a plain `dict`
(allow, replace arguments), or a `ToolPreDecision` (`"allow"` optionally
with `updated_input`, `"deny"`, `"ask"` — fails closed, no interactive
approval surface exists — or any other value, which fails closed with a
diagnostic). A post hook receives the tool name, final arguments, result
(`None` on failure), and error (`None` on success); post hooks are advisory
only since the action already happened, matching the harness convention
that `block` on a post-invocation event cannot un-run the call.

## protocols/ (additional entries)

### Pile concurrency contract

`Pile` has a two-lock concurrency contract. The sync API (`@synchronized`
methods, subscripting, iteration snapshots) is thread-safe under `_lock`. The
async API (`a`-prefixed `@async_synchronized` methods) is task-safe under
`_async_lock` AND excludes sync callers in other threads: the async wrapper
holds both locks (async lock first, then a non-blocking spin on the threading
lock) for the duration of the call. Iteration (`__iter__` / `__aiter__`)
captures a point-in-time snapshot of the *order* under the lock; item lookup
stays live, so removing a not-yet-visited item raises `KeyError` at that step
(fail-loud) instead of silently yielding a stale object. `keys` / `values` /
`items` return fully materialized snapshots. A `Pile` is iterable but is NOT
itself an iterator, matching `list` and `dict` — traversal position lives in
the object `iter(pile)` returns, so concurrent readers each get their own
cursor and a copied `Pile` never inherits a partially consumed one.

The exclusion boundary is CROSS-THREAD, not cross-task. On the event loop's
own thread, a sync call made by a different task while an async operation is
mid-await re-enters the RLock (thread-owned) and proceeds — same-thread
callers are cooperative by design; enforcing task-level exclusion for sync
calls on the loop thread would deadlock the loop. Async-side critical regions
(`async with pile`, `adump`, `adapt_to_async`, `__aiter__`) all use the
ordered both-lock protocol, so they exclude sync callers running in other
threads.

### Message render-cache safety

`Message._render_cached` caches a rendering keyed by content identity plus a
tracked revision counter, bypassing the cache entirely when content holds a
value the revision tracker cannot observe in-place mutation of.
`_content_is_render_safe` memoizes the JSON-safety verdict per (content
identity, tracked revision) so a warm JSON-safe content is walked at most once
per revision instead of on every render — but only the *safe* verdict is ever
cached. An untracked-mutable object can mutate without bumping the tracked
revision (that's the whole reason the render cache must bypass for it), so a
cached *unsafe* verdict has no revision to reliably invalidate on; recomputing
it every call is the only way to keep it honest.

The chat compiler keeps one YAML sequence entry on each action response. The
merged instruction and the separate prompt-cache result block use the same
entry. Each compile still projects the current record and merges equal context
values before assembly. An edit, bound change, recovery index change or new
retained-character constraint invalidates the entry. A borrowed projection authority or
a different original bypasses this cache. The entry lives with the message,
is replaced on the next miss and is discarded on clone or serialization.

`_has_untracked_mutable` walks a value looking for anything besides JSON-safe
primitives and list/dict/tuple/frozenset nesting of them — `type` objects are
exempt, since content only ever reads their class-level schema, never live
instance state. A list or dict held by a tuple counts as untracked too:
`_track_mutable` copies lists and dicts into revision-tracking containers but
leaves tuples as they are, so whatever a tuple holds changes without touching
the content's revision. It's iterative (explicit stack, not recursion) so deeply
nested-but-safe input cannot raise `RecursionError`, and it fails safe
(returns `True` without raising) for a self-referential (cyclic) container or
once traversal exceeds a bounded depth, since neither can be proven safe to
cache.

### Final Session tool authorization

With a Session gate, a Branch tool call first submits the proposal, including any available
callable defaults. Early denial stops plugin activation and all tool transformations. After the
existing hook, preprocessor and request-model steps, the action checks the resolved callable
and its bound arguments. Unchanged calls need one `ToolInvocation` decision. A change, including
model coercion or lazy resolution, requires a second decision. Stateful gates should expect
both proposals. Only the final value is rechecked when several stages rewrite an argument.

The gate and tool receive separate built-in copies of dictionaries, lists and tuples, including
subclasses. Type, order and shared containers matter. Callable defaults keep their Python
identity. The check compares byte arrays, memory views, sets, enum members, immutable values,
dataclass fields and stored Pydantic fields and extras by value. It does not use serializers
or copy hooks to obtain those values. A change to a shared value during authorization or
between admission and dispatch refuses the call. A replacement can receive a new decision.
A Session gate refuses an object with no verifiable value form. Its diagnostic names the
argument and type without its value. Ungated calls retain their ordinary argument semantics.

A changed binding during the final decision, a replaced or cleared policy, or a call that
cannot be bound fails closed. A Session refusal returns a denial result even with error suppression.
Manager post hooks see the failure and the hook bus emits `TOOL_ERROR`. Independent invocations
of the manager or event keep their existing contracts.

### FunctionCalling schema revalidation

`FunctionCalling._invoke` re-validates arguments after any pre-stage rewrite
(hook layer or preprocessor) so a rewrite can never bypass the tool's declared
schema. Keys outside the schema (e.g. an audit marker a preprocessor adds) are
not covered by that validation — pydantic's default `extra="ignore"` would
otherwise drop them from `model_dump`, so they are carried through untouched
rather than silently discarded.

"Outside the schema" is judged against the model's declared input names
(field names + aliases), not against the *serialized* validated dump: a
declared field that is aliased and left unset (e.g. `Field(default=0,
validation_alias="a_alias")`) is absent from `model_dump(exclude_unset=True)`
even though it is a real, schema-covered field. Classifying it as "extra"
would let a preprocessor set it by name and forward the raw, unvalidated
value straight to the callable — a schema bypass.

### Pile row serialization

`Pile.dump`/`adump` write JSONL and CSV without a pandas dependency, via
`_serialize_records` in `generic/pile.py`. JSONL is one compact JSON object
per line, newline-terminated so `mode="a"` appends valid JSONL (matching the
old `DataFrame.to_json(orient="records", lines=True)` output). CSV writes a
header of every key seen across all rows, in first-appearance order; rows
missing a key render that cell empty, as pandas did. Row values come from
`to_dict(mode="json")` — lionagi's canonical orjson encoding (ISO datetimes,
shortest round-trippable floats) — which is value-equal and round-trippable
via `Element.from_dict`, but not byte-identical to the old pandas output for
datetime and high-precision-float fields (pandas rendered epoch-ms datetimes
and double-precision floats). `parquet` stays on the pandas `to_df` path
since it needs a columnar engine; `_serialize_records` doesn't support it.

### Progression membership sync

`Progression.order` is a public, directly-mutable deque — tests, third-party
callers, and `Pile` internals all mutate it in place (`p.order.append(x)`,
`p.order[0] = x`, `p.order.popleft()`), not just through `Progression`'s own
methods. `Progression` keeps an O(1) membership set (`_members`) in sync with
that deque so `__contains__` doesn't have to scan.

A naive staleness check comparing `len(order)` across calls misses any
length-preserving external write — `order[0] = x`, or a `popleft()` paired
with an `append()` — because the length is unchanged even though the
contents are not. `generic/progression.py` solves this two ways:

- `order` is always wrapped in a `_MembersDeque`, a `deque` subclass that
  updates the bound `_members` set eagerly inside every mutating method
  (`append`, `insert`, `__setitem__`, `__delitem__`, `extend`, ...), using a
  duplicate-aware discard rule: an id is only dropped from the set once no
  occurrence of it remains in the deque. `__imul__` with `n <= 0` clears the
  set (every element is dropped); `n >= 1` only duplicates existing ids, so
  the set of unique members is unchanged and needs no update. `rotate` and
  `reverse` permute existing entries without changing which ids are present,
  so neither touches the set.
- `Progression._ensure_synced()` (called before any read of, or incremental
  update to, `_members`/`_order_len`) additionally detects wholesale
  replacement of `order` — `p.order = deque(...)`, or a plain-deque copy
  produced by pydantic re-validation — and a wrapper that is bound to a
  *different* `Progression` instance's `_members` set. Ownership is checked
  by identity (`order._members_ref is self._members`), not just type and
  length, so a foreign or unbound wrapper of matching length can't silently
  pass as synced. Either case triggers `_rebuild_members()`, which rebuilds
  `_members` from scratch and rebinds the wrapper.

Public behavior — membership correctness after *any* direct `order`
mutation, not just length-changing ones — must not be narrowed to a
length-only check; that was tried and is exactly the case this design
covers.

### Graph adjacency cache

`Graph.get_predecessors_cached` / `get_successors_cached` memoize plain-tuple
adjacency lookups per node id until a mutator invalidates them
(`add_edge`/`remove_edge`/`remove_node`/`replace_node`/`splice_after`). The
existence check only runs on a cache miss — a cached entry is proof the node
was valid when memoized, and `remove_node()` always clears its own cache
entry in the same call that removes it from `internal_nodes`, so a stale hit
past removal cannot occur.

The result is a tuple, not a list: the memoized entry is the exact object
handed back on every cache hit, so a mutable list would let one caller's
in-place edit (append/clear/sort) corrupt what every other concurrent reader
of the `Graph` sees — tuples make that aliasing hazard impossible rather than
relying on callers to treat the result as read-only. This is also zero-copy
on a cache hit. Cache snapshots are never modified after publication, so a
hit only dereferences the current snapshot; misses take the graph lock and
publish a copied snapshot after building the result, and mutators evict
entries by the same copy-and-replace strategy under that lock, which prevents
a concurrent miss from publishing stale adjacency.

### ActionManager plugin-shadow diagnostics

A registered local tool remains authoritative when a plugin declares the same
name. `ActionManager` resolves that collision only for its warning and caches
the answer per registry generation and tool name. The cache also records the
user-settings revision, so trust and enable/disable writes invalidate it
immediately even when no `PluginRegistry.reset()` occurs. Other same-generation
mutations, including bundle edits and cross-process settings rewrites that
deliberately preserve file metadata, are refreshed on a one-second monotonic
deadline. That is the complete accepted staleness window for this diagnostic;
it never affects tool routing or plugin activation.
