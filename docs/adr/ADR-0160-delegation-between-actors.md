# ADR-0160: Delegation between actors

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented; lion1 recorded it as operating (the round trip, a peer ending without answering, a peer whose backend raises, an answer landing early, the ask dropped once read and a request no run took are pinned by tests; no bench exercises the path)
- **Area**: orchestration
- **Date**: 2026-09-25
- **Relations**: migrated whole from lion1's record 0010 by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) Amendment 1 A7; depends on [ADR-0148](ADR-0148-the-actor-and-its-privileges.md), [ADR-0149](ADR-0149-the-run.md), [ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md), [ADR-0153](ADR-0153-the-notification.md)

> **Scope here.** C4 is about the runtime, which holds no graph and no scheduler. lionagi's flow graph
> is a layer above it that runs operations of Branches ([ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md)
> D4, [ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md)), and it stays. The
> long-running agent and its mail are lion1's, and lionagi has neither.

## Context

Work that one actor cannot settle from what it holds goes to another. Earlier designs put a graph, a
team or a cast object between them, each with its own scheduler. Here a handler hands the work to a
peer, the peer runs it as a run of its own, and the peer's output settles the command that asked,
under the alias the model chose. This record fixes how the work moves, how the answer comes back,
what the asker hears when it never does, and where the process ends.

The long-running agent's mail is the other layer, and the kernel below both owns who may ask whom.
The actor holds the inbox ([ADR-0148](ADR-0148-the-actor-and-its-privileges.md)); the asking command settles by the
turn's rule ([ADR-0149/C1](ADR-0149-the-run.md)) with nothing awaited inline
([ADR-0152/C2](ADR-0152-command-handling-the-bus-and-hooks.md)); the notification names what arrived
([ADR-0153/C2](ADR-0153-the-notification.md)). Source: `Actor.queue`, `Actor._take_inbox`, the
handle branch of dispatch, `Actor._deliver` and the `_ACTORS` registry in `lionagi/runtime/actor.py`;
lion1's `notebooks/03_two_actors.ipynb`.

## Definitions

- **peer**: another actor in the same process, asked from inside a handler; it runs the item as a
  run of its own.
- **handle**: the id `queue` returns for one item; the key under which the asking command finds the
  answer.
- **inbound**: an item on an inbox: the handle, the content, the origin actor, its run and alias,
  and whether it is a reply.
- **ask**: the entry the asking run keeps per handle: the command's alias and a future for the
  answer.
- **answer**: the output the peer's run ended with, made plain, settling the asking command under
  its alias.
- **reply**: an inbound carrying an answer to a run that has ended, placed on the origin actor's
  inbox.
- **registry**: the module-level map from actor name to actor; how an answer finds its asker.
- **mail**: a message from outside the process; the long-running agent takes a wake's mail as one
  inbound from "the inbox".

## Assumptions

| #  | statement                                                                 | source                                                                             | if false                                                   |
| -- | ------------------------------------------------------------------------- | ---------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| A1 | Every actor an answer must reach lives in the same process.               | the registry is a module dict; nothing beyond that (assumption)                    | C2's answer path needs an address, not a name (S5)         |
| A2 | Waiting for an answer is the same wait as waiting for a slow file read.   | the asking command is one dispatched task; the turn gathers it (ADR-0149/C1)       | the asking run needs its own wake rule                     |
| A3 | The peer's whole output is what the asker wants, not the peer's record.   | `_deliver` hands over `run.output` made plain; the example's answer is one Finding | an answer needs a projection, chosen by the asker          |

## Claims

### C1: `queue` returns at once and lands as INPUT with provenance _(enforced: mechanical)_ ^c1

- **Subject**: every call to `Actor.queue`.
- **Violated when**: `queue` blocks on the peer or starts its run, or the INPUT carries no handle or
  no origin.

`peer.queue(content, context)` appends an inbound to the peer's inbox, records the ask on the asking
run under a fresh handle, emits `inbox.queued` and returns the handle. The peer's next turn, or a
run already going, takes its inbox before the notification: each item becomes one INPUT entry whose
`meta` holds the handle, the origin actor and the reply flag, and moves to the run's consumed list.

The notification lists it under `inbound:` as a request or an answer, with origin and handle.
Running the peer is not `queue`'s business: the handler that asked starts the peer's run as its own
task, or something outside the loop does.

### C2: A handler that returns its handle is settled by the answer, or by the peer's end _(enforced: mechanical)_ ^c2

- **Subject**: every command whose handler returns a `Handle` on the run's ask table.
- **Violated when**: the alias resolves to the handle, a peer run ending without `Success` or by
  raising leaves a taken request's ask open, or an answer landing before the handler returns is
  lost.

The command's value is the peer run's output made plain, under the alias the model chose; the next
turn starts when it is in, by the settle rule. A peer that ends `Exhausted`, `Stopped` or `Refused`
settles the command failed as "<peer> ended <outcome> without answering". One whose backend raises
settles it "ended in error (<error>) without answering" before the exception leaves the peer's run:
the asker never waits on a dead run.

The ask stays on the table until the command reads it, answer or failure, so an answer landing while
the handler runs is found; then it is dropped. An ask still open when the asking run ends is
cancelled.

### C3: An answer to a run that has ended is a reply on the origin's inbox _(enforced: mechanical)_ ^c3

- **Subject**: every delivery at a peer run's end.
- **Violated when**: a `Success` whose asker has ended is dropped, a failed peer writes to an
  origin's inbox, a reply is delivered twice, or two live runs of one actor share an id.

At its end, `Success` or not, a run delivers once for every inbound it consumed that is not itself a
reply. The origin is found by name, its run by id, and no two live runs of one actor share an id. A
live run with the ask open takes the answer or the failure.

An origin whose run has ended, or whose command already read its ask, gets a reply on its inbox from
a peer that ended `Success`; its next run takes it as INPUT and delivers nothing back for it. A
failed peer sends nothing to an origin that is not waiting. Every delivery emits `inbox.answered`.

### C4: No graph object; peers are one layer, mail is another _(enforced: process)_ ^c4

A group of actors is a set of handlers that queue to each other; no scheduler stands above the
actors, and delegation is one round trip on two records. Nothing in this record reaches another
process.

The long-running agent (lion1 ADR-0013) is the other layer. Mail arrives as one
INPUT, the wake's input or one inbound from "the inbox" while a run continues; an answer goes out as
a `send` command that requires the `comm.send` privilege; every send goes through `Agent.deliver`,
which charges the thread's hop count before the transport. The gate is code review of anything that
proposes a scheduler above the actors, or a second send path.

## Decisions

### D1: One in-process registry so an answer finds its asker ^d1

Serves C2 and C3. `_ACTORS` maps names to actors; each actor keeps its live runs by id, and a new
run draws its id again while a live run holds it. `_deliver` runs when a run ends by an outcome, and
when an exception ends it, before the re-raise; it resolves the ask's future, or falls back to the
origin's inbox.

- **Landing evidence**: five tests in `tests/runtime/test_actor.py`: the answer settles the ask with the
  peer's plain output; a peer ending `Exhausted` or whose backend raises settles it failed naming
  why, and the read ask is dropped; an early answer still settles it;
  `test_a_request_no_peer_run_took_waits_on_the_peers_inbox_for_its_next_run`.

### D2: The handler starts the peer; the runtime does not ^d2

Serves C1. `queue` carries content and provenance only; the peer's profile, request and backend are
the asking handler's to choose, and it starts the peer's run as its own task. For mail, the
long-running agent is the something outside the loop that runs the actor.

- **Landing evidence**: lion1's `notebooks/03_two_actors.ipynb` (the escalation handler queues, starts the
  researcher's run and returns the handle); the tests' `_pair` helper does the same, and the
  round-trip test asserts the peer's INPUT names the asker.

## Alternatives

| approach                                    | rejected because                                                                                                       |
| ------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| A DAG, team or cast object                  | a second scheduler beside the turn loop; handlers already compose                                                      |
| Awaiting the peer's run inside the handler  | the runtime could not tell an ask from a slow read: no `inbound:` line, no provenance on either record, no reply once the asker has ended |
| The runtime starting the peer on `queue`    | `queue` would need the peer's profile, request and backend; the handler has them and decides them (D2)               |
| An address per actor instead of a name      | an address names a principal across processes; that is the kernel's, with the lineage that comes with it (S5)         |
| Copying the asker's bounds into the peer    | a copy conserves no shared budget; the peer's bounds are the handler's choice, and a shared cap is below the boundary |

## Consequences

- **S1**: Delegation costs the model one command and one turn; the answer is in view the turn after
  it lands.
- **S2**: The registry is per process, keyed by name: a second actor made with the same name takes
  the name, and answers to the first go to it.
- **S3**: No bench exercises this path; the tests and lion1's `notebooks/03_two_actors.ipynb` drive it with
  scripted backends; nothing runs it against a live model.
- **S4**: No budget is shared across peers, and a peer run started as its own task outlives an asker
  that ends: cancellation at the asking run's end reaches the ask's future, never the peer's run.
- **S5**: The boundary: who may ask whom, the lineage of an ask, ending a peer with the asker,
  authority that narrows as it passes down, and delivery across processes are not decided here.
  In-process peers are a test and bench convenience; the long-running agent's mail is the
  process-side form (lion1 ADR-0013/C2).
- **S6**: An answer whose origin actor is not in the registry is dropped with no event; a reply to
  an actor that never runs again waits on its inbox for as long as something holds that actor. The
  registry holds none: an actor nobody else holds leaves it.
- **S7**: The ask stays on the table until read, so a handler that yields after starting the peer, and
  lets the answer land before it returns its handle, is settled by that answer:
  `test_an_answer_that_lands_before_the_handler_returns_its_handle_still_settles_the_ask`.
- **S8**: The peer's end in C2 is the end of the run that took the request. A peer run that ends
  before its first turn, at `max_turns` 0 or with its time budget already spent, never took it, and
  the request stays on the peer's inbox with its ask open. The asking command waits, and its turn
  with it, until the next run of that actor takes the request.
  `test_a_request_no_peer_run_took_waits_on_the_peers_inbox_for_its_next_run` pins both bounds.
- **S9**: A run's id is 32 hex digits drawn at random, and D1 draws again while a live run of the
  same actor holds the draw, so two live runs never share one
  (`test_two_live_runs_of_one_actor_never_share_an_id` in `tests/runtime/test_actor_edges.py`). The id of a
  run that has ended is not kept from being drawn again. A late answer would then reach the new run
  only if its handle, eight hex digits, also matched one of that run's open asks; otherwise it goes to
  the actor's inbox as C3 says.
