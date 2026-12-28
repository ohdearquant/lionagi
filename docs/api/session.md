# Session

A `Session` holds Branches that work together. `new_branch` adds one, and the default is the one an operation uses
when none is named:

<!-- the model answers: ["The title is weak.", "Then try another one."] -->
```python
from lionagi import Session

session = Session()
critic = session.new_branch(
    name="critic", system="You find what is wrong.", chat_model="openai/gpt-4.1-mini"
)
writer = session.new_branch(
    name="writer", system="You rewrite.", chat_model="openai/gpt-4.1-mini"
)

found = await critic.communicate("Read this draft.", context="Some Notes")
await writer.communicate("Improve the draft.", context={"draft": "Some Notes", "found": found})
assert session.get_branch("critic") is critic
```

Two Branches can be at work at the same time:

<!-- the model answers: ["One.", "Two."] -->
```python
import asyncio

from lionagi import Session

session = Session()
branches = [session.new_branch(chat_model="openai/gpt-4.1-mini") for _ in range(2)]
answers = await asyncio.gather(*(b.communicate("Name a number.") for b in branches))
assert len(answers) == 2
```

`split` clones a Branch into the Session. A graph of operations is run by [`flow`](flow.md).

## Messages between Branches

`send` puts a message in the sender's outbox, `sync` delivers what everyone sent, and `receive` reads it. No model
sees them unless your program shows them:

```python
from lionagi import Session

session = Session()
a, b = session.new_branch(name="a"), session.new_branch(name="b")
session.send(a.id, b.id, {"done": True})
assert await session.sync() == 1
assert [m.content for m in session.receive(b.id)] == [{"done": True}]
```

With `None` as the recipient the message is for everyone.

## Hooks and events

`before` can refuse a tool call on any Branch of the Session, `before_model` a request to a model, and `on` calls a function with
each event of a kind:

<!-- the model answers: [{"call": "delete", "arguments": {"path": "notes.txt"}}, "I may not."] -->
```python
from lionagi import Session

session = Session()
refused = []


@session.before
def keep_files(run, call, arguments):
    return "files are not deleted here"


@session.on("command.settled")
def note(event):
    refused.append((event.payload["name"], event.payload["reason"]))


def delete(path: str) -> str:
    """Deletes a file."""
    raise AssertionError("it is not called")


branch = session.new_branch(chat_model="openai/gpt-4.1-mini", tools=[delete])
async for message in branch.run("Delete my notes.", tools=True):
    pass
assert refused == [("delete", "refused")]
```

They come after 2.0.0b1, with the next beta. [Hooks and events](../reference/agent-hooks.md) has what a hook may return
and all the kinds of events.

## Reference

::: lionagi.Session
    options:
      members:
        - new_branch
        - get_branch
        - split
        - asplit
        - include_branches
        - flow
        - flow_stream
        - register_operation
        - operation
        - before
        - after
        - before_model
        - "on"
        - bus
        - send
        - sync
        - receive
