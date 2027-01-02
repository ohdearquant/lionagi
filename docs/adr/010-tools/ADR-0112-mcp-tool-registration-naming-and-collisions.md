# ADR-0112: MCP tool registration naming and collision behavior

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: tools
- **Date**: 2026-08-08
- **Relations**: extends [ADR-0011](ADR-0011-function-tool-descriptor-and-branch-registry.md) D3, by which a name means one tool. How a server is started, reached and closed is
  in [ADR-0159](../011-operations/ADR-0159-the-operations-and-a-flow-over-the-runtime.md) D4 and [ADR-0157](../008-backends/ADR-0157-backends-and-integrations-on-the-runtime.md) D12, and which of its tools are
  refused for running commands in ADR-0159 D11. The text of 2026 is [this file before
  2027-01-01](https://github.com/ohdearquant/lionagi/blob/e6b6d6e0e61b461954276df052ea0badc7b4b68a/docs/adr/ADR-0112-mcp-tool-registration-naming-and-collisions.md)

## Context

An MCP server names its tools for itself. The protocol asks that a name be unique within one server, and says nothing of two. Many servers have one tool, and call it `request`,
`query` or `search`.

- **Under their own names, tools of two servers collide.** In 1.x the first server kept the name, and the other one's tool was left out with a line in a log. Which was first was
  the order of a file. With `update=True` the last one took the name, and calls meant for the first went to it.
- **A name that is made longer only where two collide** changes when a server is added that has nothing to do with the tool. A prompt or a list that names the tool is then wrong.
- **MCP and the providers take different names.** MCP has letters, digits, `_`, `-` and `.`, and up to 128 characters, with `admin.tools.list` as an example. OpenAI takes no `.`
  and 64 characters. On an actor the model writes a call as a Python name, which has no `-` either.

## Decision

### D1: a server's tool is named `mcp__<server>__<tool>`, always

The name follows from the server and the tool, whatever else is loaded. It is how command-line agents name the tools of their servers, so one instruction does for both.

| the server `fs` has | on a Branch | on an actor |
|---|---|---|
| `read` | `mcp__fs__read` | `mcp__fs__read` |
| `read-file` | `mcp__fs__read-file` | `mcp__fs__read_file` |
| `admin.tools.list` | `mcp__fs__admin_tools_list` | `mcp__fs__admin_tools_list` |

- **`<server>` is the name the program gives it**, in the configuration file or to the client. On a Branch it is letters, digits, `_` and `-`. On an actor it is a letter and then
  letters, digits and single `_`.
- **A tool name outside what MCP allows is refused**, and so is a name of more than 64 characters. It is not cut, since two tools could be the same after it. The error says the
  length and asks for a shorter name of the server. A tool whose own name is too long for that cannot be loaded, and its server with it (D2).

- **Violated when**: a tool has another name because of what else is loaded, or a name that MCP allows and that fits is refused.
- **Tests**: `tests/backends/test_mcp_client.py`, `tests/conversation/test_mcp.py`.

### D2: a server's tools are taken whole, or the load fails

`load_mcp_tools`, and `register` for an actor, take every tool a server lists, or raise and take none. An empty list means that the server has no tools.

- Two tools of a server that would have one name, such as `a-b` and `a_b` on an actor, refuse the server. So does a schema that cannot be read.
- `register` refuses the server when the actor has one of the names already. A Branch refuses a name that is taken as for any other tool (ADR-0011 D3). This is how two servers
  come to light whose names and tools read the same together, as `a` with `b__c` and `a__b` with `c`.
- The error is raised to the program that loads, before a model is asked anything.

- **Violated when**: a tool that a server lists is not there after a load, and no error said so.
- **Tests**: `tests/backends/test_mcp_client.py`, `tests/conversation/test_mcp.py`.

### D3: the server is sent its own name

A call reaches the server under the name the server listed, `admin.tools.list` and not what the model wrote. What a program says of a tool to lionagi before it is loaded goes by
that name as well: `request_options_map` has it under the name of the server, and a name there that the server does not list is an error. `command_tools` has the whole name of
D1, since it says which tool of which server may run commands.

- **Violated when**: a server is sent a name it did not list, or an option for a tool is dropped without an error.
- **Tests**: `tests/conversation/test_mcp.py`, `tests/backends/test_mcp_client.py`.

## Alternatives considered

- **The server's name for a tool, as it is.** It is the shortest. Two servers with a tool `request` could not be loaded together.
- **The longer name only where two collide.** A program with one server would keep its prompts. They would break when a second server is added.
- **The longer name, and the short one beside it while it is free.** The short one goes away when a second server is added, which is the same.
- **Cut a long name and add a hash of it.** Every server could be loaded. A model and a reader would see a name that says less, and no server has needed it yet.
- **Leave out the tool that cannot be named and load the others.** The program would have to look for what is missing, and none did.

## Amendment 2 (2027-01-01): what holds for 2.0

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice. This text
replaces the record of 2026-08-08 and its first amendment.

- **A tool with a `.` in its name is taken.** It was refused, and its whole server with it, although MCP allows the name and gives one as an example.
- **One function makes the name** for a Branch, and the one for an actor is made from it. Each had its own, with its own check.
- **`update` of `load_mcp_tools` has left.** It let a server be named twice in `server_names`, and then loaded it once.
- **Numbers**: the limits of a name (D6) are in D1, the whole server (D3) and what an empty list means (D4) in D2, and the options by tool (D5) in D3 with the name that is sent
  (D2). Amendment 1 is D1.
- **Left with what they were about**: the log that a collision was written to, the hooks of the agent factory, and the registry's own way to take a server's configuration as a
  tool.
- **Left without another place**: the consequences, the table of deltas, the notes, and two alternatives: a prefix the program chooses for a server, which its name in the
  configuration already is, and asking servers to rename their tools.
