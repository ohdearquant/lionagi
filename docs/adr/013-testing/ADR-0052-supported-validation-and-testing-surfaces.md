---
adr: ADR-0052
status: accepted
kind: retrospective
implementation: implemented
area: testing
date: 2026-07-09
---

# ADR-0052: Supported validation and testing surfaces

**Relations**: [ADR-0162](../002-data/ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) D6 took the helpers and the sample data
out of `lionagi.testing`

## Context

A program built on lionagi has to be tested without a provider. This record was written in July 2026 for that and for the work forms of
`li agent --form`. The forms are on `release/1.x`, and so is
[the record as it was](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0052-supported-validation-and-testing-surfaces.md),
with D1 to D3. This is what holds for `main`.

## Decisions

### D4: `lionagi.testing` is public

Its names are supported like those of the rest of the library: a change that breaks one is in the changelog. They are the script and its entries,
`TestBranch`, `scripted_imodel`, the functions that hand a script to a program a test starts, and the pytest plugin
`lionagi.testing.pytest_plugin`, which needs `pytest`. [The guide](../../api/testing.md) shows them.

**A script is a list of answers**, in Python or in a JSON file. An answer is a text, a tool call, an object, an answer in parts or an error. What is
no such entry is refused when the script is read, and so is a field an entry does not have.

**Which answer a call gets.** An entry may have a `when`, with one or more conditions: what the last user message contains or matches, a tool the
request offers, which call it is, and how many came before.

1. The first entry not given yet of which every condition holds.
2. Else the next entry without a `when`.
3. Else the call fails with `ScriptExhaustedError`, which names the call and the last user message.

Each entry is given once. With `mode="positional"` the first step is left out, and with `mode="when_only"` the second.

- **Violated when**: an entry is given though one of its conditions does not hold, or is given twice; a call gets an answer that the script does not
  have; or a name of `lionagi.testing` changes without a line in the changelog.
- **Tests**: `tests/testing/test_script_model.py`, `tests/testing/test_scripted_branch.py`.

### D5: a scripted model is a backend with a script in place of its server

The request is built, and the answer read, counted and refused, by the code that does it for a provider of chat completions. So a test reads the
request that a server would get, and a scripted rate limit is the error that a provider's would be. Nothing is sent, and no key is asked for.

- **Violated when**: a scripted call opens a connection, reads a key, or goes around the code that reads a provider's answer.
- **Tests**: `tests/testing/test_scripted_branch.py`, `tests/testing/test_env_activation.py`.

## Consequences

- A test of a program needs no double of a `Branch`, and covers the building of the request too.
- lionagi adds words of its own to a request with tools or a form, and they are in the last user message. A condition on that message is best on words
  of the program's own.

## Alternatives considered

- **Keep the scripts for lionagi's own tests.** Programs then make their own doubles, which drift from what a provider is sent.
- **A double of the `Branch`.** It would be a second implementation of it, and the code between the program and the provider would go untested.
- **A function as the condition of an entry.** A script could then not be a file, and a test that needs a function can give one as the model.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the
project's own choice.

- **D1 to D3 and D6 have left this copy.** The forms, their rules and their defaults are not in 2.0. The record on `release/1.x` has them.
- **Every condition of a `when` must hold** (D4). `WhenMatcher` said so of itself, but the code read only the first of `prompt_contains`, `prompt_regex`
  and `has_tool`, so an entry could be given though another condition did not hold. The record had this as open work. The code now does it.
- **D5 no longer speaks of endpoint discovery.** `scripted` is a provider name of `iModel` like any other, and ADR-0157 has the backends.
