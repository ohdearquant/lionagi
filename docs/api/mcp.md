# The MCP server

`lionagi-mcp` gives the profiles and flows of a [project](cli.md#a-project) to another agent, as tools over the Model Context
Protocol. It comes with the extra `mcp`, or is started without an install:

```json
{"mcpServers": {"lionagi": {"command": "uvx", "args": ["lionagi-mcp", "--dir", "/path/to/project"]}}}
```

It speaks over standard input and output. The client starts it and ends it.

An agent that can reach it can run every profile of the project, with the tools of that profile. Leave `bash` out of the
profiles of a project you give to an agent you would not give a shell.

## Tools

| Tool | Does |
|---|---|
| `profiles` | lists the profiles and flows, with what each is for |
| `run` | gives a profile one task, and returns its answer |
| `flow` | runs a flow with its variables, and returns its output |
| `result` | reads a run or a flow by its id |
| `runs` | lists the latest ones |
| `cancel` | stops one this server started |

`run` and `flow` wait 30 seconds for the end, or as many as `wait` says. What takes longer goes on: the answer has
its id and an `outcome` of null, and `result` reads it later. Write a `description` for each profile, as it is what the
other agent chooses by.

A run lives in the process of the server. When the client closes it, what still runs is cancelled, and its row says so.

For the other direction, the tools of an MCP server in a Branch of yours, see [tools](tools.md#mcp-servers).
