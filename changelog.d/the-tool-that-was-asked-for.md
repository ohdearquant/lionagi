### Changed

- A function in `tools=` of an operation is offered, or it is an error. Where the Branch had another tool of that name, the
  other one was offered and called, and nothing said so.
- `run`, `operate` and `ReAct` take the same `tools=`: names, functions, `Tool`s and handlers, one or several, in any
  iterable. `run` took names alone, and `operate` and `ReAct` did not take the name of a plugin's tool.

### Fixed

- A `Tool` with `request_options` can be written as JSON.

### Removed

- `is_lion_system_tool` and `system_tool_name` of `LionTool`, which nothing read.
