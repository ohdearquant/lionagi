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
restores per-call classes (disables sharing). The cache is in `ln/types/_pydantic.py`, below.

## `session/`

**`session.py`** — Every new graph-execution surface must delegate through
`Session.flow` or `Session.flow_stream`.
`Session.memory` is read-only: an explicitly supplied backend, or a
lazily-created shared `InMemoryStore` on first access; the only way to give a
`Session` its own store is the `memory=` constructor parameter.

**`lionagi/conversation/session.py`** (ADR-0161) — `_shared` is the pair of lists
behind `befores` and `afters`. Each Branch and each clone holds the same pair,
and its actor asks them ahead of its own at every call, so a hook added later
holds at once. `joined` in `conversation/_chat.py` ties an actor to them and to
the Session's bus when the Branch joins or the actor is first made. In `run` the
model's commands go to a bus of their own, and `_Acting._heard` passes on what the
`act` of a call does not tell itself, so a call is told once.

## `ln/`

**`types/_pydantic.py`** — the pydantic field, validators and model a `Spec` or an
`Operable` declares. It loads with the first `Operable.create_model`, so a
declaration alone does not import pydantic. `_model_type_cache` shares a model class
across identical constructions: a caller must not mutate one, because every later
identical construction sees the change. The key holds the base class by **object
identity**, so two classes of one name and shape stay apart. An entry holds its
model weakly and leaves with the last user of the class. `_build_model` is
deliberately **uncached**: a `FieldInfo` and a validator can be mutable, and a
declaration that holds a mutable value gets no key and a new class each time.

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

**`conversation/_tools.py`** — `Tools` keeps the tools of a Branch by name, and the
Branch's actor runs each call: the arguments are validated against the tool's
model, `before` of the Session and of the Branch is asked with the validated
request (ADR-0161), and `after` is given the result. A call whose arguments are
not valid is refused before any hook is asked. A call that `match_tool` made runs
with the tool it was matched to, whatever is registered by the time it runs.
`_resolve_plugin_tool` (ADR-0088 D3): on a registry miss, asks the
plugin registry whether a trusted, enabled, version-compatible plugin
declares the tool. Import of `lionagi.plugins` is deferred until an actual
miss (see `tests/test_import_laziness.py`); resolution and trust are
re-checked fresh on every call, never cached onto `self.registry`, so a
plugin disabled or edited mid-session stops being reachable immediately.
Raises `PluginToolCollisionError` unmodified when two enabled plugins
declare the same tool name (ADR-0088 D6) — a hard error, not a miss.

## protocols/ (additional entries)

### Collections are Python's own types

A graph keeps its nodes and its edges in dicts by id, a DataLogger keeps its
logs in a dict by id and gives them as a tuple, and a Branch and a Session give
tuples (ADR-0162, Amendment 2). A loop over a dict that is changed meanwhile
raises the dict's own `RuntimeError`, so no item is passed over without a
word. The DataLogger guards every change of its pending logs with a threading
lock, and `alog` waits on a `Lock` of `lionagi.ln.concurrency`, which stays with
no event loop. `DataLogger.logs` takes no lock and relies on the GIL, so a
free-threaded build of Python is not supported there.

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

### DataLogger row serialization

`DataLogger.dump`/`adump` write JSONL and CSV without a pandas dependency, via
`_serialize_records` in `generic/log.py`. JSONL is one compact JSON object
per line, newline-terminated. CSV writes a header of every key seen across all
rows, in first-appearance order; rows missing a key render that cell empty.
Row values come from `to_dict(mode="json")`, lionagi's canonical JSON encoding
(ISO datetimes, shortest round-trippable floats), which is value-equal and
round-trippable via `Element.from_dict`.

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

### Plugin-shadow diagnostics of a Branch's tools

A registered local tool remains authoritative when a plugin declares the same
name. `Tools` resolves that collision only for its warning and caches
the answer per registry generation and tool name. The cache also records the
user-settings revision, so trust and enable/disable writes invalidate it
immediately even when no `PluginRegistry.reset()` occurs. Other same-generation
mutations, including bundle edits and cross-process settings rewrites that
deliberately preserve file metadata, are refreshed on a one-minute monotonic
deadline. That is the complete accepted staleness window for this diagnostic;
it never affects tool routing or plugin activation.
