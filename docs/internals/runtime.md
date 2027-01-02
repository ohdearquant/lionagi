# Runtime internals reference

Terse, per-module reference for invariants, protocol contracts and non-obvious design
rationale. The source carries a 1-2 line pointer; this file carries the substance. Organized
by module path.

## lionagi/plugins/registry.py

`PluginRegistry` holds the plugins of the process, each with its state (ADR-0088). `_scan` reads the manifests, the user's
settings and the hash of each file a tool is in. It is made when something is first asked, and again when
`user_settings_revision()` is another or after `reset()`. One `stat` of the settings file is what a later question costs.

`tool(name)` gives the function. `_module` reads the file once, compares the hash of these bytes with the one that is trusted,
and compiles the same bytes. Python's own loader would read the file again, and could take a compiled copy in its place: it
tells two versions apart by the second they were written in. Modules are kept by path and hash, so content that is trusted
anew is run anew. `parse_tool_target` splits a target both where it is hashed and where it is run: two ways to split it
could hash one file and run another.

## lionagi/protocols/action/mcp_config.py

`MCPSecurityConfig` says which servers are started or reached, and with what environment. `validate_mcp_tool_admission`
says which of their tools are taken. It is pure: it reads the name, the schema and the description of the tool, and no
setting, file or connection.

A tool that runs any command a model writes is refused, unless `command_tools` has the name it is registered as. In such a
name the first `__` after `mcp__` ends the server's name, so it takes the tool of one server and never another's. One
of three things tells it:

- **Its name** is that of a shell (`_SHELL_NAMES`). Nothing in the schema clears it.
- **Its description** says that it runs commands or scripts, or spawns processes.
- **What it takes** is a text of the model's own as a command, or as the arguments or the script of a program it also
  takes. `_COMMAND` has the names of a command, and `_TOGETHER` the pairs. Case and signs such as `_`, `-` and `.` tell no
  names apart. A list to choose from (`enum`, `const`) is no text of the model's own. It does name a program, though,
  whatever is on it: no list of interpreters is kept here, which would have to be complete.
- **A pattern** of `patternProperties` counts as every name that begins as it does, and as all of them when it does not say
  how a name begins. The rest of it is not read, and it is never run: it comes from the server.

The schema is read at every depth, whatever the keyword. A part that is never applied, such as a definition nobody refers
to, counts like any other, so a keyword that JSON Schema does not have yet hides nothing. What is refused without a need
is taken by naming it. So is a tool whose schema has more than `_MAX_VALUES` values at all its depths, which is not read
to the end. A list or an object is counted before it is walked. What is not seen is a tool that runs
commands and says so nowhere: that the server is one to trust is what `allow_commands` and `allow_urls` are for.
