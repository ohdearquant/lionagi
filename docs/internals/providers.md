# Internals Reference — operations

Protocol contracts of `lionagi/operations/` that are too long for an inline comment. Source
pointers back to here read `# See docs/internals/providers.md#<anchor>`.

## Turn-origin disposition

**`operations/_turn_origin.py`**

A model-submission turn is either genuinely user-originated (a public
ingress called with no upstream instruction) or purely internal (a repair
retry, a ReAct extension round, an interpret pre-pass, ...). Distinguishing
the two lets a single blocking hook point (`USER_PROMPT_SUBMIT`) fire exactly
once per user turn, no matter how many internal calls that turn triggers
underneath it.

Three explicit states, carried as a field on the operation context (never
ambient/task-local, since concurrent branch operations must not leak state
into each other):

- `unset` — the default a genuine outside caller produces. The
  model-submission boundary mints a fresh token and fires.
- `forwarded` — an already-minted token, carried through unchanged. Never
  re-originated; a caller that receives a forwarded disposition must pass it
  on as-is, not re-mint.
- `no-origin` — the call traverses without ever holding a token. The
  boundary stays silent.

## Flow-stream driver task

**`operations/flow.py`**

`flow_stream()` needs a detached task for its driver coroutine so the generator can
yield events as they arrive. A task group cannot hold it: a generator must not yield
inside a task group's `async with`, because the consumer may close it early. The driver is
stopped through `driver_cancel_scope`.
