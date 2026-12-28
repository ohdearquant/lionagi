# Agent runtime internals

Reference material for `lionagi/ln/` and `lionagi/session/`. Each heading is pointed to by a
`# See docs/internals/agent-runtime.md#<anchor>` comment at its call site.

## safe-path-construction

`_build_safe_path` (`lionagi/ln/_utils.py`) is shared, symlink-safe path
construction for `create_path`.

Containment is always checked against the resolved (symlink-safe)
candidate. The returned `_SafePath` pair carries that resolved candidate —
the only path callers may use for `mkdir`/existence side effects — alongside
the caller-facing spelling to return to the caller: a relative `directory`
yields a relative caller-facing path, an absolute one yields an absolute
caller-facing path. Filesystem side effects must act on `resolved`, never
`caller_facing`, which can still be redirected by a symlink swapped in after
validation but before use.

Validation happens once, at call time — nothing is reserved against later
filesystem changes, so a relative `directory` is only race-safe against
concurrent mutation for as long as the caller resolves it the same way
`create_path` did. Callers that need race-safety against a
concurrently mutating relative `directory` should pass an absolute directory
instead.

## dual-lock-ordering

`async_synchronized` (`lionagi/ln/_utils.py`): when the instance also
carries a `self._lock` (threading lock), the wrapper acquires *both* — the
async lock first, then the threading lock via a non-blocking spin — so
async-decorated methods mutually exclude `@synchronized` sync callers
running in other threads. The async lock serializes async callers, so at
most one task ever contends for the threading lock per instance, which keeps
`RLock` thread-ownership semantics intact and lets the decorated body
reenter `@synchronized` methods. Lock order is strictly async-then-sync;
sync holders never await, so the spin is bounded by a sync critical section
and never deadlocks.

## non-finite-float-detection

`lionagi/ln/_json_dump.py`: JSON has no representation for `inf`, `-inf` and
`nan`. `json_dumpb` writes them as `null`, which is indistinguishable from a
genuine null on read: the value silently changes and no consumer can detect
it. Callers that pass `check_non_finite=True` get a loud `ValueError` naming
the offending path instead.

`_Plain` turns a value into text, numbers, lists and dicts before `json`
writes it, and every float goes through its `_float`: one inside a dataclass,
the value of an `Enum` member, one that `default()` returned. The check sits
there, and in `_key` for a float that is a key, so it needs no second walk, and
a type that `_Plain` learns to write later is covered without a change here.

The check is off by default because `null` is what 1.x wrote, and hashes of
saved values depend on it.
