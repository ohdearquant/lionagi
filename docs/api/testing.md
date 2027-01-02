# Testing

A program is tested without a provider in one of two ways.

## A function as the model

```python
from lionagi import Branch

asked = []


def model(messages):
    asked.append(messages[-1].content)
    return "Four."


assert await Branch(chat_model=model).chat("Two and two?") == "Four."
assert "Two and two?" in asked[0]
```

The function is given the system message first, when the Branch has one, and then each message of the conversation. When an
answer in a form is asked for, or a tool is offered, a notice of lionagi's own is the last message, so look for a question
in all of them.

It calls a tool as a model does, with a command in its reply:

```python
from lionagi import Branch


def add(a: int, b: int) -> int:
    """Adds two numbers."""
    return a + b


replies = ["<lact c1>add(a=2, b=3)</lact>", "It is 5."]
branch = Branch(chat_model=lambda messages: replies.pop(0), tools=[add])
said = [m async for m in branch.run("What is 2 + 3?", tools=True)]
assert said[-2].content.output == 5
assert said[-1].response == "It is 5."
```

## A script

`TestBranch` makes a Branch that gives the answers of a script in their order, and keeps the requests:

```python
from lionagi.testing import TestBranch, TextResponse, ToolCallResponse


def add(a: int, b: int) -> int:
    """Adds two numbers."""
    return a + b


branch = TestBranch.from_responses(
    [
        ToolCallResponse(name="add", arguments={"a": 2, "b": 3}),
        TextResponse(content="It is 5."),
    ]
)
branch.register_tools(add)
said = [m async for m in branch.run("What is 2 + 3?", tools=True)]
assert said[-1].response == "It is 5."
assert len(TestBranch.scripted(branch).calls) == 2
```

`StructuredResponse(data={...})` answers with an object, as JSON, and `ErrorResponse(kind="rate_limit")` with an error.
`StreamResponse(chunks=[{"content": "It is "}, {"content": "5."}])` answers with a text in pieces, for a program that reads
`branch.run(..., parts=True)`. A script that has no answer left fails the call. An entry with a `when` waits for the call it
describes, and is given before the next one in order:

```python
from lionagi.testing import TestBranch

branch = TestBranch.from_responses(
    [
        {"type": "text", "content": "Rain.", "when": {"prompt_contains": "weather"}},
        {"type": "text", "content": "Hello."},
    ]
)
assert await branch.chat("Hi!") == "Hello."
assert await branch.chat("How is the weather?") == "Rain."
```

The conditions are `prompt_contains` and `prompt_regex` on the last user message, `has_tool`, `call_index`, counted from 0,
and `after_calls`. When an entry has several, all of them must hold.

`scripted_imodel` makes the model alone, and `scripted_env` gives a
script file to a program your test starts.

Each of `calls` is a request as the server would get it: `payload` is its body. With tools or a form, lionagi's own words
are in the system message and the last user message, so look for yours in all of `payload["messages"]`.

## pytest

Name the plugin in the top `conftest.py` of your tests to get its fixtures, among them `scripted_branch_factory` and
`scripted_branch`:

```python
pytest_plugins = ["lionagi.testing.pytest_plugin"]
```

An async test needs a plugin such as `pytest-asyncio`.
