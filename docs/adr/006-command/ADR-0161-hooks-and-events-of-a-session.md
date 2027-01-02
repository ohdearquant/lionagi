# ADR-0161: Hooks and events of a Session

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: implemented
- **Area**: command
- **Date**: 2026-12-27
- **Relations**: extends [ADR-0148](../004-actor/ADR-0148-the-actor-and-its-privileges.md) and [ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md); in 2.0 takes the place of the
  in-process parts of ADR-0047, ADR-0086 and ADR-0120, which are on
  [`release/1.x`](https://github.com/ohdearquant/lionagi/tree/release/1.x/docs/adr); the full text of 2026 is at
  [an earlier commit](https://github.com/ohdearquant/lionagi/blob/e10b520cdb499b45532533d758483df9e545da0a/docs/adr/ADR-0161-hooks-and-events-of-a-session.md)

## Context

A program with several Branches wants one place to refuse a tool, one to refuse a request to a model, and one to hear what happens. An actor has hooks around a command and a
bus of events ([ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md) C2, C4, C5). In 1.x a Session had three mechanisms of its own above these: an observer, a set of signal
classes and a hook bus. A call passed two gates, the end of a run had three names, and some of the points a handler could be given to never fired.

| what a program wants | |
| --- | --- |
| refuse a call of a tool or change it, see or replace its result | `before` and `after` (D1) |
| refuse a request to a model | `before_model` (D7) |
| hear what happened | `on`, the events by kind (D2) |
| hear the conversation | `on_turn` (D3) |
| add work to a flow that is running | what an operation returns (D4) |

## Decision

### D1: a Session and a Branch take the hooks of an actor

`before` and `after` of a `Session` and of a `Branch` are those of ADR-0152, with the same arguments and the same answers. They are asked about every call of a tool that the
Branch may make and whose arguments are valid, whether the model made it or the program. This adds who is asked:

- The Session's hooks are first, then the Branch's, each in the order they were added. The first that refuses ends it.
- A Branch that joins a Session has its hooks from then on, and one that leaves has them no more.
- A clone has the hooks of the Branch it is made from, and those of its Session also while it is in none itself. A flow clones, and a guard must not fall away by that.
- They are plain lists, `befores` and `afters` of a Session and of `branch.actor`, so a hook for one task is taken out with `remove`. No hook is in a saved Session or Branch.

What a hook raises is on the record of the run, and the model is told the hook's name and the class alone: nobody planned the text, and it can hold a path, an argument or a key. What a hook returns
is meant for the model and is shown whole.

- **Violated when**: a tool runs that a hook of its Branch or its Session refused, or a hook is asked twice about one call.
- **Tests**: `tests/conversation/test_hooks_and_events.py`.

### D2: a Session has one bus, which hears its Branches

Each Branch's actor keeps its own bus. What it tells is told on the Session's bus too, with the Branch's id added as `branch`. `session.on(pattern)` listens there, and
`branch.actor.bus.on(pattern)` hears one Branch. The kinds and what each holds are one table in [the reference](../../reference/agent-hooks.md#the-kinds), and a test compares it with
what the code tells.

- **A run that was told to start is told to be over, once**: as `run.completed`, also when it was stopped, or as `run.failed`.
- **A call is told once.** One that ends before the runtime has it is told as not executed, and its `run` is None.
- **The ends of a run, of a call and of a request to a model are told by names, counts and classes of errors**, with no text that a provider, a tool or a hook wrote: those are on
  the record of the run. Four kinds do hold what a model wrote, and who writes events down leaves it out: the `args` of `command.requested`, the `error` of `turn.retry`, the
  `instruction` and `assignee` of `flow.operation.spawned` and the `reason`, `route` and `escalation_request` of `flow.operation.escalated`.
- **The Branch tells `model.asked` and `model.answered`**, because the runtime knows a turn and not which provider took it. The names are those the model has.
- **A flow waits for the handlers** on its Session's bus that are still at work, before it returns. One that raises does not wait.
- **Who hears of a call gets a copy of its arguments**, and cannot change it. What else an event holds is the same object for everyone who hears it.
- **The log is in memory.** It is in no saved Session and in no store.

- **Violated when**: an event of a Branch does not reach its Session, or a listener can change a call it hears of, or hold it up other than by blocking.
- **Tests**: `tests/conversation/test_hooks_and_events.py`, `tests/runtime/test_bus.py`.

### D3: `on_turn` hears the conversation of one Branch

`Branch(on_turn=...)` is called with each finished turn ([ADR-0159](../011-operations/ADR-0159-the-operations-and-a-flow-over-the-runtime.md) D6). The user's turn is told before the model is asked,
and what the function raises is raised to the program, so it can stop a prompt there. It is not told of what is no turn of the conversation, as in `chat` and `parse`, nor of a
message that a program adds itself. A clone has none, also in a flow. A guard that must see every request is `before_model`.

- **Violated when**: the model is asked after `on_turn` raised at the prompt.
- **Tests**: `tests/conversation/test_hooks_and_events.py`.

### D4: a flow takes new work from what an operation returns

In a flow that is started with `reactive=True`, an operation that returns a `SpawnRequest` or an `EscalationRequest`, or an answer that holds one, adds work or asks for help.
Without that, as is the default, the request is a result like any other. The flow listens to nothing for them.
Work that was returned has a parent, and the record can say who asked for it. To add an operation from outside, a program starts a second flow.

- **Violated when**: an event adds an operation to a flow.
- **Tests**: `tests/operations/test_reactive_flow.py`, `tests/operations/test_escalation_routing.py`.

### D7: `before_model` is asked about every request to a model

The hook is given the run, the model and the messages as they are sent. It is asked at the one place that every request of a Branch passes: each operation, each turn of a run, the
second try after an answer that could not be used, and whichever model the request goes to. Whose hooks are asked, and in what order, is as in D1.

- **None lets the request go, and a text refuses it.** The model is not asked, and the operation raises a `RequestRefusedError` with the text, which no operation hides or tries
  again. A hook that raises refuses too, and so does any other value, since True may mean yes or no.
- **It cannot change the messages.** What is sent is then what the record holds. To change them, a program gives a function as the model.
- **It waits without a place** among the calls of its model, so one that asks a person holds up no other Branch.
- **It does not see** the requests that a command-line agent makes inside its turn, nor a model that a tool or a hook asks by itself.

- **Violated when**: a request of a Branch reaches a model without the hook, or after it refused.
- **Tests**: `tests/conversation/test_hooks_and_events.py`.

## Alternatives considered

- **Keep the observer as a layer over the bus.** Programs of 1.x would keep their code, and one event would have two names for good.
- **Events as classes.** A wrong name would fail at import, where a kind that is mistyped is silent. The runtime and the store have kinds, and classes would be a second vocabulary.
- **One bus that all actors share.** It would have to be changed under an actor that may be running when its Branch joins, and one who listens to a Branch would hear all.
- **A hook that is given only a name and arguments.** It is shorter. One written for a Branch would then not fit an actor, and could not reach the run.
- **One hook for tools and for models.** They are given different things, and every guard on tools would have to let the models through first.
- **An `on_turn` for a whole Session.** The same function given to each Branch does it.

## Amendment 2 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice.

- **The names of the model and its provider are told as they are** (D2), and None for one that is missing. Such a name was `unknown` when it had a character that was not on a list, as the `@` of `@cf/meta/llama-3-8b`, or began like a key, as
  `basic-7b`. It was meant for a key set in a model's place by mistake. The record of the same run had that name in full, so nothing was kept from anyone.
- **What `on_turn` raises at the last turn of a `ReAct` is raised too** (D3). It was caught there with every other error, and `ReAct` returned an earlier round's text.
- **A listener could change the arguments of a call** (D2), since it was handed the ones the call was made with. It has a copy now.
- **Amendment 1 is D7 now.** The problems P1 to P5 are two sentences of the context.
- **D5 and D6 have left.** D5 was the list of what 1.x had, which is in [the migration guide](../../migration/1.x-to-2.0.0-code.md), and D6 the order of the work. With them went the
  required checks, which are the tests, and the consequences.
- **The table of kinds has left** for the reference, which the test holds to the code.
