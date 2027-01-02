# ADR-0088: Plugins, which are tools in a directory the user trusts

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: tools
- **Date**: 2026-07-12
- **Relations**: how a Branch has its tools is in [ADR-0011](ADR-0011-function-tool-descriptor-and-branch-registry.md) D3, the settings file in
  [ADR-0162](../002-data/ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) D7, and why there is one registry for the process in
  [ADR-0165](../001-architecture/ADR-0165-what-three-earlier-records-mean-for-2-0.md) D1. The text of 2026 is [this file before
  2027-01-01](https://github.com/ohdearquant/lionagi/blob/e6b6d6e0e61b461954276df052ea0badc7b4b68a/docs/adr/ADR-0088-plugin-system.md)

## Context

A program gives its Branches functions as tools. A plugin is for a tool that a program did not write in: a directory that someone hands on, whose tools are there in every program
of the user. Its code runs in the process, with all the rights the process has. So three questions have to be answered: whether the user agreed to this code, which code a name
leads to, and what it costs a program that has plugins and one that has none.

## Decision

### D1: a plugin is a directory with a manifest, and its manifest is data

```toml
# .lionagi/plugins/greeter/plugin.toml
name = "greeter"

[[capabilities.tools]]
name = "greet"
target = "tools/impl.py:greet"
```

- **Where.** `.lionagi/plugins/` of the working directory and of each directory above it, the nearest first, and at the end the one in the user's `LIONAGI_HOME`, which is
  `~/.lionagi` unless it is set. A directory that is reached in two ways is read once. One without a `plugin.toml` is passed over.
- **What it says.** `name` is needed. `version` and `description` are told to the user. `lionagi` is a range of versions such as `>=2.0,<3`, and a plugin for another version is
  listed as incompatible and not used. A key that is not known is an error, but for those at the top that begin with `x-`, which are left to others.
- **A tool** is a function in a file of the plugin. The path stays in the directory, also when it is a link, and has one `:`. A name is declared once.
- **A manifest that is not valid** makes that plugin invalid, with the reason in `PluginRecord.error`. The other plugins are read.
- **A directory that cannot be read**, be it that of one plugin or a `.lionagi/plugins`, is listed as invalid too, with the reason. The others are read. A `.lionagi/plugins` is
  listed by its whole path, and not as `plugins`, which a plugin may be called.
- **A directory that is reached by several names**, as through a link, is one plugin.

- **Violated when**: reading the plugins runs code of one or fails for a manifest, or a tool is taken from a file outside the directory of its plugin.
- **Tests**: `tests/plugins/test_manifest.py`, `tests/plugins/test_discovery.py`.

### D2: nothing of a plugin runs until the user has trusted its content

`trust_plugin` records a hash of the manifest and of each file that a tool is in, under `trusted_plugins` in the user's `settings.toml`. A plugin whose content is another is
listed as changed and not used.

- **The user's file, and never one of a project.** A project that brings a plugin could otherwise say itself that it is trusted.
- **All that is declared is shown.** `build_trust_disclosure` gives it, for a program to show before it asks.
- **The manifest is hashed by its values**, so a comment in it changes nothing. A file that cannot be read, such as a link to itself, is no content that can be
  trusted, and `trust_plugin` refuses the plugin.
- **What is recorded is the hashes alone.** With another key in its table, such as an `enabled = false` that belongs under `plugins` (D5), the plugin is one that changed.
- **One content for a name.** Trusting another plugin of the name takes the place of the first.

What this does not do: a file that a tool reads or imports beside its own is in no hash, and nothing holds the code back once it runs. Who trusts a plugin trusts whoever can
write to its directory with everything the program may do.

- **Violated when**: a file runs whose hash is not the one the user's settings have, or something else than the user's settings says that a plugin is trusted.
- **Tests**: `tests/plugins/test_trust.py`, `tests/plugins/test_registry.py`, `tests/plugins/test_user_settings.py`.

### D3: a name that a Branch does not have is looked for among the plugins

- **The Branch first.** A tool that is registered is called without a question to the plugins. What is found in a plugin is not registered, so the next call asks again.
- **The plugins are read once**, when a tool is first looked for, and again after the user's settings changed or `PluginRegistry.reset()` was called. So what the user turns off
  or no longer trusts is gone at the next call. A change in the directory of a plugin, or of the working directory, is seen after `reset()` or in a new process.
- **A file runs when a tool of it is first asked for**, and once for all its tools, which share what it holds. It is read once: the bytes whose hash is compared are the bytes
  that run. A file that changed since the plugins were read is refused. One that was loaded goes on as it was. A change of the manifest, or of another file, stops neither
  before the plugins are read again.
- **A file is a module by itself.** It can import what is installed, and no other file of its plugin.
- **A file that fails, or does not have the function,** is a `PluginActivationError` that names the plugin, the manifest and the error. It is run again when the
  tool is asked for again, as Python does with an import, unless another tool of the file is in use.
- **Settings that cannot be read** end the operation that asks for a plugin's tool with a `SettingsError`, since nobody knows then what is trusted. Where there is no plugin it is
  no error.

- **Violated when**: importing lionagi or listing the plugins runs code of one, a tool of a plugin is given to a model after the settings turned the plugin off, or the time of a
  call grows with the number of plugins.
- **Tests**: `tests/plugins/test_registry.py`, `tests/plugins/test_tool_consumer.py`, `tests/plugins/test_unread_settings.py`, `tests/test_import_registers_nothing.py`.

### D4: one name leads to one function or to an error

- **Two plugins that are on with a tool of one name**: a call of it is a `PluginToolCollisionError` that names them both. A model says only the name, and the order of directories
  is nothing the user chose. Their other tools are used.
- **Two plugins of one name**: the one with the content that was trusted is used. So a plugin in a project does not stop the user's own.
- **Two copies, both with that content**: the one in the user's own directory is used, because of what D2 does not do. Where neither is there, or both are, a call of a tool of
  theirs is a `PluginToolCollisionError` that names both directories. What is beside the tool's file may differ, and nothing says which is meant.

- **Violated when**: the order in which plugins are found decides which of two functions runs.
- **Test**: `tests/plugins/test_registry.py`.

### D5: a plugin is turned off in the user's settings

`enabled = false` under `[plugins."<name>"]` turns it off for every program of the user, and its directory stays as it is. The quotes can be left out where the name has only
letters, digits, `-` and `_`. To remove a plugin is to delete its directory. Its trust stays recorded, and is for that content wherever it comes back.

Each table under `plugins` takes `enabled`, which is `true` or `false`, and nothing else. `enabled = "false"`, a misspelled `enabled`, `p = false`, and `[plugins.a.b]` for a plugin
`a.b`, which TOML reads as a table of a plugin `a`, are a `SettingsError`: who wrote them meant to turn a plugin off, and it stayed on without a word. The error ends each
operation that asks for a tool of any plugin, until the file is corrected. A table for a name that no plugin has here is no error, since that plugin may be in another project.

- **Violated when**: a tool of a plugin that is turned off runs, or a plugin stays on beside something under `plugins` that is not understood.
- **Test**: `tests/plugins/test_registry.py`.

## Alternatives considered

- **An installed package with an entry point.** `pip` then brings versions and other packages. What is installed would be found without the user having said that a model may call
  it, and a single function would need a package around it. It can be added beside the directory.
- **Hash the plugins again at each call.** An edit would stop the tool at once. It took about 55 ms a call with 20 plugins. It held nothing back either, since code that runs
  already is not stopped by a change of its file.
- **Pin every file of the directory.** A change beside the tool would be seen. So would each cache and each log that is written there, and after every run the user would be asked
  again.
- **Run the tools in a process of their own.** It could hold a plugin back, and arguments and results would have to be written and read. An MCP server is that, and a Branch takes
  one.

## Amendment 4 (2027-01-01): what holds for 2.0

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice. This text
replaces the record of 2026-07-12 and its first three amendments.

- **Each call read every plugin again**, compared its hashes and looked for the tool after that. Now D3.
- **A file ran once for each of its tools**, and an error of it was kept until the process ended.
- **Both plugins were refused** when two had one name, or a tool of one name. A project could so stop a plugin of the user. Now D4.
- **The first amendment** left the `.lionagi` of the account's home out of what belongs to a project, whatever `HOME` said. A test run with another `HOME` had read the profiles,
  settings and MCP servers of the real one. 2.0 reads none of these from a project, and a plugin there runs only if the user's settings trust it, so the rule is gone. The user's
  plugins are beside these settings now, and were in `~/.lionagi` whatever `LIONAGI_HOME` said.
- **What its table in the settings held** was read as true when it was a text, and a name that is none was passed over. Now D5.
- **A plugin had to be named** with at most 32 small letters, digits and hyphens, because the name was a prefix for agent profiles and playbooks. It had to give a `version` and a
  range for `lionagi`.
- **A warning was written** when a Branch had a tool with the name of a plugin's. To know it, a call of the Branch's own tool read the plugins and started `git`.
- **The trust of a plugin that was deleted** was looked for and removed. It trusts the same content as before, so nothing is won by it.
- **Has another place**: the third amendment, which made the files TOML, in D1, D2 and ADR-0162 D7.
- **Left with what they were about**: agent profiles, playbooks, packs, providers and hooks of a plugin, and the prefixes of their names (D2, D4, D6); the command `li plugin`
  (D7); and the trust of a project's directory in the second amendment. They are in 1.x.
- **Left without another place**: the plan for packages (D8), which is an alternative above, the consequences, the implementation status and the notes.

## Amendment 5 (2027-01-02): cases the text above did not hold in

Each was found by reading the code against this record, and has a test that fails on the code before.

- **D1**: a tool whose file is a link to itself ended the search for all plugins on Python 3.11 and 3.12. It is a file that cannot be read.
- **D1**: a directory that was reached by two names was two plugins, so each call of a tool of it was a collision of the plugin with itself.
- **D2**: a key in the table of the trust that is not lionagi's was ignored, so a plugin that was turned off there stayed on.
- **D3**: a file that ran without the function of its tool was kept, and not run again. And a module had its name from its path alone, so after a change that was taken back the
  classes of the first content named a module that held the second. The name has the hash in it now.

## Amendment 6 (2027-01-02): a directory that cannot be read

This comes from a failure that was measured on `main` at 3a039097, and is in D1 now. What takes its place is the project's own choice.

A `.lionagi/plugins` is looked for in every directory above the working directory, so it may be another user's. One that the process may not read, or a plugin in it, ended the search
with a `PermissionError`, and with it each call of a tool of any plugin. On Python 3.14 some of these were passed over without a word. It is listed as invalid now, since a plugin
the user wants may be in it, and stops no other. Another error than a missing permission, such as that of a broken disk or of a link to itself, is told in the same way; a link
to itself was passed over before.
