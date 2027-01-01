# ADR-0161: Hooks and events of a Session

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: implemented; what D5 lists is on the `release/1.x` branch alone
- **Area**: hooks
- **Date**: 2026-12-27
- **Relations**: extends [ADR-0148](ADR-0148-the-actor-and-its-privileges.md) and
  [ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md); amends
  [ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) D8 and
  [ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) D1; for 2.0.0 replaces the in-process parts of
  [ADR-0047](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0047-hook-mechanism-scopes-and-canonical-ownership.md),
  [ADR-0086](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0086-local-tool-controls-and-session-authorization.md) and
  [ADR-0120](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0120-interception-observation-and-durable-delivery-planes.md)

## Amendment 1 (2026-12-27): a hook before each request to a model

D3 left one thing to the program: a guard that must see every prompt had to be a function around the model. Such a function guards
the model it is around and no other, so each `parse_model` and each model that a call names needed its own, and the Branch lost
what an `iModel` gives it: the options of a call, the count of tokens and the model's name in the events. The alternatives
deferred a hook for it to a decision of its own. This is that decision, and the reference shows the hook where it showed such a
function.

```python
class Session:
    def before_model(self, fn: BeforeModelFn) -> BeforeModelFn: ...

class Branch:
    def before_model(self, fn: BeforeModelFn) -> BeforeModelFn: ...

# lionagi/conversation/_chat.py
BeforeModelFn = Callable[[Run, Any, Sequence[Message]], str | None | Awaitable[str | None]]
```

- **What is asked.** Every request a Branch makes to a model: by `chat`, `communicate`, `operate`, `parse`, `interpret`, `ReAct` and
  `run`, each turn of a run by itself, the one after an answer that cannot be used too, and whichever model it goes to. The hook is given the run, the
  model and the messages as they are sent, the system message among them. There is one place all of them pass, and the hook is
  asked there.
- **Allowed.** The hook returns None. The messages are sent as they are: what is sent is what the run's record holds. A function
  given as the model can change them.
- **A hook cannot change them.** Each is a `Message` of the runtime, a frozen dataclass that holds only texts and frozen images, and
  they come in a tuple. It is not a message of the Branch, which can be assigned to: the request was made from those before the hook
  is asked, so changing one there changes no text of this request, and the next request is asked about anew. An assignment to a
  `Message` raises, and a hook that raises refuses. A guard of the Session is therefore asked about the very text the model gets,
  whatever a hook of the Branch does after it. Code that goes round a frozen dataclass with `object.__setattr__` is not stopped: a
  hook is part of the program and not outside it.
- **Refused.** It returns a text. The model is not asked, and the operation raises a `RequestRefusedError` with the text. No model
  reads it, as none was asked. The error is an `ExecutionError`, and a `parse` that would keep the unparsed text, or a `ReAct` that
  would go on, raises it all the same. It is not asked again.
- **Anything else refuses too.** For a hook that raises, the error names the hook and the class of what it raised, which is its
  `__cause__`. A value that is neither None nor a text is refused by its type: True may mean yes or no.
- **Order, joining, leaving and clones** are as in D1: the Session's first, then the Branch's, and the first refusal ends it. The lists
  are `Session.model_befores` and `Branch.model_befores`. No hook is in a saved Session or Branch.
- **No place is held.** The hook is asked before the request takes one of the model's places, so one that waits for a person holds
  up no other Branch.
- **What is told.** `model.asked` and then `model.answered` with the status `error`, the class of the error, and neither a latency
  nor tokens. The text of the refusal is in no event.
- **What it does not see.** A command-line agent makes requests of its own inside its turn. lionagi hands it the turn, and the hook is
  asked about that once. A model that a tool or a hook asks by itself, past every Branch, is not seen either. A hook that asks a
  model does so on a Branch outside the Session, or it is asked about its own request.

**Why this way.** A hook that returns other messages was compared. The record and the conversation would then hold one text and the
provider another, or both would have to be rewritten after the fact. One hook for tools and models, told apart by an argument, was
compared too: the two are given different things, and every guard on tools would have to let models through first. `on_turn`
stays what it is, a listener of the conversation that can refuse a turn of it.

Checked by: each way to ask a model with a hook that refuses and with one that does not; clones, a clone of a clone and a flow; a
Branch that joins later and one that leaves; a refusal at the second request of a run; an answer that cannot be used and is asked
for again; a hook that assigns to the messages, their images and the conversation after a guard let the request go; `parse` under
each `handle_validation`; and a hook that waits while another Branch asks the same model.

The event text of D2 names `Tools`, the Branch's registry, where it named the class it extends.

## Context

lionagi 2 runs every tool call through an actor of the runtime. The actor has a gate before a command,
an observer after it, and a bus of events (ADR-0152 C2, C4, C5). Above it, `Session` and `Branch` still carry the
mechanisms of 1.x for the same three things:

- `SessionObserver` (`lionagi/session/observer.py`): `observe`, `route`, `gate`, `authorize`, `emit`.
- The signal classes (`lionagi/session/signal.py`): `RunStart`, `RunEnd`, `NodeStarted`, `GateDenied` and the others.
- `HookBus` and `HookPoint` (`lionagi/hooks/`): `tool.pre`, `tool.post`, `api.pre_call`, `message.add` and the others.

That gives these problems.

- **P1: a tool call passes two gates.** `lionagi/operations/act/act.py` asks the Session's gate and `tool.pre`, and the
  actor then asks its own `before` hooks. The Session's gate is asked before the arguments are validated.
  `lionagi/operations/act/_gate_arguments.py` exists to work out beforehand what the tool will be given, and to check it
  again at the call.
- **P2: a refusal does not say why.** The model reads `denied by governance gate`. It cannot choose another way.
- **P3: one event has three names.** The end of a run is the runtime's `run.completed`, the signal `RunEnd` and, for the
  call inside it, `api.post_call`. A program that wants to know what happened has to pick one, and each hears other things.
- **P4: points that never fire.** Of the thirteen members of `HookPoint`, lionagi emits seven. A handler on one of the
  others is accepted, two of them with a warning, and lionagi never calls it.
- **P5: a flow takes new work on two routes.** An operation returns a `SpawnRequest` or an `EscalationRequest`, or something
  emits one on the Session while the flow runs. The second route has no caller in lionagi since the capability grant
  left (ADR-0159 Amendment 12), and no operation returned what it adds.

| Concern | Decision |
| --- | --- |
| A gate before a tool call, and what follows it | D1: `before` and `after`, on `Session` and on `Branch` |
| Hearing what happens | D2: one bus for a Session, events by kind |
| Every message | D3: `on_turn`, which can also refuse a prompt |
| New work in a running flow | D4: only through what an operation returns |
| What leaves | D5: the observer, the signals and the hook bus |
| Order of the work | D6: one beta before the final 2.0.0 |

Out of scope:

- `Session.send`, `receive`, `collect` and `sync`. They use the message classes of `lionagi.protocols`, and go with those.
- `Branch.control`. It stops or cancels a loop from outside and is no event.
- External hook commands and hooks named in an agent profile. They are read by programs of the 1.x line.
- The messages, tools and graph of `lionagi.protocols`. They get a record of their own.

## Decision

### D1: `before` and `after`

`Session` and `Branch` take the hooks of an actor under the actor's names.

```python
class Session:
    def before(self, fn: BeforeFn) -> BeforeFn: ...
    def after(self, fn: AfterFn) -> AfterFn: ...

class Branch:
    def before(self, fn: BeforeFn) -> BeforeFn: ...
    def after(self, fn: AfterFn) -> AfterFn: ...

# lionagi/runtime/actor.py, as they are today
BeforeFn = Callable[[Run, Lact, BaseModel], str | BaseModel | dict | None]          # or an awaitable of it
AfterFn = Callable[[Run, Lact, BaseModel, Result], Result | None]                   # or an awaitable of it
```

```python
@session.before
def only_reads(run, call, arguments):
    if call.name == "delete_file":
        return "files are not deleted here, ask the person"
```

- **What is asked.** Every call of a tool on a Branch: through `act`, `operate`, `ReAct`, `run`, and a tool the
  model calls natively. The hook is given the validated request, so there is one set of arguments, and what the hook
  saw is what the tool gets.
- **Allowed.** The hook returns None.
- **Refused.** It returns a text. The tool does not run, and the `error` of the result the model reads is
  `refused: <the text>`. A hook on a Branch's actor does this today.
- **Arguments changed.** It returns a dict or an instance of the same request, which is validated again.
- **The hook raises.** The call is refused. The model reads `refused: <the hook> failed, <class of the exception>`. The text of
  the exception goes on the run's record and not to the model: nobody planned it, and it can hold a path, an argument or a key.
  The runtime shows the text today and changes with this record. An `after` hook that raises is told in the next notice by
  the same rule. So is a job's `accept`, which is the last hook of `out`. What a hook returns is meant for the model and is
  shown whole. On the record the text is `hook_failures` of the command's entry; an `out` has no entry of its own, and its
  text is on the next system entry.
- **Order.** The hooks of the Session first, then those of the Branch, each in the order they were added. The first
  refusal ends it. A later hook sees the arguments an earlier one left.
- **More than one, and taking one away.** `Session.gate` held one function and a second call replaced it. Hooks add up. They are in
  `Session.befores` and `Session.afters`, plain lists as on an actor. A Session may live as long as a service does, and
  a hook meant for one task is taken out with `session.befores.remove(fn)`.
- **A Branch that joins later** has the Session's hooks from then on. The Session holds the list, and the Branch asks it at
  each call. A Branch that leaves loses them.
- **A clone** takes the hooks of the Branch it is made from, those added to its actor included. A guard does not fall away
  because a flow clones. A clone of a clone has them too. The Session's hooks are among them, also while the clone is in no
  Session.
- **Privileges** are checked before any hook, as in ADR-0152 C4.
- **After.** The hook is given the result, ok or not. It keeps it by returning None or replaces it with a `Result`. It is not
  called for a call that was refused. If it raises, the result stands.
- **A guard on one tool** stays with the tool: `Tool.preprocessor` and `Tool.postprocessor` are not touched.

**Why this way.** The actor's gate is asked at the one place every call passes, with the request already validated. The
Session's gate needs 261 lines to guess that request. The alternative was to have the Session's gate call the actor's; it keeps
both names and both orders. The reason is shown to the model because the runtime does so already, and a refusal
without one is asked again.

### D2: one bus for a Session, events by kind

```python
class Session:
    bus: Bus                                             # lionagi/runtime/bus.py
    def on(self, pattern: str) -> Callable[[Handler], Handler]: ...   # bus.on

@session.on("command.")
def log(event):
    print(event.kind, event.payload["branch"], event.payload["name"])
```

Each Branch's actor keeps its bus. A Session hears all of them: what a Branch's bus emits is emitted on the Session's bus with
`branch`, the Branch's id, added to the payload. `branch.actor.bus` hears one Branch.

| Kind | Payload beside `branch` | Replaces |
| --- | --- | --- |
| `run.started` | `run`, `actor`, `profile` | `RunStart` |
| `run.completed` | `run`, `outcome`, `turns` | `RunEnd` |
| `run.failed` | `run`, `ending`, `turns`, `error` | `RunFailed` |
| `command.requested` | `run`, `alias`, `name`, `args` | `tool.pre` as an observer |
| `command.settled` | `run`, `alias`, `name`, `ok`, `reason`, `execution` | `tool.post`, `tool.error`, `GateDenied` |
| `model.asked` | `model`, `provider` | `api.pre_call` |
| `model.answered` | `model`, `provider`, `status`, `latency_ms`, `tokens`, `error` | `api.post_call` |
| `flow.operation.queued`, `.started`, `.completed`, `.failed`, `.skipped`, `.cancelled`, `.paused`, `.escalated`, `.spawned` | `operation`, `name` and the fields the signal has today | the `Node...` signals |

The other kinds of the runtime (`turn.started`, `turn.retry`, `inbox.queued`, `inbox.answered`) arrive too. The signal
`NodeAwaitingApproval` gets no kind: nothing in lionagi emits it (P4).

- **A tool call is told once.** In `run` the model's command and the `act` that makes the call are two commands of the
  runtime. The Branch's bus has the one of the `act`, and the model's own when no tool was called for it. A call that is
  over before the runtime has it is told as one that was not executed, and its `run` is None: no tool the model was offered has
  its name, its arguments do not fit, `Tools` refuses it, or its run ends first.

- **A run that was told to start is told to be over**, once: as `run.completed`, also when it was told to stop, or as
  `run.failed` when an error ended it or it was cancelled. The runtime told nothing of the second until this record. `ending`
  is `failed`, `timed_out` or `cancelled`, and `error` the class of the error. The error's text is on the run's record.
- **An order left with `Branch.control`** ends a run as `run.completed` with the outcome `Stopped`, for `CANCEL` and for
  `BREAK`. In ADR-0159 Amendment 7 the second was heard as `RunFailed`. Without tools the model is asked once, and an order read at
  its answer finds that run over.
- **A refused call** is `command.settled` with `ok` false and `reason` `refused` or `privilege`. The event has the reason's
  kind and not its text. The text is on the run's record.
- **`model.asked` and `model.answered`** keep the rule of ADR-0158 D8: a name, a count or an error's class, and never a text a
  provider sent. The two are emitted by the Branch, because the runtime knows a turn and not which provider took it.
- **`command.requested` has the arguments**, as it does today on an actor's bus. A subscriber that writes events down
  decides what of them to keep.
- **A pattern** is a kind, a prefix that ends in a dot, or `*`. A program may emit its own kinds, so a pattern
  that matches nothing is no error. The kinds lionagi emits are in one table of the reference, and a test compares it
  with what the code emits.
- **A handler that raises** stops nothing. The error is in `bus.errors`.
- **An async handler** is scheduled and not awaited. `await session.bus.drain()` waits for those under way. `flow` and
  `flow_stream` drain before they return. A `drain` inside a handler of the same bus returns at once, since it would wait for
  itself.
- **The log.** The bus keeps the last 10,000 events, and `bus.events(pattern)` reads them. The observer kept every event for as
  long as the Session lived. The log is in memory only. It is in no saved Session, no store and no export, arguments of
  commands included, unless a subscriber writes it.
- **A Branch that leaves** the Session is not heard any more. Joining and leaving do not touch what listens to its own bus.

**Why this way.** Forwarding was compared with one bus shared by all actors. A shared bus has to be swapped under an actor that
may be running when its Branch joins, and someone listening to one Branch would hear all. Kinds as text were compared with classes: a
class is found by the editor and a wrong name fails at import. The runtime and what a store keeps use kinds, so classes
would be a second vocabulary beside them, which is P3.

### D3: `on_turn` for messages, and for refusing a prompt

`Branch(on_turn=...)` is called with each finished `Turn` of the conversation (ADR-0158). It takes the place of `MessageAdded`,
`message.add` and `Branch.on_message_added`. `Session.new_branch` passes it on.

`prompt.submit` was a point where a handler could stop a prompt by raising. `on_turn` does that for a turn of the
conversation: it is told of the user's turn before the model is asked, and what it raises is raised to the caller. The model is
not asked to answer.

That is less than `prompt.submit` did, and a guard that moves to `on_turn` has to know where it is not asked:

- `chat` and `parse` keep nothing on the Branch, so what they ask is no turn.
- A clone has no `on_turn`, and a flow runs operations on clones.

What every request passes is a model. A function given as one is called with the messages of each request to it, on a clone too, and can
raise instead of asking the provider. It is not called when a call names another model, with `imodel` or `chat_model`, or for what a `parse_model` is asked: each needs its own. The reference shows it. Such a Branch has the options of the function and not those of an
`iModel`.

What is given up: `on_turn` is told of the conversation and not of every message. An `ActionRequest` and its response arrive as
the `calls` of the model's turn. A message a program adds to `branch.msgs` itself is not told.

### D4: a flow takes new work from what an operation returns

An operation that returns a `SpawnRequest` or an `EscalationRequest`, or a structured answer that holds one, adds work or
escalates as today. The flow no longer listens on the Session for them, and `Session.flow` does not subscribe to anything.

- **Limits, dropped spawns and the result's fields** stay as they are.
- **What is given up**: adding an operation to a running flow from outside it. A program that needs it returns the request from
  an operation, or starts a second flow.

**Why this way.** Work that an operation returns has a parent, and the flow's record can say who asked for it. Work
from the bus has none.

### D5: what leaves

| Leaves | Instead |
| --- | --- |
| `Session.observe`, `route`, `observer`, `emit` | `Session.on`, `Session.bus` |
| `Session.gate`, `clear_gate`, `authorize`, `Branch.authorize`, `ToolInvocation` | `before` |
| `Session.hooks`, `Branch.attach_hook_bus`, `lionagi.hooks` whole, `StopHook` | `before`, `after`, `on`, `on_turn` |
| `lionagi.session.signal` whole, with `Signal` and `NodeLifecycleState` | the kinds of D2 |
| `lionagi.session.observer` whole, with `bind_db_persistence` | a Session's `store` |
| `Branch.emit`, `emit_and_log`, `on_message_added`, `drain_signals` | `branch.actor.bus`, `on_turn`, `bus.drain()` |
| `LoopBreak` raised by a subscriber | `Branch.control(LoopDirective.BREAK)`, which raises it as today |
| `lionagi/operations/act/_gate_arguments.py`, `lionagi/operations/_observe.py`, `lionagi/protocols/action/gate.py` | the actor |

The row of [ADR-0145](ADR-0145-lionagi-2-0-0-compatibility.md) D1 on `bind_db_persistence` becomes void: it asks for an open store
of the hub, and the hub is 1.x. The row on filtering events through a gate kept that until routes and subscribers could do
the same; `on` with a pattern does.

**Keeping events.** A program that wrote what the observer heard to a database had `bind_db_persistence`, and `persist_dropped`
counted what was lost. A `store` does not take the place of that for events. It keeps the record of each run: the model
calls, the tool calls with their results, and how it ended. A run whose record cannot be written fails (ADR-0149), so a loss is
an error and not a count. A program that wants the events themselves subscribes with `on("*")` and writes
them. What such a subscriber raises is in `bus.errors`. `persist_dropped` has no counterpart.

A saved Session or Branch holds no observer, no hook and no event, so nothing in the data converter changes.

### D6: order of the work

1. `before`, `after`, `on` and the forwarding are added, and lionagi's own users move to them: `act`, the notices around a
   model call, the flow's node events. Both ways work at this commit, and the tests of the old one still pass.
2. What D5 lists is deleted, with its tests. The guide gets a row for each name.

Both are in 2.0.0b1. No warning is added in 2.x. A 1.6.x warns of the names, as ADR-0159
Amendment 10 says for the others, before the final release.

## Required checks

- For each way a tool can be called (`act`, `operate`, `ReAct`, `run`, a native call): a Session's `before` that refuses keeps
  the tool from running, and the model reads the reason. A control without the hook runs it.
- The same on a Branch that joined after the hook was added, on a clone, on a clone of a clone, and on a clone a flow made. For
  the hooks of an actor these are `test_a_clone_has_the_hooks_and_one_given_to_it_later_is_its_own` and
  `test_what_refuses_a_call_on_the_branch_refuses_it_in_a_flow`.
- A Session's hook is asked once for each call, also at step 1 of D6 when both ways exist. A counter in the hook shows it.
- A hook taken out of `befores` is not asked again.
- A `before` that raises refuses. The model reads the class, the text is on the record and in nothing the model is sent. The same
  for an `after` that raises.
- A `before` that changes the arguments: the tool is given the changed ones.
- The arguments of a call are in `bus.events(pattern)` and in no saved Session, Branch or log file.
- Two Branches in one Session: each event has the id of its own Branch.
- An `on_turn` that raises on the user's turn: the model is not asked to answer it. The ways past it in D3 are tested as such, and
  a function as the model is called in each.
- A call that goes to no tool is told once, with the reason.
- The kinds in the reference are those the code emits.
- `operate`, `ReAct` and `flow` send the model what they sent before, compared request by request.
- Sessions and Branches saved with 1.x load.
- The runtime imports nothing of the layers above it.

## Consequences

- One gate, asked once, with the arguments the tool gets.
- A refusal can be acted on. A text a hook returns is read by the model, and whoever writes a hook has to know that. A hook
  that raises is looked up on the run's record.
- A program that used signal classes changes each subscription by hand. No tool can do it, because a handler reads
  other fields.
- An async subscriber no longer holds up the call it hears of. A program that relied on that uses `before`, `after` or `on_turn`,
  which are awaited.
- A mistyped kind is silent. D2 accepts that.
- `lionagi/session` holds the exchange and `control` afterwards, and `lionagi/hooks` is gone. (Both left later: ADR-0162 D5 and
  Amendment 4.)

## Alternatives considered

- **Keep the observer as a layer over the bus.** Programs from 1.x would keep their code. 2.0.0 is not the default install
  and 1.x is maintained, so the cost of moving falls on whoever chooses to move. The layer would keep P3 for good.
- **A shorter hook, `before(name, arguments)`.** It reads better. A hook written for a Branch would then not fit an actor, and it could
  not reach the run, its record or its bounds. Lost to having one signature.
- **Keep `lionagi.hooks` for its names in agent profiles.** The two handlers it registers, `log_api_metrics` and `log_tool_call`, are
  a few lines with `on`. Profiles are read by the 1.x programs.
- **A hook asked before each request to a model**, for a whole Session and kept by a clone, as `before` is for tools. DEFERRED by
  this record to a decision of its own, which is Amendment 1.
- **A Session-wide `on_turn`.** DEFERRED. It would be called with the Branch and the turn. Nobody needs it yet, and passing the same
  function to each Branch does the same.
