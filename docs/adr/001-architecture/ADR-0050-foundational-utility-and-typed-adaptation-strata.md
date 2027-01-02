# ADR-0050: Foundational utility and typed adaptation strata

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: architecture
- **Date**: 2026-07-09
- **Relations**: [ADR-0119](ADR-0119-deterministic-declaration-and-configuration-substrate.md) has the sentinels and the parameter classes of `lionagi.ln`;
  [ADR-0122](ADR-0122-feature-boundaries-and-optional-runtime-profiles.md) D9 says what every part may import;
  [ADR-0162](../002-data/ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) D6 says which helpers stay

## Context

This record was written in July 2026 for the helpers of a package that also had its own layer over pydantic, adapters for files and databases, and
rules for the paths of a workspace. Those are on `release/1.x`, and so is
[the record as it was](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0050-foundational-utility-and-typed-adaptation-strata.md),
with D1 to D7. This is what holds for `main`.

## Decision

### D1: `lionagi.ln` is at the bottom, and `lionagi.libs` stands on it

`ln` has what any part may need: JSON, the sentinels and parameter classes, one function called with each item of a list, what `asyncio` has no equal
for, and the reading of JSON that a model wrote. It loads no other part of lionagi, so every part can load it. `libs` has what knows of more than that,
such as the schema of a function or a value written as YAML, and may use `ln`.

The names in `__all__` of `lionagi.ln` are public. A module whose name begins with `_` is lionagi's own.

- **Violated when**: `ln` and another part load each other.
- **Tests**: `tests/test_imports.py`, which finds every circle between the parts.

### D6: JSON that a model wrote has a limit of length

`fuzzy_json` and `extract_json` refuse a text of more than `MAX_JSON_INPUT_SIZE` characters, 10 MiB of them, before they read it.
`max_size=` sets another limit. That there is one, and its size, is the project's own choice.

- **Violated when**: a longer text is read.
- **Tests**: `tests/libs/fuzzy/test_fuzzy_json.py`, `tests/libs/fuzzy/test_extract_json.py`.

### D7: `alcall` gives its results in the order of its input

`alcall(items, function)` calls one function with each item at the same time. `AlcallParams` holds its options, and that is what `call_params` of a
`Branch` takes for tools.

- **Order.** The results stand in the order of the items, whichever call ends first. What is asked for with `output_flatten`, `output_dropna` or
  `output_unique` is done to that list at the end.
- **Errors.** The first error cancels the calls that are still at work and is raised as it is. Several that come together are raised as an
  `ExceptionGroup`. With `return_exceptions=True` each stands in the place of its item and nothing is cancelled. A call that was cancelled while
  `alcall` was not is such an error too.
- **What is awaited.** A function may be async, or return something to await. Either is awaited, and `retry_timeout` and the tries hold for the whole.
- **Tries.** A call is made once. `retry_attempts` counts the tries after the first. `retry_default`, when it is set, is the result of an item whose
  tries all failed. A cancellation is never tried again.
- **Time.** `retry_timeout` is for each try and not for all of them. It cannot stop a function that is not async, which runs in a thread: the call
  then ends when the function does, with what it gave.
- **How many at once.** `max_concurrent` is the limit. `None` and `0` are no limit.

`lcall` is the same over a list for a function that is not async, one call after the other, without tries or limits. Any error ends it and is raised.

- **Violated when**: a result stands at another item's place; an error is lost; or a cancelled call is made again.
- **Tests**: `tests/libs/utils/test_calls_over_a_list.py`.

## Consequences

- A part that needs a small helper finds it in one place and brings no other part with it.
- Who wants each result as it comes uses `asyncio.as_completed`. `alcall` gives nothing before the last call has ended.

## Alternatives considered

- **`ln` and `libs` in one.** The schema of a function needs more of lionagi than a JSON writer should bring.
- **Results in the order in which the calls end.** Every caller that pairs a result with its item would sort them again.
- **Several tries by default.** A tool that writes would then write twice without anybody having asked for it.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the
project's own choice.

- **D2 has left this copy.** ADR-0119 D1 says what `Undefined` and `Unset` are.
- **D3, D4 and D5 have left with what they were about**: the `Spec` of `ln` and its way to pydantic (ADR-0163), the adapters (ADR-0159 Amendment 12), and
  the makers and checkers of paths (ADR-0162 D6). Of these `libs/path_safety.py` keeps the two functions that the search for plugins uses.
- **D6 had a table of every default.** A default is in the code and in the signature, and no decision hangs on it. One limit stays.
- **D7 had a second set of functions** beside `alcall`: `gather`, `race`, `bounded_map`, `CompletionStream`, `bcall` and `retry`. The
  [migration guide](../../migration/1.x-to-2.0.0-code.md) says what takes the place of each.

## Amendment 2 (2027-01-02): a list of calls ends with every result or an error

Each of these is a failure of D7 that was measured on `main` at 8958ae62. What takes its place is the project's own choice.

- **`lcall` took an `InterruptedError` for the end of the list.** `lcall([1, 2, 3], f)` gave one result when the second call raised it, and nothing said that two
  were missing.
- **`alcall` gave cancellations as results.** When one call was cancelled by something else, the list held a `CancelledError` for it and one for each call that
  `alcall` had then cancelled. `asyncio.gather` raises it, and so does `alcall` now.
- **`alcall` awaited only what an async function returns.** `lambda x: f(x)` with an async `f` gave coroutines that nobody awaited.
- **`AlcallParams` left an option out that was None,** so `retry_default=None` raised where `alcall(retry_default=None)` gives None.
