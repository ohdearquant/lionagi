# lionagi-mcp

An MCP server over a [lionagi](https://github.com/ohdearquant/lionagi) project. Another agent runs the project's
profiles and flows through it, and reads what they did.

```json
{"mcpServers": {"lionagi": {"command": "uvx", "args": ["lionagi-mcp", "--dir", "/path/to/project"]}}}
```

The [guide](https://ohdearquant.github.io/lionagi/2.0/api/mcp/) has its tools and the files of a project.
