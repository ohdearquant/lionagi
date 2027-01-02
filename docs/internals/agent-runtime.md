# Agent runtime internals

Reference material for `lionagi/ln/`. Each heading is pointed to by a
`# See docs/internals/agent-runtime.md#<anchor>` comment at its call site.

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

The check is off by default: `null` does for a log line or for a text a model
reads. What saves a value passes `check_non_finite=True`.
