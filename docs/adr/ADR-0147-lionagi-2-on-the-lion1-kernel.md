# ADR-0147: lionagi 2 is built on the lion1 kernel, with storage behind an interface

- **Status**: Proposed
- **Kind**: Aspirational
- **Implementation-status**: not-started
- **Area**: governance
- **Date**: 2026-12-19
- **Relations**: supersedes [ADR-0125](ADR-0125-bringing-the-lion1-runtime-into-lionagi.md) D1, D2,
  D6 (the Python floor) and its rejected alternative "lion1 replaces lionagi as its next major version"; keeps ADR-0125 D5
  (no store binary, SQLite by default, external stores as adapters) and D8 (one set of design
  records). Changes the scope of [ADR-0145](ADR-0145-lionagi-2-0-0-compatibility.md): its removals
  and its D2 mapping and converter become the compatibility part of this plan, and its D5 to D7 are
  decided here.

## Context

ADR-0125 chose to bring lion1 into lionagi one concept at a time, by changing the lionagi construct
that already owned each concept, in seven ordered steps. None of the seven steps has started. The
work since then moved code out of the core package rather than changing how it works: the hub
package (ADR-0136), the CLI and Studio moves (ADR-0138, ADR-0139), and the 2.0.0 compatibility plan
(ADR-0145), which is mostly the removal of compatibility names.

The repository at the time of this record, counted in lines of Python:

| part | lines | holds |
|---|---:|---|
| `lionagi/` | 61,088 | the core package: `Branch`, `Session`, operations, protocols, the provider layer (`service`, 14,013) |
| `lionhub/src/` | 205,554 | serving and the CLI (70,007), orchestration and the scheduler (45,806), providers (34,773), the state store (26,859), agents, tools, hooks, LNDL |
| `lionhub/tests/` | 371,284 | the hub's tests |
| `apps/` | 98,991 | Studio and the editor extension |
| `lion1/src/lion1/` | 6,448 | the runtime: actor, LNDL, spec, record, notes, bus, store, checkpoint |
| `lion1/` other | 100,489 | hub, apps, tests (65,706), bench, examples |

lion1's runtime is small, specified by 29 design records, and depends only on pydantic. Two of its
modules reach an external service: `khive.py` (314 lines), a client that runs the khive command line
once per call, and `store.py` (531 lines), which writes a run's rows and notes through it. The rest of
the runtime does not. `notes.py` already defines notes as a protocol (`NoteStore`). The actor uses
seven store methods: `open`, `flush`, `call_open`, `call_close`, `close`, `notes` and `history`.

The reason ADR-0125 gave for not making lion1 the next major version was that lionagi's users,
Studio, the CLI and the MCP server build on `Branch` and `Session`. Of those, Studio, the CLI, the
MCP server, the scheduler and the state store are run infrastructure: they schedule, serve, persist
and observe runs. lionagi is expected to run on top of khive-os, which provides that infrastructure
itself. Library users remain, and they build on `Branch`, `Session`, `operate` and `flow`.

## Decision

### D1: the lion1 runtime is the core of lionagi 2

lionagi 2 is built on the lion1 runtime: the actor, bounded runs with typed outcomes, handlers with
privileges, the append-only record and its view, the bus and LNDL. Notes are not part of it (D3).
The runtime moves into the
`lionagi` package as one new subpackage in one change, with its design records and its tests, and `lion1/` is
removed from the repository in the same change. It is developed there for 2.0 while 1.x is
maintained from a release branch (D7).

### D2: storage is an interface; the core's storage depends on no external service

The runtime's store becomes a protocol for a run's record only: the six methods the actor uses
(`open`, `flush`, `call_open`, `call_close`, `close` and `history`) and the five a flow uses
(`open_flow`, `close_flow`, `steps`, `messages` and `result`). It is asynchronous, since a host may
be remote, and states the rules a host relies on:

- Every write names the run acting, which every method takes.
- Every write has a key that is stable across retries: `(run, seq)` for an entry, the run id for
  opening and closing, and `(run, turn, attempt)` for a model call. A retry with the same key and
  content is the same write.
- One call writes a given record at most once.
- Entries are appended and never rewritten. The record is the durable account of a run; events on
  the bus are notifications and need not be stored.

The core ships two implementations: an in-memory store, the default, and a
SQLite store using the standard library's `sqlite3`. `khive.py` and the khive half of `store.py` leave
the core. A store that writes to khive or khive-os is an adapter that implements the protocol, lives
outside the core package, and is installed and configured by the user. Nothing in the core's
storage imports, starts or contacts an external service, and installing an adapter changes no
existing object's storage (ADR-0125 D5). Beyond its storage, the core's own code acts outside its
process state in two ways only, each chosen by the application: the model and integration requests
a user configures (D5), and the file, shell and edit tools of the built-in tool provider, each off
until the application turns it on by name, which then act with the process's own authority (D8).
Any other effect outside the process is a handler's that the application or a host registers (D3):
the core checks each call against the handler's spec and privileges, dispatches it and records it,
and the handler acts with the authority its registrant gave it, which the core neither grants nor
widens.

The protocol is the interface for connecting to khive-os later. The other points of contact are a
profile's role prose and its specs, which a host may supply, the handlers a host offers (D3), and the
bus, whose events a host may subscribe to. A host such as khive-os therefore adapts lionagi by
providing a store, profiles, handlers and a bus subscriber, without changes to the core.

### D3: notes, memory and other host capabilities are handlers the host offers

The runtime keeps no notes of its own. lion1's notes leave the core with everything that serves only
them: the `NoteStore` protocol and its khive implementation, the `note.` prefix that routed a named
value to the note store, the built-in note commands, note reads in the program language, and the
list of kept notes in a run's first notification. Persistent named values, memory, messaging between
agents and similar capabilities are what a host provides, as handlers registered on the actor like
any other command, with their own specs and privileges. On khive-os they are its own primitives,
offered to every agent and subagent it runs; elsewhere an application registers whatever handlers it
wants. The core defines how a handler is offered and called, never what a host's storage of notes
looks like.

### D4: the public API is kept as a layer over the runtime

`Branch`, `Session`, `operate`, `chat`, `parse`, `ReAct` and `flow` stay the public API of lionagi 2,
reimplemented over the runtime: a `Branch` holds an actor and a record, an operation is a run, and a
flow is runs connected by their outputs. Their 2.0 behavior is what ADR-0145 D4 states. A name with
no place in the runtime is removed under ADR-0145 D1, D3 and the 1.5.0 warnings, never kept as a
second implementation.

### D5: what is ported, and what is not

Ported by concept onto the runtime, as the runtime's backends and handlers:

- The model providers: the service layer (endpoints, `iModel`, rate limiting, retries and
  resilience, telemetry) and each provider adapter, both API providers and command-line agents.
- The other integrations: search and web providers, the MCP client, the AG2 bridge, and the
  memory store adapters.
- The tool and function-calling surface as runtime handlers, structured output, and the message types
  users construct.

The designs that made these ready for production carry over with them, each amended to the runtime
rather than rewritten: endpoint resolution (ADR-0027), the validated adapter catalog (ADR-0028), the
agentic adapter boundary (ADR-0030), provider discovery (ADR-0140), the external hook contract for
command-line agents (ADR-0048, ADR-0134), narrowed by D8 to the tool calls that remain, prompt-cache placement (ADR-0127), the per-request input
ceiling (ADR-0130), failed rounds and the output limit (ADR-0137), batched LNDL rounds (ADR-0132), the
function tool descriptor and built-in tool provider (ADR-0011, ADR-0013) and MCP tool naming
(ADR-0112). Where a design also decides control, the request side stays in the backend and the
control moves behind an interface a host implements: credentials (ADR-0126, ADR-0142) come from a
credential provider, account budgets (ADR-0126) are the host's to enforce, and admission of
command-line agents (ADR-0133) is the host's. Without a host, the defaults are environment variables
for credentials and no admission control.

Not ported: the hub's run infrastructure (serving, the CLI, the scheduler, the jobs
surface, the state store and its schema), Studio and the editor extension. Each stays in 1.x and is
not part of lionagi 2. A capability of it that a library user needs comes back only through its own
record.

### D6: the order

1. The store protocol and the two core stores, and notes removed from the runtime (D3), with the
   runtime's tests passing against both stores, while the runtime is still under `lion1/`.
2. The runtime moves into `lionagi` (D1).
3. The model providers and the other integrations as the runtime's backends and handlers, with the
   credential provider interface and the backend conformance suite (D9).
4. `Branch` and `Session` over the runtime, with ADR-0145's compatibility tests.
5. `operate`, `flow` and the remaining operations.
6. The release candidate and the converter (ADR-0145 D2).

Each step opens with its own record or an amendment to this one, and lands as a series of changes
with tests that exercise its failure modes.

### D7: 1.x

1.x is maintained from a release branch cut at the last 1.x release before step 2 lands: security
fixes and fixes for data loss, on the published 1.x API, for at least six months after 2.0.0 is
released; the 2.0.0 release notes state the earliest date its maintenance may end. The hub, Studio,
the CLI and the scheduler stay installable from 1.x for as long as that branch is maintained.

### D8: how a model asks for a command

LNDL is one way a model asks for a command, not the only one. A backend whose provider has native
tool calling (an API that returns structured tool calls) may use it instead, and the backend turns
each call into the same command record LNDL produces. Either way the command is checked against
the same specs and privileges, dispatched to the same handler and written to the same record, so
nothing downstream of the parse depends on which form the model used. A profile chooses the form;
the default is LNDL, which every backend can carry, local models without native tool calling
included, so moving a profile to another provider does not change how it asks for commands. Native
tool calling is something a profile opts into.

A command-line agent (an agent program such as Claude Code or Codex that lionagi drives as a
backend) is a way to reach a model, offered because of how access through it is priced, and is not
a second orchestrator. Its own loop runs inside one runtime turn: the runtime starts it with the
turn's input, the program may call tools several times before it answers, and its answer ends the
turn. It runs with its own built-in tools turned off: no shell, file, edit, search or fetch tool of
the agent program itself. Its only tools are offered over MCP, and they are the runtime's handlers,
so each call made through them passes the runtime's specs and privileges and is written to the
record, and on khive-os falls under its grants and audit. A built-in tool acts with the agent
program's own authority, outside the record and outside any host's grants, which is why it is not
allowed. The tools the program would otherwise bring, such as reading and editing files and running
commands, come from the runtime's built-in tool provider (ADR-0013), offered over MCP like any other
handler and sandboxed by the host when there is one. With no host nothing sandboxes them, so each is
off until the application turns it on by name, and it then acts with the process's own authority.
A command-line backend that cannot be started with its built-in tools off is not offered;
step 3 verifies this per backend by the arguments it actually starts the program with. The external
hook contract (ADR-0048, ADR-0134) carries over only as far as it still has tool calls to observe.

### D9: no behavior depends on one provider

What a profile does is defined by the runtime, never by a feature of one provider or one agent
program. A provider-specific capability, such as prompt-cache placement, a provider's own tool
format, or an agent program's hooks and settings, is allowed only inside a backend, as an
optimization whose absence changes cost or speed and never what a run does. Models served on the
user's own machine, through an OpenAI-compatible endpoint or Ollama, are backends of the same
standing as hosted ones. Every backend passes one conformance suite: the same profiles and recorded
runs, checked for the same commands, record entries and outcomes. A backend that fails it is not
offered. Moving a profile from one provider to another is a change to its backend setting and
nothing else, so a change in one provider's price, access terms or behavior is answered by moving
profiles, not by changing code.

### D10: Python 3.11 and later

lionagi 2 requires Python 3.11 or later, replacing the 3.10 floor of ADR-0125 D6. The runtime's turn
deadline is a subclass of `asyncio.Timeout`, which first exists in 3.11; lion1 already declares
`requires-python = ">=3.11"`, and its checks run on 3.11 and 3.14.

## Consequences

- Any profile can move between hosted providers, command-line agents and local models by
  configuration, and the conformance suite is what shows that it still behaves the same.
- The core package becomes a small runtime with a library API over it, and the run infrastructure
  is no longer part of what lionagi ships.
- A user on `Branch` and `Session` moves with the converter and the 1.5.0 warnings; a user of the
  hub, Studio or the CLI stays on 1.x until a host such as khive-os provides the same function.
- Persistence needs no service: memory by default, SQLite when asked, an adapter for anything else.
- Two lines are maintained for a time: 2.x on the main branch and 1.x on its release branch.

## Alternatives considered

- **Continue ADR-0125's in-place steps.** It keeps one package that always works, but every step
  changes code that 2.0 does not keep, carries compatibility names in a public package, and in the
  time since it was accepted none of its seven steps began.
- **Write lionagi 2 from nothing.** It would discard lion1's specified and tested runtime and
  lionagi's tested provider layer, both of which 2.0 needs.
- **Keep khive as the runtime's store.** It makes every install depend on an external program for
  what SQLite or memory provides, which ADR-0125 D5 already rejected, and it ties lionagi to one
  host.
- **Ship lionagi 2 under a new package name.** It would avoid a breaking major version, but splits
  one library's users and documentation across two names.

## Appendix A: what lionagi keeps and what a host provides

Each row names a concern, who owns it in lionagi 2, and what lionagi does when it runs with no host.
Where a host provides a concern, the standalone default stays a default, never a second
implementation of the host's control.

| concern | lionagi 2 | standalone default |
|---|---|---|
| turn loop, LNDL, structured output, context view | keeps | |
| flows, operation graphs, delegation logic | keeps | |
| model provider calls, routing, prompts | keeps (D5) | |
| integrations (search, MCP client, AG2, memory adapters) | keeps (D5) | |
| file, shell and edit tools | keeps: the built-in tool provider (ADR-0013), offered over MCP (D8) | off; the application turns each on by name, and it then acts with the process's own authority |
| token, cost and context budgets of a run | keeps (bounds) | |
| who may call which command | declares what a handler needs and checks it against the profile | the profile's commands and privileges, as the application sets them |
| sandboxing of commands and tools | none | none |
| supervision, lifetimes, cancellation, leases | cancels its own run | the calling process |
| invocation budgets and rate limits | none | none |
| provider credentials | asks a credential provider | environment variables |
| a run's durable record | writes through the store protocol (D2) | memory, or SQLite |
| notes, memory, messaging, inboxes | calls the host's handlers (D3) | none, or the application's handlers |
| scheduling and triggers | none | none |
| audit and events | emits on the bus | the bus |
| command registry for agents | registers its handlers | in process |

On a host such as khive-os, lionagi 2 runs as an application process attached to the host, with its orchestration
in Python and permissions, sandboxing, supervision, credentials and storage reached through the host.
