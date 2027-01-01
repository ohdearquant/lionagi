# Runtime internals reference

Terse, per-module reference for invariants, protocol contracts and non-obvious design
rationale. The source carries a 1-2 line pointer; this file carries the substance. Organized
by module path.

## lionagi/plugins/registry.py

Combines discovery + trust + settings into one snapshot, two-stage lazy like
`EndpointRegistry._ensure_loaded`. Stage 1 (`_ensure_loaded`): manifests are
scanned/parsed the first time any consumer asks, cached for the process.
Stage 2 (`activate_target`): a declared target/module is imported only when
that capability is actually invoked, never as a side effect of discovery or
an unrelated capability firing. Eligibility (compatible + enabled) and trust
are revalidated fresh on *every* call, re-reading `plugin.toml`, settings,
and every declared file from disk — an already-activated target stops being
handed out the moment the plugin is disabled or a declared file/manifest
changes, not just refusing brand-new activations. The specific target file
is read exactly once: that read's hash (checked against the currently
recorded trust entry, then used as the activation-cache key) and the bytes
that get compiled/exec'd are the same
`read_bytes()` call (`_read_and_verify_target_bytes`), never a hash-then-
reopen sequence that would leave a TOCTOU window for the file to be swapped.
`_exec_bundle_module` compiles the pre-read bytes directly rather than going
through importlib's `spec_from_file_location`/`exec_module` path, which
writes/reads a `__pycache__` `.pyc` validated by second-granularity mtime —
two writes within the same wall-clock second are indistinguishable to it, so
a re-import right after a re-trusted edit could silently execute stale
bytecode. Import results (success or failure) are cached per `(plugin,
target, content hash)`, so re-trusting changed content is a guaranteed cache
miss rather than depending on an earlier call having evicted the old entry.
`_rescan()` re-reads and re-parses `plugin.toml` itself rather than reusing
the cached `record.manifest` — a stale cached manifest object always
re-derives the same "trusted" hash regardless of what's actually on disk,
since the manifest hash is computed by re-serializing the parsed object, not
by re-reading the file. `_target_resolution_map` builds target ->
(module_path, attr) from the manifest's own typed capability lists using the
same `parse_tool_target` split the hashing path (`discovery
._collect_declared_paths`) uses — two independently written splitting
expressions could disagree on where a path ends and a callable begins; one
shared parser can't. Nothing in this module runs at `import lionagi` time.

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

## lionagi/testing/

### `testing/_script.py`

- `_build_entry()` — response entries are dispatched to their concrete subclass
  (`TextResponse`, `ToolCallResponse`, `StructuredResponse`, `StreamResponse`, `ErrorResponse`)
  by manually branching on the `type` field rather than relying on Pydantic v2's discriminated-
  union support. Deliberate: Pydantic v2 won't reliably select a discriminated-union member
  when fields beyond the discriminator (`type`) differ between candidate models, so manual
  dispatch is used to get clearer validation errors when a script entry is malformed.
- `ScriptModel.next()` — response-entry matching has a two-phase precedence contract that test
  authors writing scripts rely on. **Phase 1**: unless `mode == "positional"`, every entry with
  a non-empty `when:` matcher is checked (skipping entries already served by a `when:` match)
  and the first one whose predicate matches (`call_index`, `after_calls`, `prompt_contains`,
  `prompt_regex`, `has_tool`) is returned; if `mode == "when_only"` and nothing matched, it
  raises immediately. **Phase 2**: falls back to positional order over entries that do NOT have
  a `when:` matcher, advancing an internal cursor; raises `ScriptExhaustedError` once positional
  entries are exhausted. This order (when-matchers-first, then positional) is the core scripted-
  fixture replay semantic and isn't obvious from the fixture's public surface alone.
