# lionagi

lionagi is a Python library for programs that work with language models. A `Branch` is one conversation: it keeps
the messages, asks the model, and calls your functions when the model asks for them. A `Session` holds several
Branches and runs flows of operations over them.

lionagi 2.0 is in development and has no release yet. `pip install lionagi` installs
[1.x](https://ohdearquant.github.io/lionagi/) until 2.0.0 is final, planned for March 2027. To install 2.0 from its
source:

```bash
pip install "lionagi @ git+https://github.com/ohdearquant/lionagi@main"
```

<!-- the model answers: ["Paris.", {"city": "Paris", "population": 2100000}] -->
```python
from pydantic import BaseModel

from lionagi import Branch


class City(BaseModel):
    city: str
    population: int


branch = Branch(chat_model="openai/gpt-4.1-mini", system="You answer briefly.")

print(await branch.communicate("What is the capital of France?"))

city = await branch.communicate("How many people live there?", response_format=City)
print(city.population)
```

## Where to go

- [Getting started](getting-started/index.md): install it, set a key, make a first program.
- [Concepts](concepts.md): what a Branch, a run, a Session and a store are.
- [Branch](api/branch.md), [models](api/imodel.md), [tools](api/tools.md), [runs](api/run.md),
  [sessions](api/session.md), [flows](api/flow.md), [stores](api/storage.md), [hooks](reference/agent-hooks.md)
  and [testing](api/testing.md).
- [The command line](api/cli.md) and [the MCP server](api/mcp.md): run agents without writing a program.
- [Troubleshooting](reference/troubleshooting.md).

## Coming from 1.x

lionagi 2.0 is the core library, with a [command line](api/cli.md) and an [MCP server](api/mcp.md) as packages beside it.
`lionhub`, Lion Studio and the `li` command ship with the 1.x line, the default install, which is kept with fixes. A program that needs them should require `lionagi<2`. See
[moving a program](migration/1.x-to-2.0.0-code.md) and [loading stored data](migration/1.x-to-2.0.0-data.md).
