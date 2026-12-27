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

`StructuredResponse(data={...})` answers with an object and `ErrorResponse(kind="rate_limit")` with an error. A
script that has no answer left fails the call. `scripted_imodel` makes the model alone, and `scripted_env` gives a
script file to a program your test starts.

## pytest

Name the plugin in the top `conftest.py` of your tests to get its fixtures, among them `scripted_branch_factory` and
`scripted_branch`:

```python
pytest_plugins = ["lionagi.testing.pytest_plugin"]
```

An async test needs a plugin such as `pytest-asyncio`.
