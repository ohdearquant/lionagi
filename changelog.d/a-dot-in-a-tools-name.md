### Fixed

- `load_mcp_tools` takes a server with a `.` in the name of a tool, as `admin.tools.list`, which MCP allows. The tool is
  named `mcp__<server>__admin_tools_list`. Such a server was refused whole.

### Removed

- `update` of `load_mcp_tools`, which let a server be named twice. Name it once.
