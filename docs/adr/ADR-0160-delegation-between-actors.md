# ADR-0160: Delegation between actors

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: orchestration
- **Date**: 2026-09-25
- **Relations**: taken over from lion1 by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md); depends on [ADR-0148](ADR-0148-the-actor-and-its-privileges.md) and
  [ADR-0149](ADR-0149-the-run.md); the full text of 2026 is at
  [an earlier commit](https://github.com/ohdearquant/lionagi/blob/e10b520cdb499b45532533d758483df9e545da0a/docs/adr/ADR-0160-delegation-between-actors.md)

## Context

An actor ([ADR-0148](ADR-0148-the-actor-and-its-privileges.md)) can be asked for work that another one does better. The model should see this as one more command: it asks, and
the answer is there under the alias it chose. This record says how the work gets to the other actor, how the answer comes back, and what the one that asked is told when none
comes.

- **peer**: another actor of the same process, which a handler asks.
- **inbox**: the list of what has been put before an actor and no run of it has taken yet.
- **handle**: the id `queue` gives for one thing asked.
- **ask**: what the asking run keeps for a handle until the answer is read.
- **reply**: an answer that no command waits for any more, in the inbox of the actor that asked.

## Decision

### C1: `queue` puts the work in the peer's inbox and starts nothing

`peer.queue(content, context)` is called by a handler. It returns the handle at once. The next turn of any run of the peer takes the whole inbox, each item as an input that names
who asked and the handle, and the notification lists them as `inbound`. An item also holds the run that asked, which is where its answer goes.

Running the peer is the handler's part, as a task of its own. Under which profile, with which request and on which model is for it to say, and `queue` knows none of these.

- **Violated when**: `queue` waits for the peer or starts a run, or the peer's input does not name who asked.
- **Tests**: `tests/runtime/test_actor.py`.

### C2: a handler that returns the handle is settled by the peer's end

The command's value is then the output of the peer's run that took the work, as plain data. When that run ends without an output, or by an error, the command fails, and the text
says which. So nobody
waits for a run that is over. An answer that comes before the handler has returned is kept until it does.

A peer's run that ends before its first turn has taken nothing. What was asked is still in the inbox, and the command waits for the next run of the peer.

- **Violated when**: the alias stands for the handle, or a command waits on after the run that took its work has ended.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_edges.py`.

### C3: an answer that no command waits for is a reply

The asking run may have ended, or the command may have been cancelled. The output then goes to the inbox of the actor that asked, and its next turn has it as an input. A peer that
ended without one sends nothing, since nobody waits to hear of it. A reply is not answered.

- **Violated when**: an output is dropped because its command was cancelled or the asking run had ended, goes to another actor than the one that asked, or arrives twice.
- **Tests**: `tests/runtime/test_actor_edges.py`.

## What this does not do

- **A handler that asks and returns something else** has no answer while its run goes on. The ask stays open until the run ends, and an answer in that time is read by nobody.
- **No budget is shared with the peer.** It has its own bounds and costs, and a run of it goes on when the one that asked has ended.
- **Both are in one process, and nothing separates their code.** The model of the peer reads what was asked, who asked and the handle. A handler of the peer is a function of the
  same program and can reach the run that asked, as it can reach any other object.
- **An inbox is a list in memory.** An item in it keeps the run that asked in memory too, until a run of the peer has taken it and ended. A reply to an actor that never runs
  again stays there, and is gone with the actor.
- **No live model has been run through this.** The tests have scripted ones.

## Alternatives considered

- **A graph or a team object over the actors.** It would be a second scheduler beside the turns, and handlers that ask each other do the same. A flow over Branches is another
  layer ([ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md)).
- **Await the peer's run inside the handler.** It works, and is the simpler way when the answer is wanted at once. Neither record then says who asked whom, and an answer that is
  late has nowhere to go.
- **`queue` starts the peer.** It would need the peer's profile, request and model, which the handler has.

## Amendment 1 (2027-01-01): an answer goes to the run that asked, and the record holds what is true of 2.0

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice.

- **The table of actors by name has left** (D1). An answer was looked up there by the name of the actor and the id of the run. So a second actor of the same name took the
  answers of the first, whose command waited on. An item now holds the run itself. With the table went the check that no two runs of an actor have the same random id.
- **Two answers that were dropped are replies now** (C3): one that came while the asking run was being closed, and one for a command that had been cancelled.
- **C4, D2, S1 to S9 and the assumptions have left as sections.** C4 is in the alternatives, D2 in C1, S4, S5 and S6 in what this does not do, S7 and S8 in C2. S2 and S9 were about the table.
- **The lines about mail and the long-running agent have left**, because lionagi has neither.
