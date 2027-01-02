### Changed

- `${VAR}` and `${VAR:-default}` in the `command`, `args`, `env`, `url` and `headers` of a `.mcp.json` are filled from the environment, as
  Claude Code fills them. They went to the server as they stood. A variable that is not set and has no default is an error that names it.
  So is the key of a model provider or of AWS, or a token such as `GITHUB_TOKEN`, in `url` and `headers`: copy it into a variable with a name
  of your own to send it.
- `load_mcp_tools()` with no argument reads the `.mcp.json` of the working directory. It was an error.
- A configuration file without `mcpServers` is an error that says what the file has. It gave no tools and no word.

### Fixed

- An MCP server is given every variable that its `env` sets and its `pass_env` names. One with `API_KEY`, `ACCESS_TOKEN`, `PASSWORD` or the
  like in its name was left out without a word, also under `MCPSecurityConfig.trusted()`, so a server that needs a key of its own did not
  get it. What a server inherits is still without credentials.
