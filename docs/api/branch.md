# Branch

A `Branch` is one conversation. This page shows each operation; [concepts](../concepts.md) compares them.

## Ask without keeping it

`chat` asks after the conversation so far and adds nothing to it:

<!-- the model answers: ["Four."] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini")
assert await branch.chat("Two and two?") == "Four."
assert len(branch.messages) == 0
```

## Ask and keep it

`communicate` records both messages. `guidance` says how to answer and `context` is what to answer from:

<!-- the model answers: ["The parser fails on an empty file."] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini")
await branch.communicate(
    "What is wrong here?",
    guidance="One sentence.",
    context={"log": "IndexError: list index out of range", "file": "empty.txt"},
)
assert len(branch.messages) == 2
```

With `response_format` the answer is an object. When the answer does not have the form, the model is asked to write
it again, up to `num_parse_retries` times. The model is told each field's default as well, so keep a secret out of a
default. The default of a `SecretStr` is shown to it masked.

`images` takes addresses or data URLs of pictures, for a model that reads them.

## Ask once, with tools

`operate` asks once. With `actions=True` it calls the tools that answer asks for, and returns their results with it:

<!-- the model answers: [{"action_requests": [{"function": "add", "arguments": {"a": 2, "b": 3}}], "action_required": true}] -->
```python
from lionagi import Branch


def add(a: int, b: int) -> int:
    """Adds two numbers."""
    return a + b


branch = Branch(chat_model="openai/gpt-4.1-mini", tools=[add])
answer = await branch.operate(instruction="What is 2 + 3? Use the tool.", actions=True)
assert answer.action_responses[0].output == 5
```

`reason=True` also asks for the model's reasoning, and `field_models=[Mood]` for the fields of a
pydantic class beside those of the answer. The model does not see what a tool gave until the next operation: use `run` when it should go on from there.

## Work in rounds

`ReAct` lets the model reason and call tools in rounds, then answer. [`run`](run.md) does the same with fewer
requests and with limits, and is the one to begin with. `ReActStream` gives what each round said as it comes.

## Read an answer you already have

`parse` turns a text into an object. The model is asked only when the text does not have the form as it is:

```python
from pydantic import BaseModel

from lionagi import Branch


class Point(BaseModel):
    x: int
    y: int


branch = Branch(chat_model="openai/gpt-4.1-mini")
point = await branch.parse('{"x": 1, "y": 2}', response_format=Point)
assert point == Point(x=1, y=2)
```

## Copy, save and restore

A clone has a copy of the messages, the same tools and models, and the same
[`before` and `after` hooks](../reference/agent-hooks.md). It goes its own way:

<!-- the model answers: ["Noted.", "Blue."] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini")
await branch.communicate("My favorite color is blue.")

other = branch.clone()
await other.communicate("What is my favorite color?")
assert (len(branch.messages), len(other.messages)) == (2, 4)

saved = branch.to_dict(mode="json")
again = Branch.from_dict(saved)
assert len(again.messages) == 2
```

What `to_dict` writes holds the messages, the logs and a description of the models, and no key. Tools are not in it:
register them again. Read back only data you trust.

## Reference

::: lionagi.Branch
    options:
      members:
        - chat
        - communicate
        - operate
        - run
        - ReAct
        - ReActStream
        - parse
        - interpret
        - act
        - register_tools
        - before
        - after
        - control
        - clone
        - to_dict
        - from_dict
        - token_budget
