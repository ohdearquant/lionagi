# Tools

A tool is a function the model may ask for. Its name, the first lines of its docstring and its annotated parameters
are what the model is shown:

<!-- the model answers: [{"call": "convert", "arguments": {"amount": 10, "to": "EUR"}}, "9.2 euros."] -->
```python
from typing import Literal

from lionagi import Branch


async def convert(amount: float, to: Literal["EUR", "GBP"]) -> float:
    """Converts dollars.

    Args:
        amount: how many dollars
        to: the currency to convert to
    """
    return round(amount * {"EUR": 0.92, "GBP": 0.79}[to], 2)


branch = Branch(chat_model="openai/gpt-4.1-mini", tools=[convert])
said = [m async for m in branch.run("What is 10 dollars in euros?", tools=["convert"])]
assert said[-1].response == "9.2 euros."
```

`tools` of an operation says which tools it offers: `True` for all, or some, each by its name or as the function itself.
A function that is new to the Branch is registered. Another function under a name that is taken is an error. A call of a
tool that was not offered is refused, and the refusal is what the model gets as the result. An error a tool raises is given to the model as the result as well, and both are logged as a
warning on the logger `lionagi.operations.act`.

A `run` also offers three commands of its own, `context.hide`, `context.show` and `context.summarize`, with which the
model puts old results out of its view and brings them back. They touch nothing of your program.

An async tool lets other work go on while it waits. A tool that is not async and works for long holds up the whole
program: hand its work to a thread.

## What a tool may do

`function_handler` makes a tool that says more of itself. With `effect="read"` a `run` makes its calls together with
other calls that only read. `act`, `operate` and `ReAct` make all calls of a turn together unless you ask for
`"sequential"`. `requires` names privileges, and a Branch that does not have them cannot call it:

```python
from lionagi import Branch
from lionagi.handlers import function_handler


def look_up(name: str) -> str:
    """A customer's address."""
    return f"{name}: 1 Main Street"


handler = function_handler(look_up, effect="read", requires=["customers"])
ask = {"function": "look_up", "arguments": {"name": "Ada"}}

allowed = Branch(tools=[handler], privileges=["customers"])
assert (await allowed.act(ask))[0].output == "Ada: 1 Main Street"

other = Branch(tools=[handler])
assert (await other.act(ask))[0].output != "Ada: 1 Main Street"
```

To look at each call before it is made, and to change or refuse it, use a [hook](../reference/agent-hooks.md).

## Files

`builtin` registers tools on the files of a directory and returns their names. The tools are `read`, `list_dir`,
`read_lines`, `search`, `edit` and `write`, and only the ones you name are registered:

```python
import tempfile
from pathlib import Path

from lionagi import Branch
from lionagi.handlers import builtin

with tempfile.TemporaryDirectory() as folder:
    Path(folder, "notes.txt").write_text("Buy milk.\n")
    branch = Branch()
    assert builtin(branch, folder, enable=["read", "list_dir"]) == {"read", "list_dir"}
    assert set(branch.tools) == {"read", "list_dir"}
```

`edit` changes a part of a file that is there, or with `replace_all` every place where a text occurs. `write` makes a
file, with the directories it needs, or replaces one whole. A path outside the directory is refused.

`bash` can be named too: it runs commands as your user and is not confined to the directory, so enable it only on a
machine that confines it. It has your `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `TMPDIR`, `TZ` and locale, and no other
variable. To give it more, pass `env=`, which is then its whole environment:
`builtin(branch, folder, enable=["bash"], env={"PATH": os.environ["PATH"], "CI": "1"})`.

## The web

`web` registers `web_search` over a search service, and `web_fetch` with `fetch=True`:

```python
from lionagi import Branch
from lionagi.handlers import Tavily, web

branch = Branch()
assert web(branch, Tavily("a.made.up.key"), fetch=True) == {"web_search", "web_fetch"}
```

The services are `Brave`, `Exa`, `Firecrawl`, `Jina`, `Perplexity`, `SearXNG` and `Tavily`. `web_fetch` shows a
page's text `max_chars` at a time, and its last line names the `start` to read on from. What a page says is text
from a stranger: give a Branch that reads pages no tool you would not let a stranger use.

## MCP servers

`load_mcp_tools` reads the configuration most MCP clients use and returns the servers' tools. It starts no command
and reaches no address that `mcp_security` does not allow:

<!-- needs a server -->
```python
from lionagi import Branch, MCPSecurityConfig, load_mcp_tools

allowed = MCPSecurityConfig(allow_commands=True, command_allowlist=frozenset({"uvx"}))
async with await load_mcp_tools(".mcp.json", mcp_security=allowed) as tools:
    branch = Branch(chat_model="openai/gpt-4.1-mini", tools=tools)
    async for message in branch.run("What time is it in Tokyo?", tools=True):
        print(message.rendered)
```

A tool is named `mcp__<server>__<tool>`, as `mcp__time__get_current_time`. A `.` in the server's own name for it is a `_`
there. A name of more than 64 characters is an error, and a shorter name of the server in the file helps.

The servers are closed at the end of the `async with`.

`${VAR}` and `${VAR:-default}` in the `command`, `args`, `env`, `url` and `headers` of a server are filled from your program's
environment, as [Claude Code](https://code.claude.com/docs/en/mcp) fills them. A server that runs as a command inherits that
environment without the credentials in it. Give it a key it needs in `env`, or name the variable in `pass_env`:

```json
{"mcpServers": {"search": {"command": "uvx", "args": ["search-mcp"], "env": {"SEARCH_API_KEY": "${SEARCH_API_KEY}"}}}}
```

So a file that somebody else wrote can name a variable of yours. Say in `command_allowlist` and `url_allowlist` what it may start and reach.
A host in `url_allowlist` is reached over https, and one on another machine over plain http only when it is written so, as in
`"http://gpu-box"`. Without the list every `http://` address is taken, one written by mistake too, and what is sent there can be read on the way.
In `url` and `headers` the key of a model provider or of AWS, or a token such as `GITHUB_TOKEN`, is an error. To send one, copy it into a
variable with a name of your own. A credential belongs in `headers`: what a server answers is shown without them, while an address can
be in its answer and is in the log of `httpx`.

A tool that runs any command the model writes is refused, and with it every server of the call: one named `bash` or `exec`,
one whose description says so, or one that takes a `command`, or a `program` with any `args`. To take such a tool, name it with its server:
`MCPSecurityConfig(..., command_tools=frozenset({"mcp__build__run"}))`. A server with `__` in its name, or `_` at its end, has to be
renamed first.

## Reference

::: lionagi.handlers.function_handler

::: lionagi.handlers.builtin

::: lionagi.handlers.web

::: lionagi.load_mcp_tools

::: lionagi.MCPSecurityConfig
