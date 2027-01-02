# ADR-0149: The run

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: run
- **Date**: 2026-09-23
- **Relations**: taken over from lion1 by [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); depends on [ADR-0148](../004-actor/ADR-0148-the-actor-and-its-privileges.md); the full
  text of 2026 is on [`release/1.x`](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0149-the-run.md)

## Context

A model that works on a task speaks in turns, and one message can ask for several things at once. The runtime has to decide what a message sets going, when the next turn
begins and how the work ends. Left open, each is decided by accident: a turn that asks for nothing ends the job, or never does.

`actor.run(profile, request, backend)` is an actor ([ADR-0148](../004-actor/ADR-0148-the-actor-and-its-privileges.md)) at work under one profile. What bounds it is
[ADR-0150](ADR-0150-the-bounds.md), how a message is written [ADR-0151](../003-language/ADR-0151-the-language.md) and [ADR-0155](../003-language/ADR-0155-the-program.md), what a command goes through
[ADR-0152](../006-command/ADR-0152-command-handling-the-bus-and-hooks.md), and what the model is told [ADR-0153](../007-record/ADR-0153-the-notification.md).

- **run**: one call of `Actor.run`, from its start to its end, and the record of it.
- **turn**: the runtime's notification, one message of the model, and what follows from it until that has ended.
- **idle turn**: a turn whose message holds nothing for the runtime: no command, no value and no `OUT{}`.
- **retry**: a turn whose message, or whose output, was not accepted. The model is told why in the next one.
- **conversation**: a run whose request has a `wait`, which is asked for the other side's next word.

## Decision

### C1: what follows from a turn is this table

Before the model is asked, in this order:

| when | the run |
| --- | --- |
| a bound is spent, and no more was granted in an earlier turn (ADR-0150) | ends as `Exhausted`, which names the bound |
| in a conversation, the last turn was a reply or a person interrupted, and no command is pending | asks `wait`. False ends it as `Stopped`; time and cost are then looked at again |
| `stop()` is true, asked once the notification is written | ends as `Stopped` |

`stop()` comes after the notification because the sections of it have just looked at the world, and what they saw is what a stop goes by. Asked before, it gave the model
one turn more after every notice that the work was done.

Then the model is asked once, and the first row that fits its message holds:

| the message | what runs | the run |
| --- | --- | --- |
| is that of a plain chat ([ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md) D2) | nothing, for nothing in it is read | ends as `Success` with the text. In a conversation it goes on: this was the reply |
| holds the notification's own frame (`<system turn=`), two `OUT{}`, or a call or a program that cannot be read | nothing | goes on, a retry |
| has no command and no `OUT{}`, in a conversation | nothing; the values it declares are kept | goes on: it was the reply, and `wait` is asked next |
| is text with no command, in a run that asks for an `answer` | nothing | ends as `Success` with the text. One that may have been meant as a command is asked about once first ([ADR-0159](../011-operations/ADR-0159-the-operations-and-a-flow-over-the-runtime.md) D5) |
| has no command and no `OUT{}`, in any other run | nothing; the values it declares are kept | goes on. When it declares nothing the turn was idle, and the model is told |
| has commands and no `OUT{}` | every command | goes on once they have ended. In a conversation with `reply_on_commands` it was the reply when all succeeded |
| has an `OUT{}` that does not fit its form | every command | goes on, a retry |
| has an `OUT{}` that a hook or `accept` refuses | every command | goes on, a retry. After `max_refusals` of these in a row it ends as `Refused`. One that is refused because the time or the cost is spent counts too |
| has an `OUT{}` that is accepted | every command | ends as `Success` |

- **Every command runs, beside an `OUT{}` or not**: "edit, then done" means both. In a program these are the commands its control flow reaches.
- **`OUT{}` waits for what it points at**, and when it is accepted the other commands are cancelled. A model that needs an edit to be done points `OUT{}` at it. A program's
  `OUT{}` waits for every command the program started. One that is ready only after the time budget is refused for that, and one of which a field is still being computed
  then is cut with its turn, which is no refusal.
- **A program is judged by what its walk did.** An `OUT{}` or a command that its control flow does not reach does not count, and an earlier value that runs a command when it
  is read does.
- **A turn is over before the next begins.** Whatever its row, its commands have ended when the model is asked again.
- **Only the second row refuses a message whole.** Anything else that cannot be read is left out and named, and the rest runs (ADR-0151).
- **A retry costs a turn.** The message stays on the record, the reason is in the next notification, and the bus has a `turn.retry`.
  After the last turn there is no such notification, and only `run.retry_error` and the event say it.
- **A reply that the model's output limit cut off** and that set nothing going counts as an idle turn. Two rows take it as it is: a plain chat has the text like any other, and in
  a run that asks for an `answer` the text is the answer, unless it may have been meant as a command.
- **`Run.interrupt` cuts the call to the model that is under way.** No message comes of that turn and the run goes on, in a conversation with `wait`. A plain chat outside a
  conversation has nothing to go on with and ends as `Stopped`.
- A request can also read an output from a text that holds no `OUT{}` ([ADR-0163](../011-operations/ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) D5).

- **Violated when**: a turn runs something or ends the run in a way that is not written here.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_edges.py`, `tests/runtime/test_program.py`, `tests/runtime/test_answer.py`,
  `tests/runtime/test_plain.py`.

### C2: a command's alias is given once, and a value's may be given again

Within a turn the first use of an alias holds and the second is named. Over the run, a value declared again takes the place of the earlier one. A command whose alias is taken is
refused and named, and so is a value whose alias a command has. A native tool call of an offered tool has the
provider's id of the call as its alias, when that has the form of one and is free in the message. Any other has one that is made up and begins with `auto_`, and the runtime
changes that one until it is free in the run.

- **Violated when**: one alias names two things at a time, or the model is not told that an alias was taken.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_edges.py`.

### C3: a model that repeats itself is told so

The notification says "the same error N turns running" and "your last turn was identical to the one before it (N times now)", so the next turn has a reason to differ. A
refusal of `accept` counts as such an error.

- **Violated when**: an error or a message that repeats is told without its count.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_edges.py`.

### C4: a run ends in one of four values, or by an error

| `run.outcome` | |
| --- | --- |
| `Success(output)` | an output was accepted, or the text that was asked for came |
| `Exhausted(turns, reason)` | a bound was spent: `turns`, `idle`, `time`, `cost` or `context` |
| `Refused(why, times)` | the output was refused `max_refusals` times in a row |
| `Stopped(turn)` | `stop` or `wait` ended it before that turn ran, or an interrupt cut that turn of a plain chat outside a conversation (C1) |

Until then the value is None, or `Continue` once a turn has ended and the run goes on. What the loop does not catch is raised to the caller, such as a backend's error, a store that cannot be written, or a cancel. The
run then has no outcome, and `run.ending` and `run.error` say how it ended ([ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md) D4).
Two ends are outside of this, for they come as the row is written. When the store cannot open or close the row, its error is raised and told as `run.failed`, and
`run.ending` stays empty. A cancel that comes as the row is closed is raised once it is, and the run keeps the outcome it had.
Where an error ended the run and the store then does not take how it ended, the caller gets the error that ended it, and what the store raised is
logged as a warning, unless it says that it never had the row or has closed it already.

**Nothing outlives the run.** However it ends, a command still pending is cancelled and waited for, so that its result is on the record before `run` returns or raises. That
holds for one that `Actor.call` makes from another task as well, as for a command-line agent. An
answer another actor still owes is no longer waited for. A second cancel does not cut this short, and the run then ends as cancelled with
the first error as its cause. A command's task that ends with neither a result nor a cancel is a fault of
the runtime, and is raised.

- **Violated when**: a run ends in another value, a retry is told as an ending, a command is still running once `run` has returned, or an end is lost in the store without a warning.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_edges.py`, `tests/runtime/test_work.py`.

### C5: a run opens with its inputs, or with what `prepare` makes of a conversation

A request has `inputs`, and the earlier entries it goes on from in `history`. Or it has `prepare`, a function that gives both, and then names neither itself. `prepare` is
called once, after the store has the run's row. So a conversation that cannot be put together ends this run and is on its row, and is no error without a trace. A Branch
opens its runs this way (ADR-0158 D4).

- **Violated when**: `prepare` is called before the run has its row, or what it raises leaves the row open.
- **Tests**: `tests/runtime/test_opening.py`.

## Alternatives considered

- **Run commands only beside an `OUT{}`.** A message without one would do nothing, so a model could not look before it decides.
- **Leave the commands beside an `OUT{}` undone.** A model that was told three times that its edit had not run wrote the same message again, and its fix never landed.
- **Let an idle turn end the run.** The model was never asked whether it is done. It is told, and `max_idle` ends a row of them.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice.

- **D1, D2 and S1 to S6 have left as sections.** D1 told the loop over in words, and D2 how the name `Retry` left. What was in S1 and S6 is in C1. Of S4 the wait of
  `OUT{}` is in C1 and the end of what is pending in C4, and S5 is in C4. S2 repeated ADR-0150, and S3 was about a name of before 2.0.
- **A call that was made on the run from outside is waited for** (C4). It was cancelled and not waited for, so a tool could be at work after the run was over, and its result was
  not in the store.
- **The refusal of a turn by a backend has left.** No backend gives one since a native call is read beside the text ([ADR-0151](../003-language/ADR-0151-the-language.md) C4).
- **Three things are written down that the code did already**: the interrupt in C1, `run.ending` in C4, and C5.

## Amendment 2 (2027-01-02): an end that is not written is logged

The source is a failure. A store that raised as it closed a run or a flow that an error had ended was not heard by anybody: the row stayed open, and nothing said that a run that
is over is still told as running, or why. C4 has it logged now.
