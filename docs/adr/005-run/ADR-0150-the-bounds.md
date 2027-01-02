# ADR-0150: The bounds

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: run
- **Date**: 2026-09-23
- **Relations**: taken over from lion1 by [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); depends on [ADR-0148](../004-actor/ADR-0148-the-actor-and-its-privileges.md) and
  [ADR-0149](ADR-0149-the-run.md); the full text of 2026 is on
  [`release/1.x`](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0150-the-bounds.md)

## Context

Work that is given to a model needs limits: how many turns, how long, how much money, how much context. A limit the model cannot see ends the work in the middle and wastes
what was spent. One that the model can raise with nobody's say is none.

A **bound** is a limit a run is held to. What the caller hands to a run is its `RunRequest`, and the hat its model wears is the `Profile` (ADR-0148).

## Decision

### C1: every bound is a field of the request, and is settled when the run begins

| bound | counts | when nothing sets it |
| --- | --- | --- |
| `max_turns` | turns | 100 |
| `max_idle` | turns in a row that hold nothing for the runtime | 3 |
| `max_refusals` | outputs in a row that a hook or `accept` refused | 3 |
| `time_budget` | seconds since the run began | no bound |
| `cost_budget` | what its calls cost (C5) | no bound |
| `context_budget` | the tokens of the request, as the last notification told them ([ADR-0153](../007-record/ADR-0153-the-notification.md) C4) | no bound |

The request's value holds, else the one in the profile's `defaults`, else the one in the table. They are put on the run as `run.bounds` before its first turn, and nothing
reads the profile again. The caller knows how large the task is, and the profile what is usual for the role. A run whose commands a program makes itself has none of them set.

The size at which the view folds, `view_budget`, is a field of the request and no bound ([ADR-0154](../007-record/ADR-0154-the-record-the-view-and-the-notes.md)).

- **Violated when**: a run is held to a limit that is not in `run.bounds`, or a profile's default stands over a value of the request.
- **Tests**: `tests/runtime/test_actor.py`.

### C2: a bound is looked at when a turn begins, time and cost also before each command

In this order: time, cost, turns, idle turns, context. So a deadline that falls on the last turn is told as time. Time and cost are looked at again after a conversation's
`wait`, and before the handler of each command starts, once its pointers are there and its hooks have run. A command that finds one spent is refused.

- **A command that is running when the time is up is cancelled**, and the run ends as `Exhausted` by time, unless the turn's output was accepted or refused for the last time.
- **A call to the model is not cut.** A bound that is spent during it ends the run at the next look.
- **Nothing is set aside.** Commands that start together can each spend all that is left.
- **The context is compared by what the last notification told.** A turn whose own request goes over the bound is still sent, and the next turn ends the run.
- **A request that is over its `context_budget` before the first call** is a `JobError`, for it is the caller's mistake and no run that came to an end.

- **Violated when**: a turn or a command's handler starts after the bound that should have held it was spent.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_edges.py`.

### C3: the model is told what is left, and can ask for more

The notification names turns and time in each turn, the cost when it has a budget, and the context. It names idle turns and refusals once there is one, and from the start
where the first would end the run. Under the language `plain` there is no notification ([ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md) D2): the model is told of no
bound and has no way to ask, and the context, which the notification measures, is not held to its bound.

`run.more(bound, amount, reason)` asks for more, and the request's `extend` answers. A yes raises the bound by that amount for what comes next, a count by whole numbers, and what
is spent stays spent. A no leaves it, and the run goes on until the bound is spent. A bound that is not set has nothing to raise, and the command fails. Two in one turn are
answered one after the other. The default `extend` says yes: a program that wants another answer passes its own, and a profile whose model must never ask leaves `run.more` out of
its commands.

There is no last turn for a goodbye. A model that wants one asks while there is room.

**More time that comes after the deadline** counts for the turns after this one. A command of the turn that has not started by then is refused, and its hooks may have seen it by
that time. One that is running ends with its turn.

- **Violated when**: a run that has notifications ends by a bound that none of them named, or anything but `extend` answers a `run.more`.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_edges.py`.

### C4: `OUT{}` is a command, and `accept` is the last of its hooks

`OUT{}` is assembled from what it points at and held to the outputs of the request: no field that is none of theirs, none missing but one that could be made of its defaults
alone, each value valid. Where the request has one output, a lone key of any name is taken for it, and the model is told. Then it goes through the hooks as every command does ([ADR-0152](../006-command/ADR-0152-command-handling-the-bus-and-hooks.md)). What a hook makes of it is held to the
outputs again, and then the request's `accept` is asked.

- **`accept` approves with None or True.** A text refuses and is the reason. Any other answer refuses too, `False` among them, and the reason names its class.
- **It is given the run beside the output**, and can look on the record for an effect that the output does not name. A command that is still running is not there yet. After a
  refusal the turn is waited for, so the next try sees it.
- **The caller receives what `accept` approved.** A hook that runs after it changes nothing in it.
- **Refusals in a row are counted** up to `max_refusals`. A turn that is read and holds no `OUT{}` starts the count over.

- **Violated when**: an output leaves the run that `accept` did not approve, or that does not fit the outputs.
- **Tests**: `tests/runtime/test_actor.py`.

### C5: a cost is what the backend says it is

The run sums the `cost` of each reply. A backend that knows none gives None, and then the call is not counted: a `cost_budget` holds only a run whose model says what it costs.
That shows only in the reply, so such a run starts, and a warning is logged once, at the first such reply.

- **A cost is exactly an `int` or a `float`, finite, and zero or more.** Anything else counts as spent and never as room. `True`, a `Decimal` or a subclass of the two is not the
  figure that is owed, and a negative one would hand back what was spent.
- **A call that fails gives no reply**, and what it was billed is not in the sum.
- **The row of the run keeps the cost that is known**, and none when the sum is zero and a call did not say, or when a faulty figure has counted as spent. Zero would read as free. The rows
  of the calls say which did not.
- **The notification shows what counts against the budget**, so it shows a cost of 0 after calls that did not say.

- **Violated when**: the row of a run or of a call has a cost of zero because nobody said what it cost, or a faulty figure leaves room in the budget.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_runstore.py`.

## Alternatives considered

- **A low limit on turns as the main one.** Turns differ a hundredfold in what they cost, so time and money are the limits that mean something.
- **Put the bounds on the profile alone.** It does not know how large the task is.
- **Ask a person for each extension.** Nobody waits for the hundredth turn of a run. A program that has somebody to ask passes an `extend` that does.
- **Report the context and let the provider refuse, where the window is known.** Its error comes in the middle of the work. A program that knows the window sets the bound.
- **A number for the context when nothing sets one.** It is a guess at a window the runtime does not know. Models take from a few thousand tokens to millions, so it ends work that
  would have gone on, and stops none that is over a smaller window.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice.

- **D1 to D4 and S1 to S9 have left as sections.** D1 is in C1, D2 in C3, D3, D4 and S8 in C4. Of the rest, S1 and S3 are in C2, S5 and S6 in C3, S4 in C3 and C5, S7 and
  S9 in C5.
- **Who answers a `run.more` is the program's affair.** S2 said that the `extend` which says yes belongs to an actor with the authority and never to a person. The runtime asks a
  function and cannot tell who is behind it.
- **The two assumptions have left.** One was that a model asks for more in good faith, and the default that says yes goes by it still. The other was that it seldom asks. Nobody
  has measured either.

## Amendment 2 (2027-01-02): no bound on the context when nothing sets one

This too comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. That the bound is unset is the project's own choice.

- **`context_budget` was 200,000 when neither the request nor the profile set it** (C1). No record said where the number is from. A run on a model that takes a million tokens was
  refused before its first call, or ended in the middle, at a fifth of that.
- **The notification names the size of the context alone then**, `context: ~5200 tokens`, and `run.more` has nothing to raise. Old results still fold past `view_budget`.
- **What it gives up.** A run on a model with a window near 200,000 and no bound set ends with the provider's error and not as `Exhausted`. With a smaller window it always did.
