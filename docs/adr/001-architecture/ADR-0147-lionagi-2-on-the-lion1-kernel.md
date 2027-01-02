---
adr: ADR-0147
status: accepted
kind: retrospective
implementation: implemented
area: architecture
date: 2026-12-19
---

# ADR-0147: lionagi 2 is built on the lion1 kernel, with storage behind an interface

**Relations**: supersedes [ADR-0125](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0125-bringing-the-lion1-runtime-into-lionagi.md) D1, D2 and
D6 (the Python floor); takes the place of
[ADR-0145](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0145-lionagi-2-0-0-compatibility.md) on this line;
[ADR-0157](../008-backends/ADR-0157-backends-and-integrations-on-the-runtime.md) has the backends and handlers,
[ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md) `Branch` and `Session`, and
[ADR-0159](../011-operations/ADR-0159-the-operations-and-a-flow-over-the-runtime.md) the operations

## Context

In December 2026 this repository held two programs. lionagi 1.x had 61,000 lines in its core package and 205,000 in a hub with a command line, a
scheduler, a server and a database. lion1 had a runtime of 6,400 lines that ran an agent, kept a record of it, and depended on pydantic alone. An
earlier plan (ADR-0125) was to change lionagi piece by piece until it worked like lion1. None of its seven steps had begun.

The people who use lionagi as a library build on `Branch`, `Session`, `operate` and `flow`. The hub schedules, serves and watches runs, which is the work
of a host that lionagi runs on.

## Decisions

### D1: the lion1 runtime is the core of lionagi 2

It is the package `lionagi.runtime`: the actor, runs with bounds and a typed outcome, commands with privileges, the record of a run and what a model is shown
of it, the bus, and the language a model writes its commands in. Its records are ADR-0148 to ADR-0155 and ADR-0160, which were lion1's.

- **Violated when**: a second engine runs a model beside it.
- **Tests**: `tests/runtime/`, on both stores of D2.

### D2: storage is an interface, and the two stores of the package need no service

`RunStore` is a protocol of eleven asynchronous methods: six that an actor calls, and five for a flow and who reads one. The docstring of
`lionagi/runtime/runstore.py` has the rules a store keeps. In short:

- a write names its run and has a key that stays the same when it is tried again, so the same write twice is one write;
- an entry is added and never rewritten. The record is the account of a run, and the events of the bus are notifications.

The package has `InMemoryRunStore`, which is the default, and `SqliteStore`, over Python's own `sqlite3`. Both also have `runs()`, which lists runs and
flows with the latest first, a page at a time. It is not in the protocol, so a program that takes any store asks whether it has the method.

A file that `SqliteStore` makes can be read and written by its owner alone, since it holds whole conversations. One that is already there keeps its
permissions.

A store for another service is an adapter outside the package, which the user installs and passes in.

- **Violated when**: a store of the package needs another program or the network, a write that is tried again is written twice, or another
  user of the machine can read a file that `SqliteStore` made.
- **Tests**: `tests/runtime/test_runstore.py`.

### D3: what a host offers comes in as handlers

The runtime keeps no notes and no memory of its own. Notes, memory and messages between agents are commands that a program or a host registers, with
their own specs and privileges. lionagi checks each call, runs the handler and records it. The handler acts with the authority of whoever registered it.

The host's other ways in are a store (D2), the profile of an actor, and the events of the bus.

### D4: the public API is a layer over the runtime

`Branch`, `Session`, `operate`, `chat`, `parse`, `ReAct` and `flow` stay. An operation is a run, and a flow is runs joined by their results. A name that has
no place in the runtime leaves. It is not kept as a second implementation.

### D5: what 2.0 has, and what stays in 1.x

The model providers, the command-line agents, MCP, and the tools for files, the shell and the web are in `lionagi.backends` and `lionagi.handlers`.
A key comes from a credential provider, and by default that reads the environment. The budget of an account, and how many command-line agents may run, are
the host's to limit.

The `li` command, the server, the scheduler, the state database and Studio are in 1.x and are no part of 2.0. A command line and an MCP server of 2.0 are packages
beside the library ([ADR-0167](../014-apps/ADR-0167-the-command-line-and-the-mcp-server-are-packages-of-their-own.md)).

### D7: 1.x has its own branch

`release/1.x` gets fixes for at least six months after 2.0.0 is final, and until at least 2027-09-30.

### D8: a model asks for a command in text, or with its provider's tool calls

Text is the default, because every model can write it. `iModel(native_tools=True)` takes the tool calls of a provider that has them. Either way the command
is checked against the same specs, given to the same handler and written to the same record.

A command-line agent, such as Claude Code or Codex, is a way to reach a model and no second orchestrator. It is started with its built-in tools off,
because they act outside the record and outside what a handler is allowed. The tools it gets are lionagi's, over MCP.
A program that cannot run so is not offered, and each backend's test checks the arguments its program is started with
([ADR-0157](../008-backends/ADR-0157-backends-and-integrations-on-the-runtime.md) D6).

The tools lionagi ships are off until the program turns each on by name. Then they act with the authority of the process. lionagi has no sandbox.

- **Violated when**: the same command is allowed in one form and refused in the other, or a command-line agent runs a tool that lionagi did not hand it.
- **Tests**: `tests/backends/test_claude_code.py`, `tests/backends/test_codex.py`, `tests/conversation/`.

### D9: no behavior depends on one provider

What only one provider has, such as a cache of the prompt, is used inside its backend and may change what a run costs or how long it takes. It does not
change what the run does. A model on the user's own machine is a backend like the others.

- **Violated when**: the same recorded answer gives another record on another backend.
- **Tests**: `tests/backends/test_conformance.py`, which plays the same answers through every backend that speaks HTTP.

### D10: Python 3.11 and later

The deadline of a turn is an `asyncio.Timeout`, which Python has since 3.11.

## Consequences

- An actor moves from one provider to another, or to a local model, by changing its model.
- A run is kept without any service: in memory, or in a file.
- A user of `li`, the scheduler or Studio stays on 1.x.
- Two lines are kept for a time.

## Alternatives considered

- **Change 1.x in place**, as ADR-0125 planned. Every step would have changed code that 2.0 does not keep.
- **Write lionagi 2 from nothing.** It would have thrown away a runtime and a provider layer that were tested.
- **Keep khive as the store of the runtime.** Every install would need another program for what memory or SQLite does.
- **A new package name for 2.0.** One library's users and documents would be split over two names.

## Amendments

**Amendment 1 (2026-12-19)** moved the runtime into the package. By its A3 the rest of lion1, its hub among it, left the repository. By its A7 the records
whose code moved were taken over whole and got their numbers here.

**Amendment 2 (2026-12-31)** gave the two stores `runs()` (D2).

**Amendment 3 (2026-12-31)** named the store in memory `InMemoryRunStore`, because `lionagi.MemoryStore` is what a Branch remembers with. It also took out of
`lionagi._errors` eight errors that nothing raised: a program that caught one caught nothing and was not told. `tests/test_errors.py` finds such an error.

**Amendment 4 (2027-01-01): the record holds what is true of 2.0 and no more.** This comes from the maintainer's request of 2027-01-01 to remove the
constraints this project had set for itself. What takes their place is the project's own choice.

- **D6, the order of the work, has left.** Its steps are done but for the release. So have the parts of Amendment 1 that said how files and records were
  to be moved.
- **Two rules for the tests of the runtime have left**: that they cover every branch of its code, which no check has asked since the job for it went, and
  that a run of the whole suite tells apart which module left a socket or a file open. In a run of the whole suite a runtime test no longer fails on an error that
  Python could not raise, such as a file left open, even when the runtime caused it. A run of `tests/runtime` alone does.
- **The list of 1.x records that were to be carried over has left D5.** ADR-0157 says what became of each.
- **Appendix A has left.** It named, for sixteen concerns, what lionagi does and what a host may do. What matters of it is in D2, D3, D5 and D8.

**Amendment 5 (2027-01-02): the file of a store is its owner's.** This comes from a failure that a review found on 2027-01-02: `SqliteStore` made its file
with the default permissions of the process, so on most systems every user of the machine could read the conversations in it. What takes its place is the
project's own choice, and is in D2. Permissions that a user has given a file are not touched.
