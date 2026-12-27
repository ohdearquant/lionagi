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

`lionagi/ln/_json_dump.py`: orjson writes `inf`, `-inf` and `nan` as `null`,
which is indistinguishable from a genuine null on read — the value silently
changes and no consumer can detect it. JSON has no representation for these,
so callers that ask for the check (`check_non_finite=True` on `json_dumpb`)
get a loud `ValueError` naming the offending path instead.

Detection (`_locate_non_finite`) walks the object the way orjson does. That
means covering every form orjson encodes natively, because those never
reach `default()`; a walk that follows only `default()` sees nothing inside
a dataclass, an `Enum`, or a numpy array and reports the payload clean. The
forms orjson encodes natively that can carry a float are: `float`, `dict`,
`list`, `tuple` (and subclasses), dataclass instances, `Enum` members
(written by value), and numpy arrays/scalars under `OPT_SERIALIZE_NUMPY`.
The remaining native forms — `str`, `int`, `bool`, `None`, `bytes`,
`datetime`, `date`, `time`, `UUID` — cannot contain a float.

Two forms are outside what any walk can decide:

- `orjson.Fragment` holds pre-serialized bytes that orjson copies into the
  output verbatim, without parsing them and without calling `default()`. A
  `null` inside a Fragment is indistinguishable from one a non-finite float
  would have produced, because neither exists as a Python float by the time
  the Fragment is built. Fragment contents are the caller's to validate; the
  walk skips them.
- A future orjson may encode a container type natively that this list does
  not name (the declared dependency floor is a minimum, not an exact
  version). The list is written against the native types orjson documents;
  it is not enforced against the installed version at run time.

Cost: on a 200-item object with one legitimate null, the traversal costs
roughly 20x the dump it guards; even scanning the output for `null` first
costs about half a dump again, so gating on it doesn't help a payload that
has any null at all (most of them do). This is why `check_non_finite` is off
by default. A null-free serialized result is provably clean, so the walk is
skipped in that case regardless.
