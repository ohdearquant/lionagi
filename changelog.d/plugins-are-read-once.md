### Changed

- The plugins are read once, and again when the user's settings file changes. Each call of a plugin's tool read and hashed the files of
  every plugin: with 20 plugins it took about 55 ms, and it takes 0.3 ms now. What is turned off or no longer trusted still stops at the
  next call. A change of a plugin's files is seen after `PluginRegistry.reset()` or in a new process. Until then a file that was loaded goes
  on, and one that was not yet loaded is refused if it changed.
- A plugin's file runs once for all its tools, so they share what it holds. One that failed is run again at the next call.
- The user's plugins are in the `plugins` folder of `LIONAGI_HOME`, beside the settings that trust them, and no longer always in
  `~/.lionagi`. Those of a project are in the working directory and in each one above it. No `git` is started to find them.
- Two plugins of one name were both refused. The one with the content that was trusted is used now. Of two copies
  the one in the user's own directory is used, and where neither is there or both are, a call of their tool is an error that names both.
- Two plugins with a tool of one name were both refused. Only that tool is an error now.
- A call of a tool the Branch has does not ask for plugins, and there is no warning when a plugin has a tool of its name.
- A manifest needs `name` alone, which may be any text. One that names a tool twice is refused.
- `[plugins."<name>"]` in the user settings takes `enabled`, `true` or `false`, and nothing else. `enabled = "false"`, a misspelled `enabled`, and
  `[plugins.a.b]` without quotes for a plugin `a.b` left the plugin on without a word. They are a `SettingsError` now.

### Removed

- `get`, `resolve_tool_target`, `activate_target` and `snapshot_generation` of `PluginRegistry`, in place of which `PluginRegistry.tool(name)`
  gives the function; `PluginState.COLLISION`; `dir_name`, `version`, `enabled` and `declared_files` of `PluginRecord`; and `ToolTarget`,
  `trust_state` and `gc_trust_records` of `lionagi.plugins`.
