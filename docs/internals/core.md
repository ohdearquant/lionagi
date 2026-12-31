# Internals Reference

Invariants, protocol contracts, and design rationale for lionagi's core
packages that don't belong inline as long-form comments. Organized by module
path. Inline comments stay short; the full contract lives here.

## `operations/`

**`node.py`** and **`builder.py`** (ADR-0164) — an `Operation` says itself what it waits for, in `depends_on`, and a `Builder`
is a list of them. What a flow needs is in fields, and `metadata` is the program's own.

**`lionagi/conversation/_flow.py`** (ADR-0164) — the one implementation behind `Session.flow` and `Session.flow_stream`. Every
operation is a task of its own. It waits for those it depends on, decides whether it runs, takes the turn of its Branch and
then a place among `max_concurrent`, and runs as a step of the flow's record.

- All operations are checked before the first starts, and are the flow's until it is over: another flow refuses them.
- The order of what decides is fixed: a gate that refused, then failures, then `when`.
- An operation is over for those that wait only after the last try it asked for. `_last` follows `retry` to that try, and
  everything that is asked of an operation before is asked of its last try. A result is given under the first id.
- A turn on a Branch is taken before a place, so an operation that waits for its Branch holds no place that another could use.
- An operation that is cancelled, and a store that does not take a write, set `_ending` before the place is free. So what
  waited for the place does not start.
- Every operation that was told as queued is told as over, once, however the flow ends.

A gate's result is inspected for a top-level `"gate_verdict"`. When that is the text `"reject"`, in any case, or when the gate
failed or was cancelled, everything that depends on it, directly or over others, is skipped, whatever other way is open. A result may carry a `"gate_reason_code"`. Without one
the code is `upstream_gate_reject`. The response of an operation skipped so is
`{"skipped": True, "reason_code", "gate_id", "gate_name"}`, by which a later flow of the same operations knows of the gate.

An operation that failed gives its error to none. One that is left with no way open is skipped, and its response is
`{"skipped": True, "reason_code": "upstream_failed", "failed_operations": [{"id", "name"}, ...]}` with the failures it
traces back to. One that `when` skipped has no response.

The reasons in `dropped_spawns` are `builder_error`, `null_child`, `duplicate`, `max_spawn_exceeded`, `inherit_context`,
`depends_on` and `branch`.

**`_answer.py`** — the class an answer is read into: `request_class` is what a
model is asked for, `response_class` adds what is filled in afterwards. The same
form with the same added fields gives the same class, so never mutate one. The
key holds the classes themselves, so two of one name and shape stay apart, and an
entry leaves with the last user of its class.
`LIONAGI_OPERATIVE_MODEL_CACHE_SIZE=0` makes a new class each time. Each class
declares every field again, because the example a model is shown is read off the
annotations of the class itself.

## `session/`

**`session.py`** — Whatever runs a flow does so through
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

A DataLogger keeps its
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
