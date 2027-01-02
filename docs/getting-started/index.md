# Getting started

## Install

lionagi needs Python 3.11 or later.

```bash
pip install "lionagi @ git+https://github.com/ohdearquant/lionagi@main"
```

2.0 is in development and has no release yet, so it is installed from its source, which needs `git`.
`pip install lionagi` installs 1.x, which has [its own docs](https://ohdearquant.github.io/lionagi/).

The extras `rich`, `pandas` and `xml` add printing in color, data frames and XML. `cli` adds the [`lion` command](../api/cli.md) and `mcp` an [MCP server](../api/mcp.md); until the first release of
2.0 they are installed from a checkout, with `uv sync --all-extras`. Write `lionagi[rich,pandas,xml] @` in the line above to install the first three.

## Give it a key

Each provider's key is read from its own variable, such as `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or
`GEMINI_API_KEY`. It may be in the environment, or in a file `.env` in the directory the program starts in:

```bash
export OPENAI_API_KEY=...
```

The [models page](../api/imodel.md) lists the providers, and how to use a server of your own.

## Ask something

Everything that asks a model is async, so a program starts with `asyncio.run`:

<!-- the model answers: ["A Branch is one conversation with a model."] -->
```python
import asyncio

from lionagi import Branch


async def main():
    branch = Branch(chat_model="openai/gpt-4.1-mini")
    print(await branch.communicate("What is a Branch in lionagi?"))


if __name__ == "__main__":
    asyncio.run(main())
```

The other examples in these pages leave `main` out and use `await` directly, as a notebook or
`python -m asyncio` lets you.

## Go on with the conversation

`communicate` adds the question and the answer to the Branch, so the next question can refer to them:

<!-- the model answers: ["Paris.", "The Seine."] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini", system="You answer in one sentence.")
await branch.communicate("What is the capital of France?")
print(await branch.communicate("Which river runs through it?"))
assert len(branch.messages) == 5  # the system message, and two of each
```

## Get an object back

Give a pydantic model as `response_format`, and the answer is one of it:

<!-- the model answers: [{"title": "Dune", "year": 1965}] -->
```python
from pydantic import BaseModel

from lionagi import Branch


class Book(BaseModel):
    title: str
    year: int


branch = Branch(chat_model="openai/gpt-4.1-mini")
book = await branch.communicate("Name a novel about a desert planet.", response_format=Book)
assert book.year == 1965
```

## Let the model call a function

Give the function as a tool and use `run`, which goes on until the model has its answer:

<!-- the model answers: [{"call": "population", "arguments": {"city": "Paris"}}, "About 2.1 million."] -->
```python
from lionagi import Branch


def population(city: str) -> int:
    """How many people live in a city."""
    return {"Paris": 2_100_000}[city]


branch = Branch(chat_model="openai/gpt-4.1-mini", tools=[population])
async for message in branch.run("How many people live in Paris?", tools=True, max_turns=5):
    print(message.rendered)
```

Next: [concepts](../concepts.md), or straight to the [Branch](../api/branch.md).
