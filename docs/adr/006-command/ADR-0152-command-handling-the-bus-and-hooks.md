# ADR-0152: Command handling, the bus and hooks

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: command
- **Date**: 2026-09-23
- **Relations**: taken over from lion1 by [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); depends on [ADR-0148](../004-actor/ADR-0148-the-actor-and-its-privileges.md),
  [ADR-0149](../005-run/ADR-0149-the-run.md), [ADR-0150](../005-run/ADR-0150-the-bounds.md) and [ADR-0151](../003-language/ADR-0151-the-language.md); the hooks of a session are
  [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md); the full text of 2026 is on
  [`release/1.x`](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0152-command-handling-the-bus-and-hooks.md)

## Context

A model asks for things by name: read this file, run this tool. The loop must not know what these things are, so that a new one is one function. The program
must be able to refuse a command before it runs and to see its result after. This record says which steps a command goes through, what its function is given,
where the hooks are, and how a program can watch.

- **handler**: the function behind a command, with the Spec its arguments are checked against, the privileges it requires and its effect (C6).
- **result**: what a handler returned, or a failure with its reason. It is the `RESULT` entry of the record, under the alias the model gave the command.
- **before hook**: a function that is asked before the handler runs.
- **after hook**: a function that is shown the result.
- **bus**: it tells its subscribers of events and decides nothing.

## Decision

### C1: every command goes through the same steps

| step                                                              | the reason when it fails |
| ----------------------------------------------------------------- | ------------------------ |
| its name is one the profile has                                   | `unknown`                |
| it waits for the commands before it that its effect names (C6)    |                          |
| its pointers are replaced by their values, which waits for those still running | `invalid`   |
| its arguments are checked against the Spec                        | `invalid`                |
| the profile has the privileges the handler requires               | `privilege`              |
| the before hooks are asked (C4)                                   | `refused`                |
| the handler runs                                                  | `failed`                 |
| the after hooks see the result (C5)                               |                          |

An argument that no field of the Spec reads is refused, and the model is told which arguments there are. Otherwise a misspelled name would leave the default in
place, and the command would run with it. A Spec decides this for itself when it sets `extra`, or has a validator that is given the arguments before the fields
are read. Inside an argument that is a class of its own, that class decides.

A command that is stopped while it waits or runs ends as `cancelled`. One whose turn comes when a budget is already spent is `refused`.

A failure is a result too. The model reads it in the next turn and the run goes on. The entry also says how far the command came: `not executed`, `started`, or
`completion unknown` when it was cancelled after its handler had begun. The loop writes this. A handler or a hook cannot.

- **Violated when**: a step is left out, a failure has no reason, an argument is left out without a word, or an exception of a handler ends the run.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_execution.py`, `tests/runtime/test_arguments.py`.

### C2: a command is a task of its own, and the bus waits for nobody

The commands of a turn run side by side, and the turn waits for them together. What `time_budget` leaves is the limit of that wait: a command that is still
running then is cancelled. Without a time budget the turn waits as long as the command takes.

`Bus.emit` keeps the event in a log, calls each subscriber, and makes a task of any coroutine one returns. What a subscriber raises is kept in `errors` and
reaches nobody else. The first time a subscriber raises it is logged as a warning too. The log and `errors` keep the last 10,000 by default. A bus
made with `keep=0` keeps neither, and logs every failure. `drain` waits for the tasks. A subscriber that blocks holds up the one who emits.

A subscriber names one kind of event, all kinds that begin the same way (`command.`), or every kind (`*`). The kinds are `run.started`, `run.completed`,
`run.failed`, `turn.started`, `turn.retry`, `command.requested`, `command.settled`, `inbox.queued` and `inbox.answered`, and any that a handler emits.

- **Violated when**: `emit` waits for a coroutine, what a subscriber raises reaches the one who emits, or a subscriber fails and nothing is logged.
- **Tests**: `tests/runtime/test_bus.py`.

### C3: a handler is called with its request and a `Context`

`actor.handler(Spec)` registers a function of `(request, context)`, and `actor.register` also takes an object that has a `spec` and can be called that way.

With `Context`, a handler reads a value of the run by its name (`get`), emits an event (`emit`) and changes the view
([ADR-0154](../007-record/ADR-0154-the-record-the-view-and-the-notes.md)). `get` gives a copy, and only of what is there: for a command that is still running it raises
`KeyError`, as it does for a name nobody has. A handler that needs such a value takes it as an argument, where the model points at it and C1 waits for it.

`Context` is an interface and not a sandbox. A handler is Python that the program trusts.

- **Violated when**: a handler is registered without a Spec, or the runtime calls it with anything else.
- **Tests**: `tests/runtime/test_actor.py`, and `test_what_a_handler_is_given_of_an_earlier_result_is_its_own_to_change`.

### C4: a before hook that does not clearly allow a command refuses it

| the hook                                     | what happens                                                            |
| -------------------------------------------- | ----------------------------------------------------------------------- |
| returns `None`                               | the command goes on                                                     |
| returns a text                               | it is refused, and the model reads the text                             |
| returns a dict or an instance of the Spec    | these are its arguments now, after the Spec has checked them            |
| returns anything else, `False` among them    | it is refused, and the model reads the class of what came back          |
| raises, or gives arguments the Spec refuses  | it is refused. The model reads the class of the error, the record has its text |

The hooks are asked in the order they were registered, and each sees the request as the one before it left it. Each has a copy, so only what it returns counts.
The output of a run goes through them like any command, and the run's `accept` is asked last ([ADR-0150](../005-run/ADR-0150-the-bounds.md) C4).

- **Violated when**: a handler runs after a hook refused, raised or answered something else.
- **Tests**: `tests/runtime/test_actor_hooks.py`.

### C5: an after hook may replace a result and cannot undo a command

It is asked about every command whose handler was called, whether it failed or not. `None` keeps the result and a `Result` replaces it. When the hook raises,
the result stands and the next notification names the hook ([ADR-0153](../007-record/ADR-0153-the-notification.md)). The output of a run is not replaced, because `accept` has
judged it.

The record keeps three things, each a copy: the request as the handler was given it, what the handler returned, and the result after the hooks. A pointer gives
the third. The model does not see the first two. A copy is one of lists, dicts, tuples, sets, pydantic models and results
([ADR-0154](../007-record/ADR-0154-the-record-the-view-and-the-notes.md) C1).

- **Violated when**: an after hook is asked about a refused command, or what it raises changes the result.
- **Tests**: `tests/runtime/test_actor_hooks.py`.

### C6: what a handler does decides what it waits for

| `effect`             | waits for                                                   |
| -------------------- | ----------------------------------------------------------- |
| `write`, the default | every earlier command of its turn that is not `pure`        |
| `read`               | the nearest earlier `write`                                 |
| `pure`               | the commands it points at, as every command does            |

So reads run side by side, and each command finds what the writes before it left. `write` is the default because the runtime cannot see what a handler touches,
and a wait that was not needed costs less than one that is missing. A write that points at a later write of its turn would wait in a circle and is `invalid`.
The output of a run waits only for what it points at ([ADR-0149](../005-run/ADR-0149-the-run.md) C1).

This orders the commands of one run. It does not make two commands one transaction, and two runs over one directory know nothing of each other.

- **Violated when**: a command runs before one it waits for has ended.
- **Tests**: `tests/runtime/test_actor_effects.py`.

## Alternatives considered

- **Governance in the loop.** Every new ability would change the loop. Here it is a set of privileges on a handler.
- **Events as the gate.** An event cannot refuse, and a gate must.
- **An effect that names what it touches, such as a path.** In a measurement of 733 turns no turn needed the name.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own
choice.

- **C7 to C10, D3, S3 to S5 and the turn hook have left.** They were about hooks that are shell commands, which 2.0 does not have. A hook is a function.
- **D1 and D2 have left** because they only repeated C1 to C6, and S1, S2, S7 and S9, which held the history of the change. What was in S6 is in C2 and C3, what
  was in S8 and S10 is in C4.
- **`Actor.gate` has left the public names.** It was the privilege check and the before hooks by themselves, for a kind of backend that 2.0 does not have, and
  only the loop called it.

## Amendment 2 (2027-01-02): an argument the Spec does not read is refused

C1 and C4. Found by running it: a command `look` with the fields `path` and `limit`, asked for as `look(path="x", limt=3)`, ran with the default `limit`, and
neither the model nor the program was told. A function that is a tool has refused such a call all along. The same holds for the dict a before hook gives in
place of the arguments.

## Amendment 3 (2027-01-02): a subscriber that raises is logged

C2. Found by running it: a function on the bus with a mistake in it raised at every event, and did nothing. That was in `bus.errors`, which only a program that
suspects it reads. It is logged the first time, and not at each event, since one that listens to every kind would fill the log.
