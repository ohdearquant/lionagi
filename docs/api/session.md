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

## Observe

`observe` calls a function with every event of a type, and with the context it came in:

<!-- the model answers: ["Hello."] -->
```python
from lionagi import Session
from lionagi.session.signal import RunEnd

session = Session()
heard = []


@session.observe(RunEnd)
async def note(event, context):
    heard.append(event.data)


branch = session.new_branch(chat_model="openai/gpt-4.1-mini")
await branch.communicate("Say hello.")
assert heard == ["Hello."]
```

The events of a Branch are `RunStart`, `RunEnd`, `RunFailed` and `MessageAdded`, and `branch.emit` tells one of your
own. [Hooks](../reference/agent-hooks.md) are called at named points instead, and some can refuse what is about to
happen.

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
        - observe
        - send
        - sync
        - receive
