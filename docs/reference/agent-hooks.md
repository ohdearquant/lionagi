# Hooks and events

A hook is a function of yours that is asked before a tool is called or a model is asked, or given the result of a tool.
An event tells what happened, and what a listener returns or raises changes nothing. A `Session` has both for all of its Branches, and a
`Branch` has hooks of its own.

## Refuse a call

`before` is asked at every call of a tool whose arguments are valid and that the Branch may make, whether your program or
the model made it. When it returns a text the tool is
not called, and the model reads the text as the reason:

<!-- the model answers: [{"call": "delete", "arguments": {"path": "notes.txt"}}, "I may not delete it."] -->
```python
from lionagi import Session

session = Session()
deleted = []


def delete(path: str) -> str:
    """Deletes a file."""
    deleted.append(path)
    return "deleted"


@session.before
def keep_files(run, call, arguments):
    if call.name == "delete":
        return "files are not deleted here, ask the person"


branch = session.new_branch(chat_model="openai/gpt-4.1-mini", tools=[delete])
said = [m async for m in branch.run("Delete my notes.", tools=True)]
assert deleted == []
assert said[-1].response == "I may not delete it."
```

`call.name` is the tool and `arguments` its arguments, already validated: `arguments.path` here. `run` is the run the call
is in. What the hook returns decides:

| Returned | What happens |
|---|---|
| `None` | the tool is called |
| a text | it is not, and the model reads `refused:` and the text |
| a `dict` of arguments, or `arguments` itself after a change | they are validated and take the place of the ones asked for |

A hook that raises refuses the call too, and so does one that returns anything else, `False` among them: the reason
names what it returned. The model is told the class of an error and not its text, which is in the record of the run in
the [store](../api/storage.md).

!!! warning
    The record has that text as `hook_failures`, word for word. It can hold whatever the hook itself knows: a path, an
    argument, a key. A program that writes records to a file or sends them somewhere leaves `hook_failures` out.

## Change a result

`after` is given the result of each tool that ran, also of one that failed. It keeps the result by returning `None`, or
returns another `Result`. Any other value it returns is left out:

```python
from lionagi import Branch
from lionagi.runtime import Result


def read(path: str) -> str:
    """Reads a file."""
    return "x" * 50_000


branch = Branch(tools=[read])


@branch.after
def shorten(run, call, arguments, result):
    if result.ok and len(result.value) > 1_000:
        return Result(result.spec, True, value=result.value[:1_000])


(answer,) = await branch.act({"function": "read", "arguments": {"path": "notes.txt"}})
assert len(answer.output) == 1_000
```

When an `after` hook raises, the result stands.

## Refuse a request to a model

`before_model` is asked before each request to a model. When it returns a text the model is not asked, and your program gets a
`RequestRefusedError` with the text:

<!-- the model answers: ["Hello."] -->
```python
from lionagi import Session
from lionagi._errors import RequestRefusedError

session = Session()


@session.before_model
def no_keys(run, model, messages):
    if any("password" in str(message.content) for message in messages):
        return "leave the password out"


branch = session.new_branch(chat_model="openai/gpt-4.1-mini")
assert await branch.chat("Hi.") == "Hello."
refused = None
try:
    await branch.chat("My password is 1234.")
except RequestRefusedError as error:
    refused = str(error)
assert refused == "leave the password out"
```

`messages` are what the model would be sent, the system message and the earlier turns among them, and `model` is the one that
would be asked. It sees the requests of every operation, those of `parse` and each turn of a `run` or a `ReAct` included, and those
to a `parse_model` or a model that one call names.

- Returning `None` lets the request go, as it is. To change what is sent, give a function as the model: it is called with the
  messages of each request to it.
- A hook that raises refuses the request too, and so does one that returns anything but `None` or a text. The error names the hook
  and the class of what it raised, which is its `__cause__`.
- An async hook may wait for a person. It holds up no other Branch that asks the same model.
- A command-line agent such as `claude_code` makes requests of its own while it works. The hook is asked once, before its turn.
- A hook that asks a model itself does so on a Branch outside the Session, or it is asked about its own request.

## Which hooks are asked

- Hooks add up. The Session's are asked first and then the Branch's, each in the order they were added. The first one that
  refuses ends it.
- A Branch that joins the Session later has the Session's hooks from then on, and one that leaves has them no more.
- A clone has the hooks of the Branch it was made from, so what refuses a call or a request refuses it in a
  [flow](../api/flow.md) too.
- `session.befores`, `session.afters` and `session.model_befores` are lists. `session.befores.remove(keep_files)` takes a hook
  out.
- A hook may be async.

## Listen

`session.on` calls a function with each event of a kind:

<!-- the model answers: ["Hello."] -->
```python
from lionagi import Session

session = Session()
answers = []


@session.on("model.answered")
def note(event):
    answers.append((event.payload["model"], event.payload["status"]))


branch = session.new_branch(chat_model="openai/gpt-4.1-mini")
await branch.communicate("Say hello.")
assert len(answers) == 1
assert session.bus.events("run.")[0].payload["branch"] == str(branch.id)
```

Give it a kind, the beginning of kinds up to a dot, such as `"command."`, or `"*"` for all. An event has a `kind`, a
`payload` and the time as `at`. `session.bus.events(pattern)` are those already told, the last 10,000 of them. They are
in memory only.

What a function raises stops nothing: it is kept in `session.bus.errors`, and the first time it is logged as a warning. A function that is not async is called at
once, and what told the event goes on after it. An async one is started and not waited for. `await session.bus.drain()` waits for those under way, and a flow does so before it returns. To hear one Branch
alone, use `branch.actor.bus.on`.

## The kinds

Beside what the table lists, each payload on the Session's bus has `branch`, the id of the Branch as text.

| Kind | Payload | When |
|---|---|---|
| `run.started` | `run`, `actor`, `profile` | an operation or a model call of it begins |
| `run.completed` | `run`, `outcome`, `turns` | it is over, also when it was told to stop |
| `run.failed` | `run`, `ending`, `turns`, `error` | an error ended it, or it was cancelled |
| `turn.started` | `run`, `turn` | the model is about to be asked |
| `turn.retry` | `run`, `turn`, `error` | the model's answer could not be used, and it is asked again |
| `model.asked` | `model`, `provider` | a request to a model |
| `model.answered` | `model`, `provider`, `status`, `latency_ms`, `tokens`, `error` | the request is over, also when it failed |
| `command.requested` | `run`, `alias`, `name`, `args` | a tool is asked for |
| `command.settled` | `run`, `alias`, `name`, `ok`, `reason`, `execution` | its result is there, or it was refused |
| `flow.operation.queued`, `flow.operation.started`, `flow.operation.completed`, `flow.operation.failed`, `flow.operation.skipped`, `flow.operation.cancelled` | `operation`, `name`, `elapsed`, `parent_id`, `depends_on` | an operation of a flow comes to that state |
| `flow.operation.spawned` | `operation`, `name`, `parent_id`, `independent`, `assignee`, `instruction` | another operation added it |
| `flow.operation.escalated` | `operation`, `name`, `reason`, `route`, `escalation_request` | it asked for help |
| `inbox.queued` | `actor`, `handle`, `origin` | an actor was asked for something |
| `inbox.answered` | `actor`, `handle`, `by` | the answer is there |

!!! warning
    `args` of `command.requested` are the arguments as the caller wrote them, and may hold anything: a path, a text, a
    key. The `error` of `turn.retry` may quote the model's answer, and `assignee`, `instruction`, `reason`, `route` and
    `escalation_request` of the two last `flow.operation` kinds are what the operation wrote. A function that writes events to a file or sends
    them somewhere leaves these out.

A refused call is `command.settled` with `ok` false and `reason` `refused`, or `privilege` when the Branch may not use the
tool. `reason` is `unknown` when no tool the model was offered has the name, `invalid` when the arguments do not fit,
`cancelled` when its run ended first, and `failed` when an error did. `execution` says whether the tool had begun:
`not executed`, `started`, or `completion unknown` for one cut off at its work. `run` is `None` for a call that ended before it had one. `model` and `provider` are `None` for a model without these, such as a function of yours. `model.answered` may come after the event that ends its run. `error` of `model.answered` and of `run.failed` is the class of the error. A request that a hook refused is told by both `model.` kinds, with the status `error` and `RequestRefusedError`. `ending` is `failed`, `timed_out` or
`cancelled`.

## Messages, and refusing a prompt

`Branch(on_turn=...)` is called with each finished turn of the conversation: what was asked, before the model is, and then
the answer. What it raises is raised to your program, and at a prompt the model is not asked:

```python
from lionagi import Branch


def no_keys(turn):
    if turn.role == "user" and "password" in turn.text:
        raise ValueError("leave the password out")


branch = Branch(chat_model=lambda messages: "Hello.", on_turn=no_keys)
assert await branch.communicate("Hi.") == "Hello."
try:
    await branch.communicate("My password is 1234.")
except ValueError as error:
    assert str(error) == "leave the password out"
```

It is this Branch's alone, and it is told of the conversation. It is not asked about a request that is no turn of it:
that of `chat` or of `parse`. A clone has none, also in a flow.

What must see every prompt is a [`before_model`](#refuse-a-request-to-a-model) hook.
