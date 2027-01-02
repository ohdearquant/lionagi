# lionagi

![PyPI - Version](https://img.shields.io/pypi/v/lionagi?labelColor=233476aa&color=231fc935)
![PyPI - Downloads](https://img.shields.io/pypi/dm/lionagi?color=blue)
![Python Version](https://img.shields.io/badge/python-3.11%2B-blue)
[![codecov](https://codecov.io/github/ohdearquant/lionagi/graph/badge.svg?token=FAE47FY26T)](https://codecov.io/github/ohdearquant/lionagi)

lionagi is a Python library for programs that work with language models. A `Branch` is one conversation: it keeps
the messages, asks the model, and calls your functions when the model asks for them. A `Session` holds several
Branches and runs a graph of operations over them.

[Docs](https://ohdearquant.github.io/lionagi/2.0/) |
[Discord](https://discord.gg/JDj9ENhUE8) |
[PyPI](https://pypi.org/project/lionagi/) |
[Changelog](https://github.com/ohdearquant/lionagi/blob/main/CHANGELOG.md)

> **Looking for lionagi 1.x? It is on the [`release/1.x`](https://github.com/ohdearquant/lionagi/tree/release/1.x) branch.**
> 1.x is the default: `pip install lionagi` installs it until 2.0.0 is final, planned for March 2027. This page is about
> 2.0, the core library on a new runtime. It is in development and has no release yet.
>
> | | 1.x | 2.0, in development |
> |--|--|--|
> | Install | `pip install lionagi` | `pip install "lionagi @ git+https://github.com/ohdearquant/lionagi@main"` |
> | Holds | the library, the `li` command, Lion Studio, `lionhub` | the library, the `lion` command, an MCP server |
> | Gets | fixes, until at least 2027-09-30 | new features, and changes before 2.0.0 |
> | Branch | [`release/1.x`](https://github.com/ohdearquant/lionagi/tree/release/1.x) | [`main`](https://github.com/ohdearquant/lionagi/tree/main) |
> | Docs | [1.x docs](https://ohdearquant.github.io/lionagi/) | [2.0 docs](https://ohdearquant.github.io/lionagi/2.0/) |
>
> Coming from 1.x? See
> [moving a program to 2.0.0](https://github.com/ohdearquant/lionagi/blob/main/docs/migration/1.x-to-2.0.0-code.md).

## Quick start

```bash
pip install "lionagi @ git+https://github.com/ohdearquant/lionagi@main"
export OPENAI_API_KEY=...
```

<!-- the model answers: [{"risk": "low", "reasons": ["every change is tested"]}] -->
```python
import asyncio

from pydantic import BaseModel

from lionagi import Branch


class Assessment(BaseModel):
    risk: str
    reasons: list[str]


async def main():
    branch = Branch(chat_model="openai/gpt-4.1-mini", system="You are a careful reviewer.")
    result = await branch.communicate(
        "What is the risk of merging without a review?", response_format=Assessment
    )
    print(result.risk, result.reasons)


if __name__ == "__main__":
    asyncio.run(main())
```

## What it does

- **Objects as answers.** Give a pydantic model and get one back. An answer in the wrong form is asked for again, a few
  times at most.
- **Tools.** A function with named, annotated parameters, the tools of an MCP server, and tools on files and the web that
  you turn on by name.
- **Runs with limits.** `branch.run` calls tools until the model has its answer, and ends at the turns, the time or the
  cost you allow.
- **Flows.** A graph of operations, run at the same time where they do not depend on each other.
- **A record.** What was asked, what was said and each call with its result, in memory or in a SQLite file.
- **Many models.** OpenAI, Anthropic, Gemini, OpenRouter, DeepSeek, Groq, NVIDIA NIM, Perplexity, Ollama, any server
  that speaks the OpenAI chat protocol, the Claude Code and Codex command-line agents, or a function of yours.
- **Without a program.** The [`lion` command](https://github.com/ohdearquant/lionagi/blob/main/docs/api/cli.md) and an
  [MCP server](https://github.com/ohdearquant/lionagi/blob/main/docs/api/mcp.md) run the agents a directory describes.

## Docs

| | |
|--|--|
| [Getting started](https://github.com/ohdearquant/lionagi/blob/main/docs/getting-started/index.md) | Install it, set a key, make a first program |
| [Concepts](https://github.com/ohdearquant/lionagi/blob/main/docs/concepts.md) | Branch, operations, Session, flow, store |
| [Models](https://github.com/ohdearquant/lionagi/blob/main/docs/api/imodel.md) | Providers, keys, a server of your own |
| [Tools](https://github.com/ohdearquant/lionagi/blob/main/docs/api/tools.md) | Functions, files, the web, MCP |
| [Troubleshooting](https://github.com/ohdearquant/lionagi/blob/main/docs/reference/troubleshooting.md) | What an error means and what to do |
| [Roadmap](https://github.com/ohdearquant/lionagi/blob/main/docs/roadmap.md) | The two lines, and what comes next |
| [Contributing](https://github.com/ohdearquant/lionagi/blob/main/docs/contributing.md) | Setting up, tests, pull requests |

Agents that need memory across sessions can use khive, a hosted memory and
knowledge graph served over MCP:
https://khive.ai/?utm_source=github&utm_campaign=lionagi-readme

## Community

- [Discord](https://discord.gg/JDj9ENhUE8): questions, ideas, help
- [Issues](https://github.com/ohdearquant/lionagi/issues): bugs and feature requests

**Citation**

```bibtex
@software{Li_LionAGI_2023,
  author = {Haiyang Li},
  year   = {2023},
  title  = {LionAGI: Towards Automated General Intelligence},
  url    = {https://github.com/ohdearquant/lionagi},
}
```
