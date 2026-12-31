
# Changelog

All notable changes to lionagi are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

2.0.0, the core library alone on a new runtime. `pip install lionagi` installs 1.x until 2.0.0 is final. The entries
say what differs from 1.6.1.

### Added

- `lionagi.runtime`: actors, their runs and the stores that keep them. A run records its model calls as steps, with
  the tool calls, the usage and how it ended, in memory or in a `SqliteStore`. An input or a message may hold an
  `Image`.

- `lionagi.runtime.flow`: a flow written as a file, whose steps are runs. A step's `each` runs it once per item of an
  earlier step's output, at most as many as the flow's `items`.

- `lionagi.backends`: the models the runtime can ask. OpenAI's Responses endpoint, Anthropic, Gemini and OpenRouter,
  any server that speaks the OpenAI chat protocol, and the Claude Code and Codex programs.

- `lionagi.handlers`: tools to turn on by name. `builtin` reads, searches and edits the files under a directory, and
  `web` searches the web and reads public pages. `bash` runs commands with the rights of your user and is not held to
  the directory.

- `Branch(store=...)` and `Session(store=...)` keep every run. `Branch(on_turn=...)` is told each finished turn, the
  user's before the model is asked, and ends the operation when it raises. `Branch(privileges=...)` names what the
  Branch's tools may require.

- `Branch.run` takes `tools`, with any model, and for a run with tools `max_turns`, `time_budget` and `cost_budget`,
  which are read between turns. When a run ends without an answer, the error's `details["reason"]` names the bound that
  was spent. A long run takes old tool results out of the model's view, and the model can bring one back.

- `before` and `after` on `Session` and `Branch`: a hook asked before each tool call, which can refuse it with a reason
  the model reads or change its arguments, and one given each result. Any other answer of a `before` hook refuses the
  call. A Session's hooks hold for all of its Branches, also those that join later and those a flow makes.

- `before_model` on `Session` and `Branch`: a function asked before each request to a model. A text it returns, or an
  error it raises, refuses the request, and the operation raises `RequestRefusedError`.

- `Session.on` and `Session.bus`: the events of all the Branches of a Session by kind, such as `command.settled`,
  `model.answered`, `flow.operation.completed` and `run.failed`, each with the id of its Branch. A flow waits for the
  async functions that listen before it returns.

- `chat_model` may be a function, async or not, from the messages to the reply.

- `examples/one_chat.py` asks a model one question from the command line, with the key read from a file that only its
  owner can read.

- `examples/without_a_model.py` runs a Branch, a tool, a hook and a flow with a function in the place of the model.

### Changed

- `Branch`, `Session` and `iModel` run on `lionagi.runtime`. A chat, `communicate`, `interpret`, `operate`, `parse` and
  `ReAct` send the model what 1.x sends, and each is kept as a run, with what it asked the model as steps.
  `from_dict` reads what 1.x saved, and refuses a model with an option that left, by the option's name.

- A Session that is loaded, or made from Branches, has those Branches and no more. 1.x adds an empty one and makes it
  the default.

- A model may call only the tools it was offered. A call for any other is answered with an error and not run.

- `Session.flow` and `flow_stream`: the flow is a run and each operation a step of it. Operations that can begin
  together each run on a clone, operations on one Branch take turns, and another call on the flow's Branch waits until
  the flow is over.

- A run without `max_turns` ends after 100 turns. It also ends after three turns in a row that gave neither a call nor
  an answer, and when the conversation is over the model's `max_input_tokens`, or 200,000 tokens when it names none.

- An answer in the wrong form is asked for again at once. 1.x waited between the attempts, 6.3 seconds in all for a
  `parse` that used every one.

- A request over the model's `max_input_tokens` raises `InputTokenCapError` as before, which is now an `ExecutionError`
  too. Its `details` have `reason` and `turns`. `parse` raises it at once instead of asking again.

- `branch.messages` is a tuple of the messages in order and `branch.progression` a tuple of their ids. `id in
  branch.messages` is `False` and raises nothing, because the tuple holds messages, and so is `str(id)` or a message
  asked in `branch.progression`: ask `id in branch.msgs`. A slice is a tuple, and `branch.msgs.get(id)` finds a message.

- `session.branches` is a tuple of the Branches in the order they joined. `id in session.branches` is `False` and raises
  nothing: find a Branch with `session.get_branch`, by id or by name. `split`, `asplit` and `change_default_branch` find
  one by its name too, and `Session.concat_messages` gives a tuple.

- `graph.internal_nodes` and `graph.internal_edges` are dicts by id. Looping over one gives the ids, not the items: use
  `graph.internal_nodes.values()`. `get_heads`, `get_tails`, `get_predecessors`, `get_successors` and `find_node_edge`
  give tuples.

- `branch.logs` and `DataLogger.logs` are tuples. `DataLogger.log` adds a log and `DataLogger.clear` empties it. A dump
  removes only the logs it wrote. When one holds a value of a type JSON does not have, it keeps them all and warns.

- `Builder.add_operation` makes the edge of a dependency whose id is given as text. 1.x made none, and the operation did
  not wait for it.

- An action response is linked to its request with `ActionResponse.answering(request, output)`.

- A model call that fails raises `ExecutionError`, whose text says why. `CredentialMissingError`, `ProviderStreamError`
  and `RateLimitError` can still be imported and are not raised.

- A server lionagi does not know by name is given with `base_url=` and `openai_compatible=True`. Its address is https,
  or a port of this machine.

- Every request to Anthropic is marked for its prompt cache. 1.x left the last request of an operation unmarked, so an
  operation writes the cache once more.

- `load_mcp_tools` needs no extra for a server it starts, and `lionagi[mcp-http]` for a server at an address. It returns
  a list with a `close`.

- The settings file is `settings.toml` and a plugin's manifest is `plugin.toml`. `python -m lionagi.migration convert`
  writes them from the YAML files of 1.x, which stay as they are, and a plugin trusted in 1.x stays trusted. The command
  needs PyYAML, which 1.x installs and 2.0.0 does not: run `pip install pyyaml` first. A tool call ends its operation
  with an error when a plugin is installed and the settings file cannot be read.

- lionagi supports asyncio only, and `lionagi.ln.concurrency` is written over it. A `CancelScope` cancels the code inside
  once, as `asyncio.Task.cancel` does. `run_sync` uses the event loop's default executor and drops the result of a
  function whose caller a scope cancelled. A task that holds a token of a `CapacityLimiter` may take a second one.

- lionagi requires `pydantic`, `tiktoken` and `typing-extensions`, and no longer `aiocache`, `aiosqlite`, `anyio`, `httpx`,
  `json-repair`, `markdown-it-py`, `orjson`, `packaging`, `psutil`, `pydantic-settings`, `python-dotenv`, `pyyaml`,
  `sniffio`, `sqlalchemy` or `toml`. It reads the environment and the dotenv files itself, by the same rules.

- JSON is written with Python's own `json`, as the text `orjson` wrote, so a hash of a saved value stays the same, and the
  YAML a model reads is, for text, numbers, lists and mappings, the text PyYAML wrote. The migration guide lists the
  differences. `JSONDecodeError` of `lionagi.ln` is the class of the standard library.

### Removed

- `lionhub`, Lion Studio, the VS Code extension, the `li` command, scheduling, the state store and the agent workbench
  image. They are maintained on the `release/1.x` branch and ship with lionagi 1.x. A program that needs one stays on
  `lionagi<2`.

- `lionagi.service`: endpoints, `CLIEndpoint`, rate limits, hook registries, embeddings, and the search, image and audio
  endpoints. `Branch.acts`, `Branch.connect`, `MCPConnectionPool` and `create_mcp_tool` leave with it. `iModel` is
  imported from `lionagi`.

- The modules that passed on names from elsewhere: `lionagi.session.branch`, `lionagi.session.session`, `lionagi.utils`,
  `lionagi.types` and `lionagi.protocols.types`, with the second names `UNDEFINED` and `hash_dict`. A Branch or a
  Session that 1.x saved still loads. `docs/migration/1.x-to-2.0.0-code.md` says where each name is.

- `lionagi.models`: `FieldModel`, `OperableModel`, `HashableModel`, `SchemaModel` and `Note`. A field is a
  `Spec`, a form is a pydantic model, and a flow's context is a `dict`. `field_models=` refuses what is not a `Spec`.
  `Instruct`, `Reason` and the action models keep their fields and have pydantic's own methods, without `to_dict`,
  `from_dict` and `to_json`.

- `Pile` and `Progression`, from `lionagi` and `lionagi.protocols.generic`. Use a dict of the items by id, a list or a
  tuple; an order of items is a list of ids. Data that 1.x saved still loads.

- `Event`, from `lionagi` and `lionagi.protocols.generic`. An operation of a flow is an `Operation`, with the same
  `execution`, `status` and `invoke`.

- `FunctionCalling` and `RevalidationDeniedError` of `lionagi.protocols.action.function_calling`. Call a tool with
  `branch.act`, and catch `ActionGovernanceDeniedError`.

- The messages between Branches: `Session.send`, `receive`, `pop_message`, `collect`, `sync`, `register_participant` and
  `exchange`, `Exchange` of `lionagi.session`, and `Flow` of `lionagi.protocols.generic`. Give one Branch's answer to
  another as the `context` of its next call, or as an edge of a flow.

- `lionagi.adapters`, with `adapt_to`, `adapt_from`, their async forms and `list_adapters` of a `Node`, and the eight
  adapter names `lionagi` exported. `to_dict(mode="json")` gives what Python's `json` and `csv` can write.
  `Operable.create_model`, `Operative` and `Step.request_operative` take no `adapter=`.

- The observer, the signals and the hook bus: `Session.observe`, `route`, `emit`, `gate`, `clear_gate`, `authorize`,
  `observer` and `hooks`, `Branch.authorize`, `emit`, `emit_and_log`, `on_message_added`, `drain_signals` and
  `attach_hook_bus`, `lionagi.hooks`, `lionagi.session.observer` and `lionagi.session.signal`. `before`, `after`,
  `before_model`, `on` and `on_turn` take their place. A running flow takes a `SpawnRequest` or an `EscalationRequest`
  when an operation returns it, and not when it is emitted.

- `MessageManager` and its message makers. `branch.msgs` has `get`, `add`, `remove`, `set_system` and `clear`, and a
  message is made with its own class, for example `Instruction(content={"instruction": "..."})`.

- `ActionManager`, and the tool hooks of `lionagi.protocols.action.tool_hooks` such as `add_tool_pre_hook`. A Branch's
  tools are `branch.tools`, by name. `branch.register_tools` adds them and `branch.act` calls them; with
  `suppress_errors=False` it raises `ActionGovernanceDeniedError` for a refused call.

- The settings file of a project's `.lionagi` directory, with `load_settings` and the other functions of
  `lionagi.settings` that read it. A warning names such a file.

- Helpers of `lionagi.ln`, `lionagi.libs` and `lionagi.protocols` that nothing in the library used, among them `bcall`,
  `race`, `retry`, `bounded_map`, `CompletionStream`, `run_async`, `short_id`, `parse_duration`, the `Registry` classes,
  `Executor` and `Processor`, `NodeConfig` and `create_node`, `load_pydantic_model_from_schema`, `deep_update` and
  `make_options`. `get_orjson_default` is now `get_json_default`.

- `shield` and the settable `deadline` of `CancelScope`, `TaskGroup.start`, and `remaining_tokens`,
  `acquire_on_behalf_of` and `release_on_behalf_of` of `CapacityLimiter`.

- Helpers of `lionagi.ln` that Python 3.11 has or that nothing uses. The migration guide names what takes the place of each.
  - Concurrency: `fail_after`, `gather`, `sleep`, `current_time`, `maybe_await`, `Event`, `ConcurrencyEvent`, `is_cancelled`,
    `get_cancelled_exc_class`, `non_cancel_subgroup`, `ExceptionGroup` and `BaseExceptionGroup`. `CancelScope`, `move_on_after`,
    `TaskGroup`, `create_task_group`, `Lock`, `Semaphore`, `CapacityLimiter`, `run_sync` and `is_coro_func` stay.
  - Hashes: `compute_hash`, `hash_file`, `HashAlgorithm` and `MAX_HASH_INPUT_BYTES`.
  - Types: `union_members`, `is_union_type`, `async_synchronized`, the filters of `lionagi.ln.types` and `Spec.q`.

- `MinimalDumper`, and the parameters `indent`, `line_width` and `sort_keys` of `minimal_yaml`.

- `Branch.grant_capabilities`, `revoke_capabilities` and `capabilities`, with `CapabilityViolation` and
  `render_capabilities_prompt`. A tool that takes the same fields replaces a grant.

- The process-group functions of `lionagi.ln`, such as `terminate_process_group`, and `OperationManager`. Start a
  command with `start_new_session=True` and end its group with `os.killpg`. Register an operation on a Session.

- What lionagi 1.6.1 warns of. `docs/migration/1.x-to-2.0.0-code.md` lists each with what to use instead. An argument
  that left is refused by its name.

- The extras `mcp`, `sqlite`, `postgres`, `studio`, `ollama`, `ruvector` and `ag2`. `all` is `rich`, `pandas`, `graph`,
  `xml` and `mcp-http`.

- `ANTHROPIC_ACCOUNTS`. While it is set, an Anthropic model that is given no `api_key=` is refused.

- The settings only the state store, worker processes, an embedding store and Studio read, and `OPENAI_DEFAULT_MODEL`.
  `LIONAGI_CHAT_MODEL` names the default model.

- The import paths 1.x kept for modules that had moved. Stored data that names one is converted while 1.x is
  installed: `docs/migration/1.x-to-2.0.0-data.md`.

- Design records about code that ships only with 1.x. They are on the `release/1.x` branch, and their numbers stay
  taken.

- The examples `event_lifecycle.py`, `pile_and_types.py` and `run_local_examples.py`.

### Fixed

- A tool result that held an `Enum`, a `Decimal` or a `UUID` made every later request of its Branch fail.

- A `response_format` dict that holds a path, a `Decimal` or a set is shown to the model as JSON. It was the text Python
  prints.

- A `datetime.time` with fewer than 100,000 microseconds was written as another time: `08:56:43.019922` became
  `08:56:43.19922`.

- `from lionagi.ln import concurrency` ended in a `RecursionError` unless that module had been imported before.

## [1.6.2] - 2026-12-31

### Deprecated

- `Spec` and `Operable` of `lionagi` and `lionagi.ln.types`, `CommonMeta`, the ready-made fields of `lionagi.operations.fields`,
  `Operative`, `Step` and `Structure` warn when a program uses them, for they are not in 2.0. Declare the fields in a pydantic
  class and pass it as `response_format=`. The warnings of 1.6 for `FieldModel` and `OperableModel` said to use `Spec` and
  `Operable`; they name a pydantic class now.
  ([#6067](https://github.com/ohdearquant/lionagi/pull/6067))

### Fixed

- Branches that share one CLI model, such as Claude Code, no longer continue each other's session. The second
  branch answered from the first one's conversation and never sent its own history. A parse repair and
  `branch.interpret` leave the conversation's session as it was.
  ([#6049](https://github.com/ohdearquant/lionagi/pull/6049))

- `branch.run(..., resume=...)` resumes the session it is given. When the branch already had a session of its
  own, that one was resumed instead, without a word.
  ([#6049](https://github.com/ohdearquant/lionagi/pull/6049))

- A review run no longer approves because `APPROVE` came last in a synthesis reply that proposes several
  decisions. Decisions that differ publish `REJECT` or `REQUEST-CHANGES`, the rationale names each of them, and
  `blocking` keeps the items of every proposal.
  ([#6057](https://github.com/ohdearquant/lionagi/pull/6057))

- `fuzzy_match_keys` gives the same mapping in every process. It walked sets of names, so the hash seed decided which of two
  close keys gave a field its value, and in what order the keys came. The first of two close keys takes the field now,
  and names given as a set are read in sorted order.
  ([#6061](https://github.com/ohdearquant/lionagi/pull/6061))

## [1.6.1] - 2026-12-29

### Changed

- Writing JSON takes longer: about 4 µs instead of 0.2 µs for a chat message, and 79 ms instead of 1.6 ms for
  100,000 floats.

- With `allow_non_str_keys=True`, two keys with the same text, such as `1` and `"1"`, are written once, with
  the last value. The key was written twice.

### Deprecated

- `Session.register_operation` and `Session.operation` warn of the names `actor`, `after`, `before`,
  `before_model` and `model_befores`. `Branch` has them itself in 2.0.0, which refuses them.

- `to_dict`, `to_json`, `from_dict` and `from_json` of the forms, such as `Instruct` and `Reason`, warn
  and name the method of pydantic to call. An `Element` keeps them.

- `TaskGroup.start`, `remaining_tokens`, `acquire_on_behalf_of` and `release_on_behalf_of` of
  `CapacityLimiter`, and `PluginRegistry.active_provider_targets` warn that they leave.

- An import of a name of `lionagi.libs.path_safety` or `lionagi.libs.validate.common_field_validators`
  that leaves warns, and so does one of `MinimalDumper`, `NumericType`, `parse_assistant_response` or
  `DEFAULT_SYSTEM`.

- `OperationGraphBuilder.add_operation` warns of a `depends_on` id that is no operation of the builder.
  It makes no edge for one, so the new operation waits for nothing. 2.0.0 refuses it.

### Fixed

- `Element.to_dict` and `Element.to_json` take an `include` or `exclude` that leaves `metadata` out.
  They raised a `KeyError`.

- A `datetime.time` with fewer than 100,000 microseconds was written as another time: `08:56:43.019922` became
  `08:56:43.19922`.

- A `response_format` dict that holds a path, a `Decimal` or a set is shown to the model as JSON. It was the
  text Python prints.

- `run()` refused a model that is no CLI model only after it had set it as the branch's chat model. The branch
  now keeps the model it had.

- Claude Opus 4.5 is budgeted at its window of 200,000 tokens. It was budgeted at 1,000,000.

- `li mirror` skips a first line that is not UTF-8. The session of an idle transcript with such a line stayed
  at `running`.

- The usage totals of a run count both calls of a structured reply that needed a repair request. They counted
  only the repair.

- A scheduled prompt that is refused once its trigger values are filled in is recorded as a failed run and the
  timer moves on. The schedule stayed due and was refused again on every tick.

- `li schedule export` writes the working directory a schedule was declared to run in when its spec omits it or
  gives a relative one. Applied from another directory, the document moved the schedule there.

- `li kill` says that a cancellation could not be confirmed when its deadline passes. It said the cancellation
  did not finish, and it may still land.

- `li kill` and the Studio cancel also stop the commands a run started in sessions of their own. Such a command used to keep running after its run was reported stopped. Another lionagi run started from inside the stopped one is left to its own kill. (#6033)

- The usage totals of a run count every repair request of a structured reply. They counted the reply and the last
  repair, and no repair at all when none of them parsed or the turn was streamed.

- `li kill` and the Studio cancel leave a command alone when the process that started it exits while the kill reads the process table. It can belong to another run, which has a kill of its own. (#6035)

- A `DataLogger` at capacity dumps entries it keeps in memory again only after `capacity` more. With
  `clear_after_dump=False` it wrote a new file at every entry, and it tried a failing dump again at every entry.

- The warning `li schedule create` gives for a cron that next fires about a year away reads the cron in the scheduler's configured zone and names that zone. It read the cron in UTC, so a time later the same day could be reported as already passed. (#6038)

- Forwarding MCP servers to a codex agent refuses a server whose name holds `.` or `=`, and a
  server that sets a field of the other transport, such as `env` on a URL server. Codex wrote the
  first into another entry and refused its whole config over the second.
  ([#6039](https://github.com/ohdearquant/lionagi/pull/6039))

### Security

- `json_dumps`, `json_dumpb` and `json_lines_iter` write with Python's own `json`. `orjson.dumps` can overflow
  the heap on nested arrays (PYSEC-2026-4406), and no release fixes it. The text is the same, so a hash of a
  saved value stays the same, except for two values: with `allow_non_str_keys=True`, two keys with the same text
  are written once, with the last value, and a `datetime.time` with fewer than 100,000 microseconds is written as
  the right time. `orjson` writes only what you name it for: an option such as
  `OPT_SERIALIZE_NUMPY`, or an `orjson.Fragment`.

## [1.6.0] - 2026-12-29

### Added

- A field declared with a list of validators runs them in order in `OperableModel.new_model` and
  `PydanticSpecAdapter.create_model`: each result goes to the next, and the first failure stops that
  field. Before, building the model raised `TypeError`.

- `child_env` in the global `~/.lionagi/settings.yaml`: with `mode: allow-list` a Claude Code, Codex,
  Antigravity or Pi agent, interactive sessions included, inherits a named list of environment
  variables, the names under `pass` and the one login it signs in with. A launch whose login cannot
  be settled does not start, and the error names the variable. The default, `inherit`, hands an agent
  what it is handed today.

- `li agent --no-access`, and `no_access: true` in an agent profile: a run on the Antigravity CLI
  (`gemini-cli`) whose agent and subagents are refused every file and command tool. Web search,
  subagents, swarm and timers still answer. The rule for MCP tools is set but has not been seen to
  act. Any other model, `yolo` and `bypass` refuse it.

- `li doctor --child-env [PROVIDER]` names the variables an agent would no longer inherit under the
  allow-list, and the launches it would stop, without starting one. It never shows a value.

- `python -m lionhub.providers.anthropic.claude_settings_probe` checks whether a project's settings files
  can redirect the requests of the installed Claude Code under `child_env` `mode: allow-list`, and
  records the result. It talks to listeners on this machine only and needs no login, and it needs the
  `openssl` program. A `claude -p`
  launch that loads the project's settings starts under `allow-list` once every check has passed for
  that version. Run it again after each Claude Code update. An interactive session still stops.

- Such a launch logs one warning that names the provider, proxy and certificate variables a project's
  settings file sets and the agent ignores.

- `li schedule export --check-live` reports a declared schedule whose stored settings
  differ from its spec as `DRIFTED`, with the names of the settings and never their
  values, and a schedule that cannot be compared as `UNCHECKED`. Either makes the
  command exit 2. The exported document is unchanged.

- Scheduled commands: a command action can list the credentials it needs, with `passEnv` in a
  ScheduleSet, `--action-pass-env` on `li schedule create`, and `action_pass_env` over HTTP.
  `li schedule apply` prints the names a change adds or removes.

- `lionagi.MCPSecurityConfig`, which says what `load_mcp_tools` may start or reach.

- `ActionGovernanceDeniedError` can be imported from `lionagi.protocols.action.tool`, where 2.0.0 has it.

- The CLI reference shows how to sign in to the Antigravity CLI on macOS so that an agent can use the
  sign-in: once, with the login keychain out of reach. The error of a failed sign-in under the sandbox
  gives the address of that section, and so does the error when `agy` is not installed.

### Changed

- The macOS sandbox a gemini-cli child runs in never opens the keychain service or
  `~/Library/Keychains`. `child_sandbox.agy_keychain` in `~/.lionagi/settings.yaml` is still accepted
  and does nothing: with it on, a launch runs confined and logs one warning. The Antigravity
  CLI keeps its sign-in in the login keychain when that is unlocked, and a sign-in kept there cannot
  be read under the sandbox. The sign-in error says so.

- On macOS and Linux an Antigravity CLI that lionagi starts runs with
  `AGY_CLI_DISABLE_AUTO_UPDATE=true`, so a run no longer replaces the installed CLI with a newer one,
  and a `child_env` entry cannot turn it back on. On Windows the variable is not set.

- `PydanticSpecAdapter` builds fields and models without importing `lionagi.models`. A `Spec` with
  more than 10 metadata entries no longer warns there that a `FieldModel` has too many.

- The first agent launch the allow-list would change logs one line per process that says so.

- Making messages, piles, progressions, graphs and branches is about two to four times faster on Python
  3.11, and putting items into a `Pile` or looking one up by its id costs a small part of what it did. A
  pile of 100 nodes is built in about 48 microseconds instead of 616. Nothing a program can see has
  changed: a `Pile` still holds any object that has an `id`.

- Scheduled commands: when the daemon's environment holds a credential the action does not list, the
  run names it in its record, in `li schedule runs`, in `li status` and in the daemon's log. Nothing
  is removed yet. A later release removes the unlisted ones before the command starts.

- `iModel(provider="openai", model=...)` no longer warns that 2.0.0 stops selecting the endpoint, and
  reading a context window with no catalog given no longer warns either. 2.0.0 finds the endpoint by the
  provider's name and knows the model's window. A program that passes `provider_catalog=` only because
  1.5.0 advised it can leave it out.

- The warnings that name a new path in `lionhub`, and `li --help`, say that lionhub, Studio and `li` ship with
  lionagi 1.x and that a program that needs them stays on `lionagi<2`.

### Deprecated

- `child_sandbox.agy_keychain` and `lionhub.agent.child_sandbox.agy_keychain_allowed`, which now
  returns False. Both will be removed in a future minor release.

- Each use that lionagi 2.0.0 removes now emits a `DeprecationWarning` when a program makes it. The
  warning names the program's own line and what to use instead. The removals are listed in ADR-0158 D9
  and Amendment 1 and in ADR-0159 D8 and Amendment 1. Among them are calling an `iModel` itself, its
  hook and rate-limit arguments, `provider_catalog=` and `Endpoint` instances, the search and media
  endpoints, `Branch.acts` and `Branch.connect`, a command-line agent's own tools and options, the files
  `run` writes, tools with unnamed parameters, and observing `APICalling`.

- An MCP server's configuration given as a tool, `MCPConnectionPool` and `create_mcp_tool`,
  `MCPSecurityConfig` imported from `lionagi.service.connections`, and MCP servers that speak only HTTP with
  server-sent events. 2.0.0 has none of them, and each use says what to use instead.

- Every name of `lionagi.service` and its modules but `iModel`, such as `Endpoint`, `EndpointConfig` and
  `RetryConfig`. 2.0.0 does not have the package. A program that wrote a provider with them passes a function
  from messages to a reply as `chat_model`.

- `ANTHROPIC_ACCOUNTS`, said where a model of Anthropic is made while it is set. 2.0.0 does not spread
  calls over accounts or keep budgets for them.

- A flow under Trio. 2.0.0 runs under asyncio only.

- `prepare_process_group_env`, `observe_process_group_leader`, `capture_group_witnesses`,
  `terminate_process_group` and `aterminate_process_group` of `lionagi.ln`. In 2.0.0 a program starts a
  command with `start_new_session=True` and ends its group with `os.killpg`.

- `OperationManager` of `lionagi.operations.manager`. `Session.register_operation` stays.

- `CLIEndpoint` leaves in 2.0.0. Its warning said 2.1.0.

- The pytest fixtures `mock_factory`, `mocked_branch`, `make_mocked_branch` and `mocked_error_branch`, and
  `IModelKwargCaptor` and `MockClaudeCode` imported from `lionagi.testing.helpers`.

- `lionagi.models` and its names, such as `FieldModel`, `OperableModel` and `Note`. Declare a field with
  `Spec`, and a form with a pydantic model or `Operable`.

- `lionagi.adapters`, `adapt_to` and `adapt_from` of a `Node` or a `Pile` with their async forms,
  `Pile.list_adapters`, and `adapter=` of `Operable.create_model`, `Operative` and
  `Step.request_operative`. Write each item with `to_dict` and read it with `from_dict`, and keep a
  collection as a list of those dicts. The first use of the `lionagi_async_pg` key no longer advises to register that adapter: a
  `Node` of 2.0.0 has no adapters.

- `Branch.capabilities`, `Branch.grant_capabilities` and `Branch.revoke_capabilities`. Give the Branch a
  tool that takes the same fields.

- A name taken from a module that only passes it on, such as `Branch` from `lionagi.session` and the
  names of `lionagi.types` and `lionagi.protocols.types`. The warning gives an import that works in 1.x
  and in 2.0.0.

- `hash_dict` of `lionagi.ln`, for `hash_obj`, and `AccountConfigError`, `ProviderAccount` and
  `CacheConfig` of `lionagi.config`.

- `Pile`, `Progression` and `prog` now warn when a program makes one, as do fifteen methods of
  `MessageManager` (`add_message`, `clear_messages`, the `create_*` methods and the rest),
  `Session.exchange`, the verbs that use it (`register_participant`, `send`, `receive`,
  `pop_message`, `collect`, `sync`) and `Exchange`. Importing `Event`, `Executor`, `Processor`,
  `Flow`, `Pile`, `Progression`, `prog` or `to_list_type` from `lionagi.protocols.generic`,
  `MessageManager` from `lionagi.protocols.messages`, or `FunctionCalling` from
  `lionagi.protocols.action` warns too. lionagi 2.0.0 removes all of them. Each warning says what
  to use instead, and says so where only 2.0.0 has it.

- Four uses that answer differently in 2.0.0 without an error now warn: asking `in` of
  `branch.messages` or `session.branches` with an id, asking `in` of a graph's nodes or edges
  with a node, an edge or an id as text, and looping over a graph's nodes or edges.

- The hook bus, the signals and the observer of a Session, which 2.0.0 replaces with `session.before`,
  `session.after` and `session.on`: the names of `lionagi.hooks`, `lionagi.session.signal` and
  `lionagi.session.observer`; `Session.hooks`, `observer`, `observe`, `route`, `gate`, `clear_gate`,
  `authorize` and `emit`; and `Branch.attach_hook_bus`, `authorize`, `emit`, `emit_and_log`,
  `drain_signals` and `on_message_added`.

- Names of `lionagi.ln` and `lionagi.libs` that 2.0.0 does not have, among them the wrappers around
  asyncio such as `gather`, `sleep` and `fail_after`, the hash functions but `hash_obj`, the filters,
  the registry and `bcall`. The warning names the call of Python's own library where there is one.

- `Node.touch`, `soft_delete`, `restore` and `rehash`, `Event.assert_completed` and `as_fresh_event`,
  `Spec.q`, `NodeConfig` and `create_node`, and the functions of `lionagi.settings` that read a
  project's settings files.

### Fixed

- A command or CLI agent whose caller gives up while it is still being started no longer keeps
  the process from exiting on Python 3.11 and 3.12. The command is not run.

- A command cancelled just after it was started, before its start was confirmed, is ended with
  its process group instead of being left running.

- A Studio command that gets an HTTP error closes that response once it has read
  it, instead of leaving it open until the garbage collector frees it.

- Studio retention on PostgreSQL: with no archive directory, a session chunk that meets a lock
  conflict is tried again, three attempts in all, where the first conflict used to end the pass.

- `lionhub`: runs that check a model's availability at the same moment on macOS share one listing again.
  macOS can refuse to open a lock file that another process is creating, and the refused check then listed
  the models by itself.

- A confined child can no longer read the sign-ins kept in `~/.lionagi/logins` when `LIONAGI_HOME` or
  `LIONAGI_LOGINS_DIR` points the run elsewhere. `~/.lionagi/.env` and the Studio daemon's socket
  directory under `~/.lionagi` stay denied in the same way. An `accounts.toml` there that cannot be
  read now refuses the launch.

- A Codex session started with `li session` on a login from an environment variable is resumed on that
  login. The session record keeps the variable's name, never its value. A session recorded before this
  release resumes on the stored login, and `li session resume` says so.

- `CLAUDE_CODE_USE_BEDROCK` and `CLAUDE_CODE_USE_VERTEX` set to `no` or `off` count as off, as Claude
  Code reads them, so the agent is not handed that cloud's credentials.

- `li agent --resume-on-timeout`: when setup alone spends the first attempt's share of the deadline,
  the run ends `timed_out` without a continuation. Before, the continuation tried to resume a branch
  that had never been saved, or, for a run started with `-r` or `-c`, went on from the earlier work
  without the new prompt.

- `li agent -c` no longer points at a run that ended before its first turn.

- Studio Operator attachments: one file the background sweep cannot remove no longer stops it from
  removing the others. A limit setting that is not a positive integer is reported by its name
  instead of as a storage failure, and failed uploads, deletes and sweeps are logged with their
  cause.

- A chat on a Branch with a system message no longer drops the results of tools that ran before its
  first instruction, as after `branch.act(...)` on a new Branch. The model was sent the system text and
  the instruction without them.

- `Session.to_df()` and `Session.concat_messages()` mean every Branch when none is named, as documented,
  instead of raising. An empty list means no Branch.

- An empty `progression` shows the model no earlier message. The whole conversation was sent, as if none had
  been given.

- `Branch(messages=...)` keeps the messages of a `Pile`. It took them from a list only, and began empty
  without a word when it was given a pile.

- A chat given an `Instruction` keeps its guidance, its context and its images. Only its text was sent.

- `Pile.from_dict` reads what `to_dict(mode="db")` writes, and `to_df(columns=...)` of an empty pile is an
  empty table with those columns.

- `Branch.parse`: a field that the text leaves out keeps the default its class declares. It was set to `None`: a
  field such as `retries: int = 3` then failed validation, and the model was asked to repair the text, four
  times with the settings `parse` has by default. `level: str | None = "low"` came back as `None`.

- The default system message (`use_lion_system_message=True`) names the project's own repository,
  `github.com/ohdearquant/lionagi`.

- `Branch.ReAct(between_rounds=...)` keeps the callback out of the options of each request, where it made a
  request that is sent as JSON fail with a `TypeError`. `Branch.ReActStream` now takes `between_rounds` and
  `continue_after_failed_response`; it sent both to the provider as options.

- `Branch.ReAct` leaves the `response_kwargs` it is given as they were. It added the response format to them.

- A tool whose function takes the rest of its arguments under a name other than `args`, `kw` or `kwargs`, as
  `**options` does, can be called without that name.

- A look at the members of a process group no longer counts as unreadable because some process on the machine
  ended during it. `li kill` could say of a run that was already over that its identity could not be verified.

- A tool call whose arguments a gate cannot read is answered on the request the Branch already holds. A second
  request was recorded for the refusal, and the first stayed without a response.

- Tools: a function with a parameter annotated `X | None` can be registered. It raised an
  `AttributeError` before. `Optional`, `Union`, `Literal`, `Annotated`, `List`, `Dict`, `Tuple` and
  `Any` now give a valid JSON schema, where their own names were sent as the type. `Any` allows every
  kind of JSON value. A list or tuple parameter says what its items are, which some providers require. A
  tuple of a fixed length says how many items it takes, and its description says what each place holds.

- An answer in the wrong form is asked for again at once. `Branch.parse`, and what calls it, waited 1, 1.85 and
  3.4 seconds between the requests, though none of them had failed. A request that fails still waits.

- `Branch.dump_logs` and `Branch.adump_logs` take `persist_path` as text. Only a `Path` worked.

- `python -m lionagi.migration convert` refuses a file that is nested too deeply to read, or whose text no UTF-8 file
  can hold, and converts the others. It stopped there without a report. It also converts a dict written with
  `to_dict(mode="db")`, which it called unchanged and 2.0.0 could not load.

- `from lionagi.ln import concurrency` works in a program that has not imported it before. It ended in
  a `RecursionError`.

- The 1.6.0 notes say that an Antigravity CLI which keeps its sign-in in the macOS login keychain cannot sign
  in under the sandbox, and that signing in again the same way does not change that.

- Warnings that advised a `HookBus`, which 2.0.0 does not have, name what 2.0.0 has.

- `DataLogger.dump` and `adump` keep every log when one holds a value of a type JSON does not have, and warn. `dump` removed them
  all, though none had been written, and `adump` raised the error.

- `OperationGraphBuilder.add_operation` makes the edge of a dependency whose id is given as text. Until now it made none and said
  nothing, so the operation did not wait. A graph that names its dependencies as text now runs in the order it asks for.

### Security

- An interactive session started or resumed with `li session` no longer inherits every variable of
  the terminal it was started from. It keeps its own provider's login. Like other child agents, it is
  not handed any other credential: `GH_TOKEN` and `SSH_AUTH_SOCK` are removed, for example, and so are
  names declared in `secrets.lookup`, the Studio credentials, `LIONAGI_STATE_DB_URL` and
  `LIONAGI_STATE_AUTO_MIGRATE`. Commands run inside the session that relied on one of these need to
  sign in another way.

## [1.5.0] - 2026-12-19

### Added

- `load_agent_profile` now reports the selected file through `AgentProfile.source_path`.

- An `APICalling` event now keeps the status, selected response headers and
  measured retry sleeps of the latest 32 HTTP sends in metadata. Treat these
  observations as sensitive.

- A read-only SQLite report measures completed Anthropic request durations and open reservation ages for comparison with the default two-hour lease.

- `li agent --machine` reports a foreground run and any automatic continuations in
  one JSON result. A terminal result sets the process exit status from the recorded
  lifecycle.

- `create_agent` accepts `effort_in_model=True` when the caller already applied
  the spec's effort to the supplied model. Pass `False` to apply the usual rules
  for this call. Omission preserves the saved choice.

- A leg host warns at startup about mirrored sessions left in its store.

- `lionhub.orchestration.flow.spec` now exposes `ApprovedPlaybook`, `read_flow_spec` and the shared helpers for parsing, checking and forwarding playbook arguments.

- `li stats accounts` reads a usage ledger for Claude Code accounts: a directory, named by `--usage-ledger DIR` or `LIONAGI_USAGE_LEDGER_DIR`, holding one `<account>.json` report per account written by an outside reader of the provider's limits. For each account the newer of the ledger report and the last run record is shown (on a tie, the ledger report); a report dated more than five minutes ahead of the clock reads as malformed, and a ledger file that cannot be read or has the wrong shape is reported beside the row instead of being read as zero use. The option is refused on the MCP and machine channels, which read the environment variable only.

- `li state runs list [--older-than DAYS]` lists run directories with their status, age and size after a line stating how many were scanned, and `li state runs remove RUN_ID` removes one finished run's directory by its exact id, refusing a run that has not finished, whose status is unknown, or whose execution lease is held.

- A profile's `account_fallback` now moves a Codex run too: when the run's account refuses its
  first turn for quota, the model is built again on the next account's home (its config profile,
  `config.toml` and generated MCP profile) and the prompt is sent there on a new thread that
  carries the branch's messages. `account_attempts` names each Codex attempt's home, model and
  effort, and a refusal the run could not move away from names the account and the reason.

- `AgentSpec.set_origins()` records where a spec's model and effort came from. It refuses an
  origin other than `explicit`, `profile` or `default`, and so does a `dataclasses.replace`
  copy, so a spec can no longer save a file its own trusted loader refuses.

- The run list and the invocation list accept `status=active`, which selects every entity still
  in flight and is applied by the server before the page limit, so active work behind newer
  finished entries is reachable by paging. Both list responses carry `active_only`, which is
  `true` when the server applied that filter.

- `lionagi.settings` is the public module for the settings readers that packages built on
  lionagi import: `load_settings`, the global and project settings layers, `merge_settings_layers`,
  `settings_layers`, `project_search_dirs`, `project_search_root`, `find_project_settings_file`,
  `user_settings_path` and `check_project_settings_file`. The last runs the same refusal checks the
  settings loader applies to a project settings file, so a caller that reads the file itself refuses
  exactly what the loader refuses. lionhub now imports these from `lionagi.settings` instead of the
  private `lionagi._settings`.

- Enabling or disabling a schedule records who the client says made the change, from which
  working directory and through which interface (`cli`, `mcp` or `http`), labelled as
  client-reported, with `http`, the route the change arrived through, as its source;
  `li schedule status` shows the latest change and who made it, with any
  control character in the stored actor or reason printed as its escape.

- LionAGI warns when a private khive configuration directory reaches 4,096 copies.

- The Studio daemon can read its bearer token from an open file descriptor (`LIONAGI_STUDIO_AUTH_TOKEN_FD`) or from a file only its user can read (`LIONAGI_STUDIO_AUTH_TOKEN_FILE`), read once at startup. The sandboxes of the agents and commands it runs deny reading that file, and on Linux the daemon then marks itself non-dumpable.

- Timed flows and playbooks accept `--deadline-grace SECONDS` to limit how
  long the run waits for active work after it stops admitting assignments.
  The run records unresolved calls and earlier limits in `run.json`.

- `compose_provider_catalog` is importable from `lionagi.service.connections` and `get_provider_manifest` from `lionhub.providers`, so the built-in catalog is `compose_provider_catalog(get_provider_manifest())`. Both names resolve on first use: importing either package loads neither the catalog module nor the manifest, and the core name never imports `lionhub`.

- The result of `flow()` and `Session.flow()` has a new key,
  `operation_branches`, mapping the id of each operation that started to the
  id of the Branch it ran on.

- `python -m lionagi.migration convert` rewrites the lionagi 1.x module paths that 2.0.0
  removes in copies of stored Element JSON, JSON Lines and `.lionagi/settings.yaml` files,
  from a published mapping it checks by digest. Originals are kept, and each copy has a record
  of the converter version, the mapping digest and every rewrite. See
  `docs/migration/1.x-to-2.0.0-data.md`.

- `li state report-old-names` lists the message class names a SQLite or PostgreSQL state store
  holds that lionagi 2.0.0 no longer loads, in `message_types.lion_class` and in the `lion_class`
  of `messages.node_metadata`, with the name each becomes and how many messages carry it. The
  store is opened read-only and never changed.

### Changed

- A non-streaming `iModel.invoke()` request whose estimated tokens can never fit
  a full positive token window now raises `RequestExceedsTokenWindow` from
  `lionagi.service.rate_limited_processor` instead of returning a pending event
  after ten seconds, and `except ValueError` does not catch it.

- Cancelling an `iModel.invoke()` whose call is still waiting in the rate-limit
  queue now withdraws that call: it is marked cancelled, is never sent and
  spends no request or token quota. Before, the queue could still send it later.

- Importing or reloading a built-in provider no longer registers extra endpoints.
  The default listing still includes previously imported classes. Runtime providers
  can continue to use the public registration decorators.

- Share API agent launch setting validation, context-fold defaults and manifest fields across new and resumed runs.

- Both consumer retirement APIs now use the same idempotent update. Repeated operator retirement reports the existing error without scanning delivery history.

- Reserving an account with expired holds now looks up later settlements by scope and time. Existing credential ledgers gain the index on their next open.

- Release source validation supplies the Python test matrix. Image preparation returns the verified source and the decision about tagging the image as latest.

- The shared Studio client builds the public health probe without an authorization header, including when the daemon has a configured bearer token.

- `lionagi.libs.file`, the text chunking and directory ingestion helpers (`chunk_by_chars`, `chunk_by_tokens`, `chunk_content`, `dir_to_files` and `chunk`), moves to `lionhub.tools.chunking`. With lionhub installed, the old import paths `lionagi.libs.file`, `lionagi.libs.file.chunk` and `lionagi.libs.file.process` still work with a deprecation warning and return the same modules; they are removed in 2.0.0. Without lionhub, importing an old path raises `ModuleNotFoundError` for `lionhub`.

- The leg host hashes and writes incoming file chunks on a worker thread so it can answer other requests during an upload.

- `li remote run` reuses a connection for input checks and uploads when the leg host keeps it open, and sends files in 64 KiB blocks.

- khive injection runs its recall, graph and compose reads concurrently, so a turn waits for the slowest read instead of all three in turn. A transport failure of the recall or compose read now costs only that read's block, as one of the graph read already did; the turn gets no injection only when no read yields a block. The reported degradation reason is unchanged: the last in read order (recall, graph, compose).

- A flow graph node that raises a `light` agent profile's `workload` to `heavy` is now admitted, where it was refused: its CLI worker counts against the agent caps as heavy and stays confined light. A worker is confined light when its profile's workload or its node's is `light`, as before for a node at `light`, and a node that sets `confinement` is refused. Existing profiles, commands and graphs keep their command lines.

- A Claude Code, Codex, Gemini or Pi request with workload `light` and confinement `heavy` is now refused with `CLIInputRefusedError` before anything starts: an agent counted light runs confined light.

- `li agent` runs an agent profile with `read_roots` on a Claude Code CLI model when the child sandbox is on, the user settings set `child_sandbox.single_tenant_uid: true`, and the Claude Code read probe has a passing record for that exact binary. The child gets Bash alone, no MCP server, the read rules the probe measured and a temporary directory of its own, and `run.json` records the admission. Every other route still refuses `read_roots` on Claude Code.

- The Claude Code read probe records a state for each tool (passed, failed or absent), measures a `denyRead` entry inside a read root and a write root granted for reading, and writes record format 2.

- An engine stage tells a profile's read-rule refusal from any other refusal by its type, never by the words of its message. The profile loader raises a `ConfigurationError` subclass for every refusal about `deny_read`, `read_roots` or `read_only`; the stage raises that one and reads any other loader refusal as a profile that did not load.

- The CLI reference now states that the 1-second bound on a timed-out run covers the turn. Stopping the provider's process, writing the final records and handing off to the automatic continuation fall outside it, and the handoff is spent from the continuation's window.

- `li profile show --check-availability` and the model check `li agent` makes before an Antigravity run now say why an answer is `unknown`: the CLI was not found, the listing timed out, printed more than 64 KiB, wrote to its standard error, the CLI failed (with the first line it gave), or the output was not a complete, recognized model list. `profile show` reports it as `cli_model.reason`. Its `cli_model.check_command` now shows the agy arguments the check passes (`--output-format=json`, and `--sandbox` where it applies), and a profile whose model runs on no CLI account reports `not_applicable` with a reason instead of `unknown`.

- A declared secret lookup command that exits now has whatever it left running in its process
  group ended: SIGTERM, then SIGKILL one second later, as for a flow's command step and a
  scheduled command. A helper that stays in the lookup's process group is ended when the lookup
  command exits, and the common agents (gpg-agent, rbw-agent, ssh-agent) are unaffected because
  they start their own session. A helper in the group that keeps the command's output open no
  longer holds the lookup until its timeout: the lookup returns what the command printed.

- With `LIONAGI_PROJECT_SEARCH_ROOT` unset or empty, the project-settings search stops at the
  nearest directory at or above the run's directory that holds a `.git` entry or is the account
  home, and a run outside both reads only its own directory. Set the variable to `/` for the walk
  through every parent directory.

- A submodule or a worktree is its own bound, so a settings file in the superproject is no longer
  read from inside the submodule.

- Provider model facts (context windows, default models, Claude effort aliases and model
  families, Codex effort ceilings, and the agy families, tiers and short names) are read from a
  `models.yaml` in each provider package instead of being written in code. A model a file does
  not list is sent to the provider as written, so a newly released model needs no code change.

- Claude Code receives `xhigh` as asked on every model; only `ultra`, which Claude does not have,
  is sent as `max`. Before, a model outside a fixed list of Opus names was sent `high` instead.
  On the Messages API route a resumed run's inherited `xhigh` is still sent as `high` to the
  models `anthropic/models.yaml` lists under `no_xhigh_effort`, and a model it does not list is
  sent `xhigh`.

- agy: a model name is a display name, a short name `models.yaml` lists, or a short name with a
  suffix naming one of its family's tiers; any other name is sent to agy as written. Retired ids
  (`gemini-2.5-flash`, `gemini-3-pro-preview` and the like) are no longer turned into a newer
  model, a `-preview` or `-latest` qualifier is no longer dropped to reach the released model,
  and other spellings (`argon high`, `gemini-v4`, `argon-max`) or a tier the family does not have
  (`gemini-4-carbon-xhigh`) are no longer read as a listed name. An effort given with a name the
  file does not list is not applied, and a warning on the `antigravity-cli` logger says so.

- Studio's attention board (`GET /api/attention/`) reuses its last successful read of gated
  plays for 5 seconds, so concurrent pollers share one walk of the shows on disk. A reused
  read keeps its own `sampled_at`, and a failed read is retried on the next request.

- Stdio MCP servers launched by LionAGI's connection pool and Studio's connection
  check no longer inherit known third-party tokens by default. In the pool, list
  the names a server needs in its `pass_env` list. Both launchers continue to
  accept explicit server `env` values. To check an existing setup: a stdio server
  whose program reads one of these tokens from its environment (such as `GH_TOKEN`,
  `HF_TOKEN` or `NPM_TOKEN`; ADR-0041 lists them all) and does not set it in its own
  `env` needs that name in the pool's `pass_env` list. Studio's connection check
  accepts explicit server `env` values and has no `pass_env` field.

- When a child agent's khive server is attributed to its actor, dropping a `--namespace` option
  or args that are not a list is now logged as a warning naming the server.

- `li schedule disable` and the machine-mode and MCP disable verbs refuse a missing or blank
  `--reason`. The HTTP disable route still accepts no reason and records it as absent.

- `json_loads` raises `TypeError` for a `memoryview` argument; pass `bytes` or `str`.

- `json_loads`, `fuzzy_json` and `extract_json` refuse a document nested deeper than 512
  arrays and objects, with `JSONDecodeError`, on every Python version. orjson refused past
  1024 levels, and the standard parser's own limit differs between Python versions.

- `to_dict` decodes a JSON string, and the JSON text an object's own `to_json` or `json`
  method returns, with `json_loads`: `NaN`, `Infinity` and numbers that overflow a double raise
  `JSONDecodeError`, and a document nested deeper than 512 arrays and objects is refused. When
  decoder options such as `cls` or `parse_float` are passed, the standard parser still takes
  them, after the same nesting check.

- `json_loads`, and through it `fuzzy_json` and `extract_json`, parses a document without a Python call per number when no number in it can fall outside the 64-bit integer bounds or overflow a double: no run of 19 digits and no 3-digit exponent. A valid document of short numbers now costs about 1.7 standard `json` parses, where it cost about 4.3. Other documents are converted and checked as before.

- Building the settings for a sandboxed Claude Code child reads the hook, playbook and skill
  directories under the lionagi home once instead of twice, and reads the way to each directory
  once for all the links it holds. On a home whose skills link to a large tree, a launch spends
  about an eighth of the time it did there. The denied paths and refusals are unchanged.

- The OpenAI chat, reasoning, embedding, image, moderation and audio model lists are read from
  the `openai` section of `providers/openai/models.yaml`; `providers/openai_models.yaml` is
  removed. The lists are unchanged.

- `li agent` with a model spec that names only the provider (such as `codex`) says, when the
  account does not list the provider's default model, that the model was the default and how to
  name another.

- The CLI reference lists how a `light` worker is confined per CLI under the workload table instead of in one table cell, and says the child sandbox denies khive's home at its default path `~/.khive` only: a home moved elsewhere is added with the `child_sandbox` key's `deny_read` list.

- A `child_sandbox` `allow_read` exemption is matched to its deny entry by the location both name, so one written through a link, as an absolute path for a `~/` entry, or in another case on a case-insensitive volume finds its entry, and a refused exemption names every entry that still covers it.

- A scheduled run an operator cancels, with `li kill`, the Studio cancel or Ctrl-C, no longer launches its schedule's `on_fail` follow-up; the run records the cancel's reason beside a `none` chain decision. A run stopped any other way (a timeout, an error, a reaper or an admin abort) still launches it. `li kill` records the request on the run before it signals the process, so a run that records its own end first still counts as cancelled; the request counts only for a run that ends cancelled or interrupted within the kill's grace period plus 30 seconds.

- A Claude Code child sandbox takes an agent profile's `allow_read` exemption only from the
  profile its launch is bound to (by `create_agent`, a resume that names the profile, or an
  orchestration worker). The launch profile is runtime state on the endpoint and is never
  serialized; a stored policy naming another profile runs on the default policy and logs a
  warning. `effective_policy` takes the launch profile as the keyword `launch_profile`; a call
  without it runs as a launch under no profile. `bind_launch_profile` binds a list of models.

- Terminal notification replay stops searching once it finds evidence for each project diagnostic. Global replay reports unrecognized context labels and omits empty legacy delivery counters.

- After a running notifier times out, `job.status` and `job.list` report whether its process group was confirmed empty. Delivery remains uncertain.

- A daemon given its token through `LIONAGI_STUDIO_AUTH_TOKEN` logs a warning naming the two other sources. It refuses to start with more than one source set.

- Agent profiles now use the same location rules for account integration grants and account selection.

- Provider lookup during plugin activation now checks only the sources claiming the requested alias.

- Cancelling a queued rate-limited call now removes it directly instead of cycling every waiting call through the queue.

- `job.output` now preserves an empty or whitespace-only final answer when the reply records that text
  was supplied without a tool call. An empty answer has a zero-byte file. Tool-only replies and blank
  replies without that evidence still return `null` and no answer file.

- The source archive now carries the Python packages and what they need to build, without the web
  client tree under `apps/studio/frontend`. The wheel's contents are unchanged.

- Clarified how `--max-ops` limits the operations in a flow's graph. Children replaced by a retried parent stop counting on the next resume.

- The `lionagi.testing` helpers build or name their endpoints, so they emit no
  selection warning; `LionAGIMockFactory.create_mocked_branch` passes its
  mocked model to `Branch` instead of replacing a default model afterwards.

- The `gemini_code` model table lists the models agy serves: Gemini Neon,
  Carbon, Hydrogen and Helium, Claude Opus 5.5 and Claude Sonnet 5.5, and the
  untiered Orchestrator (Neon) and Orchestrator (Carbon). The default model is
  `gemini-4-neon`, Gemini Neon (High). New short names: `claude-opus-5-5`,
  `claude-sonnet-5-5`, `gemini-pro-orchestrator-neon` and
  `gemini-pro-orchestrator`.

- Studio's Operator offers the `xhigh` effort on Gemini Neon, Hydrogen and
  Helium, which agy serves at an XHigh tier, and still not on Gemini Carbon,
  which has none.

- Studio's model catalog reads which efforts a Gemini model honors from the
  family tiers in the gemini_code model table, through the new
  `agy_serves_effort`, instead of from the suffix of the resolved display name.
  The efforts offered are unchanged.

### Deprecated

- The `AgentSpec` constructor argument `_effort_in_supplied_model` remains
  available without a runtime warning for at least one full minor release.
  Use `create_agent(..., chat_model=model, effort_in_model=True)` for one
  model or `AgentSpec.set_origins` to record the choice.

- Every deprecation warning in the `lionagi` package now names the release
  that removes the deprecated spelling: 2.0.0 for spellings with a direct
  replacement, 2.1.0 for the `CLIEndpoint` alias and the `Branch`
  `system_template` and `system_template_context` arguments. The hub's
  `lionhub.agent.gate.adapt_legacy_hook` and `lionhub.agent.hooks.log_tool_use`
  name 2.0.0 as well.

- The module-level `create_message` function is deprecated under each of its
  three spellings; use `MessageManager.create_message` instead.

- Each LNDL name re-exported at the `lionagi` root warns once per name, also
  when `lionhub.lndl` was imported first; import it from `lionhub.lndl`.

- Selecting an endpoint without a `provider_catalog` is deprecated and removed
  in 2.0.0. `iModel`, `iModel.from_dict`, `match_endpoint`, `Branch` and
  `Session` warn when they select from the bundled provider catalog, a runtime
  registration or a provider plugin; pass
  `provider_catalog=compose_provider_catalog(get_provider_manifest())`, or an
  `Endpoint` instance. The warning names the line that called into lionagi.
  Selections lionhub makes for its own commands stay silent.

- `CodingToolkit(notify_threshold=..., notify_max_tokens=...)` is removed in
  2.0.0; both arguments are unread and the warning now names that release.

- `--resume-on-timeout` on `li orchestrate flow` and `li orchestrate fanout` is
  removed from those commands in 2.0.0; the flag has no effect there, and
  `li agent` keeps it. The warning and the option help name the release.

- Starting a chat on a `Branch` while another is still running on it now emits
  a `FutureWarning`: lionagi 2.0.0 runs chats on one Branch one at a time.
  `chat`, `chat_and_record`, `communicate`, `operate`, `ReAct`, `run` and
  `ReActStream` count, and a flow counts as one call on the Branch its root
  operations run on; `act()` and calls made from inside a running call do not.
  Use a separate Branch for concurrent work. The parallel root operations of a
  flow share that Branch today and are not covered by this warning; their
  behaviour in 2.0.0 is decided separately.

- A flow that can run two or more of its root operations (no predecessor,
  `branch_id` or `inherit_context`) at the same time on one Branch now emits a
  `FutureWarning`: lionagi 2.0.0 gives each of them its own clone of that
  Branch, so their messages no longer land on it. A flow that can run two or
  more operations on one Branch at the same time warns too, whether they are
  given the same `branch_id` or one is the flow's only root operation and the
  other's `branch_id` names the flow's Branch: 2.0.0 runs them on that Branch
  one at a time. One warning per flow, at the
  caller's line; flows with `parallel=False` or `max_concurrent=1` stay
  silent. Give each operation its own `branch_id`, or pass `parallel=False`,
  to keep the same placement before and after 2.0.0.

- The first `Node.adapt_to_async` or `Node.adapt_from_async` call with the
  `lionagi_async_pg` key, which registers the PostgreSQL adapter on its own,
  now emits a `DeprecationWarning`: lionagi 2.0.0 registers nothing on first
  use. Register the adapter before using the key with
  `Node.register_async_adapter(create_lionagi_async_postgres_adapter())`,
  importing the factory from `lionhub.integrations.postgres_adapter`. A `Node`
  subclass that holds async adapters of its own does not see adapters
  registered on `Node`: register it on that subclass instead. The warning
  names the class to use.

- `li studio` now warns, once per process, that the Studio application it
  serves ships inside lionagi and that lionagi 2.0.0 no longer includes it:
  from that release Studio is installed separately. The hosted launch,
  `--no-frontend` and `--dev` emit a `DeprecationWarning` and print the same
  line; `--docker` runs the application from its image and is unaffected.

- `lookup_context_window` called without `provider_catalog`, and so a Branch's token budget for a
  model with no `context_window` on its config, now warns that the context window was read from the
  bundled provider catalog. lionagi 2.0.0 removes that automatic lookup: set `context_window` on the
  endpoint config, or pass `provider_catalog=compose_provider_catalog(get_provider_manifest())`.

### Removed

- Studio Mission Control and Attention need daemon 1.2.0 or later to show what needs attention.
  On an older daemon the board still shows running and recent work, and says the daemon must
  be upgraded instead of working out the attention queue in the browser.

- `lionagi.operations.select` (`select`, `select_v1` and its `utils` helpers), deprecated since
  0.29.0. Use `Branch.operate()` with a caller-owned response model.

- Short names for models agy no longer serves no longer resolve and are sent
  to agy as written: `gemini-4`, `gemini-4-argon`, `argon`,
  `gemini-3.8-flash`, `gemini-flash`, `flash`, `gemini-3.6-flash`,
  `gemini-3.6`, `gemini-3.5-flash`, `gemini-3.1-pro`, `gemini-pro`, `pro`
  (with their tier suffixes), `claude-opus`, `opus`, `claude-sonnet`,
  `sonnet`, `gpt-oss` and `gpt-oss-120b`.

### Fixed

- A flow, playbook or version 1 written graph can finish after its deadline when the last call or save runs late. A deadline that prevents required synthesis still leaves the run timed out. Resume can synthesize the saved worker results.

- A flow or playbook deadline lets a planning call finish. If it returns a usable plan after the deadline, the run saves that plan for resume without starting workers. A timeout before a usable plan reports that there is no resumable checkpoint. Planning and save errors still fail the run.

- A worker already running when a flow, playbook or version 1 written graph reaches its deadline can finish and save its result. Queued workers wait for resume. Checkpoints retain deferred follow-ups and the order of escalation retries.

- A written graph always runs with a fixed topology. Its `reactive_spec` is treated as `off`, including when a direct caller passes `reactive_spec="all"` or a resumed run restores that option.

- A worker reports its start after its start hook finishes and the run admits it. If the deadline passes during the hook, the queued attempt reports cancellation with zero running time.

- When a session observer subscriber raises before the queued signal writes start, each unstarted write is now closed and counted as dropped on the persistence binding that created it, instead of being left unawaited and counted as still in flight.

- Install hints for missing Ollama and AG2 dependencies now quote the package extras so shells pass the brackets to pip unchanged.

- When a provider plugin fails to load, the endpoints and aliases it tried to register
  no longer appear in provider listings or block another provider from using those names.

- Account settlement and usage estimates now price complete Claude Opus 5.5 responses that report fast mode.
  An interrupted fast stream or conflicting speed reports leave the reservation open and the cost unknown.

- Anthropic API runs show the configured output limit at startup and record each request’s limit and effort. A tool-loop failure that exhausts its output budget reports the settings of the capped response.

- A recorded provider validation failure clears traceback frames on its surviving parent and sibling exceptions. Ordinary failure diagnostics retain their existing tracebacks.

- Session and schedule-run pruning now retains the records an active consumer needs for outstanding terminal deliveries. CLI prune and the maintenance audit report how many records delivery debt protected.

- API usage estimates honor the service tier an Anthropic account route actually submitted.
  Token summaries use consistent integer counts and preserve missing provider usage.

- Building an agent with another provider no longer loads the Claude Code endpoint just to
  check its type.

- Saved branch snapshots and new database branch rows now filter provider-reported model
  names with the same rules as run usage records. Other model metadata survives a reload.

- Waiting for an account's keychain prompt no longer stalls other tasks on the event loop.

- Naming a directly configured Codex home on resume now reports that the home stayed
  the same. The history still records `null` for the original unnamed selection.

- Remote launches distinguish invalid account names, missing entries, duplicate definitions
  and registry errors.

- The leg host records the requested account name on the launch invocation.

- Studio starts its two built-in Operator MCP servers without automatically adding the working directory to Python's import path.

- PostgreSQL state stores allocate new message class IDs above existing registrations, including the built-in types seeded on first open. Existing messages retain their type IDs.

- Filtering admin events by target ID now works on PostgreSQL, including IDs recorded in batch event details. SQLite now compares those IDs literally and case-sensitively, so a different letter case or a SQL wildcard match no longer selects an event.

- Studio rejects repeated JSON names when creating, updating, checking or running a workflow. The error identifies the duplicate field without exposing its value.

- Workflow requests reject invalid UTF-8, unpaired surrogates and nonfinite numbers before saving or starting work. Defaults and supplied inputs follow the same rules.

- Workflow requests accept identity encoding up to 2 MiB, including whitespace. New workflow revisions accept up to 1 MiB of canonical UTF-8 JSON. Older revisions remain readable.

- MCP playbook and file submissions now reject undeclared or missing prompt arguments before model work and preserve explicit false values. Local runs with a GitHub pull request also require every prompt argument to be bound. Other direct local runs keep their playbook's strictness setting.

- Playbook launches, schedules and worker tasks preserve empty inputs and explicit `false`, even when a boolean defaults to `true`. These runs and inline YAML flows reject unbound or undeclared prompt arguments before model work.

- ScheduleSet playbook targets accept `prompt: ""` to keep an empty input through export and adoption, while omission or `null` means no input.

- The Operator launches the playbook version shown for approval.

- The Operator checks playbook arguments and defaults before asking for approval and preserves explicit empty input.

- Playbooks without placeholders keep their prompt unchanged when given an empty input. Nonempty input still follows the prompt after a blank line.

- Fanout records each worker’s observed start and end times on its own branch, including when a worker fails before sending a message.

- Studio image uploads no longer hold the store's write lock while the file is moved into place.

- `li stats accounts` and `stats.accounts` now include a Codex usage report that starts
  exactly one MiB from the end of a rollout file.

- On macOS, a CLI provider that exits cleanly and leaves a platform binary (such as `/bin/sleep`) running in its process group no longer leaves that process running after teardown; the group now keeps a member teardown can identify, so the group is ended.

- Ending a process group no longer collects the direct child's exit status: the child is signalled by pid instead of through `Popen.send_signal`, whose poll could reap an already-exited child so that asyncio reported exit code 255 for a child that had exited 0.

- `li state doctor` settles a `run.json` that a process which died left at `running`: after its session sweep it writes `cancelled` and `ended_at` when the file is older than `--stale-hours`, the store records at least one session for the run, every one has ended, and every process those sessions recorded, and any the run.json itself records, is gone. Any other run is left as it is and printed with the reason, and `--dry-run` writes nothing. `li state runs remove` can then remove such a run.

- A Codex run that cannot move to its next account now closes the model it built for that account and removes the MCP profile it wrote into that account's home, whichever step refused the move. Before, a failure other than a configuration refusal left the profile in place until the process exited, and a model refused by a later step was not closed.

- A Codex run that grants no MCP server now refuses a `-c` override whose key TOML cannot read
  when the key's root holds a quote or a backslash, the characters a quoted or escaped
  `mcp_servers` is written with. Such a root was read as its literal text and accepted, which
  depended on how the Codex CLI reads a key it cannot parse. The check on the run's overrides
  and the check on the final command both refuse it.

- A spec saved with `to_yaml` and reloaded with `from_yaml(path, trust_origins=True)` keeps
  `setting_origins.effort_in_model`, so `create_agent` no longer applies the effort a second
  time to a supplied model that already carries it. The key is written only when true, and a
  file without it loads as before.

- A Codex CLI that stopped reading a prompt small enough to fit in its input pipe is now reported as not having received the whole prompt, with the number of bytes it left unread, in the turn's failure and in `run.json`, as a larger unread remainder already was.

- The terminal error frame of a Studio Operator turn is now held to the 64 KiB per-frame payload limit and carries the same truncation note as other frames; when only its structure is over the limit it keeps a complete error (code, shortened message, retryable) and names the fields it dropped.

- Studio attention: a gated play recorded with an empty status can be acknowledged again; its disposition sends the row's reason as the seen status instead of the empty string the server refuses.

- Launching a saved Studio engine preset now checks its options as saving one does: a `test_cmd` or `export_dir` ending in a newline is refused, and `export_dir` resolves inside the Studio export root, so the engine writes to the same directory a workflow run uses. A preset saved before these checks existed whose `export_dir` falls outside the root is refused at launch. If the export root's own path holds a character outside the option rule (a non-ASCII user name, a parenthesis, a backslash), a launch that sets `export_dir` is refused with a message that names the root; set `LIONAGI_STUDIO_ENGINE_EXPORT_ROOT` to a directory whose path uses plain characters.

- An unreadable play in the Studio attention queue can now be acknowledged like a gate: the row offers Acknowledge, counts until it is acknowledged, and is discharged by that acknowledgement. The acknowledgement covers the unreadable state only, so a play that reads as a gate again counts and offers Acknowledge until the gate itself is acknowledged.

- A Studio workflow input or `input_from` result made of large integers is now refused by its character limit before it is encoded, instead of after the whole encoding has been built. The internals guide states the limits for inputs, declared outputs and `input_from` results separately.

- A held leg-host bench window is now refused with one public error, `lionhub.serve.daemon.leg_host.HoldLockError`, on every launch path, including the launch service an attached application is handed; the Studio Operator resume command reports it as unavailable. A hold-lock setting that becomes empty or relative after startup now refuses each launch with HTTP 503 naming the setting instead of a 422, and the launch capabilities response no longer fails on it.

- Studio Mission Control and Attention, on a daemon older than 1.2.0: a run or invocation without a status no longer turns the board into an error, and the board no longer asks such a daemon for the attention route on every poll. It asks again once a minute.

- A process left running in its group after a declared lookup command, a flow's command step or a
  scheduled command exits is now ended at teardown, including a platform binary on macOS whose
  environment cannot be read. These spawns start through the group launcher, whose sentinel keeps
  the group findable until the call is over.

- A process left running in its group after the bash tool's command, an external hook or a
  terminal-notice command exits is now ended at a deadline, a failed exchange or a cancellation,
  including a platform binary on macOS whose environment cannot be read. These commands start
  through the group launcher. A process a command leaves running in the background on purpose
  keeps running once the call completes normally.

- The bash tool and the terminal-notice hook no longer wait without limit for the group launcher
  to report its exec. The wait comes out of the command's or the delivery's own timeout, and a
  launch given up on is ended, its child collected and its pipes closed.

- A spawn that raises an exception the caller does not handle closes the group launch instead of
  leaving its pipes open, and `GroupLaunch` execs an empty `executable` as given, as `subprocess`
  does.

- The bash tool and the terminal-notice hook end a launch interrupted anywhere between its spawn
  and its exec report, not only one interrupted during the wait for that report: the command is
  killed, collected and its pipes closed instead of being left running.

- Studio Fleet's live counts and org units are read from the active-filtered pages, so running
  work no longer drops out of view when a page of newer finished runs or invocations sits ahead
  of it. Against a server that does not report `active_only`, Fleet reads the unfiltered page as
  before.

- Studio Fleet says "Showing part of the live work" in its counts strip when an active read
  stopped at its page bound, so a fleet with more active invocations or runs than Fleet reads
  no longer looks complete.

- The `status=active` invocation list (`GET /api/invocations/?status=active`) is ordered
  newest start first and returns a `next_cursor` on `(started_at, id)`, so a row that finishes
  or is updated while a client pages the list no longer pushes an unread active invocation
  past it. Studio's Fleet view follows the cursor.

- The `status=active` run list (`GET /api/runs/?status=active`, default order) is ordered
  newest created first and returns a `next_cursor` on `(created_at, id)`, so a run that
  finishes or is updated while a client pages the list no longer pushes an unread active run
  past it. Studio's Fleet view follows the cursor.

- Invocation, engine-run and run cursors whose position is not a finite number (an integer
  past the float range, `1e999`, `NaN`, `Infinity`) are refused with a 422 instead of raising
  a server error.

- Studio Operator: a turn's `truncation` frame is no longer rewritten after it is stored, so a
  client streaming past it no longer misses later counts. The first refused frame stores a
  `truncation` frame with `final: false`; later refusals are counted on the turn; the turn's end
  writes a second `truncation` frame with `final: true` and the totals immediately before `done`.

- A `gemini_code` run on Gemini 4 Neon, Carbon or Hydrogen now reads its family's
  1,048,576-token context window. The agy display names of those families (for example
  `Gemini 4 Neon (XHigh)`) matched no row of the window table and read the 128,000-token
  default.

- Under a session gate, the gate and the tool each get their own copy of a tool call's
  container arguments, including subclasses (`OrderedDict`, `defaultdict`, named tuples,
  subclasses of `dict`, `list` and `tuple`), as the exact built-in types and built from
  what each container stores. A subscriber that changes the gate's view after it allows
  the call no longer changes what the tool receives, and a subclass that overrides how it
  is read can no longer show the gate one value and the tool another. Under a gate a named
  tuple therefore reaches the tool as a plain `tuple` (and an `OrderedDict` or `defaultdict`
  as a plain `dict`), so a tool that reads an argument by attribute name should take a dict
  or a Pydantic model instead. Calls without a gate are unchanged.

- A Studio Operator JPEG upload is refused when its header holds 1024 or more markers, or
  more than 1024 `0xFF` fill bytes, before the frame header, so an upload made of empty segments or
  fill bytes no longer runs the header scan once per byte.

- The child sandbox names the links of a configured path, such as an `extends` entry, on the
  path that is read: a `..` after a link is taken where the link leads, as when the file is
  read, instead of being removed as text.

- Studio Operator attachment uploads refuse a conversation or store already at its count or
  byte limit before reading the body, and the bytes of uploads still in flight count against the
  conversation and storage limits as they stream, including uploads that registered while
  another was staging. Concurrent uploads can no longer together stage more than the storage
  limit, and an upload is never charged for a newer upload that is still staging.

- Child agents use khive's configuration search order when a database path is set.

- A required key in a provider's `models.yaml` that is present as `null` is refused with the key
  named, as a missing one is, instead of reading as an empty value.

- The variable names a configured MCP server reads its credentials from are removed from a coding
  command's environment on every provider, including one that does not forward MCP servers.

- `to_dict(..., recursive=True)` documents that strings inside the structure are returned as they
  are, and the parse step that could never apply to them is removed.

- The scan of `~/.lionagi/agents` for Codex homes, and `list_agents()`, skip profile names the loader refuses, such as a `._name.md` resource-fork file, instead of stopping every sandboxed launch or the profile list.

- An unreadable global agents directory raises `SubscriptionAccountError` naming it, and a global profile's parse warnings print once per version of the file instead of on every launch.

- A checkout profile hiding a global profile name with two spellings is refused, since whether that profile names an account cannot be checked.

- A profile whose frontmatter cannot be read and names `account` or `codex_home` is refused instead of running on the machine's own login.

- Coding commands now withhold common third-party tokens by default. Grant an exact variable name through `command_env_allowlist` when a command needs it.

- Command filters and diagnostic redaction share sensitive environment name patterns.

- `agent.submit` now refuses a new job before recording it when the selected provider is
  known to lack support for the profile's `read_roots`. Launch still checks the actual run.

- A Session gate now checks the final arguments of a Branch tool call when hooks, preprocessing,
  request validation or lazy resolution change what would run. An unverified call is refused.
  Stateful gates may receive a second proposal for one call.

- A tool call with a `bytearray` argument now returns its result and records
  `<unserializable>` in place of the arguments in the event log.

- The Studio daemon refuses to start when `LIONAGI_STUDIO_AUTH_TOKEN` contains whitespace or a control character. The error names the variable and omits the token.

- Error summaries from khive redact credential values in more forms: after any scheme word in
  an authorization field, after a common scheme word in any secret field, and in quoted field
  names and values.

- A plugin provider module now loads outside the endpoint registry lock, so a provider that starts a thread which looks up providers no longer deadlocks, and unrelated plugin providers can load at the same time. A second thread that activates the same provider directly waits up to one second for it, then gets the published module or a `PluginActivationError` naming the target. While a provider is being reloaded, lookups neither use nor remove its previous endpoints, and its names no longer route to the generic endpoint unless `openai_compatible=True` is passed.

- Studio readiness no longer probes an unrelated default `state.db` when the
  configured store is a server URL or in memory. The store check reports
  `unavailable` with `store_present: false` instead of reporting healthy.

- A provider lookup made while a plugin's provider module is still loading, before that module has registered its first endpoint, no longer loads the module a second time.

- An unknown field under `notify.on_terminal.filter` in a settings file now
  produces one warning that names each unknown field, the settings file that
  declared it, and the running lionagi version. Field values are not printed.
  The terminal notifier stays disabled for that configuration, as before.

- A provider catalog whose endpoint failed to activate is released once it is replaced, and each live catalog warns once about its own failed endpoint, instead of one process-wide failure table keeping every replaced catalog alive.

- Codex runs with a reasoning effort now pass it under the key the Codex CLI accepts.

- `Tool()`, `ActionManager.register_tool()` and `function_to_schema()` now accept functions defined under
  `from __future__ import annotations`. String annotations are read from their spelling and never evaluated:
  a built-in type name such as `int` or `str` maps to its JSON type, a class name such as `MyModel` or a
  dotted one such as `models.MyModel` maps to the class name, `list[...]`, `dict[...]` and `tuple[...]` keep
  their outer type, and a quoted forward reference is unwrapped once. Any other spelling, such as a union,
  a call or a subscripted class, is described as `"string"`.

- `Pile.adapt_from()` and `Pile.adapt_from_async()` no longer raise `TypeError` on every call. They passed
  `obj_key` positionally to a base method that takes it by keyword only; it is now passed by keyword, and both
  still accept `obj_key` positionally or by keyword.

- `StateDB.activity_stats()` on a PostgreSQL state store no longer counts a session in the next time bucket
  when it ended past the bucket's half-way point. PostgreSQL rounded the bucket number where SQLite drops the
  fraction; the bucket number is now rounded down first, so both backends return the same buckets.

- Resuming a flow a second time no longer restores children replaced when their parent ran again with `--retry-failed`.

- Retrying a failed team follow-up with `--retry-failed` keeps its messaging tools. If the worker no longer has the required messenger, resume stops before running the follow-up.

- `li schedule list` now reports omitted rows and shows how to reach them. The CLI, machine mode, `schedule.list` and `GET /api/schedules/` support stable pages with a default of 100 and a maximum of 200. API and machine results include the filtered total and a truncation flag.

- PostgreSQL now returns spend by project, agent, and playbook, with unreported
  totals after all reported amounts, including zero.

- On PostgreSQL, a run prune's archive now holds exactly the chain and dispatch links the prune
  clears. Each chunk locks its runs first and locks the child rows it archives without waiting
  for them; a chunk whose transaction fails on a lock timeout, a deadlock or a serialization
  conflict deletes the archive it wrote and is tried again, and after three attempts the prune
  raises `PruneArchiveRetryExhaustedError`.

- A run prune chunk retried after a lock conflict waits 0.25 seconds before its second attempt
  and 1 second before its third, with nothing locked while it waits. One prune pass waits at
  most 10 seconds in all; after that a chunk retries without waiting.

- The generic OpenAI-compatible endpoint (`openai_compatible=True` with `base_url=`) sends the `api_key` it was given; before, an explicit key never reached the `Authorization` header and the first request failed with "API key is required". `EndpointConfig.update` now resolves the key again whenever `api_key` or `api_key_env` changes.

- The generic OpenAI-compatible endpoint posts to `chat/completions` when the endpoint is unset or `"chat"` (iModel's default), instead of `<base_url>/chat`. Any other endpoint name is kept as the path. A server that really serves `<base_url>/chat` keeps that path through an explicit `Endpoint(EndpointConfig(..., endpoint="chat"))` passed as `iModel(endpoint=...)`.

- `flow(session, graph, branch=...)` now starts each dependent operation from a copy of
  the Branch it was given, the Branch its root operations run on. Before, dependents
  started from a copy of `session.default_branch` whenever `branch=` named another Branch.

- An adapter registered under the `lionagi_async_pg` key, on `Node` or on a
  subclass, is no longer replaced by the built-in one the first time the key
  is used.

- A `Node` subclass that holds async adapters of its own gets the built-in
  PostgreSQL adapter in its own registry the first time it uses the
  `lionagi_async_pg` key. Before, the adapter went to `Node` only, and the
  subclass failed with `AdapterNotFoundError` on every use of the key.

- `gemini_code` and `gemini-cli` requests for the Gemini Neon, Carbon and
  Hydrogen families are sent under the display names agy now serves, "Gemini
  Neon (High)" and so on, instead of the former "Gemini 4 Neon (High)", which
  agy refuses. `gemini-4-neon`, `neon` and the other short names resolve to
  the current names, and a model recorded under a former family name is sent
  under the current name at the same tier. Gemini Helium is added, with the
  short names `gemini-helium` and `helium`.

- The agy model probe reads a complete, successful model listing even when
  agy also writes to its standard error, so a model's availability is
  reported instead of left unknown.

- Gemini Helium names, `gemini-helium` and "Gemini Helium (High)" among them,
  read the same 1,048,576-token context window as the other Gemini families.

- `python -m lionagi.migration convert` writes each copy and its record with the original
  file's read, write and execute bits instead of 0600, never broader than the original's while
  they are written, and refuses a JSON file in which an object repeats a
  key rather than keeping only the last value.

### Security

- A resumed Claude Code agent gets an agent profile's `allow_read` exemption only when the
  resume names that profile with `-a`. Before, the profile named in the sandbox policy stored
  with the branch chose the exemption, so an edited branch file could pick another profile's.
  A resume that names no profile, or a different one, keeps the stored deny lists, applies no
  stored exemption, and logs a warning naming the `-a` flag that keeps it.

- The response cache's digests of credential headers and call keywords are now HMAC-SHA256 under
  a random key of each process's own, forked workers included, instead of a plain SHA-256. Cache
  keys no longer let anyone who can read them test guessed secrets offline. The cache is in-memory
  with a 300-second ttl by default, so a new key after a restart only costs a cache miss; with a
  cache backend shared between processes, credential-keyed requests are cached per process.

- A write-capable run's khive servers now start on a copy of its per-run actor config kept in
  the run's job directory, with the actor pinned, so a child that rewrites the config in its own
  tree, or writes a `khive.toml` there, through a shell command no longer changes who a server
  started after that signs as. The copy is read-only and used only while its bytes match the
  digest taken at submit, so a copy rewritten to keep the actor and widen its namespaces is
  refused. `job.status` reports `child_actor_config_copy`, and once the run ends,
  `child_actor_config_check` says whether either file differs from what was minted.

- `json_loads`, `fuzzy_json` and `extract_json`, and the read-backs in `Element.to_dict`,
  `HashableModel.to_dict` and `json_dumps(as_loaded=True)`, decode with the standard
  library's `json` parser instead of orjson, whose `loads` has advisories with no fixed release. They still
  refuse `NaN`, `Infinity` and numbers that overflow a double, read integers outside the
  64-bit range as floats, refuse unpaired surrogates, and raise the same `JSONDecodeError`
  class; error messages now come from the standard parser.

- Every khive server a child agent starts, not only those of a write-capable run, is now given
  `--config` naming a private read-only copy of the khive config it would have found from its
  working directory, beside `--actor`. A `khive.toml` or `.khive/config.toml` the child writes
  in its own tree after launch is no longer read by a server it starts, so the child cannot
  widen the namespaces it reads or turn off `require_attributed`. When the config the server
  would read leaves `require_attributed` unset and another config on the discovery path sets
  it, the copy sets it too. A config that cannot be read or parsed refuses the launch instead
  of falling back to discovery.

- The copies are read-only files named by their digest in `khive-configs` under the lionagi
  home, a directory only its owner can open and Claude Code children may not edit. A child
  under the macOS sandbox whose writable roots would hold that directory, or lie inside it, is
  refused. The one exception is a lionagi home under the temporary directory, which the child
  may write: nothing in `khive-configs` can then be written, removed, renamed or linked, and the
  directories between it and the temporary directory cannot be removed or renamed, so the
  directory cannot be moved away and made again. Codex children run in Codex's own sandbox,
  which this does not cover. They are kept after the configuring
  process exits, so a server started or restarted later in the run still finds its copy. A
  child running unsandboxed as the same user can still rewrite one; the next server configured
  from that config writes it back.

- The khive config minted for a write-capable child now sets `require_attributed` when any
  config the submitting directory's khive server would consult sets it, not only when the
  submitting directory's own config does. Before, a project `khive.toml` or a home config that
  required attribution was lost in the child's config. A config on that path that cannot be
  read or parsed refuses the mint, unless a config read before it already requires
  attribution, and an earlier mint without the setting is written again.

- A sandboxed Claude Code child is now denied a directory link on the way to the configuration
  later runs load from the lionagi home, such as a linked parent directory of a hook, when the
  link sits in a directory the child may write (its working directory or a writable root).
  Before, the child could replace such a link and redirect what a later run loads. The link is
  denied by its own entry, so its target becomes read-only to the child and the rest of the
  working directory stays writable. A link whose target is, or holds, the working directory, a
  writable root or the home directory cannot be denied this way, because that would make the
  directory read-only, so a sandboxed launch that meets one is refused.

- Behaviour change: a sandboxed Claude Code launch is refused when a directory link on the way to the configuration later runs load from the lionagi home sits in a directory the child may write and leads to the working directory, a writable root or the home directory, or to a directory holding one of them. Such a link cannot be denied without making that directory read-only to the child, and before, the child was started with a warning and could replace the link to redirect what a later run loads. The error names the link and its target and says how to fix it: move the link out of the working directory and the writable directories, or point it at a directory that holds none of them. Runs without the sandbox are unchanged.

- A scheduled `command` action and a queued run resume start without the Studio daemon's `LIONAGI_STUDIO_AUTH_TOKEN` and without any `LIONAGI_REMOTE_*` token, so neither is handed a credential for a daemon's write routes.

## [1.4.0] - 2026-12-07

### Added

- When the codex CLI reports that a turn of a `li agent` run was not given its whole prompt, the
  run records the CLI's sentence in `run.json` as `input_incomplete`, and the `--notify` notice
  carries the same key when the run recorded it. A run whose prompt reached the CLI whole
  carries no key.

- `ReviewEngine.run`, `CodingEngine.run` and `li engine run review|coding` take a stage
  checkpoint (`--checkpoint PATH`). Completed stages are saved to it, and a run that stops
  partway resumes from them instead of starting again. A coding resume is refused when the
  workspace moved since the stage it reuses. See ADR-0034 Amendment 5.

- An agent profile may declare `read_roots: [path, ...]`. A run on an API model with
  `api_tools: write` then reads only under its working directory, its other writable roots,
  those paths and the system set; denied paths stay denied inside a root. Every other route,
  and a run with the child sandbox switched off, is refused before it starts, with the reason.
  A launch with read roots needs a passing read probe record for each volume it reads, and
  refuses a temporary directory that other users can write to (`/tmp` among them) or that is or
  holds the home directory. See ADR-0041 Amendment 14.

- `Engine` takes a `pack` (a `Pack` or the path of a pack file) and applies each role's model,
  effort, default modes and policy text from it to the agents the engine makes. A call's or the
  engine's own model and effort still win; a stage that names its own modes keeps them.

- An engine given a pack refuses a role the pack has no entry for before any agent is made, and
  refuses a pack whose settings are not text, name an unknown mode or pair conflicting modes.

- Review and coding checkpoints record the pack's settings for their roles, so resuming under a
  changed pack is refused; a checkpoint written without a pack keeps its digest.

- `KhiveInjectionPolicy.graph` (`GraphPolicy`, off by default) adds to the injected khive
  context the notes that annotate named anchor entities, that no other note supersedes and whose
  record is active, newest first among the notes read and at most `graph.limit` of them.
  Candidates are taken from the anchors in turn, the block's header names the anchors whose
  notes are shown, and the block sits inside the same untrusted-context wrapper as recall. A
  refused or unreadable answer renders `# khive graph unavailable` and sets
  `degradation_reason`; a transport failure of the graph read does the same and keeps the recall
  and compose blocks. A profile turns the read on with
  `khive_injection: {graph: {enabled: true, anchors: [...]}}`.

- An agent profile takes `read_only: true`, which keeps its child from writing its working
  directory. A Gemini CLI run under lionagi's macOS sandbox gets writable roots without the
  working directory and the include directories, and `run.json` records both lists under
  `read_only`. A route that cannot hold the key refuses the profile and says why: `li agent` on
  another provider, on a host without `/usr/bin/sandbox-exec` or with the child sandbox
  switched off, before the run directory exists; the orchestrator of a flow, fan-out or play at
  launch and its workers when they are built; and an engine stage when its agent is built.

- `MessageManager.remove_messages()` removes the named messages from a branch's history, all
  of them or none. The system message and a message not in the history are refused and leave
  it unchanged; a branch's curated view drops the removed messages too.

- An agent profile can list `account_fallback: [name, ...]` beside `account`. When the first
  turn of a new `li agent` run is refused for quota before any reply, the run moves to the next
  account in that list with a fresh provider session, prints one line per move and a last line
  naming every account tried. An `account` given by flag or MCP argument pins the run; a resumed
  run, a worker and the orchestrator do not move.

- The run record lists each attempt under `account_attempts` and names the account the run ended
  on, and the MCP `account.list` verb credits each refused attempt's limit to its account.

- A profile whose provider cannot move between accounts, or whose fallback list names an account
  that does not resolve, is refused at launch with the profile file, the key and the reason.

- A written flow graph can run a host-approved command as a node. Its argv must equal an
  entry of `flow_commands` in the user settings file; the plan records that entry with the
  executable's resolved path and digest, and every launch checks both again and refuses a
  command that changed or was withdrawn. A graph with an unapproved command is refused at
  submit, from the command line and over MCP alike. The command runs under its resolved path,
  never the name of a link.

- A command node runs under a Seatbelt policy (other hosts refuse command nodes) that lets it
  write only its workspace, its own output directory and a scratch directory, with no network
  unless its entry allows it, a fresh `HOME` and `TMPDIR`, and an input file holding its
  predecessors' results. Its result keeps the exit code or signal and the last 65,536 bytes of
  each stream, and counts the bytes it cut.

- A command past its deadline, or cancelled with its run, has its whole process group ended. A
  resume ends the recorded group of a command it finds still running when the leader can be
  identified and records the command `uncertain`; `--retry-failed` reopens it only once no live
  process holds that group. A resume without `--retry-failed` names each node that did not
  complete under the status it ended with.

- Version 2 written graphs run flow nodes: a flow node runs another graph file once with its
  `inputs` or once per item, items may need other items, and a report node gives each item's
  outcome. Each item works in its own owner-only workspace, kept across a resume. A graph that
  expands past the size limit is refused with the multiplication shown.

- Version 2 written graph flow nodes take a `seed`: a directory listed once when the graph is
  checked and copied into each item's workspace before the item's first node runs. A seed that
  holds anything but directories and single-link regular files, or whose size times its item
  workspaces passes `max_seed_total_bytes` in the global settings, is refused at submit. A seed
  that changed since it was listed fails its items with `seed.changed`.

- What a version 2 node leaves in its output directory is copied into the run's artifact store
  when the node ends, up to 1,024 files and 256 MiB per item, or per node outside any item. A
  directory holding a subdirectory, a link or a special file ends the node with
  `artifact.collection`; files past a limit end it with `artifact.limit` and an incomplete list.

- Each item of a flow node has a row in the checkpoint and in `child-flows.json` from the start
  of the run, and one terminal event per execution in the run's outbox. Events are not delivered
  yet: each records whether the run has a notifier. A resume adds no event for an item that had
  already finished.

- The item events of a version 2 written graph's flow nodes are sent through the run's notifier
  when it is an exec adapter: one adapter process per event, the events of one node at the same
  time, up to three attempts each. Each item's checkpoint row records whether its event was
  delivered, failed, not sent (the notifier is a python adapter) or is still pending, and a
  failed delivery changes no item or node status. A resume sends every event not yet delivered
  before any node runs.

- A version 2 flow node can carry `remediate` (`flow`, `max_attempts`, optional
  `reject_exit_codes`): for each item it runs the checked file, and while the check's output
  command exits with a listed code and attempts remain, the repair file and the check again, in
  the item's workspace. Each repair receives its attempt and the rejecting check's result. The
  item's row reports how the loop ended (`loop.exhausted` when every check rejected) with a
  trace of every phase. `--retry-failed` reruns a check that ended in error and does not reopen
  a loop that is final.

- A gate operation can name the reason code its dependents are skipped under
  (`gate_reason_code`); a node restored skipped by a gate keeps the code it recorded.

- Agent profiles take `completion_status: true` (off by default). The run's system prompt then
  asks the model to end its final message with `Completion: done` or `Completion: incomplete`.
  When the last line reads `Completion: incomplete`, `li agent` ends the run `failed` with the
  reason `run.failed.ended_incomplete` and exits 1; a final message without the line counts as
  done. Profiles without the key are neither asked nor checked.

### Changed

- `li agent` asks a CLI provider's signed-in account for its model list before a new run
  starts, and refuses a model that list, fetched during the check, does not name, naming the
  model and the account. Where no list can be trusted (no sign-in, a list answered from the
  CLI's bundled copy, a model sent to another model provider, a listing that fails, or a CLI
  with no listing command), the run goes ahead and the launch says the model was not verified.

- A state store whose file cannot be read from its URL now logs a warning, once per store
  and with credentials masked, that its connections share one log-index lock with every
  other such store. Only the errors SQLAlchemy raises for such a URL fall back to that
  shared lock; any other error while reading the URL now propagates.

- The model availability check before a new `li agent` run reports `available`, `unavailable`
  or `unknown`, and the run records the answer in `run.json` as `model_availability`
  (`model`, `availability`, `reason`). The `--notify` notice of a `li agent` run carries the
  same key when the run recorded it. A resumed run and an API model run carry no key.

- `li profile show --check-availability` checks a codex profile's model against the account
  or codex home the profile runs in, resolves a model named by a codex config profile, and
  prints the reason with the answer.

- Model availability checks of one codex home, by `li agent` and by
  `li profile show --check-availability`, run one `codex debug models` at a time and share its
  answer for 60 seconds from the end of the check that made it. A listing that stalls costs one
  timeout per home and interval instead of one per run, and a shared answer without a list stays
  `unknown`: only a list can refuse a model. An answer taken from an earlier check says in its
  `reason` how many seconds earlier the list was fetched. The shared answers are kept under
  `LIONAGI_HOME/model-lists`, readable by their owner only, and an answer that someone else could
  have written, or that is reached through a link, is not used.

- The check reads the model cache's `fetched_at` to the microsecond and compares it with the
  exact time the check began, so a cache written earlier in the same second no longer counts as
  fetched by the check.

- `li agent` and `li profile show --check-availability` take the settings the codex model check
  reads from one list, so for a model that names a codex config profile and a run handed no MCP
  servers both ask about the same model with the same settings.

- The help for `li profile show --check-availability` and the CLI reference now say a codex
  model is checked as for a run handed no MCP servers. A run's MCP servers come from how it is
  launched, and a server that carries `env` or `http_headers` makes the run select a codex
  profile of its own, which can change the answer. A codex config profile that cannot be read is
  still `unknown` with its reason.

- An operation graph in which an operation sets `inherit_context` and names a branch other than
  its primary dependency's now raises `OperationError` before any operation runs, naming each
  such operation, its branch and the primary dependency's. Before, the operation ran on its own
  branch without the conversation it asked to inherit. A primary dependency that names no branch
  counts as another branch. Leave the operation's branch unset to run on a clone that inherits
  the conversation, or give it the primary dependency's branch to share it. An operation with no
  primary dependency has nothing to inherit and is not affected.

- A reactive flow now refuses an operation added to a running graph, by a spawn request or by
  `inject()`, that asks to inherit conversation (`inherit_context`). Nothing could give such an
  operation that conversation, so it ran on a fresh branch while it appeared to inherit. The
  refusal is logged and recorded in `dropped_spawns` with the reason `inherit_context`. See
  ADR-0023 Amendment 3.

- The macOS read probe record (`python -m lionhub.tools.seatbelt_read_probe`) now names the
  workspace its arms ran in. Records written by earlier versions are refused at a launch with
  read roots; run the probe again on each volume.

- The read probe and the launch check that compares a record's digest now build the measured
  policy through one function, so a change to one can no longer leave every real record failing
  its comparison.

- Every route that cannot hold an agent profile's `read_roots` now refuses with the same wording
  and the same remedy. `li agent` and the agent factory check that the child sandbox is on
  before anything else, so building an API-model `li agent` run from such a profile now also
  refuses while the child sandbox is switched off. An engine stage refuses such a profile
  whatever the sandbox setting.

- A role's effort now resolves in the same order as its model, for flow workers and for
  engine agents given a pack: an explicit override, then the selected pack's value for the
  role, then the agent profile's. A profile's effort no longer outranks the pack's. An
  effort suffix on a model (`provider/model-low`) ranks with the source that supplied that
  model, below that source's own `effort`, and the suffix on a model that a higher source
  replaced is not used. The warning for a role set by both a pack and a profile names, for
  model and for effort, the source used and each source it outranked, and a flow worker's
  effort guidance names the effort it runs at.

- An agent node of a version 2 graph now works in its scope's workspace with its `output_dir`
  writable beside it, so a file written by relative path stays in the workspace. A worker that
  can write only its working directory is refused at submit.

- A flow node's seed listing is kept in each run's directory, a resume included, as
  `seed-listings/<sha256>.json`, and the checkpoint carries only the seed's path and digest. A
  resume reads the listing from the run it resumes and is refused when it is missing or differs.

- A profile's `completion_status` is checked by `li agent` alone, and the other runners now say
  so. A flow, fan-out or play warns once per run per profile that the key has no effect there, as
  it does for `completion_marker`; an engine stage logs the same once per role; and a saved
  workflow refuses a worker profile that sets it. A flow still completes a node whose final
  message ends with `Completion: incomplete`.

- `LionAGIMockFactory.create_api_calling_mock` builds its default endpoint config without request
  options, so `endpoint.config.request_options` is `None` on that default mock. Its payload and
  canned response are unchanged.

### Deprecated

- `lionagi.service.connections._chat_schemas` moved to `lionhub.providers._chat_schemas`, so the
  request model the OpenAI-compatible chat endpoints share, and the OpenAI model lists, live with
  the providers that use them. The old path keeps working, with a `DeprecationWarning`, until it
  is removed in 2.0.0.

- `lionagi.providers.openai._chat_schemas`, the older path of the same module, now resolves to
  `lionhub.providers._chat_schemas` in one step. It is also removed in 2.0.0.

### Fixed

- A leg host no longer lists its whole blob store to check for room before each upload and
  each kept output; it keeps a running total of the bytes the store holds. Unused blobs are
  swept at most once a minute, instead of before every upload and every launch, and a sweep
  never removes an upload that is still arriving.

- On Linux and macOS the completion marker check now opens the working directory before it
  resolves the marker path and walks from that descriptor, so a directory put at the working
  directory's path, or above it, after that open is never read.

- Studio waits longer between statistics requests for an open live session when the previous
  request was slow, so one open view keeps the server busy at most a tenth of the time for
  replies up to 3 seconds, and never waits more than 30 seconds. Fast replies still refresh at
  most once a second.

- `li agent` refuses a completion marker whose file or text holds a control, format or
  surrogate character or a line or paragraph separator, as it already refuses such a
  correlation id. Before, an escape sequence, a bidi override or a zero-width character in a
  profile's or a flag's marker reached the terminal, the log and the continuation prompt.

- A connection waiting on one SQLite store's busy timeout no longer holds up connections to
  other stores in the same process: the lock taken while a connection may first read a
  store's write-ahead log index is now one per store file.

- A prompt sent on standard input to a CLI that stopped reading it early is no longer lost
  without a trace. The write now waits until every byte is in the child's pipe and keeps a
  broken pipe or reset instead of dropping it, and an empty turn's failure says first that the
  CLI did not receive the whole prompt. A remainder small enough to fit in the pipe buffer
  itself still cannot be detected.

- A coding engine run resumed from its stage checkpoint (`--checkpoint PATH`) now continues
  from the last tested change and spends only the fix rounds that remain. Before, a run
  stopped after a test run or a fix round could not resume, because the workspace no longer
  matched the saved change. A temporary file the checkpoint's rewrite leaves beside it after a
  hard stop no longer blocks a resume. See ADR-0034 Amendment 5.

- A coding run resumed from a checkpoint now compares a tracked workspace file named like the
  checkpoint's temporary file (`.<checkpoint>.<random>.tmp` beside it) instead of skipping it.
  Only an untracked file of that shape is skipped, as one a stopped rewrite left behind. See
  ADR-0034.

- `create_agent(agent_env=...)` now carries the overlay to a gemini-cli agent's child process,
  as it does for codex and claude_code; before, a gemini-cli model refused it as an endpoint
  that takes no environment. The overlay stays out of the saved endpoint configuration. An
  overlay that sets `HOME` is refused for gemini-cli, since the sandbox opens the CLI's state
  directories under this process's home.

- A hook whose trust hash, as recorded in the codex home, differs from the hash lionagi
  computes for it now reads `modified` rather than `unconfirmed`: the computation has been
  checked against hashes the CLI wrote. `CodexCodeRequest.require_hooks` and a profile's
  `require_hooks: true` refuse such a hook as modified.

- A review or coding engine run with a checkpoint no longer saves a stage unit after a
  setting the checkpoint records (the engine's model, effort, pack and the rest) changes
  during the run. The run reports `checkpoint_inputs_changed` naming each changed setting,
  goes on, and saves no further unit.

- A declared or quick-created schedule records the project and member name it was declared
  under, the schedule listing serves both, and `?project=` now lists the declared schedules of
  that project.

- A `[claude_code.<name>]` table in `accounts.toml` that holds only `max_concurrent` (the cap
  for the token file of the same name) no longer refuses every sandboxed Claude Code launch. The
  list of sign-in files a sandboxed child may not read now skips that table and keeps the token
  file; a cap table with no token file, and a full table beside a token file, are read as
  before.

- A flow that exits cleanly while one of its child sessions is still running resolves its
  invocation `completed_empty` (`run.completed_empty.no_evidence`), as the scheduler does for
  its leader, instead of `completed`. A failing exit still resolves `failed`.

- A resume no longer requires an artifact directory for an operation that keeps none.

- Loading the chat request schemas no longer installs a process-wide
  warnings filter that hid every `UserWarning` raised from pydantic for the rest of the program.

- `load_pydantic_model_from_schema` gives a property named like a `BaseModel` attribute (such as
  `schema` or `json`) a field name ending in `_` and keeps the property name as its alias, so the
  rebuilt model no longer shadows the attribute and validation and by-alias dumps keep the
  property name. An endpoint whose `request_options` is such a schema keeps the property in
  the request payload under its own name.

- A `ScheduleSet` member whose project and member name join to the stored name of a row
  declared from a different project and name (project `a/b` with member `c` and project `a` with
  member `b/c`, or a project named `global` and a global set) is refused before any write, and
  the error names both. `--adopt` no longer takes such a row, and `li schedule create` names both
  in its refusal.

- A relative `LIONAGI_HOME` is refused with `LionagiHomeNotAbsoluteError` (a
  `SettingsLocationError`) instead of reading the user settings file from whichever directory a
  process starts in. Settings reads and writes, the secret lookup, the plugin trust gate and the
  command environment all refuse; a leading `~` still expands.

- An agent profile block that is hidden by text on its opening `---` line, or that follows
  prompt text, is refused when it sets `deny_read`, `read_roots` or `read_only` as a flow
  mapping key, an explicit `?` key or a tagged key, as it already was for a plain `key:` line.
  Such a profile used to launch with the limit ignored.

- Studio's workflow run route now validates a stored workflow spec before compiling it, as
  check-run does, whether or not the request carries `expected_spec`. A stored definition with a
  string, missing or unknown `version`, or with no executable node, is refused with a 422 instead
  of running. A per-node validation refusal names its node on both routes.

- Studio's run detail no longer shows a run's `RunEnd` event in the success tone. `RunEnd` means
  the model call returned, and a run can still end failed after it. The `session.end` hook row now
  takes the tone of the status the run ended with.

- A relative `LIONAGI_HOME` is refused with `LionagiHomeRelativeError` (a `ConfigurationError`)
  wherever a launch reads a sandbox probe record, instead of reading the records from a directory
  under whichever directory the process starts in. The claude, codex and seatbelt probe records
  are covered; a leading `~` still expands. `lionagi._paths.checked_lionagi_home` is the check.
  The settings refusal for a relative home, `LionagiHomeNotAbsoluteError`, is now also a
  `LionagiHomeRelativeError`, so one `except` catches a relative home whichever state refused it.

- A relative `LIONAGI_HOME` is now also refused with `LionagiHomeRelativeError` by the
  subscription accounts directory (`<LIONAGI_HOME>/logins` and a `LIONAGI_LOGINS_DIR` line in
  `<LIONAGI_HOME>/.env`), the subagent admission leases, each claude, codex and seatbelt probe's
  default scratch directory, and the run files, loaded configuration and `.env` the child sandbox
  protects. These paths resolved against the working directory before, so a checkout could supply
  login accounts or split the subagent caps. An accounts directory named by `LIONAGI_LOGINS_DIR` in
  the process environment does not read the home; an absolute home or a leading `~` behaves as
  before.

- Applying a global ScheduleSet and a project-scoped ScheduleSet that carry the same metadata
  `project` and `name` no longer disables the other set's schedules. The two share one owner value,
  so the plan now reads the scope that declared each row under it and refuses, with an `ERROR`
  naming both sets and zero writes, when a row of the other scope is there. A row written before
  member names were recorded is placed by the start of its name. Give one of the two sets its own
  `metadata.name` to apply both.

- For a project named `global`, whose two scopes give the same row names, a member the set declares
  plans as before, and an enabled member left out of the set is refused instead of disabled, because
  the row could belong to the other scope's set. Declare it with `enabled: false` to stop it. A
  member left out that is already disabled plans as before.

- A relative `LIONAGI_HOME` is refused with `LionagiHomeRelativeError` where the default state
  store, the last-branch pointer and the teams directory are used, instead of resolving them
  against whichever directory the process starts in. Each is read from the home when it is used:
  `lionhub.state.db.default_db_path()` and `lionhub.serve.cli.team.teams_root()` are the new
  accessors, and a codex team worker is granted the teams directory of the home read at launch.
  A value set on `DEFAULT_DB_PATH` or `TEAMS_DIR` is still used as it is.

- `load_project_settings_layer` now refuses an untrusted project `.lionagi` directory in a run the
  MCP server started, as `load_settings` already did: both readers take the project settings file
  through one check, and either raises `UntrustedLionagiDirError` there. Outside such a run nothing
  changes. The `child_sandbox` warning in a project settings file leaves a refused file to the
  settings loader and never raises.

- A terminal notice checks every value it puts into the delivery command's argv. A target or
  sender taken from the environment fallbacks gets the same check as a submitted `notify_seat`,
  and the check now bounds the length at 256 characters. When a value the template names is not one
  plain argument, nothing runs and the result names the placeholder.

- `li session start` on a state store that has no interactive sessions table is refused with an
  `unavailable` error naming the table, before any terminal slot is taken or anything is launched.
  It used to fail with a raw database error.

- `li o flow --resume` refuses, before any worker starts, when the artifact directory of an operation an earlier run completed was changed since: a file there changed, added or removed, the response file the run wrote changed or removed, or a response file there that the run did not record writing. The refusal names the operation and the directory. Checkpoints written before this record no digest; their operations are not checked and the resume names them once.

- Two Codex interactive sessions can no longer record the same thread on a PostgreSQL store: a partial unique index on Codex threads refuses the later claim, and a store that already holds such rows still opens and names them in a warning.

- `li session end` can now stop a session's program when its launcher was killed after starting the program but before recording its pid; such a session was previously closed as found dead while its program kept running.

- A remote run's `run.json` now carries the status its invocation row holds: a row another path had already closed no longer leaves a `run.json` reading `completed`, and a row that holds no terminal status leaves its `run.json` open.

- A schedule's `max_runs`, `interval_sec` and `poll_interval_sec` are refused above 2**31-1, the largest value their columns hold on PostgreSQL, instead of failing at the store; update now validates `poll_interval_sec` too.

### Security

- Model availability checks share a codex model list only through a `LIONAGI_HOME/model-lists`
  directory of the current user's that is not a link and that no one else may read, write or
  enter. Otherwise each check lists on its own, so a directory that already has group or other
  permissions stops sharing until it is removed.

- A shared answer that someone else may read or write is no longer used, and an answer is opened
  without waiting, so a FIFO put in its place cannot stall the check. A failure reason longer
  than the 2,000 characters a reader accepts is cut to that length when it is written, so it is
  still shared.

- A model availability check opens the shared `LIONAGI_HOME/model-lists` directory once,
  refusing it when that name is itself a link, checks it as opened, and reaches the lock, the
  shared answer and its temporary file through that open directory. Renaming or replacing the
  directory after the check no longer moves where the check reads or writes.

- The lock is used only when it is a regular file of the current user's that no one else may
  read or write. Otherwise, and where files cannot be opened relative to an open directory, each
  check lists on its own, so a lock that already has group or other permissions stops sharing
  until it is removed.

- Files a flow or fanout run writes into a directory its workers can write (each node's
  response file, the worker and synthesis files, the graph image and the background log) are
  now created as new owner-only files and renamed over their names. A link or a FIFO a worker
  left under the name is replaced, never written through or opened. A response file that cannot
  be put in place is logged and the run goes on.

- A flow or fanout run is refused at setup when its project directory or its `--save`
  directory is the directory every run's state is kept in, or holds it, since the run's
  workers can write both. A `LIONAGI_HOME` inside the project directory must now sit outside
  it.

- A flow node's output directory is made and opened one segment of its id at a time without
  following a link, and each segment is owner-only. A segment replaced with a link or a file
  is refused, and the node's response file is written through the open directory, never by
  path.

## [1.3.0] - 2026-12-04

### Added

- `li doctor` reports the codex sandbox probe record of the codex binary a launch would run. A record that is missing, of another format or made for other bytes is a warning, because every codex launch under the child sandbox is refused at spawn until `python -m lionhub.providers.openai.codex_sandbox_probe` writes one. For a present record it names each kind of launch the record refuses (a run with the network off, a heavy run whose codex config sets `network_access` on, a run with a scratch directory, a read-only run with a scratch directory) and the probe arms it lacks, read the way a launch reads them. It also lists record files of other formats for the same binary. Nothing is probed: the only process it starts is `codex --version`, which a launch also runs to find the record.

- `li stats host` and the MCP read verb `stats.host` report the 1, 5 and 15 minute load
  averages and, on macOS, the kernel's memory pressure level (normal, warning or critical) of
  the machine they run on. Both are read in process, so the command starts no other process.
  A figure that cannot be read says why (`unsupported_platform`, `unreadable` or
  `unrecognized`) instead of reporting a value.

- A GitHub-triggered schedule takes `"once_per_head": true` in its `github_filter` to run at
  most once per pull request head commit. A comment, label or title edit moves the PR's
  `updated_at` and used to fire the action again on a commit it had already run on; with the
  key set, only a head the schedule has not run on fires. A run that started and then failed
  counts; a run refused before its process started does not. The match reads run history, so
  a head whose runs were pruned by retention (`LIONAGI_STUDIO_PRUNE_KEEP_DAYS`) can fire
  again. The key is refused together with `"event": "pr_merged"`.

- `li stats accounts` and the MCP read verb `stats.accounts` show each declared subscription
  account's usage windows as its provider last reported them. For Codex this is the newest
  `token_count` record in the account's rollouts, with each window named by its length in
  minutes; for Claude Code it is the stream's `rate_limit_event`, which an agent run now records
  in its `run.json` as `rate_limit`. No provider is asked and no other process is started. An
  account with no report, an unreadable one or one in an unknown shape says which instead of
  reporting a value.

- A GitHub-triggered schedule with `"once_per_head": true` takes `"result_dir"` (an absolute
  path) in its `github_filter` to keep each run's outcome as a file at
  `<result_dir>/<owner>/<repo>/pr-<number>/<head_sha>.md`. The scheduler writes it after the
  run ends: a header naming the repository, pull request, head, run, status and whether the
  body was cut, then the last 1 MiB of the action's standard output when the run completed. A
  run that started and did not complete gets the header alone, and a run refused before it
  started writes nothing. The file is replaced atomically, so a reader never sees a partial
  file.

- `li hooks run <event> --harness claude|codex` answers a Claude Code or Codex hook event from the
  `hooks_external` registry (ADR-0048 Amendment 3). Entries run one at a time, global then project,
  and the harness gets one answer for all of them: the first refusal ends the chain, `PreToolUse`
  exits only 0 or 2, `--deadline` bounds the dispatch, and each entry learns its context window
  from `LIONAGI_HOOK_WINDOW` and `LIONAGI_HOOK_FIRST_IN_WINDOW`. An imported entry not approved
  with `li hooks trust` refuses on `PreToolUse` and `UserPromptSubmit`, and `li hooks import`
  rejects a hook whose command is `li hooks run`.

- `li hooks trust --project` records the project's `.lionagi/settings.yaml` by resolved path and
  SHA-256. Without that record, or after the file changes, `li hooks run` leaves the project layer
  out and says so.

- `hooks_external` entries take `direction: agent|harness|both` and `on_failure: allow|block`, and
  `parse_external_hooks` returns both keys. An entry for an event lionagi has no hook point for
  loads when it declares `direction: harness`.

- `li session start NAME -a PROFILE` runs Claude Code or Codex interactively in the current
  terminal under a name, on the profile's account, holding that account's concurrency slot
  while it runs. `li session list`, `show`, `end` and `resume` list, stop and relaunch named
  sessions, `resume` optionally on another account; `li monitor` shows the live ones. The
  MCP server offers `session.list`, `session.show` and `session.end`. Sessions are recorded
  in a new `interactive_sessions` table in the state store (ADR-0143). A session's program
  ended by signal N makes `start` and `resume` exit with 128 + N.

- A GitHub-triggered schedule with `result_dir` takes `"notify": "<target>"` in its
  `github_filter`. Once a head's result file is written, the scheduler hands the target to the
  delivery command terminal notices use (the schedule's `notify_command`, else
  `notify.on_terminal`), with the repository, pull request, head, run id, status and file path
  as JSON on standard input. The run's new `notice` field records whether the notice went out
  and why not; a notice that does not go out never changes the run's outcome.

- A GitHub-triggered schedule with `notify` takes `"result_within": "<duration>"` in its
  `github_filter`: a whole number with `s`, `m`, `h` or `d`, at most `30d`. When an open pull
  request's head has gone that long since a poll first saw it without a result file naming
  `completed`, the scheduler sends one alert through the same delivery command, with the
  status `result_missing` and a `case` of `none` (no file) or `failed` (another status). A pull
  request that was closed or moved to a new head is not alerted about, and a new head starts
  its own clock. The alert goes out at most once per head within the run retention period.

- `li remote run --input LOCAL PATH` hands a remote leg a file, placed read-only at `PATH` in its
  worktree. The file is uploaded once to the leg host under its SHA-256, and a later run naming
  the same content sends nothing. A leg host keeps uploads in `~/.lionagi/leg_blobs`, limited by
  `LIONAGI_STUDIO_LEG_HOST_MAX_BLOB_BYTES` (default 64 MiB) and
  `LIONAGI_STUDIO_LEG_HOST_MAX_STORE_BYTES` (default 4 GiB). It refuses an input path with a part
  named `.git`, `.lionagi`, `.mcp.json` or `.claude` in any case, and fails the leg when an input
  would replace a file the checkout has or pass through a symbolic link the checkout carries.

- `li remote run --output PATH` brings back the file a remote leg leaves at `PATH` in its
  worktree. Once every process in the leg's process group has ended, and before the worktree is
  removed, the leg host keeps each named file in its blob store by SHA-256 and lists it in the result's
  `outputs`; `li remote run` downloads it into `--output-dir` (by default
  the local run's artifacts directory), checks its size and digest, never overwrites a file, and
  exits non-zero when an output was not brought back. The host refuses a symbolic link, a
  non-regular file, a file with more than one link and a file on another device, and records why
  for each path. `GET /api/leg-blobs/{sha256}` serves a stored blob.

- `li remote run` records each remote run on the caller's machine: a local run listed by `li runs`
  (its `run.json` has kind `remote`) and a state database row with skill `remote` listed by
  `li monitor`. Both read running until the remote reports the run ended. `li kill` on the row
  cancels the remote run and closes the row once the remote reports it ended, or exits non-zero
  and leaves the row running when it could not be stopped. A row whose `li remote run` has died is
  closed by the next `li remote` command for that remote, from the remote's own record.

- `li agent` takes a completion marker: `--completion-file`, `--completion-marker` and
  `--max-continuations`, or a profile's `completion_marker`. While the file still holds the
  text when a turn ends, the run takes another turn on the same branch, up to the limit, and
  then ends `completed_empty` with the reason `run.completed_empty.marker_present`. `run.json`
  records each continuation, and a `--notify` notice carries the final state as
  `completion_marker_state`.

### Changed

- Studio loads a session's message page before its lifetime statistics. Session detail takes
  `stats=deferred`, which returns the newest message window and a link to
  `GET /api/sessions/{id}/stats` for exact message, tool-call and error counts with bounded
  error and file samples. A request without `stats`, or with `stats=inline`, returns the same
  response as before.

- A codex child with the network on now runs under codex's managed network proxy while the child sandbox is on. The launch adds `-c features.network_proxy=true`, and the permission profile's network table lets every host through, in full mode, with loopback allowed. Under the proxy the sandbox refuses the child's connects to unix sockets, which a network-on child could otherwise make to a socket inside a denied directory, such as a local daemon's. The child's traffic leaves through the proxy: proxy variables are set in its environment, loopback and the private address ranges are in its `NO_PROXY`, and a connection that bypasses the proxy, such as raw TCP or an ssh git remote, does not reach a public host. A network-on launch that sets `features.network_proxy` another way (a config override, `disable_features`, the user config or the selected codex profile) is refused.

- The codex sandbox probe record moves to format 9. Its network-on runs carry the proxy, and a new arm, `proxy_fetch_network_on`, has the child fetch a public URL through it. When the probe cannot fetch that URL itself the arm is recorded as skipped and refuses nothing, and `li doctor` names it as not measured. A format 8 record admits no launch: run `python -m lionhub.providers.openai.codex_sandbox_probe` again.

- State store schema version 11 adds a `notice` column to schedule runs and an empty
  `schedule_result_heads` table that a later change reads. Run `li state migrate` to upgrade a
  version 10 store. Runs recorded before the migration have no notice.

- A GitHub schedule's result notice now goes out after the run's own records are written, so a
  slow delivery command never holds them up. A run ended by scheduler shutdown records its
  notice as `scheduler_shutdown` and runs no delivery command, so shutdown never waits on one.

- `github_filter.notify` refuses a target that starts with `-`, which the delivery command
  could read as an option.

- `li remote run --output-dir` now defaults to the local run's artifacts directory.

- A GitHub schedule with `result_within` reads a head's result file once: a head found with its
  completed result is marked settled and not checked again. The new `settled_at` column of
  `schedule_result_heads` is added to an existing store on its next writable open; the schema
  version stays 11.

- The `result_within` check reads GitHub at most 10 times per schedule per poll, and a pull
  request GitHub did not answer for waits a minute before it is asked again, twice as long
  after each further failure, up to an hour. The check runs after the poll has released its
  fire slot.

- An open pull request that GitHub returns without a head commit counts as not read, so its
  head's row is no longer dropped as if the pull request had moved on.

- A result notice or alert whose stored target fails the `notify` check is not sent and
  records `notify_target_refused`.

- A leg host writes uploads and collected outputs to its blob store through one shared
  step.

- `li kill` loads the remote-run record only for a remote run's row, no longer each time it
  starts. The skill and actor names of a remote run's row have one definition, shared by the
  scheduler, `li kill` and `li remote`.

- Studio's session statistics read only the action fields they count, in progression order,
  and the page asks for them again at most once per second while a live session grows.

- `li orchestrate flow` and `li orchestrate fanout` warn once per run for each profile that sets
  `completion_marker`, which only `li agent` checks.

- `li play` names `li play` in its warning about a profile's `completion_marker`, where it named
  `li orchestrate flow`.

- Engine stages log a warning once per run for each role whose profile sets `completion_marker`,
  which only `li agent` checks.

- A saved Studio workflow refuses to compile when a node's profile sets `completion_marker`,
  naming the node and the profile.

### Fixed

- A correlation id that holds a lone surrogate, which is what a byte that is not UTF-8
  becomes in a command-line argument, is now refused before the run starts, from
  `--correlation-id`, from an MCP submit's `correlation_id` and by `check_correlation_id`.
  It used to pass that check, and the run could then fail when its arguments, environment
  or notice were written.

- A codex launch with the network on is no longer refused on a host where codex's network
  proxy refuses every local socket. The probe's network-on socket check now passes when the
  child is refused the control socket as well as the denied one, as the network-off check
  already did, and the record names which case it saw. A host whose record failed that check
  runs `python -m lionhub.providers.openai.codex_sandbox_probe` again.

- With `LIONAGI_PROJECT_SEARCH_ROOT` set, a project directory written with a `..` after a link
  is now judged by where it resolves. Before, the `..` was removed as text first, so
  `inside/link/..` counted as `inside` and read the root's settings even when the link led
  outside the root.

- A GitHub-triggered schedule with `"once_per_head": true` no longer passes over a head whose
  only run never started and was later ended as `timed_out` by the stale-run cleanup. Such a run
  did nothing on that head, so the head is offered again on the PR's next change; a run that
  started and then timed out still counts.

- A cancel that lands while a scheduled or remote run's child is being ended no longer leaves a
  process that ignores SIGTERM running. After a normal exit, a deadline or a first cancel, ending
  the child and its process group now runs to its end, SIGKILL after the grace period included,
  and the cancel is raised after it.

- `li remote run --poll` refuses a wait under one second, and one that is not a finite number,
  before it reaches the remote. A poll of 0 read the remote's status in a tight loop, and a
  negative one stopped the run with a traceback at the first wait.

- `li remote` no longer prints or saves a remote's text as it came. Control and format
  characters in a remote's error detail, in a kept output's error and in a run's status are
  written as escapes, so a remote cannot send terminal escape sequences through them, and the
  remote's token, should its text echo it, is replaced with `[token]` in the printed error and
  in the run's `run.json`.

- `li remote cancel`, `status` and `output` send the request asked for before they close the
  rows of earlier runs whose `li remote run` has exited. That sweep starts no read of the remote
  once 5 seconds have passed, and each read is given the time left as its timeout, where a slow
  remote could hold it for 30 seconds per row. Rows it has not read by then are left for the
  next `li remote` command.

- An upload whose digest another upload stored while it was being received keeps the stored
  blob, removes its own copy and reports the blob as already held.

- `li remote` refuses a remote token that holds a space, a control character or a non-ASCII
  character, naming its variable and never its value. Such a token used to reach the request
  header, and the resulting error printed it.

- A queued task that runs longer than its five-minute lease is no longer handed back to the
  queue and run a second time while its worker is alive and its renewals land. The worker
  renews the lease while the run executes, and a renewal never takes back a row the reaper or
  another worker now holds. Renewal stops one lease after the run's execution deadline, so a
  run that never returns still loses its lease and is requeued or failed as before.

- A finished queued task records when it ended, its exit code and its error detail on its row,
  in the same write as its final status. A task the reaper fails after its last lease lapses
  records its end and the reason, with no exit code.

- A remote run's `run.json` is closed in one place. Closing the run's state row writes it, with
  the outputs and error when `li remote run` has them, so a run closed by `li remote run`, by the
  sweep of earlier runs or by `li kill` gets its `run.json` from the same code. `li remote run`
  writes `run.json` itself only for a run that has no row, or whose row could not be closed.

- Opening the state store no longer fails with `database is locked` when several connections
  open a new store file at the same moment. SQLite refuses one of two connections that both switch
  the file to WAL without waiting out the busy timeout; that connection now asks again, and the
  second ask waits like any other statement. Any other error is raised as before.

- The wait before a pull request is read again for `result_within` is forgotten once its
  schedule is deleted, disabled or no longer polls GitHub, instead of staying in the
  scheduler's memory until it restarts.

- A pull request that keeps failing to read for `result_within` stays at the longest wait
  between reads. After about a thousand failures in a row the doubled wait overflowed, and
  the pull request was read on every pass from then on.

- A state store open or write no longer fails with "database is locked" while another
  connection in the same process holds the write lock. A statement that had failed left its
  cursor to the garbage collector, and a collection on the event loop thread then waited on
  the lock of the connection that was waiting, stopping the loop and the writer with it until
  the busy timeout ran out. Such a cursor is now closed on its connection's own thread when
  the statement fails.

- A writable state store connection made while another open in the same process was reading the
  store's write-ahead log could fail every write with "attempt to write a readonly database".

- On Linux and macOS the completion marker check no longer reads a file outside the working
  directory when a parent directory is replaced by a link between the path check and the open; the
  marker then counts as missing.

## [1.2.0] - 2026-12-02

### Added

- The daemon can list durable dispatch rows by status and their latest transition reason. Looking up a dispatch ID returns its delivery state and full transition history.

- Mirrored Claude assistant text records its provider-reported model, including
  model changes within a session. Identified source events can also retain
  reported token counts on their first text fragment.

- Studio's Operator API can store, retrieve and delete conversation-owned image uploads with
  header validation, configurable quotas and automatic expiry for unused files.

- Fixed workflows can opt in to typed inputs, explicit engine input sources and named outputs with spec version 2. Studio preserves these declarations in YAML and TOML.

- Playbooks warn about unresolved prompt arguments and can refuse them with `strict_args: true`.

- `li profile show NAME` and MCP `profile.show` report the resolved Antigravity CLI model. Pass `--check-availability` to the CLI to check the model against the signed-in account.

- Leg-host operators can configure an advisory lock for benchmark windows. The daemon
  returns HTTP 503 before using a launch slot while a benchmark holds the lock.

- A leg host refuses to start when a Codex configuration under the leg's default or registered homes names an MCP server, and a Codex request with an empty MCP grant is refused before spawn unless its final command keeps the server set empty.

- Studio Library lists saved workflows in All and Workflows. Open a workflow to inspect its structure, supply run inputs and a base directory when needed, and open the resulting run in Fleet.

- Studio checks the saved workflow and supplied arguments with the runtime compiler before enabling Run now. A workflow with unsaved edits, or one the check refuses, stays open in the editor with the reason beside Run now. A stored definition whose graph shape is invalid shows the reason in place of the graph.

- Version 2 saved workflows can run a named agent profile on its own branch with a typed prompt. A gate requests a verdict and findings in one turn. Rejection, missing or invalid verdicts, and failed or cancelled gates stop downstream nodes even when another incoming edge succeeds.

- A gate’s verdict remains available as a workflow output. A skipped node supplies a null optional output. A missing required output names the output and its source node.

- Saved workflow readiness and run history now report the resolved profile for each agent and gate node. Studio checks the profile identity again at launch and asks for a new readiness check if the profile changes.

- An agent profile can name the khive store its context injection uses: `khive_injection: {mcp_config: <path>}` takes an absolute path to an MCP config file that names one khive server, and recall and writeback call that server in place of the default. A named store whose file cannot be read, that names no khive server or more than one, or whose command is not found stops the agent from starting with an error that names the profile.

- `li schedule apply --machine` and the `schedule.apply` MCP verb return a ScheduleSet's plan as a machine result, with or without `--dry-run`: one row per member and per owned row the set no longer declares, each with its action and the id of the schedule row it concerns (null for a row a dry run would create). A set that does not resolve, or a row another set owns, is reported as `valid: false` and nothing is written; a row that changes while the apply is planning is refused as a conflict, and nothing is written.

- Each CLI call records `continuation` (`native`, `replay` or `resume_failed`) and the `provider_session_id` the CLI reported for that call in its metadata, and `branch.run` and `branch.chat` copy both onto the answer they add to the branch.

- `ProviderError` has a `provider_session_id` attribute: the session or thread the CLI reported for the call that failed, set by the Claude Code, Codex, Gemini CLI and Pi endpoints. A failed call's `provider_session_id` is read from it, so a call never records a session another call on the same model reported.

- An agent run records the deadline it is held to. `run.json` carries `deadline` with `seconds` and `origin`: `explicit` when the caller passed a timeout, `profile` when the agent profile's `timeout` set it. `job.status` returns it under `run`. A run with no timeout records none.

- `li agent`, `li o flow`, `li o fanout` and `li play` take `--correlation-id ID`, and an MCP submit takes `correlation_id`. The value is the caller's own, at most 200 characters, never empty, and free of control, format and surrogate characters and line and paragraph separators (any other value is refused before the run starts; a value that starts with `-` is given as `--correlation-id=VALUE`): every terminal notice for the run returns it unchanged in a new `correlation_id` field, which is `null` when none was given, and the MCP job handle returns it too. Two runs started with different values can be told apart by their notices alone, and the same field is read the same way for CLI and MCP runs. A resumed flow keeps the value it started with unless the resume passes its own. The value carries no attestation and is stored in the job record, on the child's argv and in the notice environment, so it must not hold a secret.

- Every terminal notice now carries the same common fields at `schema_version` 1, including `correlation` with the run's lifecycle ids. The `--notify` override adds `schema_version`, `run_id`, `label`, `sender`, `output_dir`, `correlation_id` and `correlation` beside its existing keys, none of which changes, and the MCP job notice adds `correlation`. `docs/internals/runtime.md` lists the fields each producer sends.

- `li doctor --notify-settings [--project-dir DIR]` shows which file a run's terminal callback
  (`notify.on_terminal`) comes from. It prints the global and project settings paths, where a
  linked project file resolves, the search root in force, and for each part of the effective
  value the file that supplied it. It starts no process.

- `LIONAGI_PROJECT_SEARCH_ROOT` bounds the project settings search. When it names a directory,
  only the run's directory and its parents up to that directory are searched, and a project
  settings file inside it that links outside it is refused.

### Changed

- Context folding reuses its temporary request view when clipping tool results. A
  bounded result that reaches its minimum size uses the count already measured
  for that request. Each distinct proposal still uses the full provider payload.

- Tool loops reuse the YAML rendering of unchanged tool results on later requests, both with and without prompt-cache placement.

- Simplify how the Anthropic provider orders prompt-cache marks inside and across content blocks. Request payloads and placement diagnostics retain their existing behavior.

- Chat request preparation now returns prompt-cache placement coordinates alongside the compiled request. Token estimates can compile the same messages without collecting placement coordinates.

- New and resumed API agent runs share effort selection. A model override is validated before changing the saved request settings.

- Share the terminal-delivery capacity check across exact attempts and replay, and track when an interrupted attempt has started delivery or is waiting for acknowledgement.

- Consolidated the offline process, signal and network guards used by CLI cleanup tests.

- Flow checkpoint journals can store separated array insertions and deletions as compact edits. Existing records keep their wire format and replay in their recorded order.

- Use `adapt_tool_hook` for security pre-hooks that return a verdict, rewritten arguments, or `None`. The old `adapt_legacy_hook` name remains available for one minor release and emits a deprecation warning when called.

- Provider declarations now check names and endpoint kinds against their configuration. Repeated plugin activation failures retain the warning that identifies a conflicting alias.

- Index the current account-routing, settlement and cancellation rules in ADR-0126, and identify the implemented and pending parts of its evidence and diagnostic contracts.

- Claude worker profiles keep tool names separate through containment validation, and team-round refusals name the role profile.

- Agent and flow resume now share validation of recorded MCP file choices while retaining their respective legacy checkpoint handling and diagnostics.

- Studio explains that engines are launch-only when a schedule create or update requests an engine action.

- Studio engine preset catalog pages and detail views keep oversized option values in the database
  and spend less time checking the nesting of large options.

- Updated six design records to point to the implemented rules for scheduled follow-ups and terminal writes.

- Clarified which notifier cancellation tests verify the child process and which verify its process group.

- State store schema version 10 adds an indexed preset ID to sessions. Run
  `li state migrate` to upgrade a version 9 store. Sessions recorded before the migration
  remain available in Fleet with no preset association.

- Studio translations can retain shared wording independently of English edits or explicitly follow the English source. Full ICU catalogs can be exported and imported with the frontend's `messages` command.

- The VS Code run detail and tree panels now share the same reconnect schedule and cancel pending retries when closed or pointed at another run.

- The Claude Code and Codex request models now share the validation and serialization rules for their child environment, spawn callback and secret-fill exclusions.

- Engine definitions and schedules now use the same optional model and identifier validators.
  Worker matching and scheduler admission use the same decoder for stored capability lists.

- The moved-module registry groups compatibility paths by their deprecation and removal releases.

- Studio now uses one request builder to send JSON updates for projects, schedules, workflows, and other API resources.

- Agent launches, flow checkpoints and worker retries share the profile-origin record.

- Profile loading reuses the declaration count for shared YAML merge mappings.

- The dispatch list reads the newest outbox rows through a new index on `dispatch_outbox(created_at DESC, id)` instead of sorting the whole outbox on every request. Existing stores gain the index the next time they are opened for writing; the schema version is unchanged.

- A profile whose only `mcp` key is nested inside another setting is refused when it loads,
  instead of loading with a warning and no MCP choice.

- The PostgreSQL migration that widens token columns to 64-bit now builds its statements from one
  list, and a test requires every column declared BIGINT on PostgreSQL and INTEGER on SQLite to be
  in it.

- Studio: the run graph and the per-node statuses now come from one fold, `OperationGraphReducer` and `NodeStatusReducer` in `lib/operationGraph.ts`, whether they are built from a stored list of signal rows or kept up to date on the live signal stream. Lifecycle state, timestamps, names, causal edges and escalation-retry continuations follow the same rules on both paths. The live stream still drops replayed and out-of-order rows before they are folded.

- Studio: what a run-canvas node is doing (tool, streaming text, counter, and the work and lifecycle clocks) is now read by one fold in `lib/nodeActivity.ts`, used both by the full-history `deriveNodeActivity` and by the live signal projection that feeds Run Detail's canvas. The live stream still refuses replayed and stale rows and still files rows that arrive before their node is named.

- LNDL: the lexer reads the four declaration tags (`<lvar`, `<lact`, `</lvar>`, `</lact>`) from one table, and the parser reads `<lvar>` and `<lact>` declarations through one shared routine. Token positions, extracted bodies, the alias rules and every error message are unchanged.

- Studio and daemon route registrations share their HTTP method and area declarations.

- The scheduler’s startup missed-fire tests share their clock and dispatch fixtures. The nine existing cases retain their individual coverage for recovery, skipping and immediate ticks.

- The Rust core now shares the wire-format implementation for rights, security levels, policy decisions and message states while preserving their public names, aliases and numeric codes.

- The route registry tests now pin the area of every studio and daemon route module and every route whose OpenAPI tags differ from its area.

- The scheduler tests now pin that a cron schedule due exactly at daemon start keeps its due fire instead of being moved to the next slot.

- The scheduler's exactly-due startup recompute test now uses the shared startup test helpers instead of its own copy of the setup.

- The Rust core crate no longer depends on `thiserror`, which it did not use.

- Native CLI request fields share their flag metadata construction and retain their constructor and argument-rendering behavior.

- Tests check that every literal field description declared on the Claude Code, Codex and Pi CLI request models reaches the built model's field.

- The frozen CLI contract shares the parser expectations for three equivalent canonical and alias command pairs.

- Mutable-model inventory tests share repeated source fixtures while retaining the individual cases and their inputs.

- Studio workflow definitions retain immutable revisions. Run detail can open the exact graph used by a run after later edits or deletion, and concurrent saves against the same expected revision return a conflict.

- A save's `message` and source fields are recorded only when the graph changes.

- Run `li state migrate` before restarting Studio and daemon writers. Existing definitions keep their ids and become revision 1, including drafts with a null graph. Older workflow runs display their recorded definition as unpinned.

- Tests cover falsy non-string Pi model values as validation errors on the model field.

- The backup checkpoint gate test pins the 25 ms poll interval and the attempt count it implies.

- The Studio Operator MCP tests share one helper that starts a running turn and points the MCP bridge at it.

- Tests also check field descriptions written as f-strings and descriptions that the Claude Code and Codex CLI request models take from shared field types, and they fail when a request model carries a description its class body does not declare.

- The MCP verb catalog declares its 31 uniform machine commands through one helper; every registration keeps its name, summary, command path and parameters in the same order.

- The iModel hook registry contract tests pin that a stream handler registered for a chunk's concrete type is used once, ahead of one registered under the type's name.

- Split the shared-memory delivery regression into independent checks for a late acknowledgement and an early lookup failure.

- Share validation and state updates across copied and in-place kernel operations.

- Reuse Studio's SVG icon frame across navigation and Fleet while retaining the existing icons
  and accessibility attributes.

- Studio's layout budget now measures and pins twelve- and thirteen-card fold chains.

- CLI argument preparation and the engine judge read their request refusal classes from one registry (`lionhub._request_refusals`); the classes reconstructed from a redacted CLI diagnostic are unchanged.

- Tests: the configured hook loader test covers both loader stages and a finder error, and the Studio workflow run test covers a profile that carries tool settings.

- ADR-0041: Amendment 11 (configured Python tool hooks) is marked Accepted.

- ReAct: the option names forwarded from `Branch.ReAct` and `ReAct_v1` are built in one helper, and `Branch.ReAct` runs through the same observed-run lifecycle as the other branch operations. No behaviour change.

- Studio's browser tests now cover the engine catalog: loading, error recovery, preset listing and keyboard focus.

- Provider packages share one lazy export binding; their exported names, targets and order are unchanged.
  The private `__getattr__` and `__dir__` hooks now report `lionagi.ln._lazy_init`
  as their module and cannot be pickled by their former package-level names.

- A flow operation that fails no longer lets its dependents run on its error. A dependent with no
  other open path is skipped with reason code `upstream_failed`, and its result and metadata name
  the failed operations it traces back to. On a join that runs on any open path, a predecessor
  whose sibling path is open is not required; a node with no open path is. A written graph
  (`li o flow --graph`, `flow.submit(graph=...)`) follows the same rule, and a node it skips this
  way is not written to the checkpoint.

- A codex launch refused for account containment now names the agent profile that contained it and says to set `contain_account_integrations: false` in that profile. A launch made without an agent profile keeps the advice to launch through one. The profile name appears only in the refusal text; it never reaches the codex command line.

- A CLI model sends its stored session id only to a CLI that continues sessions itself (Claude Code and Gemini CLI). Codex and Pi are no longer handed an id they cannot resume; they are sent the whole conversation each turn, as before, and the id each one reports is kept on the model as `provider_session_id`.

- With `LIONAGI_HOME` set, lionagi reads its user settings from `settings.yaml` in that directory alone. When that file does not exist and `~/.lionagi/settings.yaml` does, lionagi now refuses with `SettingsLocationError`, naming both files, instead of running on default settings. Copy the file into `LIONAGI_HOME` or unset the variable. A `LIONAGI_HOME` that names `~/.lionagi` itself, directly or through a link, is never refused, so a first write there that races another one is not refused either.

- `load_settings()` reads the user settings file as the global layer reader does: a `settings.yaml` entry that is there but is not a readable regular file, such as a dangling link or a directory, raises an error naming the path instead of being read as no settings.

- Every message that names the user settings file names the one lionagi reads. A refusal of the `child_sandbox` settings or of the `lionagi_dir_trust.gate` setting also names the lionagi release that read the file, since an older release sharing it refuses a key a newer one added.

- A sandboxed Claude Code child may not edit the user settings file under `LIONAGI_HOME`, as it may not edit the other configuration there.

- `lionhub.agent.child_sandbox.CHILD_SANDBOX_OPT_OUT` now stops before the settings file: it ends with "in the lionagi settings file", and each refusal follows it with the path of the file lionagi reads. Code that showed the constant as a whole sentence should append that path.

- A server whose command is `kkernel`, handed to a child agent as an MCP server, is refused when the agent is built if its args pass `--config` or `--db` (or `--config=`, `--db=`), with a `ConfigurationError` naming the server and the option. Either option would point the child at a store other than the one its own actor's config names, and a config file also names the namespaces its actor may read. `KhiveInjectionProvider` given an `actor` refuses such a server in the same way. The store an agent profile names with `khive_injection.mcp_config` is the one server that keeps these options; name a store there to give an agent one of its own.

- A server whose command is `kkernel`, handed to a child agent, also no longer keeps `KHIVE_SOCKET`, `KHIVE_PID` or `HOME` from its server entry's `env`. The first two hand the server to a khive process that is already running and serves its own store, and `HOME` holds the default database and config file. Only the entry's own `env` changes: a value the server inherits from the process that starts it still reaches it. A store named with `khive_injection.mcp_config` whose server sets any of them in its env is refused, as one setting `KHIVE_DB` already is.

- The CLI reference names the MCP route for hook files: `agent.submit` carries one leg's hook file
  with `hooks_from`, `hooks_from_format` and `hooks_from_carry`.

- A `UserPromptSubmit` hook that refuses a prompt now ends the run with its own reason,
  `run.failed.hook_refused`, in the run's status, the job record and the terminal notice. The
  reason names the hook and keeps only the first line of the reason the hook declared, with
  credentials and directory paths removed; what a hook that crashed or timed out printed stays
  in the log. The refusal is raised as `HookRefusedError`, a `PermissionError`.

- The machine-wide subagent pools now tell a slot whose agent has ended, while the end of its
  process group could not be confirmed, from a slot whose agent still runs. Such a slot stays
  held until the process that started the agent exits; `li monitor` counts it as
  `(N cleanup pending)` and each pool in the status reports `cleanup_pending` and `available`,
  the room the next admission finds.

- A `--notify` or `notify.on_terminal` command template that puts `{payload}` or `{invocation_id}` anywhere in its arguments, as a whole argument or inside one, is now refused when the config is resolved, with reason `on_terminal_placeholder_in_argv` and a warning naming the token. Both values can hold text from outside the config: the payload carries the run's working directory, save directory and playbook name, and `li agent --invocation` passes its value through unchecked. A program the template names may interpret any argument it is given, and other local users can read a process's arguments. `{status}` is still substituted. Migration: a template that passed the payload or the invocation id as an argument now resolves to disabled with a warning, and the run sends no notice. Read the JSON payload from stdin, or from `LIONAGI_NOTIFY_PAYLOAD` and `LIONAGI_NOTIFY_INVOCATION_ID`.

- A terminal-notice command for runs the MCP server starts may no longer name `{label}` or `{reason_detail}` in its arguments. Both carry text the server did not choose (the label a caller gave, and the detail a run recorded about its own end), which could open with `-` or hold spaces and quotes. A command that names either, from `notify_command`, `LIONAGI_MCP_NOTIFY_COMMAND` or `notify.on_terminal`, is refused where it is loaded: nothing runs, and the job's `notify_delivery` records `delivery_command_takes_free_text_in_argv` with the placeholders it named. Read `label` and `reason_detail` from the JSON object the command receives on stdin instead. A `notify_seat`, which fills `{target}`, must now be one plain argument (no whitespace, control character, quote or backslash, and not starting with `-`); any other value is refused at submit. An empty `notify_seat` still means no target.

### Removed

- Studio's Library no longer has an Engine tab. It does not list engine blueprints or
  presets, and it has no form to create, edit or launch a preset. The retired `/engines`
  address opens the Library. The engine-definition and engine-catalog API routes are
  unchanged, and a workflow engine node still names a saved preset.

### Fixed

- Stdio MCP servers that ignore discovery can connect through a single initialize-only retry after the handshake deadline. Each attempt uses the configured timeout.

- A GitHub schedule poll keeps the target generation it observed at the start, even if its schedule is refreshed before the poll finishes.

- Queued GitHub poll batches and stored schedule edits now use the same target comparison. Changing only the page limit preserves pending events.

- Copying an `AgentSpec` or using `dataclasses.replace` preserves model and effort precedence for unchanged settings. Use `AgentSpec.from_yaml(path, trust_origins=True)` to restore that precedence from a spec you saved.

- Studio Operator now names the Session when a state-store error leaves its terminal status unconfirmed. A subsequent turn on the same conversation reports the running Session as a conflict and links to its run.

- Corrected the credential ledger’s timing documentation. Each SQLite lock wait has its own busy timeout, so one ledger call can take longer than the five-second default, including after worker admission.

- Studio workflow compilation now checks engine node options against the same registered
  engine kind as preset creation and updates. Newly registered options pass compilation,
  and options belonging to another kind produce an error naming the node.

- Studio engine presets and workflows resolve export directories inside the daemon's configured export root.

- Claude Code buffered calls with `auto_finish=True` can now resume the same saved session once
  when the CLI returns a successful, explicitly empty text result. A failed or interrupted turn
  still ends immediately.

- PostgreSQL session pruning now allows delivery acknowledgments and consumer registrations to commit during archive writes. The prune rechecks archive contents and delivery debt before deletion, reports delivery lock time, and raises `PruneArchiveRetryExhaustedError` when three attempts cannot verify a stable chunk.

- Batched message writes accept one-shot progression ID iterables and append messages to each requested progression in order. The batch checks each linked message ID once before writing. For a live write admitted in compatibility mode, a malformed message ID raises `ValueError` before the store checks whether the run created the target progression. The retry queue warns and drops that malformed event. A valid message ID targeting another run's progression raises `StateCompatibilityRefused`, which the queue propagates.

- Studio Operator reports a required state store migration as a non-retryable store
  refusal and gives the `li state migrate` command in the conversation.

- External Claude Code, Codex, Antigravity CLI (`agy`) and Pi processes now start without
  `LIONAGI_STATE_DB_URL` or `LIONAGI_STATE_AUTO_MIGRATE`. Managed `li` workers
  keep the operator's store settings for run persistence.

- Opening a pre-versioned SQLite state store that needs historical session end-time repair now reports the required migration before rebuilding tables or writing rebuild backups.

- Studio Operator now asks for confirmation only after storing the full proposal. A proposal that exceeds the frame or turn limit returns a tool error immediately.

- Studio Attention shows a play with unreadable metadata as unavailable. Its name links to Fleet, and confirmed gates keep their acknowledgement control.

- An agent schedule with a missing, empty or whitespace prompt is refused at create, at an update
  that sets the kind or the prompt, and in a schedule-set declaration. Rows already stored without
  a prompt are left as they are and can still be renamed, described, disabled or removed.

- The dispatch list now reads only the fields it displays and orders equally recent rows by ID. An empty PostgreSQL store returns an empty list and a 404 for an unknown dispatch. The daemon reuses its PostgreSQL read engine across requests.

- On PostgreSQL, session token counts and schedule token budgets are stored as 64-bit integers,
  as they already were on SQLite, so a value above 2,147,483,647 is no longer refused. An
  existing PostgreSQL store is widened the next time it is opened for writing: that open
  rewrites the `sessions` and `schedules` tables once, under an exclusive lock, and takes
  longer the larger those tables are.

- Anthropic account routing: when the ledger refuses the account block after a 401, a 403 or a billing rejection (busy or unavailable), the router now holds the block and writes it before its next reservation, and after a 401 or 403 the attempt's reason is still recorded. A refused block while the ledger clock gives no reading holds nothing and the caller receives `transport_error` (ADR-0126 Amendment 17).

- Agent profile frontmatter now counts indentless YAML lists toward the existing 64-level written nesting limit during recovery from a missing closing delimiter.

- State schema 8 enforces text engine preset IDs and kinds on SQLite, including the existing empty-string ID. Migration preserves valid records and refuses historical NULL IDs or non-text values with recovery guidance.

- Overlapping SQLite migrations retry a busy backup checkpoint within the configured wait and skip a table rebuild once another migration completes it.

- Agent profile loading now reports a configuration error before constructing a YAML mapping
  whose merges exceed the 65,536-unit expansion budget or form a merge cycle. The budget
  counts inherited source visits and copied mapping entries, including repeated uses.

- The codex sandbox probe records each denied location it tried, with what the child's step showed: `refused`, the exit status it printed, or no output. A launch refused for the deny arm names the locations the sandbox did not refuse. The arm's count is described as locations tried, which is what it always counted.

- The codex sandbox probe no longer reads a denied directory reached through a link as readable. It lists `<dir>/.` and opens one file under the link. Probe records move to format 8, so run the probe again after upgrading.

- SQLite uses the same engine preset identity check to plan the backup and the schema 8
  rebuild, so a legacy table with a nullable ID gets a backup before repair. A declaration
  without a `kind` column, or whose first column is not a plain `id TEXT`, is refused before
  anything changes.

- The codex sandbox probe record names each denied linked directory under which it found no file
  to open, in `links_without_a_file`, and names the file it opened under a link by the link and a
  digest of its path instead of the file's own name.

- The Studio show import route lists its OpenAPI tag once instead of twice.

- The cleanup budget test starts its frozen clock on a whole second, so its exact wait comparison no longer fails on float round-off.

- `PiCodeRequest` reports a non-string `model` as a validation error instead of raising `AttributeError`.

- Building a Gemini, Pi, Codex or Claude Code CLI request from input that is not a mapping raises a validation error instead of an `AttributeError` or `TypeError`.

- Building a Claude Code, Gemini, Pi or Codex CLI request from `messages` that are not a list of mappings with `role` and `content` raises a validation error instead of a `TypeError` or `KeyError`.

- `li state migrate` backs up a SQLite store before the workflow revision migration only when that migration will rebuild `workflow_defs`. The decision now reads the table's columns rather than matching text in its stored declaration.

- A CLI request whose `messages` is an empty iterator or generator is refused with the same validation error as an empty list. Claude Code and resumed Gemini requests raised a bare `IndexError` for it, and the other Gemini, Pi and Codex requests built an empty prompt.

- A Gemini, Pi or Codex CLI request can be built from a read-only mapping such as `types.MappingProxyType`. It raised a `TypeError` because the derived prompt fields, and Pi's inferred provider, were written into the caller's input; they now go on a copy and the input is left unchanged.

- Refuse explicit sensitive input declarations in historical workflows that run without typed inputs, before checking readiness or starting a run.

- Agent construction now refuses a configured Python pre-tool hook whose module or callable is missing. Missing post-tool and error observers produce warnings. Errors raised by a hook module during initialization propagate in every phase.

- Engine judges propagate deterministic refusals from CLI argument preparation and from callbacks reporting a denied expansion. CLI preparation reports the registered refusal class with a redacted diagnostic. Notification callbacks preserve the original refusal and cause.

- The test runner registers the shared pytest hooks once across the core, hub and Studio test suites, including when per-test memory logging is enabled.

- OpenRouter chat completions now record the cache-read and cache-write token counts the response reports, the same way OpenAI chat completions do. A response without them records no count, not zero.

- An OpenRouter chat request now keeps its `provider` routing object (for example `provider={"order": [...]}`) and sends it to OpenRouter unchanged. Before, the field was dropped from the request.

- `Branch.from_dict` loads the two recordings shipped with the cookbook again. Older message records carry an unused `template: null` entry; the message loader now ignores it when the message type declares no template field.

- Two installs that read different codex sandbox probe record formats can share one
  `LIONAGI_HOME`. The record's file name now carries its format, so a probe by one install no
  longer replaces the record the other launches on, and each launches after probing once. A record
  written before the name carried the format is still read when it is of the current format.

- The Codex stream now reports completed MCP tool calls and web searches as paired tool-use and tool-result events, with the item's id, the qualified MCP tool name (or `web_search`) and a `completed` or `failed` outcome. The call's arguments and results are not copied into the session.

- A flow resumed from a checkpoint keeps a rejected gate's veto. A gate restored as completed with a reject verdict skips its dependents again, and a node the gate had skipped keeps that reason, so the nodes after it name the same gate.

- `li o flow` records whether each operation completed, failed, was skipped or left no result, and the run summary marks every operation that did not complete.

- The synthesis pass reads only the output of operations that completed. Operations that failed or were skipped are named to it as work not done, and their error text is no longer handed to it as output. When no final operation completed, or the executor skips the synthesis step, no synthesis is written.

- A khive MCP server handed to a child agent no longer keeps `KHIVE_NAMESPACE`, `KHIVE_CONFIG` or `KHIVE_DB` from its server entry. Those settings could point the child at another namespace, config file or database than its own actor's config names, including the per-run config a write-capable child is given. A store that a profile names with `khive_injection.mcp_config` and chooses through one of those variables is refused when the agent is built, naming the variable, rather than losing it and recalling from the directory's store; such a file names a database or config file in the server's args, where a namespace option is removed too.

- Checking whether an MCP job is still running no longer reaps the process it checks. When a job's recorded pid had been reused by another child of the same process, the check took that child's exit status, and the code waiting on it read 255 (asyncio) or 0 (`subprocess`) instead of the real exit code. An exited child is now recognised from the process table, and its status is left for its own waiter.

- A Codex or OpenAI refusal that asks the caller to check the plan and billing details, which is
  a spend or billing limit, now ends the run as `run.failed.provider_quota_exhausted` and is not
  retried. It was an unclassified provider error before. The runtime guide lists each provider
  failure class with its run reason and whether a retry can succeed.

- `li engine run` records a run that degraded (budget or deadline) without producing any
  result text as `failed`, with reason `run.failed.degraded_empty` and outcome reason
  `degraded_empty`, and exits 1. Such a run used to be recorded as completed and exit 0.

- Cancelling `Branch.operate` while its start is being reported no longer leaves a
  `coroutine 'operate' was never awaited` warning: the operation that never ran is closed.

- An agent's deadline now bounds the whole run when `resume_on_timeout` is on. The automatic continuation used to start with a fresh copy of the full timeout, so a run could last twice its deadline. The first attempt now gets the deadline minus a continuation window (10% of it, at least 60 seconds, never more than half) and the continuation gets the window. `run.json` lists both shares as `legs` in its `deadline` record. The deadline is counted from when the run starts, so the run's setup and the handover to the continuation are spent from these shares rather than added to them, and a continuation whose window is already spent ends as timed out without starting a turn. A timed-out run ends once its deadline passes and it has written its final records, plus the time the provider's process takes to stop after the cancel. A timeout of zero or below still sets no deadline, writes no `deadline` record and still outranks the profile's timeout.

- A resumed flow now points the workers it re-runs at the artifact directories where earlier runs wrote their completed upstream operations' files, named read-only in the worker's prompt. Before this, it pointed them at the new run's empty directories. This holds across a resume of a resume. A resume refuses before any worker starts if one of those directories is missing, naming the operation and the path. A resume also refuses, naming both runs, when the run it continues was itself a resume and its checkpoint, written before operations recorded their directory, does not say where those operations wrote their files; start a fresh run instead. That check reads the earlier run's `run.json` and then the state store. When neither can say whether that run was a resume (there is no store, the store cannot be read, or it holds no record of the run's session), the resume is refused as well, naming the reason. `run.json` of a resumed run records `resumed_from_run` and `resumed_from_session`.

- `load_settings`, `find_project_settings_file` and `load_project_settings_layer` now find the
  project settings file through one search. A dangling link or a directory at the nearest
  `.lionagi/settings.yaml` now ends that search: `find_project_settings_file` returns its
  path, and `load_settings` and `load_project_settings_layer` raise reading it, where
  `load_settings` used to pass over it to a farther file.

- When `LIONAGI_HOME` is the `.lionagi` directory of one of the run's parent directories, the
  global settings file is no longer read a second time as the project layer. That second read
  had repeated each element of a notifier `argv` the file sets.

- A relative `project_dir` (such as `.`) now searches the working directory's parents for a
  project settings file; the search used to stop at the relative path's own parents.

### Security

- The Studio frontend lockfile moves `cross-spawn` to 7.1.2 (GHSA-ghv9-86vm-4v8m), `ws` to 8.23.1 (GHSA-37g9-w4hg-h9qr) and `zod` to 4.6.7 (GHSA-mrhx-c7xc-m3w5).

## [1.1.0] - 2026-11-29

lionagi 1.1.0 moves the async PostgreSQL Node adapter into `lionhub` and changes four behaviors to check when upgrading from 1.0.0:

- Probe the Codex sandbox again after upgrading: `python -m lionhub.providers.openai.codex_sandbox_probe`. Probe records written before 1.1.0 (format 6 or earlier) no longer let a Codex child launch under lionagi's permission profile. The probe now opens every denied location in `child_sandbox.deny_read` that exists on the host, and a launch refuses a record whose deny check opened none.
- A profile or Studio library file whose first line starts with `---` but is not a bare `---` (such as `--- # agent` or `---settings`) has no frontmatter. Settings below such a line are no longer read: loading the profile warns that they are ignored, or refuses it when they set `tools`, `deny_read` or `mcp`, and the strict save-time check refuses the file. Make the first line a bare `---` to keep those settings.
- Requesting the `lionagi_async_pg` adapter from `Node.adapt_to_async` or `Node.adapt_from_async` raises the `ImportError` that names the `postgres` extra when the extra or lionhub is missing. Before, nothing was registered and the request failed later, at the adapter lookup. The adapter's import path is now `lionhub.integrations.postgres_adapter`; `lionagi.adapters.async_postgres_adapter` still works with a deprecation warning until 2.0.0.
- `CredentialLedger.adjust()` raises `AccountRoutingError(budget_exhausted)`, the same refusal every other ledger write gives, where it raised `ValueError` for an adjustment that would take an account's month past the signed 64-bit range. Code that caught `ValueError` for that case should catch `AccountRoutingError`. An adjustment that would make settled spend negative still raises `ValueError`.

### Added

- `global/NAME` runs `~/.lionagi/playbooks/NAME.playbook.yaml` even when a project-local playbook of the same name would hide it, from `li play` and `play.submit` alike. An active plugin named `global` that declares `NAME` keeps that token.

- A play's session record keeps the playbook file that ran (`playbook_path`) and, when a project-local file hid the global one, the global file (`playbook_shadowed`) in its node metadata. The shadow warning now names the `global/NAME` spelling.

- `python -m lionhub.providers.anthropic.claude_tools_probe` records whether a `claude` binary,
  given `--tools ""`, `--strict-mcp-config` and one server in `--mcp-config`, offers its model no
  tool but that server's, read from the tool list of every model request it sends to a loopback
  stand-in. The record is written to `LIONAGI_HOME/claude-tools-probes`, keyed by the binary's
  path, version and bytes. No launch reads it yet.

- `python -m lionhub.providers.openai.codex_tools_probe --candidate '<codex args>' ...` measures
  which sets of codex arguments leave the model no tool but those of the one MCP server named on
  the command line, read from the `tools` array of every Responses request codex sends to a
  loopback stand-in. Each candidate is one run and one row beside a native and an ambient
  control. The table is written to `LIONAGI_HOME/codex-tools-probes`, keyed by the binary's path,
  version and bytes. No launch reads it.

- `child_sandbox.agy_keychain` in `~/.lionagi/settings.yaml`, off by default, gives the macOS
  sandbox gemini-cli runs in the lookup of the keychain service again and leaves
  `~/Library/Keychains` readable to it, even where `child_sandbox.deny_read` names that folder, so
  an Antigravity CLI that keeps its sign-in in the login keychain can read it, as it could in
  0.38.0. Any command agy runs can then read that folder and ask `/usr/bin/security` for any
  keychain item whose access list admits that tool. Only the global settings block takes the key;
  every other sandbox policy stays without the service.

### Changed

- CI no longer starts the path-filtered jobs (studio-docker, minimal-import, no-eager-heavies,
  compat-deps, lionrs, lion1 and core-without-hub) after a run is cancelled. The aggregate
  `ci-gate` job still fails when one of them did not succeed while its inputs changed.

- Ruff and the pyupgrade pre-commit hook now target Python 3.11, the version the package has
  required since 1.0.0. Code and tests use `datetime.UTC` and the builtin `TimeoutError`, and
  tests no longer branch on Python 3.10.

- `lionagi.adapters.async_postgres_adapter` moves to `lionhub.integrations.postgres_adapter`. With lionhub installed, the old import path still works with a deprecation warning and returns the same module; it is removed in 2.0.0. Without lionhub, importing the old path raises `ModuleNotFoundError` for `lionhub`.

- Requesting the `lionagi_async_pg` adapter from `Node.adapt_to_async` or `Node.adapt_from_async` now raises when the adapter cannot be registered, where it used to register nothing and fail at the lookup. A missing `postgres` extra, or a missing lionhub, raises the `ImportError` that names the extra; any other failure propagates. A request after a failure tries the registration again.

- lionhub reads TOML with the standard library's `tomllib` alone; the Python 3.10 fallbacks to `tomli` and `toml` are removed, including the one in project detection from `.lionagi/config.toml`.

- The machine-mode dispatcher reports an internal failure from one handler, and the CLI reference and CLI internals pages now link to ADR-0106 D8 for what stdout holds on exit 78 instead of restating it.

- `CredentialLedger.adjust()` refuses an adjustment that would take the account's month past the signed 64-bit range with `AccountRoutingError(budget_exhausted)`, the same refusal every other ledger write gives, instead of `ValueError`. An adjustment that would make settled spend negative still raises `ValueError`.

- A profile or Studio library file whose first line starts with `---` but is not a bare `---` (such as `--- # agent` or `---settings`) has no frontmatter, and settings that sat after such a line are no longer read. The frontmatter reader returns the whole file as the body, the strict save-time check refuses the file with "frontmatter opening line must be a bare ---", and loading the profile warns that its settings are ignored, or refuses when they set tools, `deny_read` or `mcp`. Before, the block between the next two bare `---` lines was read as the file's settings and the lines above it were dropped.

- The frontmatter readers always drop a leading byte-order mark from the body they return, including when no frontmatter follows it.

- The strict and tolerant frontmatter readers find their delimiters through one shared step,
  and the delimiter pattern is built from the opener. What either reader accepts, returns or
  raises is unchanged.

- The codex sandbox probe tries every denied location in `child_sandbox.deny_read` that exists
  on the host, with no cap: a file is opened for zero bytes and a directory is listed. The probe
  record states how many it opened of how many are present, and a launch refuses a record whose
  deny arm opened none; that refusal says to add a file or directory this account can read.

- Probe records written before this release (format 6 or earlier) no longer let a codex child
  launch under lionagi's permission profile. Probe again after upgrading:
  `python -m lionhub.providers.openai.codex_sandbox_probe`.

- The claude tools probe's control run passes when `claude` offers `Bash`, and says whether the
  server's tool was offered beside it. Each record keeps, per offered tool, its name, the keys of
  its definition, its scalar values and the byte lengths of its description and schema, never
  their text. `--extra-flag '<flag> [value]'`, repeatable, adds a flag to all three runs; the
  flags are written into the record and give it a file of its own. Records are format 2.

- The codex tools probe's control run passes on any tool of codex's own, and its ambient arm
  counts a user server as loaded when the server answered `tools/list` even if its tool was not
  offered.

- The claude tools probe's launch flags begin with
  `--settings '{"env":{"ENABLE_TOOL_SEARCH":"false"}}'`, so `claude` offers no placeholder for
  tools it would load on demand; `--extra-flag` refuses a second `--settings`.

- The codex tools probe's MCP flags approve the one server's tools with
  `mcp_servers.<server>.default_tools_approval_mode="approve"`, so its calls run under an
  approval policy of `never`.

- `li state migrate` reports when it creates a store, upgrades the schema version,
  repairs a current-version store, or finds nothing to migrate. A completed
  LionAGI 0.38.0 store already uses the schema version required by 1.0.0.

- `li state version` shows the recorded and target schema versions while writers
  continue running. Use `--machine` to read the result as JSON, or the
  read-only `state.version` verb on the MCP server.

### Fixed

- The release workflow's image job no longer fails when PyPI has not yet served the version
  it just uploaded. It reads the version up to 10 times, 30 seconds apart, before it refuses.

- The feature-boundary checker records a dynamic import that names its module by keyword (`importlib.import_module(name=...)`, `__import__(name=...)`, `lionagi.ln.import_module(package_name=...)`); it used to read only the first positional argument and missed those imports.

- The response cache keys a call by the text of every `SecretStr` inside a keyword argument's dict, list, tuple, set or frozenset. A nested secret used to be keyed by its masked form, so two calls that differed only in it shared one cache entry and the second got the first call's response.

- An MCP machine verb whose `li` child fails masks credentials in the stderr it returns on every failure, not only on the startup refusal, and masks the keys of the startup refusal's error detail as well as its values.

- ADR-0133 and the `workload` field description of the Antigravity CLI request no longer say a `light` request always gets the CLI's `--sandbox`: on a host with the macOS sandbox it runs under lionagi's own sandbox policy without that flag, and only elsewhere gets `--sandbox`.

- ADR-0141's links to ADR-0035 D5, ADR-0057 D4 and ADR-0058 D1, D2 and D5 now reach those decisions on the docs site; they used GitHub's double-hyphen anchor form, which the site does not generate.

- A failing machine command run through the MCP server no longer masks the child's whole stderr: the dispatcher masks only the last 2,000 characters plus a 4,096-character margin, then returns the last 2,000, the same way for the environment exit (78) and every other failure. A credential that the cut splits is still masked when it starts inside the margin.

- A streamed settlement in the credential ledger could, after a credit, leave an account's settled spend above the signed 64-bit maximum; the account then read as `ledger_unavailable` for the rest of the month. That settlement is now refused with `budget_exhausted` and the attempt stays open.

- A profile whose frontmatter cannot be read is now refused when it spells a protected key with YAML escapes, such as `"\x74ools"` for `tools` or `"deny\x5fread"` for `deny_read`, the same way as when the key is written plainly. This covers a block after the prompt text, a block behind text ahead of `---` on the first line, and `deny_read` in a body block. Studio treats an escaped `lion_system` key in an unreadable agent file as a mention and protects the file.

- `li skill` finds a skill's frontmatter block by the same rules as the frontmatter readers.
  A leading byte-order mark is dropped, so a block after one is no longer printed as part of
  the body, and only a bare `---` first line opens a block, so a first line such as
  `--- # skill` no longer cuts text from the body.

- A malformed `child_sandbox` block, an unreadable `extends` file or accounts file, or an `allow_read` entry the settings refuse no longer ends its refusal by telling you to set `child_sandbox: {enabled: false}`. These checks run whether the sandbox is on or off, so that setting never lifted them; the refusal now says to correct the value or file it names.

- The codex sandbox probe opens each denied file outside the sandbox before asking the child to
  open it. A file that does not open there is recorded as untested in the deny arm, instead of
  counting as a sandbox refusal.

- Under the codex permission profile, a write root that begins with `~` (a child sandbox
  `allow_write` entry or a caller's `writable_roots`) now expands against the child's `HOME`,
  else the account's home directory, as a denied location does. It no longer expands against
  the launching process's `HOME`.

- A codex launch under the permission profile no longer holds the event loop while it renders
  its command line: the render, which reads the binary's version and digest, runs on a worker
  thread. The binary's digest is read once per launch and kept for the life of the process
  while the file's size, modification time, inode and status-change time stay the same.

- A resumed `li o flow` run started with `--mcp-config` now starts with the MCP servers its
  first run read from that file, not what the file holds at resume time. The run copies the set
  into its run directory (`mcp-config.json`, readable by its owner alone), its checkpoint points
  at the copy and keeps the named path as `mcp_config_named`, and each resume copies it again into
  its own run directory. A resume whose copy is gone is refused, naming the file. Checkpoints
  written before this change read the named file again.

- The codex tools probe calls a tool that codex nests under a namespace tool by the tool's own
  name and the namespace, as the Responses API names such a call, so `server_connected` reads the
  binary rather than failing on the probe's own call. Both tools probes list every offered tool
  whole in their evidence and printed table instead of cutting the list at 240 characters.

- A gemini-cli sign-in that fails under the macOS sandbox is reported in one line that names
  `child_sandbox.agy_keychain` and what it exposes, and is not retried.

- gemini-cli on a host without the macOS sandbox is refused while the child sandbox is enabled,
  since agy's headless print mode creates new files and reads outside the working directory
  without asking; `child_sandbox: {enabled: false}` runs it with agy's own flags.

- Gemini CLI requests preserve unrecognized model names. Model-selection and sign-in failures are terminal: a failed sign-in now records `run.failed.provider_auth`, where it recorded `run.failed.provider_nonretryable` before, and an invalid model records `run.failed.provider_invalid_model`; in addition, individual quota exhaustion reports the provider's reset interval when available.

- `li agent` reports a classified provider failure once with its run reason. Use `--debug` to see the traceback.

## [1.0.0] - 2026-11-26

The first stable release. lionagi now requires Python 3.11 or later. A `Session` used through the
SDK no longer writes to the state store, and `DataLogger` persists only when it is given a
directory; runs started through the hub (the CLI and the MCP server's agent runs) still record
their sessions and branches. The run state store, the Anthropic account engine, the CLI provider
tables, the flow spec and checkpoint codecs, the command environment modules, the frontmatter
parser and the CLI declaration types move from `lionagi` into `lionhub`, and the Studio
application moves into its own package, `lionagi_studio`; each old import path keeps working with
a deprecation warning until 2.0.0. The Codex sandbox probe writes a new record format, so run the
probe again before starting a confined Codex child. Eighteen security fixes are listed under
"Security".

### Added

- `lionagi_studio/compatibility.json`: the daemon reads the attached application's
  compatibility manifest before it adds a route and refuses a missing, malformed or incompatible
  one with an installation error.

- `job.output` returns `transcript_path` for an `agent.submit` job: the saved branch file, named by the
  run's own `run.json`, that holds every message including each tool call and its arguments. It is null
  for other job kinds, before the branch is saved, and when the file is unavailable or is a link.

- `LIONAGI_STUDIO_PRUNE_CHUNK_PAUSE_SECONDS` (default `0.5`, `0` disables): the retention prune waits
  this long after each committed chunk, so a writer waiting for the store's lock can take it between chunks.

- `gemini_code` resolves the Gemini 4 Neon, Carbon and Hydrogen families to their own agy model
  names, at each family's own tiers: Low, Medium and High, plus XHigh on Neon and Hydrogen, where
  `xhigh`, `max` and `ultra` resolve to XHigh. Before, every such spec ran as Argon, and every effort
  above high became High.

- `li agent` records `resolved_model` in `run.json`: the exact `agy --model` name the run asked for.

- CLI agent legs can run on named subscription accounts. A Claude Code account is a login token read
  at spawn from a token file, a macOS keychain item or a `.env` variable, and reaches the child only
  as `CLAUDE_CODE_OAUTH_TOKEN`. A Codex account is a Codex home, which reaches the child as
  `CODEX_HOME`. Accounts are listed under `LIONAGI_LOGINS_DIR` (default `<LIONAGI_HOME>/logins`);
  a leg picks one with `li agent --account <name>`, or `account:` or `codex_home:` in its agent
  profile, which flow and fan-out orchestrators and their workers honour too. The profile keys are
  honoured only in `~/.lionagi/agents`: a project's own or a plugin's profile that sets either is
  refused, and the leg does not start. An account that does
  not resolve refuses the launch; nothing falls back. `run.json` and saved branches record the
  account name, and for Codex the home, never a token.

- A resumed branch keeps its account unless `--account` names another, and each move is recorded. A
  Claude Code branch may move to any account; a Codex branch stays in the home it ran in, so it moves
  only to another account on that home.

- `create_agent(agent_env={"CODEX_HOME": ...})` runs a Codex agent in that home, which must be an
  existing absolute directory.

- A leg-host launch may name a subscription account with `action_account`, and `li remote run`
  takes `--account`. The leg host refuses a malformed name, or one with no entry for the
  profile's provider in its own accounts directory, and runs the leg with `li agent --account`.
  The launch response echoes the account and `GET /api/launches/capabilities` reports
  `named_account`; `li remote run --account` refuses an empty name and a host without the
  capability, and cancels a launch whose response does not confirm the account.

- An agent profile can declare a Claude Code agent with no built-in tool: `tools: none`, written
  with no list around it, becomes `--tools ""`, and the agent works only through the MCP servers
  it is handed. An empty `tools` list is still refused, a list that names `none` as a tool is
  refused, and the declaration is refused for a model on another provider like the other tool
  fields. A contained worker (`contain_user_settings: true`) whose role declares it keeps no
  built-in tool.

- `ndjson_from_cli()` takes `secret_values`: literal values to remove from every message it logs or
  raises, for a secret that no environment mapping or named argument holds.

- `POST /api/approvals/{id}/consume` uses a granted Studio approval once, for exactly the
  `action_kind` and `params` it was granted for, so an executor outside the Studio process can
  consume it. A mismatch is a 422 and leaves the approval granted. The route needs the daemon's
  bearer token (`LIONAGI_STUDIO_AUTH_TOKEN`), as granting does: a request without it is refused,
  and a daemon started with no token configured refuses every consume with a 403.

- The Studio approval lifetime is configurable: `LIONAGI_STUDIO_APPROVAL_TTL_SECONDS` sets the
  default (five minutes when unset), `LIONAGI_STUDIO_APPROVAL_MAX_TTL_SECONDS` the cap (one hour
  when unset), and a proposal may ask for `ttl_seconds` up to the cap. A request over the cap is
  refused, never shortened.

- A subscription account in `accounts.toml` may set `max_concurrent = N`: at most `N` CLI agents
  on that account run at once on this machine, counted in their own admission pool beside the
  machine-wide caps. A cap that is not a whole number of at least 1 refuses the account.

- Background jobs submitted through the MCP server record the subscription account their
  submission asked for (`account`, `account_provider`) in the job record, `job.status` and
  `job.list`.

- New MCP verb `account.list`: each declared subscription account with its source kind, cap, held
  slots, running jobs, jobs ended in the last 24 hours and the last usage-limit refusal recorded
  for it (Codex only; Claude Code limits are not yet recorded). It never returns where a
  credential is kept.

- A Studio approval records who granted or denied it, and `GET /api/approvals/{id}` returns it
  as `decision_principal_id`, `decision_epoch`, `decision_method`, `decision_origin` and
  `decision_scope`. A grant or deny that carries a verified `X-Studio-Decision-Token` (the
  decision capability `li studio` pairs its page with) records that principal, method
  `pairing`, as Operator decisions already do. One that the bearer token admits without such a
  capability records the credential: id `studio-credential`, method `credential`, the daemon
  start's epoch, and no origin or scope. That principal says the configured token decided; it
  does not tell apart the people or programs holding it, since everyone with that one token is
  the same principal, and neither the token nor any digest of it is stored. The evidence hash
  includes the principal only when one is recorded, so existing evidence chains still verify.
  Existing stores gain the columns as NULL on their next writable open.

- An older lionagi checking the evidence chain of a store this version wrote reports a content
  hash mismatch on every grant or deny that recorded a principal, because it does not know the
  field. The rows are intact; check the chain with this version or later.

- An agent profile's `scratch: true` or `scratch: keep` gives each `li agent` run of the role on a Claude Code model a private writable directory inside the run's state directory, the one write root added to an otherwise read-only sandbox and the child's temporary directory. `true` removes it when the run ends without following any link; `keep` leaves it. run.json records the path and the outcome. Codex, Gemini CLI and API-model runs, and flows, fan-outs and plays, refuse such a profile and name the reason.

- `li doctor` reports, for the codex home the environment names and for each codex
  subscription account's home, the hooks codex will not run because their trust record is
  missing, stale or unreadable under that home.

- `CodexCodeRequest.require_hooks` (off by default) refuses to start a Codex run when a hook
  its codex home declares will not run.

- An agent profile can declare `deny_read`, a list of absolute or `~/` paths its child may not
  read. The entries are added after the `allow_read` exemptions, so no exemption lifts one, and
  any profile file may carry them. A relative path, a pattern, or a path through a symbolic link
  refuses the profile when it loads; the link refusal prints the path to write instead.

- A run whose profile declares `deny_read` is refused before its run directory exists on a
  route that cannot hold the entries: an API model with the read tool set (and, in a flow,
  fan-out or play, an orchestrator or worker on any API model), the Gemini CLI on a
  host without `sandbox-exec`, a CLI with no child sandbox, and any route while the child
  sandbox is switched off.

- An orchestration engine stage whose role's profile declares `deny_read` is refused when its
  agent is built: a stage takes only the model and effort from the profile, so nothing would
  carry the entries to its child. A profile that fails to load for another reason is refused
  the same way when its file names `deny_read` or cannot be read, since such a stage runs on
  its other settings.

- `python -m lionhub.providers.openai.codex_exec_capture --out <new directory>` records what
  `codex exec --json` writes for fixed prompts (a run asked to write nothing, a run naming an
  unknown model, and a run whose prompt a hook in a scratch codex home blocks; `--case NAME`
  picks them), read-only and with no MCP server, so the cases can be told apart from captured
  output. Each command line is printed before it runs, the command writes nothing outside
  `--out`, runs under the operator's codex home are ephemeral, and no sign-in file is read.

- The codex exec capture has a `scratch_no_hook` case, the hook case's control: the same prompt
  in a scratch codex home with no hook. `--hook-case` runs both.

- `python -m lionhub.tools.seatbelt_read_probe --scratch <dir>` measures, on the volume holding
  `<dir>`, whether lionagi's Seatbelt policy with reads denied by default refuses a read outside
  its roots (a direct read, a stat, a read through a symlink, a listing of the directory above the
  workspace, and files under `/tmp`, `/var/tmp` and `/Users/Shared` spelled through their links)
  while a shell and the interpreter still start. It writes a record keyed by the volume. The
  policy variant (`SeatbeltPolicy.read_roots`) is not used by any launch yet; with it unset the
  policy text is unchanged. With it set, the root directory is readable, every directory and link
  on the way to the running interpreter has its metadata readable (so an interpreter reached
  through links outside the roots starts), and rendering the policy fails if the base policy no
  longer holds its unrestricted read line exactly once.

- A codex `li agent` run whose profile declares `scratch` gets the run's scratch directory as
  one write entry in its permission profile, in every workload and sandbox mode, with `TMPDIR`,
  `TMP` and `TEMP` set to it for the commands the child runs.

- The codex sandbox probe has a `scratch_env` arm, and a scratch launch needs it to have passed.

- `python -m lionhub.providers.openai.codex_read_probe` measures whether a codex binary honours a
  permission profile that denies reads by default and grants a read entry per root, and writes a
  record under `LIONAGI_HOME/codex-read-probes`. `permission_profile_table` takes `read_roots` to
  build such a table. No launch uses either yet.

- `python -m lionhub.providers.anthropic.claude_read_probe` measures, for one `claude` binary,
  whether Claude Code's sandbox with `denyRead: ["/"]` and an `allowRead` list refuses a read
  outside the allowed paths (a direct read, a stat, a read through a symlink, a listing of the
  directory above the working directory, files under `/tmp`, `/var/tmp` and `/Users/Shared`, and
  the Read tool) while reads inside them, a shell and the interpreter still work. It runs the
  binary against a loopback stand-in for the Messages API with a placeholder key, no MCP server and
  its own home and config directories, beside a control run without the read rules, and writes a
  record under `LIONAGI_HOME/claude-read-probes`. No launch reads the record.

- A test freezes the old `lionagi.studio` import paths: every module path at the base of
  ADR-0136 Amendment 5 and every Studio row of the moved-path table, each with the module it
  must resolve to as the same object, and the three kept parent packages importing as
  themselves. A module or row lost in a later change now fails this test instead of dropping
  out of the comparison.

- CI builds the wheel, installs `lionagi[studio]` from it into a fresh environment outside the
  checkout, and runs the Studio boundary checks with that interpreter. The run fails unless
  `lionagi` and `lionhub` are imported from that environment and the installed files match the
  wheel's RECORD. The new `studio-wheel` job is required by the CI gate.

- `lionhub.hooks.hooks_from` reads a Claude Code `settings.json` or a Codex `hooks.json` once
  (an absolute path, no symbolic link as the last component, a regular file of at most 256 KiB,
  strict UTF-8 JSON with an object at the top) and plans what a leg carries from it: hooks become
  `hooks_external` entries tagged `source: imported:<format>`, deny and ask rules are rendered so a
  relative or `/`-anchored rule keeps meaning what it meant where it was written, every other key
  is reported, and a guard that cannot be carried refuses the whole plan, named by key path and
  index. A `Cd` rule carries only when written from the filesystem root (`Cd(//x)`) or the home
  directory (`Cd(~/x)`), and a path rule for `Write`, `NotebookEdit`, `MultiEdit`, `Glob` or
  `Grep`, which Claude Code accepts and never matches, refuses naming the spelling to use.
  Refusals carry no bytes from the file. Nothing calls it yet.

- `python -m lionhub.providers.anthropic.claude_deny_probe` records whether a `claude` binary
  refuses the deny and ask rules `plan_carry` renders for a leg: one rule of each source shape,
  run once with no rules as the control and once with the rendered rules. The record is keyed by
  the binary's resolved path, version and bytes; no launch reads it yet.

- `agent.submit` takes `hooks_from`, `hooks_from_format` and `hooks_from_carry`. The server reads
  the named Claude Code `settings.json` or Codex `hooks.json` once, keeps a digest-checked copy
  beside the job, and refuses a guard the leg cannot apply. A claude_code leg receives the carried
  deny and ask rules as `permissions.deny` in its `--settings` value. Hook entries are refused on
  every provider for now, so a file holding them needs `hooks_from_carry=["deny"]`.

- Agent profiles take `require_hooks: true`: a leg of that role is refused at submit and at spawn when a
  hook declared for it will not run, and a run refused at spawn ends failed with the refusal's text.

- `li o flow --graph FILE` and `flow.submit(graph=...)` run a JSON graph of agent legs as written, with
  no planner or synthesis; each node sees only the results it names under `needs`, and a resume replays
  the run's digest-checked copy of the graph.

- The `lionagi_dir_trust.gate: mcp` setting makes MCP-started jobs load profiles, playbooks and project
  settings from a project `.lionagi` directory only once `li lionagi-dir trust` has recorded it; the
  spawn verbs refuse an untrusted file at submit.

- A test refuses any core module under `lionagi/` that imports or names the Studio backend package
  `lionagi_studio`; only the moved-path table in `lionagi/_moved.py` may name it.

- A CI job runs the core suite with lionhub imports refused and fails when a test module outside
  `tests/hub_dependent_modules.txt` needs lionhub, a listed one no longer does, or the list grows.

- An agent submission's `hooks_from` file can carry hook entries to a leg whose models are all API
  models. Each hook command must match a `trusted_hook_commands` record by argv, resolved program
  and content digest, and a command whose program or file argument the leg can write is refused.

- `li hooks trust --from <path> --format claude|codex [--cwd <dir>]` approves the hook commands of
  a hooks file that was never imported, reading it the way `hooks_from` does.

- `LIONAGI_SCHEDULER_HOLD`: set to a true value, the daemon serves its API with the scheduler engine not started, so schedules can be listed, disabled and enabled while none of them fires. Unset or false, startup is unchanged; any other value stops the start with an error naming the variable. A disabled row stays disabled at the next normal start, a cron row enabled under the hold gets its next fire recomputed, and other rows keep their missed-fire policy.

### Changed

- The daemon's root application is built in `lionhub.serve.daemon.app.create_daemon_app`, and
  Studio attaches to it through `attach_studio`; the daemon alone imports no application module.
  Studio's routes keep their paths; in the OpenAPI document, routes are ordered by their module's
  position in the combined daemon and Studio route inventory, then by registration order.

- A Gemini 4 name with a family word the resolver does not list, such as `gemini-4-flash`, or with
  two family words, is passed to agy as given instead of running as Argon (Medium). agy refuses a
  name it does not serve. `gemini-4`, `gemini-4-high` and `gemini-4-preview` still mean Argon.

- A sandboxed Claude Code child is now denied the whole default Codex home, `~/.codex`, not only its
  `auth.json`: the home's `config.toml` can hold provider keys and MCP server `env` values. An
  `allow_read` exemption that names a path inside another entry its profile leaves denied, such as
  `~/.codex/auth.json` alone, is now refused with that entry named, because it would lift nothing;
  list the directory in the same `allow_read` to lift both. Such a settings file stops every launch
  that reads the child sandbox policy until it is corrected.

- A `codex` command run by a sandboxed Claude Code child on the default Codex home now fails when it
  reads `config.toml`. Under the default policy it already failed at startup, because the home is
  not writable to the child. It used to start only where the settings add `~/.codex` to
  `allow_write`. An `allow_read` exemption for `~/.codex` does not restore it: a read exemption never
  lifts the edit denial, so the home stays unwritable. Run the nested agent on a Codex home outside the
  denied entries, named with `codex_home` and added to `allow_write`.

- A Codex home named in `codex_home` by a profile under `~/.lionagi/agents` is now denied to a
  sandboxed Claude Code child, like the homes in the accounts directory. A global profile that
  cannot be read, or that the profile loader refuses for any of its settings, now stops every
  launch that reads the child sandbox policy (Claude Code, Codex and Pi command-line legs, flow
  workers and the leg host) with an error naming the file, instead of leaving its home readable.
  Before, the same file stopped only launches of its own role.

- A project profile under `.lionagi/agents` is now refused when it shares its name with a global
  profile that sets `account` or `codex_home`, or with a global profile that cannot be checked (a
  symlink whose target cannot be read, or a file that cannot be read or loaded), because loading it
  could silently drop that account. Rename it or remove it; a global profile that names no account
  can still be shadowed.

- The agent profile list leaves out a profile refused for its account settings, names it with the
  reason in a warning, and lists every other profile instead of failing. The MCP `profile_list`
  result also returns it in a `refused` list.

- The account refusal message now says to move the setting to a profile under `~/.lionagi/agents`
  or remove it.

- A leg-host leg's environment now carries the daemon's `LIONAGI_HOME` and `LIONAGI_LOGINS_DIR`,
  so the leg finds subscription accounts in the directory the daemon is configured with.

- The Studio application moved out of the `lionagi` package into its own package,
  `lionagi_studio`, whose source is under `apps/studio/backend/src/`. The wheel ships it beside
  `lionagi` and `lionhub`, and `li studio`, `python -m lionagi_studio` and
  `uvicorn lionagi_studio.app:app` serve it. `lionagi.studio`, `lionagi.studio.services` and
  `lionagi.studio.operator` stay as packages in `lionagi`, so the daemon modules that earlier moved
  to `lionhub` keep their old import paths without the application installed. The first two are
  empty, and `lionagi.studio.operator` only forwards the three names the application's Operator
  package exports.

- A data file read by the old package name, such as a built-in playbook through
  `pkgutil.get_data("lionagi.studio", ...)`, is not found there any more: package data moved with
  the application. Read it through `lionagi_studio`.

- `li studio` reports a Studio application that is not installed, naming the install command,
  before it starts the server and before a hosted launch prints a pairing link. An installed
  application that fails to import stops the server with its import error.

- Each API write-set spec and each confined gemini-cli launch gets a new, empty uv cache of its own;
  the shared uv cache is no longer writable from either.

- `SeatbeltPolicy` takes an opt-in `deny_read` list.

- `lionhub.agent.child_sandbox.credential_deny_read()` returns the one unreadable list the Claude
  Code policy, the API write set and the gemini-cli policy all start from.

- With the child sandbox on, a Codex child's command line carries no `--sandbox` and no `-s`: it
  carries `default_permissions` and a `permissions.lionagi_child` table as the last `-c`
  overrides, with the same write roots and network setting the sandbox mode gave: the network
  is off for a light child and a read-only one, and a heavy workspace-write child takes the user
  config's `sandbox_workspace_write.network_access` (off when nothing sets it). The
  `sandbox_workspace_write` pins are no longer emitted in that state. With the child sandbox off
  the command line is unchanged.

- A Codex launch under the profile refuses `sandbox_mode`, `permissions` and `default_permissions`
  overrides, a user config that sets `default_permissions` or defines `[permissions.lionagi_child]`,
  and a project `.codex/config.toml`. A user config that sets a root `sandbox_mode` is accepted,
  and the leg log says in one line that the command-line profile governs over it.

- Under the profile, an override key is refused when either reading of it names a guarded key
  (`sandbox_mode`, `default_permissions`, `permissions.*`, `profile`, `sandbox_workspace_write.*`):
  split at dots, the way Codex reads command-line keys, or decoded as a TOML dotted key, so a
  quoted part, spaces around a dot or a `\u` escape does not hide it. A profile the run could apply
  (the request's `profile`, a `profile` override, or the root `profile` key of `config.toml`) is
  refused when it sets `sandbox_mode`, `default_permissions` or `permissions`, as a
  `[profiles.<name>]` table or a `CODEX_HOME/<name>.config.toml` file. A request's own `full_auto`
  or `sandbox` setting no longer exempts a user config that turns the sandbox off, because no
  `--sandbox` flag is emitted, and `as_cmd_args()` reaches the same refusals as a launch.

- The profile's write entries are the set the sandbox mode it replaces granted. A read-only child
  has none, its working directory included; a light child writes its working directory only; a
  heavy child writes the child sandbox's roots, the `writable_roots` the run's own overrides set
  (a string, list or tuple, at the root or in the selected config profile, with a leading `~`
  expanded), the `--add-dir` directories and a linked worktree's git roots. A heavy profile
  honours the user config's `exclude_slash_tmp` and `exclude_tmpdir_env_var`. Codex ignores
  `sandbox_workspace_write.*` under a permission profile, so those pins and the caller's
  `writable_roots` overrides are no longer emitted beside it; the table carries them.

- A heavy request that names no sandbox takes the mode Codex would have used without
  `--sandbox`: the user config's `sandbox_mode`, then the selected profile's, and read-only when
  neither sets one. A read-only profile has no write entry at all.

- A denied location is emitted as written, as the sandbox places it (the real path of its
  directory plus its own name) when that differs, and at each link hop. A leading `~` expands
  against the child's `HOME` and the account's home directory, both when they differ, never the
  launching process's `HOME`. A per-profile `allow_read` list is not applied to a Codex child,
  which does not know the agent profile the way a Claude Code child does; the sandbox's default
  read policy applies.

- The probe's arms test what they name. The real-path deny arms open the path for zero bytes
  with `/bin/sh -c ': < "$1"'` (BSD `head -c 0` exits 1 on its own argument check, so those arms
  passed when nothing was denied), and each has a same-run control, the same open on a readable
  file, that must succeed. The deny arm fails when no denied file exists on the host to open.
  The write-entry arm tests an entry only the profile table grants and
  passes no `--add-dir`. The scratch root is a caller-given directory (`--scratch`), by default
  under the lionagi home's `state` directory, and the probe refuses one inside `/tmp`,
  `/var/tmp`, the platform temp directory or `$TMPDIR`. With `TMPDIR` unset the second temporary
  directory arm is recorded as skipped instead of testing `/tmp` twice; that arm is listed in
  `CONDITIONAL_ARMS`, and such a record satisfies a launch whose `TMPDIR` is also unset.
  A new unix-socket arm has the child connect to an in-process listener inside a denied
  directory and passes only when the connect is refused and a same-run connect to a socket
  outside every denied path succeeds, so a launch is refused on a host where Codex's sandbox
  lets the connect through.

- A Codex turn whose CLI exits cleanly without any text or tool call no longer finishes as a
  completed run with an empty answer. It fails with `ProviderEmptyTurnError` and the run reason
  `run.failed.empty_turn`, is not retried, and quotes the end of the CLI's stderr (redacted). An
  MCP job that ends this way carries that text as its `reason_detail`.

- The codex sandbox probe records format 4. It checks the unix-socket refusal once with the network on and once with the network off, and adds a read-only write-root check. A profiled codex launch now needs the socket check of its own network state. When that check did not pass, the launch is refused, and the refusal names the codex version, the binary, the check and the remedies. A probe record of format 3 or earlier no longer admits a launch: run the probe again.

- The codex sandbox probe reads each unix-socket connect by the token it prints
  (`connect=ok`, `connect=<errno name>`, `connect=timeout`); only `EPERM` counts as the sandbox
  refusing, so a connect that finds no socket no longer passes as a refusal.

- Each probe run that connects to the two sockets is bracketed by the probe's own connects from
  outside the sandbox, and a listener's count for the run is read only after the after-run
  connect is counted, so a child connection queued before the listener counted it is not missed.

- The network-off socket arm passes a run whose control connect the sandbox refused as well as
  one whose control connect was reached, and the record names which. On codex 0.162.1 this
  admits network-off profiled launches, which every earlier record refused.

- The probe record is format 5 and keeps every connect's token and count; a format 4 record
  admits no launch, so the probe is run again.

- The default reasoning effort for a codex model launched with no explicit effort comes from the
  codex adapter, `CodexCLIEndpoint.unset_reasoning_effort`, reached through the provider catalog.
  Core no longer imports the codex profile module for it. The outcome is unchanged for every model,
  effort level and profile override. With no codex provider in the catalog, or the hub absent, the
  default is `None` and a launch reports the provider error itself.

- The codex probe record is format 6; a format 5 record admits no profiled codex launch, so the
  probe is run again.

- A codex scratch launch is refused under `bypass_approvals`, with the child sandbox off, and
  for a scratch path over a denied location, the probe record directory, or a `/tmp` or
  `$TMPDIR` the profile makes read-only.

- An empty codex turn whose usage counts are all zero and whose stream had no item now says, before
  the stderr tail, that the prompt did not reach the model, that a prompt refused by a hook before
  the turn started ends this way, and that codex does not report the hook's message. The reason
  stays `run.failed.empty_turn`.

- The Studio boundary check now runs `li schedule validate` and `li schedule export`, human and
  machine, as separate processes over valid and invalid cron, interval, command, flow and playbook
  declarations and over populated declaration-managed and legacy rows, including a partial export.
  It fails if validation leaves any file behind, if export changes a row, or if a command loads the
  Studio application. In the wheel arm the commands run through the installed `li` script.

- `plan_carry` refuses a source project directory or leg working directory that is not absolute,
  or that holds a character the rule syntax reads as a pattern (`*`, `?`, `[`, `]`, `{`, `}`, `(`,
  `)` or a backslash), since a rule pasted with it would name something else in the leg. The
  refusal says which directory was the cause and quotes neither.

- The built-in `pr-review` playbook works again: the launcher fetches the pull request and posts the
  review comment with its own `gh` sign-in, through a new `github-pr` playbook field, so the run's
  agents need no GitHub access.

- `lionagi._flow_spec` moves to `lionhub.orchestration.flow.spec`; the old import path is removed in 2.0.0.

- `lionagi._checkpoint_version` moves to `lionhub.orchestration.flow.checkpoint_version`; the old import path
  is removed in 2.0.0.

- `lionagi._checkpoint_v3_codec` moves to `lionhub.orchestration.flow.checkpoint_codec`; the old import path is
  removed in 2.0.0.

- `lionagi._command_env` moves to `lionhub.tools.command_env`; the old import path is removed in 2.0.0.

- `lionagi._command_env_metadata` moves to `lionhub.tools.command_env_metadata`; the old import path is removed
  in 2.0.0.

- A `Session` used through the SDK no longer writes to the state store: `lionagi.hooks.DEFAULT_HOOKS` is empty, so
  a session's hook bus starts with no handlers. Runs started through the hub (the CLI and the MCP server's agent
  runs) still record their sessions and branches, through
  `lionhub.orchestration.run_persistence.install_run_persistence`. To keep the old behaviour in SDK code, wire the
  handlers by name, for example `build_session_bus({"session.start": ["persist_session_start"]})`.

- `lionagi._spec_limits` moves to `lionhub.orchestration.spec_limits`; the old import path is removed in 2.0.0.

- `lionagi.ln._paths` moves to `lionhub.tools._paths`; the old import path is removed in 2.0.0.

- `lionagi.state` moves to `lionhub.state`; the old import path is removed in 2.0.0.

- `lionagi._log_channels` moves to `lionhub.state.log_channels`; the old import path is removed in 2.0.0.

- `lionagi._cli_worker_context` moves to `lionhub.state.cli_worker_context`; the old import path is removed in 2.0.0.

- `lionagi.hooks._message_retry` moves to `lionhub.state.message_retry`; the old import path is removed in 2.0.0.

- `lionagi.hooks._persistence_handlers` moves to `lionhub.orchestration.run_persistence`: the five `persist_*` handlers leave `lionagi.hooks.builtins`, which forwards their names with a deprecation warning until they are removed in 2.0.0. `lionhub.orchestration.run_persistence` registers them when it is imported.

- `SessionObserver.bind_db_persistence` called without `db=` writes nothing and logs a warning, instead of opening a store for each signal.

- `lionagi.service._subagent_admission` moves to `lionhub.providers._subagent_admission`; the old import path is removed in 2.0.0.

- `lionagi.providers._subagent_admission` now resolves to `lionhub.providers._subagent_admission`; the old import path is still removed in 2.0.0.

- `collect_api_turn` takes an optional keyword-only `estimate_cost`. Without it, core records a turn's tokens with cost and pricing version `None`; the lionhub CLI agent passes `estimate_response_cost`, so its usage records stay priced.

- `estimate_response_cost` moves from the private `lionagi.service._api_telemetry` to `lionagi.service.accounts._pricing`.

- Core modules outside `lionagi.service.accounts` import only its seam: the shared types, the routing scope, the new request guard (`_request_guard`, moved from `_router`, which re-imports it) and the new usage-shape helpers (`_usage_shape`, with `cache_write_split` and `CACHE_WRITE_LIFETIMES`).

- `DataLogger` persists only when it is given a directory. `DataLoggerConfig.persist_dir` now defaults to `None` and `auto_save_on_exit` to `False`, and the settings `LOG_PERSIST_DIR` and `LOG_AUTO_SAVE_ON_EXIT` default to `None` and `False`. Using lionagi as a library no longer writes `data/logs` into the working directory. To keep the old behaviour, set `LOG_PERSIST_DIR` (and `LOG_AUTO_SAVE_ON_EXIT=true` for the save at exit), or pass `persist_dir` to the logger's config.

- Without a directory, a logger at capacity drops its oldest entries instead of writing them out.

- `DataLogger.dump()` and `adump()` with no directory and no `persist_path` raise `ValueError`, and keep the entries.

- The global hook logger no longer writes to `./data/logs` by default, and `Branch.__aexit__` dumps its logs only when its logger has a directory.

- `lionagi.service.accounts._credentials` moves to `lionhub.providers.anthropic.accounts._credentials`; the old import path is removed in 2.0.0.

- `lionagi.service.accounts._ledger` moves to `lionhub.providers.anthropic.accounts._ledger`; the old import path is removed in 2.0.0. The ledger keeps its logger name `lionagi.service.accounts._ledger`, and its store file and schema do not change.

- `lionagi.service.accounts._pricing` moves to `lionhub.providers.anthropic.accounts._pricing`; the old import path is removed in 2.0.0.

- `lionagi.service.accounts._router` moves to `lionhub.providers.anthropic.accounts._router`; the old import path is removed in 2.0.0.

- `lionagi.service.accounts` keeps the routing seam the core reads: the shared types, the routing scope, the request guard and the usage-shape helpers. Without the hub installed, the core has no account engine.

- `lionagi.service._model_spec` moves to `lionhub.providers.model_spec`: the CLI provider tables (backend aliases, the effort, fast, bypass, yolo and repository kwargs, the Claude, Codex and Gemini effort clamps), `parse_model_spec` and `codex_unset_effort_default`. With lionhub installed, importing these names from `lionagi.service.providers` still works with a deprecation warning; the old import path is removed in 2.0.0. Without lionhub that import raises `ModuleNotFoundError`, where `codex_unset_effort_default` used to return `None`.

- `lionagi.service.providers` keeps the effort-suffix grammar: `EFFORT_LEVELS`, `normalize_effort` and `split_effort_suffix`.

- `iModel` reads an effort suffix through the endpoint class's `effort_kwarg` (and its `clamp_effort` when it has one); a model string for a provider whose endpoint declares neither passes through unchanged without importing the hub.

- lionagi, the Studio backend and the agent workbench require Python 3.11 or later. Python 3.10
  reached end of life in October 2026, and the fixed dnspython release supports 3.11 and later
  only. CI and the release workflow test 3.11 through 3.14 for 1.0.0 and later releases.

- `lionagi.libs.frontmatter` moves to `lionhub.orchestration.frontmatter`. With lionhub installed, the old import path still works with a deprecation warning and returns the same module; it is removed in 2.0.0.

- `lionagi._auto`, the CLI command declaration types and the `auto_register` decorator, moves to `lionhub.serve.cli.registration`. With lionhub installed, `import lionagi._auto` still works with a deprecation warning and returns the new module, and its deprecated catalog functions still forward to `lionhub.serve.cli.catalog`; the old path is removed in 2.0.0. Without lionhub, importing either old path raises `ModuleNotFoundError` for `lionhub`.

### Deprecated

- `lionagi.studio` moved to `lionagi_studio`. The old import path, `python -m lionagi.studio`
  included, warns once and is removed in lionagi 2.0.0. The application's loggers keep their
  `lionagi.studio.*` names until then.

### Removed

- `lionagi.service.connections._provider_compat.codex_unset_effort_1x`, a private helper; use
  `lionagi.service.providers.codex_unset_effort_default`.

### Fixed

- A Studio daemon whose start fails or is cancelled part way now stops what it had already
  started (scheduler, launches, Operator, reconnect socket, mirror, warmup) in the normal stop
  order, and every shutdown step still runs when an earlier one fails or the shutdown itself is
  cancelled. A start failure is raised unchanged when its cleanup succeeds; when a cleanup step
  also fails, both are raised together in an `ExceptionGroup`. When the cleanup itself is
  interrupted, the interrupt propagates and the start failure is logged.

- A reconnect channel that fails after binding its socket, including when its accept thread
  cannot start, no longer leaves its socket file behind.

- The daily retention prune no longer holds the state store's write lock for minutes at a time, which
  made schedule fires and other writers fail with `database is locked`. Two partial indexes,
  `idx_sched_runs_chain_parent` and `idx_dispatch_outbox_schedule_run`, let each prune chunk find the
  rows that point at a pruned run without scanning the table; existing stores gain them when the
  schema-managing process opens them, and that first open builds them once, holding the write lock
  while it does.

- Stopping the transcript mirror during daemon shutdown cancels its tail when the stopping call is itself
  cancelled, instead of leaving the tail running.

- A second interrupt during an already interrupted daemon shutdown is logged at error level with its
  traceback instead of being dropped; the first interrupt still propagates and every shutdown step still runs.

- The six statements in each session chunk of the retention prune that clear or delete the chunk's
  session references no longer read every terminal session in the store: each re-checks that the
  sessions it touches are still terminal by looking them up by id. A partial index,
  `idx_dispatch_outbox_session`, lets the `dispatch_outbox` statement find its rows without scanning
  the table; existing stores gain it when the schema-managing process opens them, and that first open
  builds it once, holding the write lock while it does.

- A session chunk of the retention prune that has no messages to delete no longer counts every
  progression in the store while it holds the write lock, and a malformed progression collection
  outside its sessions' history no longer stops it. A chunk that has messages to delete still fails
  on malformed JSON before its archive is written. The `non_array_survivor_progressions` warning is
  logged only by chunks that counted.

- The MCP server's `play.submit` and `flow.submit` resolve a named playbook under the op's
  `cwd`, where the spawned run resolves it, rather than under the server's own directory. A
  project's `.lionagi/playbooks/` playbook is no longer refused as not found, and a same-named
  playbook beside the server is no longer the schema checked. `help` takes a `cwd` beside
  `playbook` to return the matching schema and fingerprint.

- The codex sandbox probe reads a step's exit status when the step's output has no trailing
  newline. The network arm (`heavy_network_on`) failed on hosts where the network did reach
  the probe's stub, because `curl -s` output ran straight into the exit-status marker.

- `scripts/fold_changelog_fragments.py` no longer folds when given `--help` or an argument it does not know. It prints the usage, or refuses the argument, and changes no file. A new `--check` option validates the fragments and the fold without writing anything.

- The codex exec capture writes `stdout.jsonl` and `stderr.txt` one line per line of output,
  newlines kept, with secrets removed per line; before, the log redaction turned every newline
  into the two characters `\n` and each file was a single line.

- A Codex turn input longer than the CLI's limit is now refused with the same input-refusal error whether the request was built that way or copied from a smaller one, instead of a plain `ValueError` on the copied request. A judge whose oversized copied Codex request is refused this way now raises the refusal rather than returning a pass with a judge error.

- A judge whose containment or exclusive-selection refusal has an unreadable cause now raises that refusal itself, not the error its cause read raised.

- The JSON response-format prompt no longer tells the model "No triple backticks" right after asking for a JSON code block, on the same line as the closing fence. The fence now ends its line, and the guidance says not to put triple backticks inside JSON string values.

- The OpenAI chat request and the agent's reasoning-effort handling now read one shared classification of OpenAI model names (reasoning, non-reasoning, or unlisted), so both always agree on whether a model takes `reasoning_effort`. The classification reads a model id the way the developer-message choice already did: a routing prefix such as `openrouter/openai/` is dropped, case is ignored, and a fine-tuned `ft:` id is judged by its base model. A routed or fine-tuned reasoning model therefore drops sampling parameters such as `temperature`, and a fine-tuned non-reasoning model drops `reasoning_effort`, where both used to be passed through unjudged.

- The Claude Code read probe now kills the probed binary's process group before it collects the
  binary's process, so the kill cannot reach another group that took over the id. The exit is
  observed with kqueue, or with `os.waitid` and `WNOWAIT` where kqueue is absent.

- A coding tool command whose exit watch kqueue refused with an error other than "no such
  process" is now waited on until it exits or reaches its deadline. Before, the refusal was
  read as the command's exit, and a command that had closed its output could come back with no
  return code while it was still running.

- `flow.submit` with `resume` and no prompt is admitted and reaches the flow's resume path, as
  `li o flow --resume` does. A new flow with no prompt is still refused.

- Studio approvals: a grant or consume that reaches an approval after it has expired now marks it
  expired, records the expiry in the evidence chain and answers 409 "has expired". Before, an
  approval that expired between the read and the status change could still be granted or consumed.

- `li agent` with `--mcp-config` now keeps a copy of the MCP servers it was handed in the run
  directory, and a resume, manual or automatic, replays that copy instead of re-reading the named
  file. A resume whose copy is missing is refused and names `--mcp-config` and `--no-mcp-config`.
  Branches recorded before this change still read the named file.

- The codex sandbox probe now runs codex with `--disable apps --disable plugins`, as a contained
  codex launch does, so it certifies the profile under the same features and no longer fetches
  the plugin catalog over the network at startup.

- The Claude read probe gives each run its own Claude temp directory and grants only that one,
  checks that Bash command output lands inside it, grants each link to the interpreter without
  the directories on the way, and counts a Bash read as refused only when the refusal names the
  path. Both Claude probes now start the child with `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`.

- A Claude Code leg's file tools are denied edits to the job's MCP server snapshot
  (`mcp/jobs/<id>/mcp-servers.json`), which an agent or flow resume reads again, so a leg can no
  longer change the servers a later run of the same job is given.

- In an MCP job with the `.lionagi` trust gate on, a flow or fanout worker refused for an untrusted
  project profile now ends the run with the refusal printed whole, naming the worker, and `li` exits 1;
  it printed a traceback before.

- The engine deadline test asserts that the watchdog cancelled the call in flight instead of holding
  the run to a 2 s wall-clock bound that a loaded runner exceeds.

### Security

- The attached application is no longer handed the daemon's launch and access modules, and the
  reconnect key is no longer kept on the application's state; neither a handler nor a response or
  log line carries the admission bearer, pairing codes, decision capabilities or the reconnect key.
  This bounds what the application is handed: it runs in the daemon's process, so code that imports
  a daemon module can still reach that material.

- A sandboxed Claude Code child is denied each account's sign-in: the accounts directory, each token
  file, each `.env` file a row reads and each listed Codex home, at the path as written and at the
  path it resolves to. A token kept in the macOS keychain stays readable to such a child; keep a
  token that must stay out of a Claude Code child's reach in a token file or a `.env` row. A Codex
  child is not denied these reads, and a Codex home set only by a profile's `codex_home:` or by
  `agent_env` is not on the deny list.

- An API-model leg launched with `api_tools: write`, whose editor and bash run under a macOS
  Seatbelt policy, and a gemini-cli leg launched with yolo, which runs the whole Antigravity CLI
  under one, can no longer read or overwrite the child sandbox's credential locations
  (`DEFAULT_DENY_READ`: `~/.ssh`, `~/.secrets`, cloud and package-registry credential files, the
  agent CLIs' login files, shell histories and others), lionagi's own `.env`, or any sign-in the
  subscription accounts directory keeps or names (the directory, its token files, the `.env` files
  its rows read and its Codex homes). A denied path is denied as written, at every link it passes
  through and where it resolves. An accounts file that cannot be read refuses the launch.

- Neither policy lets a networked command reach the keychain service any more.

- With the network on, neither policy lets a command connect to a unix socket inside a denied
  path (a local store's server socket, an agent socket), so a daemon there cannot read or
  write for it.

- Neither policy lets a command connect to the Studio daemon's reconnect socket, which answers
  with a pairing code and the daemon's key, when the daemon keeps its socket where the
  launching process resolves it (the same store setting and home). The Claude Code child
  sandbox also lists that directory as unreadable.

- A Codex child under the child sandbox is now denied reading the credential locations the
  child sandbox lists, and its own Codex home, as Claude Code children already were. The child
  runs under a permission profile, and a launch is refused before the process starts unless a
  probe record shows that the codex binary it runs enforces the profile. The record is written by
  `python -m lionhub.providers.openai.codex_sandbox_probe`, and its directory is on the child
  sandbox's edit-deny list so a child cannot forge one.

- The probe record directory is now also a deny entry of the Codex permission profile, resolved
  through symlinks as the other deny entries are. A write root (`--add-dir`, a caller's
  `writable_roots`, the child sandbox's roots or a linked worktree's git roots) that contains the
  record directory or lies inside it is refused before the launch, and so is such a working
  directory for a launch that is not read-only. The record is keyed by the
  resolved path, the version and the SHA-256 of the binary's bytes, so a binary replaced in place
  has no record, and the binary a launch looks up is the one found on the `PATH` of the child's
  final environment, by the lookup the spawn uses. Records of the earlier format are not read:
  run the probe again.

- A write root (`--add-dir`, a caller's `writable_roots`, the child sandbox's roots or a linked
  worktree's git roots), and the working directory of a launch that is not read-only, is refused
  when it is, holds or lies inside a denied location, the child's `CODEX_HOME` included, so no
  launch rests on a read denial winning over a write grant on the same path.

- Limit: the probe refuses a scratch root inside the temp directories it can name (`/tmp`,
  `/var/tmp`, the platform temp directory, `$TMPDIR`). It cannot list every other location a Codex
  version leaves writable under `:workspace`, so a caller-given scratch directory elsewhere that the
  profile leaves writable is the caller's to avoid.

- Limit: the profile's deny entry and the write-root refusal keep a Codex child from writing the
  probe record directory; they do not stop another process of the same account from writing it. The
  write-root refusal compares the spellings it sees when the command line is built, and a link made
  later is not seen.

- The `deny_read` entries of `child_sandbox` in `~/.lionagi/settings.yaml`, and of its `extends`
  files, now reach the two sandbox policies lionagi builds itself: the API write set's bash and
  editor, and the confined gemini-cli process. Before, both took only the built-in credential
  list, so a path the user added there was denied to a Claude Code child and still readable to
  those two. They take the list a Claude Code child launched without a profile is denied, with no
  profile's `allow_read` exemption, and `enabled: false` does not shorten it there. A malformed
  `child_sandbox` block now refuses their launch too, with no opt-out in the message.

- On a volume mounted with ownership ignored (an external APFS disk's default), the Seatbelt
  policy of the API write set and the gemini-cli process let a confined command hard-link a file
  outside the writable roots, or the workspace's `.git/config`, into the workspace and then write
  it. The policy now denies the link operation outside the writable roots and under each
  read-only and unreadable path.

- A write-capable API launch (`api_tools: write`) is refused unless the volume of every writable
  root has a passing record from `python -m lionhub.tools.seatbelt_link_probe --scratch <dir>`,
  which tries those links on the volume holding `<dir>`. The record is keyed by the volume UUID,
  the kernel and the policy text, so a kernel update or a policy change asks for a new probe.

- A Claude Code child reads a non-empty `mcp_servers` set from a file only the launching user can
  read, named on its command line, and no longer from the command line itself. The file is removed
  once the child is gone. Every header value (whole and by each word after the first) and every
  `env` value under a credential-reading name, each also in its JSON-escaped form, are removed from
  the messages the spawn logs and raises. Matching is literal, so a value the child transforms in
  another way is not removed; a credential inside a server's `url` or in the `args` of a stdio
  server is not declared by this rule; an `env` value under a name the credential rule does not
  match is not declared; a value under eight characters is not redacted.

- The Codex sandbox probe requires a new arm, `read_only_cwd_write_refused`: under the profile a
  read-only launch builds, a write into the working directory must be refused and leave no file,
  while a read in the same run succeeds. The probe record format goes from 2 to 3, so a record
  written before this release no longer satisfies a launch; run the probe again before starting a
  confined Codex child.

- Dependency floors move to fixed releases: `opentelemetry-api` 1.45.2 (GHSA-mf5v-w3w3-f6cg,
  quadratic-time `traceparent` parsing), `dnspython` 2.9.2 (GHSA-vvf4-9x63-8xvv, excessive memory
  and CPU use) and `joserfc` 1.7.6 (GHSA-jpxq-7h8p-2q76 and GHSA-9pg5-8c7x-5hfx, unbounded JWE
  recipients and an oversized compact JWS allocation).

- The Studio frontend and the VS Code extension lock `minimatch` 11.0.1 or later
  (GHSA-g3hv-75wg-m249, glob pattern amplification), and the Studio frontend locks `seroval`
  1.6.11 or later (GHSA-f86p-h4j2-7qgj and GHSA-9wx9-5pv9-3349, code and script injection in
  serialized output).

## [0.38.0] - 2026-11-18

Breaking: Claude Code child agents now run in Claude Code's sandbox by default. Their commands
cannot read credential locations, neither they nor the file tools can write outside the working
directory and the toolchain caches, and the file tools cannot change the configuration later runs load. The sandbox needs
Claude Code 2.1.323 or newer and a sandbox backend (built into macOS; bubblewrap and socat on Linux
and WSL2); set `child_sandbox: {enabled: false}` in `~/.lionagi/settings.yaml` to opt out. The
state store moves to schema version 7, and writing to an older store now needs an explicit
migration: run `li state migrate` during the upgrade, or set `LIONAGI_STATE_AUTO_MIGRATE=1`. Codex
launches from `li agent` and orchestration turn off the signed-in account's apps and plugins unless
the agent profile sets `contain_account_integrations: false`. Anthropic API agent legs size their
output limit by effort (65,536 tokens at `xhigh` and `max`) and accept a profile
`max_output_tokens`. The `lionagi.cli`, `lionagi.agent`, `lionagi.tools`, `lionagi.integrations`
modules and most `lionagi.studio` modules move under `lionhub`; each old path keeps working with a
deprecation warning until 2.0.0. Eighteen security fixes are listed under "Security".

### Added

- `ReviewVerdict.served_models` lists every leg a review run built (each reviewer, a fallback
  reviewer when one ran, each verifier, the clean audit and the synthesis), in the order the legs
  finished; a leg whose construction fails makes no call and has no row. Each `StageServed` row
  gives the stage, agent name, the model the engine asked for and `served`, the model the provider
  named for the leg's most recent call that reached it. `served` is `None` when the provider named
  none or the call itself failed (an error raised on the client after the provider named a model
  keeps that model on a streamed call and clears it on a non-streamed one), and a call that never
  left the client does not change it. A reviewer,
  verifier, fallback or clean-audit leg whose call failed still has a row; a failed synthesis call
  emits no verdict. `served_model` still names the synthesis call.

- CI runs the compatibility-mode tests on each supported aiosqlite release (0.22.0 and 0.22.1) and
  on SQLAlchemy at its floor (2.0.38) and its newest release (2.1.6), checking before the tests
  that the installed versions are the ones the row names.

- An agent profile can set a Claude Code agent's tool set with `tools`, `allowed_tools` and
  `disallowed_tools` in its frontmatter, each a list of tool names. They reach the agent's
  `--tools`, `--allowedTools` and `--disallowedTools` in `li agent`, on resume, and for the
  workers and orchestrator of `li o flow` and `li o fanout`. A `light` workload still adds its
  own denials to the profile's `disallowed_tools`. A profile that declares any of the three for a
  model on another provider, or gives one a value that is not a list of non-empty tool names, is
  refused when the agent starts, with the field named.

- A worker run with `contain_user_settings` can have its role narrow its tools and never widen
  them. The role's `tools` replace the default list and must all be among the tools containment
  grants; its `allowed_tools` may name only those tools or the tools of the MCP servers the run
  hands the worker. Each `allowed_tools` entry must be one rule: a tool name, optionally followed
  by one parenthesised argument pattern such as `Bash(git status:*)`, which is judged by its tool
  name. Anything else, an entry that carries two rules included, is refused when the worker is
  built, naming the tool or entry, the role and the granted set.

- An agent that a worker spawns with no role named, which is a copy of the orchestrator's
  branch, no longer takes the tool fields of the orchestrator's profile, which confine the
  orchestrator only. It runs as a worker with no role does, so a contained spawn is no longer
  refused when the orchestrator's profile lists a tool that a contained worker does not get.

- Check pull requests for unapproved data files and oversized JSON files.

- Agent profiles can declare `mcp: none` to launch without MCP servers. Containment follows reactive spawns and remains in force when applied during resume; a conflicting explicit MCP configuration is refused. The unreadable-frontmatter scan runs in linear time.

- Unreadable profile frontmatter containing MCP text or a backslash is refused until its YAML is fixed.

- Added a read-only engine preset catalog with paginated browsing and availability information.

- `UnparsedResponse.reason` carries the reason `parse()` gave up under `handle_validation="return_value"`:
  no readable JSON, no text at all, a reply stopped at its output token limit, or the schema rejection
  message. It survives `copy`, `deepcopy` and `pickle`.

- API usage in run records includes the model reported by the provider when the response names one.

- API run records include provider-reported request and run token counts, plus estimated costs in nanodollars when pricing is available.

- Terminal `--notify` callbacks include the run's final response, capped at 4,096 bytes with a
  truncation flag, and a path to the full response in the run directory.

- `POST /api/launches/` accepts `action_cwd`, an existing absolute directory on the daemon's host that the launched process runs in; anything else is refused with 422 before the launch starts.

- Use one JSON schema for executable terminal notices and accept `--notify-sender` on CLI run commands.

- Leg-host mode for the Studio daemon (`LIONAGI_STUDIO_LEG_HOST=1`): it runs Claude Code agent legs for a caller on another machine, each in a detached worktree checked out at a full commit the caller names, with an allow-listed environment, no MCP servers and the child sandbox enforced, and keeps each leg's final output. Every other write route answers 403. See the remote legs guide.

- `li remote {run,status,output,cancel}`: run an agent leg on a leg host named in `~/.lionagi/remotes.yaml`, whose token is read from its own `LIONAGI_REMOTE_*` variable and sent only to that host.

- Let user settings quiet the missing MCP configuration warning.

- Resume an MCP agent job from its own saved snapshot by full run ID. The
  submit handle reports the resolved branch ID. Job status and terminal
  notices report the branch ID when the job has an available, eligible saved
  snapshot. A branch that moved to the subscription route reports null and
  refuses resume with the CLI's reason.

- Add a checked provider inventory for endpoint declarations, aliases and
  context-window lookup order.

- Add `StateDB.validate_progression_message_id` for checking progression
  message IDs before opening a store or starting an import transaction.

- Add `li doctor --probe-anthropic-account` to verify an Anthropic billing block and record a confirmed clear in the credential ledger.

- Accept a runtime provider catalog when restoring a branch so its stored
  models use the endpoints selected by the caller.

- Agent profile key `max_output_tokens` sets the output limit of every Anthropic model of an API leg, over the default and over a limit the model names. On a model of another provider it is refused before the first request.

### Changed

- `EndpointRegistry.register` refuses a provider key or alias that the bundled provider catalog
  declares, with `ProviderAliasCollisionError`, unless the class's `module:qualname` equals the
  diagnostic id of one of the endpoints the catalog declares for that provider. Registering a
  custom class under a built-in provider's name (for example `openai`) used to succeed; register it
  under its own provider name instead. Inside a plugin provider module the refused class is skipped
  with a warning, and the module's other endpoints still register.

- The minimum SQLAlchemy is now 2.0.38 (`sqlalchemy[asyncio]>=2.0.38`, was `>=2.0.0`). Before
  2.0.38 SQLAlchemy's aiosqlite dialect gives file databases no connection pool, and the
  compatibility mode for stores another schema lineage manages is tested and supported only with
  pooled connections. Upgrade SQLAlchemy if an environment pins an older 2.0 release.

- An explicitly supplied provider catalog is no longer extended by the generic OpenAI-compatible
  endpoint: asking it for an endpoint it does not declare, for a provider it declares with more
  than one endpoint, now raises `ProviderNotFoundError` naming the catalog and the endpoints it
  declares, whatever `openai_compatible` or `base_url` say.

- `iModel.from_dict` follows the same rule when given a catalog: restoring a model whose stored
  endpoint the catalog does not declare for its provider raises instead of rebuilding the stored
  endpoint as a generic one. Omitting the catalog is unchanged, as are a provider the catalog does
  not declare and a provider that declares a single endpoint, which still selects that endpoint
  for any endpoint name.

- Selecting a bundled provider whose implementation cannot be imported now raises, where the
  failure used to be logged and skipped and the request fell through to the generic
  OpenAI-compatible endpoint or to `ProviderNotFoundError`. An internal import failure, a syntax
  error or a defect in the endpoint's factory raises `ProviderActivationError` (reason
  `activation_failed`, original exception chained). A `ModuleNotFoundError` counts as a missing
  optional dependency only when its `name` equals a top-level import root the endpoint declares;
  then `MissingFeatureError` is raised. The failure is kept per endpoint, so repeated selection
  does not repeat the warning, and other providers stay usable.

- With the bundled provider hub missing from the installation, selecting a built-in provider
  raises `MissingFeatureError` (feature `providers`, the requested provider, distribution
  `lionagi`) instead of `ProviderNotFoundError`. A request that asks for the generic
  OpenAI-compatible endpoint, with `openai_compatible=True` or with `base_url=`, raises the same
  error, because a 1.x installation without the hub is incomplete and the generic endpoint does not
  hide that. A hub that is installed but cannot load never gives way to the generic endpoint
  either. Providers that are registered or come from plugins still resolve.

- `list_providers()` and `failed_providers()` activate each endpoint the way a selection does.
  An activation failure, an import error or a syntax error or a defect in the endpoint's factory
  included, no longer stops the listing: `list_providers()` completes instead of raising on a
  defect, and the other endpoints and providers still load. `failed_providers()` returns one row
  per provider with a failure, naming the provider's first failed endpoint and carrying the source
  and reason of the error a selection of that endpoint raises. The failure is kept per endpoint,
  so a listing does not call a factory that already failed in a selection or repeat its warning,
  and a selection does not call one that a listing saw fail.

- `list_providers()` returns the rows of the built-in endpoints in the bundled catalog's order
  whichever providers were selected first, then the rows registered by callers and plugins, with
  the test-only scripted provider's after the entries registered before the load.
  `failed_providers()` follows the catalog's order.

- A provider the bundled catalog declares is answered by its declared endpoints alone. A class
  registered under the module and qualified name of a declared endpoint no longer answers a request
  that names no endpoint ahead of the declared default.

- A flow or fanout run whose orchestrator is a codex model and is given a non-empty `--mcp-config`
  set now stops at setup with a `ConfigurationError` when a codex profile is selected: a root
  `profile` key in `$CODEX_HOME/config.toml`, a profile named on the request, or a `profile`
  override. Before this release the same run started and loaded the profile's servers beside the
  named set. A profile can declare servers that an exclusive set cannot switch off, so the run is
  refused rather than started with servers outside the set. To run it, remove the profile
  selection, or pass `--no-mcp-config` to run the orchestrator with no MCP servers.

- The design records under docs/adr cite Python code by the symbol that holds it, by one unique quoted line, by
  the module alone, or by a line pinned at a commit, in place of `path.py:N` line numbers.
  tests/docs/test_adr_code_citations.py checks that each cited symbol, quote and pin resolves, and fails
  when a record gains a `path.py:N` citation. Line numbers written in running prose are not checked, and citations
  of other files, such as SQL schemas and other records, still use line numbers.

- Tests for packages already moved to LionHub now live under `lionhub/tests`; the
  LionHub README describes the current layout and import compatibility paths.

- The schedule CLI shares host and URL resolution between human and machine
  commands without importing the Studio command module for machine requests.

- Correct the progression and CLI extraction design records to match current behavior and source citations.

- Built-in CLI command discovery now lives in `lionhub.serve.cli.catalog`; command names,
  aliases and lazy loading are unchanged.

- Engine preset updates now preserve omitted fields, clear explicit nullable overrides, and validate kind-specific options atomically. New presets follow the runtime registry; unrelated edits preserve legacy options. Preset writes reject option values with trailing newlines.

- `lionagi.cli._argtypes` moves to `lionhub.orchestration.arguments`; the old import path is removed in 2.0.0.

- `lionagi.cli._code_identity` moves to `lionhub.serve.diagnostics`; the old import path is removed in 2.0.0.

- Importing the orchestration package or its prompt constants now loads orchestration functions only when requested.

- `lionagi.cli._logging` moves to `lionhub.orchestration.console`; the old import path is removed in 2.0.0.

- `lionagi.cli._mirror_settings` moves to `lionhub.serve.mirror_settings`; the old import path is removed in 2.0.0.

- `lionagi.cli._project` moves to `lionhub.orchestration.project`; the old import path is removed in 2.0.0.

- `lionagi.cli._mcp_resolve` moves to `lionhub.orchestration.mcp_config`; the old import path is removed in 2.0.0.

- `lionagi.cli._team_service` moves to `lionhub.orchestration.team`; the old import path is removed in 2.0.0.

- `lionagi.cli._engine_definitions` moves to `lionhub.orchestration.engine_definitions`; the old import path is removed in 2.0.0.

- `lionagi.cli._util` moves to `lionhub.orchestration.job`; the old import path is removed in 2.0.0.

- `lionagi.cli._inspection` moves to `lionhub.orchestration.inspection`; the old import path is removed in 2.0.0.

- `lionagi.cli._providers` moves to `lionhub.orchestration.spawn`; the old import path is removed in 2.0.0.

- `lionagi.cli._orchestrate_parsing` moves to `lionhub.orchestration.flow.parsing`; the old import path is removed in 2.0.0.

- `lionagi.cli._schedule_parsing` moves to `lionhub.orchestration.schedule.parsing`; the old import path is removed in 2.0.0.

- `lionagi.cli._mirror_service` moves to `lionhub.serve.mirror`; the old import path is removed in 2.0.0.

- `lionagi.cli._runs` moves to `lionhub.orchestration.runs`; the old import path is removed in 2.0.0.

- `lionagi.cli._kill_service` moves to `lionhub.orchestration.kill`; the old import path is removed in 2.0.0.

- `lionagi.cli.orchestrate._checkpoint` moves to `lionhub.orchestration.flow.checkpoint`; the old import path is removed in 2.0.0.

- The moved-module import hook now looks up only the rows whose first name component matches the import, so unrelated imports skip the table.

- `li agent` on an `anthropic/<model>` profile with the read tool set (`api_tools: read`) now moves to `claude_code/<model>` when the account router refuses the run's first request for spend, before anything was sent: on `budget_exhausted`, or on `account_blocked` when every blocked account hit its spend ceiling.
  The run prints one warning naming the refusal code, the new model and the directory its read tools are granted under, records the original model, the model used and the refusal code in `subscription_fallback` in `run.json`, and records `claude_code` and its model as the run's provider and model.
  The moved run has only Claude Code's `Read`, `Grep` and `Glob` tools, each granted only under the run's working directory (resolved, the root the API route's reader is held to) and denied the names that reader refuses there (`.env`, `.netrc`, `.htpasswd` and private key files, at any depth, in any spelling that case-folds to one of them, and everything below a directory with one of those names, a recursive search included), runs in Claude Code's `dontAsk` permission mode, which refuses every call those grants do not cover, a symlinked path that leaves the directory included, has no permission bypass whatever its `yolo` and `bypass` were, no MCP server and no MCP config of its own, and reads no user, project or local Claude Code settings.
  Its Claude Code process gets this process's environment without the credential names the API route's commands went without (the names the run's configuration declares, the shared sensitive-name patterns and the shell startup names), keeping only Claude Code's own `CLAUDE_CODE_OAUTH_TOKEN`, and a configured secret lookup fills none of its declared names into that process except that token; the fallback never carries an API key into the Claude Code CLI, so an `ANTHROPIC_API_KEY` is never billed in place of the subscription.
  `subscription_fallback` also records `tools`, the `--tools` value the run continued with, `allowed_tools`, the rules granting those tools under the working directory, `disallowed_tools`, the rules denying them the protected names, `permission_mode`, `env_removed`, the sorted names (never the values) of the variables this process held that the moved process's environment does not carry, and `env_fill_skipped`, the sorted names the secret lookup may not fill into it.
  A run does not move, prints one warning saying why and fails with the routing error when it is pinned to an account with `LIONAGI_API_ACCOUNT`, when it was refused with `account_blocked` for any other block reason or its block reasons cannot be read, when it has the write set or any set other than the read set, when its working directory's path has a character other than letters, digits, `.`, `_`, `-` and `/`, which a permission rule cannot carry literally, or a protected name in any of its components, when the credential names to remove cannot be read, or when its Claude Code request does not take the child environment, the lookup's skip set or the permission rules.
  A refusal after a reply, any other router code, any other provider and a resumed branch still fail with the routing error, and a run moves at most once; a branch that moved is not resumed, because the reduced environment its Claude Code process ran with is not saved with it.

- Added rejection zero and stream usage estimate settlement bases to the provider attempt ledger, with their evidence validated and recorded. The Anthropic Messages provider does not settle attempts through them yet.

- Recorded settlement evidence and the HTTP status that ended an attempt in nullable ledger columns.

- Schedule declaration parsing and export, `lionagi.studio.services.schedule_declaration` and
  `lionagi.studio.services.schedule_export`, no longer import the scheduler runtime, the Studio application or FastAPI.

- Schedule validators move into `lionagi.studio.services.schedule_action_validation` (action-field validators, from
  `lionagi.studio.scheduler.subprocess`) and `lionagi.studio.services._schedule_validation` (`validate_rate_limit`,
  `merged_page_limit` and the GitHub repository validator, from `lionagi.studio.scheduler.admit` and
  `lionagi.studio.scheduler.github`). The old modules import the same objects.
  `lionagi.studio.scheduler.subprocess._RESERVED_FLOW_FLAGS` is no longer bound there; code that patched it must patch
  `lionagi.studio.services.schedule_action_validation`.

- `lionagi.studio.scheduler.github._MERGED_MODE_MAX_PAGES` is no longer bound there; the merged-scan page limit reads
  `lionagi.studio.services._schedule_validation._MERGED_MODE_MAX_PAGES`, so code that patched it must patch that name.

- Scheduler timezone resolution, its snapshot and report move from `lionagi.studio.config` into
  `lionagi.studio.services.schedule_timing`, together with `resolve_schedule_timezone` and
  `resolve_schedule_cadence_seconds` from `lionagi.studio.scheduler.engine`. Execution-root resolution moves into
  `lionagi.studio.services.schedule_execution_root`, and the stored-project lookup `get_project` into
  `lionagi.studio.services.project_lookup`. The old modules import the same objects.

- Code that patched one of these private names on its old module, such as `lionagi.studio.config.SCHEDULER_TZ`, must
  patch the new module, because the moved functions read the new module's globals.

- Codex launches started by `li agent`, orchestration planners, and orchestration workers now turn off the signed-in account's apps and plugins by default, including launches without a role profile. To opt out, launch through an agent profile that sets `contain_account_integrations: false`; naming `account_connectors` continues to grant access for that launch. A branch cloned from the orchestrator (a spawned flow node, fanout synthesis) does not carry its connectors; it is contained unless the orchestrator opted out with `contain_account_integrations: false` and named no connectors, in which case the clone keeps that opt-out. Library entry points (`AgentSpec` / `create_agent`, `OrchestrationEngine`, a codex request built directly) keep their opt-in default; see #4267.

- A routed Anthropic Messages attempt refused with HTTP 400 `invalid_request_error` or HTTP 529
  `overloaded_error` now settles at zero cost instead of staying open at its reserved ceiling. A 529
  still raises the same retryable error, and every other refusal keeps the ceiling.

- A routed Anthropic Messages stream that ends before `message_stop` after reporting its output count
  now settles at that usage plus a margin of at least 1024 output tokens, instead of staying open at
  its reserved ceiling. Streams with no reported output count, conflicting models or unpriceable
  usage keep the ceiling.

- `lionagi.studio.services._schedule_validation` moves to `lionhub.orchestration.schedule.validation`; the old path is deprecated in 0.38.0 and will be removed in 2.0.0.

- `lionagi.studio.services.schedule_action_validation` moves to `lionhub.orchestration.schedule.action_validation`; the old path is deprecated in 0.38.0 and will be removed in 2.0.0.

- `lionagi.studio.services.schedule_timing` moves to `lionhub.orchestration.schedule.timing`; the old path is deprecated in 0.38.0 and will be removed in 2.0.0.

- `lionagi.studio._timezone_rules` moves to `lionhub.orchestration.schedule._timezone_rules`; the old path is deprecated in 0.38.0 and will be removed in 2.0.0.

- `lionagi.studio.services.schedule_execution_root` moves to `lionhub.orchestration.schedule.execution_root`; the old path is deprecated in 0.38.0 and will be removed in 2.0.0.

- `lionagi.studio.services.schedule_declaration` moves to `lionhub.orchestration.schedule.declaration`; the old path is deprecated in 0.38.0 and will be removed in 2.0.0.

- `lionagi.studio.services.schedule_export` moves to `lionhub.orchestration.schedule.export`; the old path is deprecated in 0.38.0 and will be removed in 2.0.0.

- `lionagi.studio.services.project_lookup` moves to `lionhub.orchestration.project_store`; the old path is deprecated in 0.38.0 and will be removed in 2.0.0.

- `lionagi.studio.services._db` moves to `lionhub.orchestration.state_store`; the old path is deprecated in 0.38.0 and will be removed in 2.0.0.

- `QUICK_CREATE_KINDS`, `build_quick_create_parser` and the quick-create trigger and policy flag builders now live in
  `lionhub.orchestration.schedule.parsing`, and the nested-agent refusal printer in `lionhub.orchestration.console`.
  `lionagi.studio.cli` imports the same objects. Code that patched one of these names on `lionagi.studio.cli` to change
  behaviour inside its new owner must patch `lionhub.orchestration.schedule.parsing` or `lionhub.orchestration.console`.

- The credential ledger now closes an open reservation older than its lease (two hours by default) at zero
  cost on the next admission that names its account, for the current credit period only, so a leaked hold no longer
  keeps an account's budget reserved. Each closure writes a reconciliation adjustment naming the attempt, its age
  and its scope; complete or estimated usage that arrives later for a closed attempt is recorded as a correction at its cost (a stream estimate is checked as on an open attempt), typed zero evidence changes nothing, and none of it blocks the account (a correction too large to fit the account's signed 64-bit total is refused). ADR-0126 Amendment 11 records the decision.

- The `li studio` launcher now lives in `lionhub.serve.cli.studio` and the `li schedule` client in `lionhub.serve.cli.schedule`; the
  command catalog selects them there, and `li schedule` no longer imports `lionagi.studio.cli`. Through 1.x,
  `lionagi.studio.cli` still exposes every name it defined, and every name it re-exported from
  `lionhub.orchestration`, as the same object. Modules and helpers it imported only for its own use,
  such as `json` or `lionagi._log_channels.warn`, are no longer attributes of it. A patch on a
  `lionagi.studio.cli` attribute no longer reaches the moved code, which looks its names up in its new module: patch
  `lionhub.serve.cli.studio` or `lionhub.serve.cli.schedule` instead.

- A routed Anthropic request rejected with HTTP 400 `invalid_request_error` whose message begins with the
  credit-balance or spend-limit text now blocks its account in the same ledger transaction as the zero settlement,
  so new conversations stop selecting an account that cannot serve them. The call still fails with
  `request_rejected` and is not retried on another account. `AccountRoutingError.billing_block`
  (`credit_balance_low` or `spend_limit_reached`) and the error message name the remedy: an operator unblocks the
  account after the credit is topped up or the spend limit resets. `CredentialLedger.settle_billing_rejection`
  performs that settle; `CredentialLedger.settle` is unchanged. ADR-0126 Amendment 12 records the decision.

- The scheduler's execution, reaper, maintenance and terminal settings, `SHOWS_ROOT` and the boolean flag parser now
  live in `lionhub.orchestration.scheduler.settings`; process liveness, the process snapshot cache and phantom
  detection in `lionhub.orchestration.scheduler.liveness`; the show artifact helpers and `read_json_file` in
  `lionhub.orchestration.scheduler.show_artifacts`; and `_user_label_selection` in `lionhub.orchestration.state_store`.
  Through 1.x, `lionagi.studio.config`, `lionagi.studio.services.admin`, `lionagi.studio.services.shows`,
  `lionagi.studio.services._io` and `lionagi.studio.services.sessions` still expose each of these definitions as the
  same object, with three exceptions: `_PS_SNAPSHOT_CACHE`, `_PS_SNAPSHOT_METRICS` and `_PS_SNAPSHOT_SEQUENCE`, which
  the snapshot code reassigns at runtime. They are no longer attributes of `lionagi.studio.services.admin`; read and
  reset them on `lionhub.orchestration.scheduler.liveness`. A patch on an old-module attribute no longer reaches the
  moved code, which looks its names up in its new module: patch the new owner instead.
  `lionagi.studio.services.lifecycle` no longer binds the liveness helpers it imported from the admin module
  (`process_liveness`, `resolve_process_liveness_probe`, `process_identity_is_foreign`, `_artifacts_path`) or that
  module as `admin_svc`; it calls them on `lionhub.orchestration.scheduler.liveness`, which is where to patch them.

- `lionagi.studio.services.db_maintenance` moves to `lionhub.orchestration.scheduler.db_maintenance`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.retention_archive` moves to `lionhub.orchestration.scheduler.retention_archive`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.lifecycle` moves to `lionhub.orchestration.scheduler.lifecycle`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.terminal_reconciliation` moves to `lionhub.orchestration.scheduler.terminal_reconciliation`; the old path will be removed in 2.0.0.

- `lionagi.studio.scheduler` moves to `lionhub.orchestration.scheduler`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.scheduler_state` moves to `lionhub.orchestration.scheduler.scheduler_state`; the old path will be removed in 2.0.0.

- Hook trust compares canonical module names: a hook module named by its old path or by the path it moved to
  is trusted when either name is in `trusted_hook_modules`. Trust is still never granted by prefix.

- `import lionagi.agent` no longer imports its submodules; each export loads on first access and is the same
  object as before.

- Models defined in a moved module keep their sentinel-collapse policy: a policy site under a moved module's new
  name is checked against the allowlist under the name it had.

- `lionagi.tools` moves to `lionhub.tools`; the old path will be removed in 2.0.0.

- `lionagi.agent` moves to `lionhub.agent`; the old path will be removed in 2.0.0.

- `lionagi.casts` moves to `lionhub.agent.casts`; the old path will be removed in 2.0.0.

- `lionagi.hooks.external` moves to `lionhub.hooks.external`; the old path will be removed in 2.0.0.

- A configured Python hook that cannot be imported now logs a warning naming the hook and the import error; the hook is still skipped.

- A runtime bill that arrives after an operator reconciled the attempt is now logged as a warning with both costs; it is still not recorded and blocks nothing.

- Breaking: Claude Code children now run in Claude Code's sandbox by default. The sandbox refuses Bash reads of credential locations (`~/.ssh`, `~/.aws`, `~/.gnupg`, the `gh`, `gcloud` and `kubectl` configuration, package-registry and cloud-provider credential files, agent login files, Claude Code's `~/.claude.json` (which holds user-scope MCP servers and their environment) and its user settings files `~/.claude/settings.json` and `~/.claude/settings.local.json` (whose `env` block can hold credentials), shell history, and lionagi's own `.env` under the lionagi home), refuses the Read tool the same locations, and refuses Bash writes outside the working directory and the toolchain caches (uv, cargo, npm, pip). The sandbox's write limit covers Bash only, so the Edit and Write tools are refused, by permission rules, the configuration that decides how later children run and what Claude Code loads: `~/.lionagi/settings.yaml`, every `extends` file (by the path written and the file it resolves to), `~/.lionagi/agents`, the Claude Code user settings files and `~/.claude.json` (which holds user-scope MCP servers), `CLAUDE.md`, hooks, plugins, agents, skills, commands and project memory directories under `~/.claude`, the configuration later runs load from the lionagi home (Studio's hook library and operator hooks, the operator's MCP configuration and house rules, the MCP server registry and its synced `.mcp.json`, and the playbooks and skills directories), and every `deny_read` location, including one a profile may read. The same rules refuse, at any depth, the project configuration Claude Code and lionagi load from a working directory, its parents or the git root: `.claude` (project settings, hooks, commands, agents and skills), `.mcp.json`, `CLAUDE.md`, `CLAUDE.local.md`, a project's `.lionagi/settings.yaml`, `.lionagi/agents` and `.lionagi/playbooks`, and the `.env`, `.env.local` and `.secrets.env` files lionagi's settings load from the working directory over the user-wide `.env`, so a child can no longer edit a repository's copies of those files; and the run files a resume reads back: `run.json`, `checkpoint.json`, `branches` and `stream` in each run directory, and `logs/agents` and `last_branch.json` under the lionagi home. A run's `artifacts` directory stays writable. Claude Code applies these denials to Bash as well. A policy stored with an agent, which a resume reads back, is resolved again against the global settings at every launch: the global `enabled` decides whether the sandbox applies, so a stored policy that turns it off is overruled with a warning and the global opt-out reaches a resumed child; every path the settings deny stays denied; a profile's exemption holds only while it is still configured and the profile still resolves to the global file; and a stored policy keeps only the writable paths the settings allow. An agent built from a Claude Code model the caller supplies gets the policy for its agent profile, as one whose model the factory builds does. The `child_sandbox` key is read from the global settings file `~/.lionagi/settings.yaml` only: `deny_read`, `allow_write` and `deny_edit` add paths, `extends` loads more files carrying `deny_read`, `allow_write`, `deny_edit` and `profiles`, `profiles.<name>.allow_read` exempts listed credential locations for the agent profile `<name>` (the profile passed with `-a`, not the role it casts; the exemption applies only when that name resolves to a file in `~/.lionagi/agents`, so a project profile of the same name, which is searched first, gets the full list and a warning), and `enabled` turns the sandbox on or off. A `child_sandbox` block in a project `.lionagi/settings.yaml` is ignored, and a warning names the file. To run Claude Code children without the sandbox, set `child_sandbox: {enabled: false}` in ~/.lionagi/settings.yaml. While the sandbox is on, a machine with no sandbox backend refuses to start Claude Code children: macOS has one, native Windows and other platforms have none, and Linux and WSL2 need bubblewrap (`bwrap`) and `socat` installed. A Claude Code older than 2.1.323 or whose version cannot be read, a global settings file that cannot be read, any malformed `child_sandbox` value (paths must be absolute or start with `~/`, without `.` or `..` segments), and `--settings` handed to the child that carry a `sandbox` block of their own refuse the launch too, and every refusal names the opt-out. While the sandbox is on, the `Read(...)` deny rules in your own Claude Code settings, such as `Read(**/.env)` or `Read(**/*.pem)`, also refuse the child's commands those files under its working directory, so a test run that opens a matching file inside the checkout, such as the CA bundle of a virtual environment kept there, fails until the rule is narrowed or the run reads that file from another path (`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`). A child's commands reach HTTP and HTTPS destinations through Claude Code's sandbox proxy, so package installs and git over HTTPS work; other outbound connections, such as raw TCP, are refused, and a tool whose credentials sit in a denied location, such as the GitHub CLI, cannot authenticate. A child whose working directory is a linked git worktree can commit: the sandbox lets it write the main repository's git directory, except its hooks and configuration. Flow and fanout workers write in their artifact directory, which is their working directory, and in the project root, which is passed to them as an additional directory. Limits: the sandbox confines files only, so the OS keychain and the credential helpers that talk to it stay reachable from a child's commands, and MCP servers and hooks run outside the sandbox. The Edit, Write, MultiEdit and NotebookEdit tools are also refused any file outside the working directory and the writable caches; see "Security". Each link in that configuration's chain is denied, but a directory link along the way, such as a linked parent directory of a target, is not, so a child can replace such a link in a directory it may write and redirect what later runs load. The toolchain caches stay writable, and builds that run later outside the sandbox read them, so a child can leave a package there that such a build then runs. A child also inherits its launcher's environment variables, and Claude Code adds the variables of a settings `env` block to it, so a credential held in an environment variable stays readable inside the sandbox.

- Response cache attribution now documents the ordering contract that distinguishes cache hits from transport executions.

- The account ledger's open-lease sweep now raises `ValueError` when the admission time a reservation passes does not parse as an ISO datetime with a timezone; it used to skip the sweep silently.

- Strict late settlement logs process-control failures and follows the normal reservation release path. A deferred memory-store acknowledgement retains the reservation until the drain releases it.

- Clarified that late settlement retains its reservation until the effect finishes and documented the attempt timeout that bounds waiting on a foreign Future.

- Scoped watchdog test thread and timer replacements to the reconciler module.

- CI runs the test suite on Python 3.10 and 3.14 for a pull request into `dev/lionagi`, on 3.10 alone when every changed file in such a pull request is documentation, and on every supported version for the pull request that promotes `dev/lionagi` into `main`, for pushes to `main` and for manual runs.

- The command catalog and the `li studio` and `li schedule` command modules live in `lionhub.serve.cli`.

- `lionagi.cli` moves to `lionhub.serve.cli`; the old import path is removed in 2.0.0. The `li` console script targets `lionhub.serve.cli.main:main`, and `python -m lionagi.cli` keeps working until then.

- Run the full Python test matrix nightly on new `dev/lionagi` commits and report scheduled failures in a single issue.

- Share the environment-fault classification between CLI startup and machine dispatch.

- Document that exit 78 can leave a complete diagnostic envelope without a trailing newline or an incomplete write that does not parse.

- CLI and Studio session pruning share the rule that preserves legacy progressions and their message references.

- State schema version 7 stores the scheduler's chain decisions. Drain existing state writers before upgrading the store.

- Require explicit migration before writing to an older state store or a
  current-version store with incomplete historical session end-time repair.
  Run `li state migrate` during the upgrade, or set
  `LIONAGI_STATE_AUTO_MIGRATE=1` to opt in to migration on open.

- Checkpoint v3 replay rebuilds an object's member table once per group of consecutive edits.

- Session statistics use one rule to decide when to reuse a branch's stored progression JSON.

- `lionagi.studio._host` moves to `lionhub.serve.daemon._host`; the old path will be removed in 2.0.0.

- `lionagi.studio._traceback_dump` moves to `lionhub.serve.daemon._traceback_dump`; the old path will be removed in 2.0.0.

- `lionagi.studio.daemon_log` moves to `lionhub.serve.daemon.daemon_log`; the old path will be removed in 2.0.0.

- `lionagi.studio.reconnect` moves to `lionhub.serve.daemon.reconnect`; the old path will be removed in 2.0.0.

- `lionagi.studio.services._io` moves to `lionhub.serve.daemon.services._io`; the old path will be removed in 2.0.0.

- `lionagi.studio.services._path_safety` moves to `lionhub.serve.daemon.services._path_safety`; the old path will be removed in 2.0.0.

- `lionagi.studio.services._sse` moves to `lionhub.serve.daemon.services._sse`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.artifact_verification` moves to `lionhub.serve.daemon.services.artifact_verification`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.signals` moves to `lionhub.serve.daemon.services.signals`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.run_view` moves to `lionhub.serve.daemon.services.run_view`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.task_applications` moves to `lionhub.serve.daemon.services.task_applications`; the old path will be removed in 2.0.0.

- `lionagi.integrations` moves to `lionhub.integrations`; the old path will be removed in 2.0.0. The `ruvector` extra and `uv add 'lionagi[ruvector]'` are unchanged.

- `lionagi.studio.operator.redact` moves to `lionhub.serve.daemon.services.redact`; the old path will be removed in 2.0.0.

- Run-tag storage, the rule that decides whether a session has a control consumer, and the
  engine-definition lookups a launch uses moved into `lionhub.serve.daemon.services`
  (`run_tags_store`, `control_consumers`, `engine_lookup`). The Studio modules keep the same
  names as the same objects, and the daemon's run, session and launch routes no longer import
  the Studio application modules that serve run tags, Operator and engine-definition editing.

- Studio route registration moved to `lionhub.serve.daemon.routes`, which holds the daemon's
  own route inventory; `lionagi.studio.registry` keeps the application's inventory and
  re-exports the decorator. The HTTP routes and how requests are matched are unchanged; the
  engine-definition and engine-catalog routes now register at their own module's position, so
  they appear later in the OpenAPI path order. Loading the daemon inventory alone imports no
  application route module.

- The Studio daemon's listener, CORS and Claude Code and Codex mirror settings now live in
  `lionhub.serve.daemon.settings`. `lionagi.studio.config` keeps every name as the same value,
  and the Operator execution-root settings stay there.

- `lionagi.studio.launch_access` moves to `lionhub.serve.daemon.launch_access`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.runs` moves to `lionhub.serve.daemon.services.runs`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.run_resume` moves to `lionhub.serve.daemon.services.run_resume`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.run_resume_worker` moves to `lionhub.serve.daemon.services.run_resume_worker`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.engine_runs` moves to `lionhub.serve.daemon.services.engine_runs`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.invocations` moves to `lionhub.serve.daemon.services.invocations`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.launches` moves to `lionhub.serve.daemon.services.launches`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.identity` moves to `lionhub.serve.daemon.services.identity`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.pairing` moves to `lionhub.serve.daemon.services.pairing`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.sessions` moves to `lionhub.serve.daemon.services.sessions`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.admin` moves to `lionhub.serve.daemon.services.admin`; the old path will be removed in 2.0.0.

- `lionagi.studio.services.schedules` moves to `lionhub.serve.daemon.services.schedules`; the old path will be removed in 2.0.0.

- `lionagi.studio.services._session_tail` moves to `lionhub.serve.daemon.services._session_tail`; the old path will be removed in 2.0.0.

- Let the selected endpoint prepare streaming requests, keeping Gemini timeout policy in its adapter.

- MCP terminal notices use `null` when no sender is available.

- MCP terminal notices always include `reason_code`, with `null` when no reason is available.

- Let the Anthropic adapter supply cache evidence for routed requests, removing its direct dependency from core account routing.

- Document logger naming for moved LionHub modules and cover both legacy hook configurations explicitly.

- The remote legs guide records that the environment of a leg's Bash tool carries neither the Claude login nor the leg host's bearer, measured on a leg host, and how to repeat the check.

- Let the selected Codex adapter supply the configuration reader used to resolve unset effort.

- Route terminal notification configuration rejections through separate reporters
  that preserve detailed legacy warnings and fixed durable reason codes.

- Specify shared CLI and MCP command declaration ownership in ADR-0139.

- Both adapters now report an invalid verdict as `invalid GateResult: <rule>`, naming the
  broken rule. This replaces the session gate's `invalid allowed type: ...` and
  `contradictory GateResult: ...` reasons and the legacy adapter's bare
  `invalid GateResult`; code that matches on the old reason text needs updating.

- A stdio MCP server config's `cwd` is now the directory the server starts in, both for
  agents and for Studio's connection test. It was ignored before, and every server started
  in the launching directory. A `cwd` that is not a string is refused.

- ADR-0126 Amendment 16 states that a native cancellation of a ledger call after
  worker admission is delivered when the worker returns; Amendment 14 is
  Accepted. ADR-0128 D6 states that input validation runs before refusal
  classification.

- An Anthropic API leg whose requests carry effort `xhigh` or `max` now sends an output limit of 65,536 tokens instead of 32,768, so a thinking model has room to answer after it thinks. Any limit above 32,768 raises that model's request timeout to at least one second per 50 tokens of the limit (1,311 seconds at 65,536).

### Deprecated

- `lionagi._auto` command catalog functions are deprecated; import
  `build_cli_parser`, `command_exists`, `iter_cli_seeds`, `load_cli_command`, and
  `seed_for` from `lionhub.serve.cli.catalog`. The lazy aliases remain until 2.0.0.

- Automatic Codex effort lookup for the public compatibility wrapper and the Studio transition is scheduled for removal in 2.0.

### Removed

- The unused HTTP route loader in the private `lionagi._auto` module (`load_http_modules`, `iter_http` and its fixed module list). Studio routes are registered by Studio's own route decorator, which is unchanged.

### Fixed

- A routed Anthropic request rejected because the account's prepaid credit has run out now records
  the rejection class `credit_balance_low`, and one rejected at a spend limit set on the
  organization or a workspace records `spend_limit_reached`, where both recorded `other` before.
  Both classes are diagnosis only: nothing blocks the account, retries the request or moves it to
  another account because of them.

- ReAct no longer asks the model for a chain-of-thought summary in the analysis field of its round
  schema, which every round repeats. On Claude Sonnet 5.5 that wording made deep runs end mid-task
  with a refusal; the field now asks for notes on progress so far.

- A built-in provider whose `_config` module fails to import no longer stops every other built-in
  provider from registering. The registry logs one warning naming it, keeps loading the others, and
  selecting it (through `EndpointRegistry.match`, `match_endpoint` or `iModel`) raises its
  `ProviderActivationError` for its key or any alias, never another endpoint or the generic
  OpenAI-compatible one. `EndpointRegistry.failed_providers()` lists the failed providers with
  their provider, endpoint, source and reason.

- A hosted Studio page paired by `li studio` now keeps its access across reloads, new tabs and
  bookmarks with any daemon, including lionagi 0.36.0 and a daemon that uses a configured
  `LIONAGI_STUDIO_AUTH_TOKEN`. The page stores the bearer it was paired with, bound to the
  daemon's API base, and forgets it on the first refusal. To keep a configured token out of a
  browser, clear the site's data or pair in a private window.

- A `light` codex agent can no longer write to `/tmp` or `$TMPDIR`. Its sandbox now sets
  `exclude_slash_tmp` and `exclude_tmpdir_env_var` after any setting from the user's codex
  config, so the working directory is the only place it writes.

- The first provider selection (`iModel(provider=...)`, `match_endpoint`, `EndpointRegistry.match`)
  no longer imports every built-in provider. It reads the bundled provider catalog's declarations
  and imports only the endpoint it selects, so a process that uses one provider does not load the
  others. `EndpointRegistry.canonical_provider` resolves a declared name or alias from its
  declaration in the same way. `list_providers()` and `failed_providers()` still import every
  provider, because their rows describe every built-in class.

- Selecting the Ollama endpoint without the `ollama` package installed now raises
  `MissingFeatureError`, naming the provider, the endpoint, the distribution and the install hint,
  where it raised a bare `ModuleNotFoundError`. `li` treats it as it treated that error: a
  provider that cannot activate because a declared package, or the provider hub, is not installed,
  found before a run is allocated, still exits with status 78 and the broken-environment message,
  which now names the missing package and its install hint. Once a run is allocated the error
  propagates as before.

- Resuming a Claude Code session in a new process (`li agent -r`) no longer sends the whole
  conversation as the `-p` argument, which failed with `Argument list too long` once the history
  was long enough. A CLI model now keeps the CLI's session id when it is saved and restored, so
  the restored branch passes `--resume <id>` and sends only the new instruction. The saved id is
  accepted only when it is a UUID; any other value, and a snapshot saved without one, behave as
  before. If the CLI no longer holds the restored session, a streamed turn (`branch.run`, and
  `branch.operate` on a CLI model) is sent once more without the id and with the whole history,
  and the branch continues from the session the CLI starts for it; nothing the refused attempt
  produced reaches the branch. A session the CLI reported in the current process is not sent
  again. A non-streamed call (`branch.chat`) drops the restored id and raises, so the next call
  sends the whole history.

- On Python 3.14.7 and 3.14.8, when work that the framework shields from cancellation fails after
  the task waiting on it was cancelled, the event loop's exception handler is no longer called, so
  its default handler no longer logs the exception text. That text could include the output of a
  failed secret lookup.

- On every Python version, such a failure is no longer logged as "exception was never retrieved"
  when no task is left waiting on it.

- When a secret lookup is cancelled while its command is being stopped and that cleanup then fails,
  the failure is logged as one warning that names only the exception's type, never its message.

- A flow or fanout run whose orchestrator is a codex model now takes the MCP servers named with
  `--mcp-config` as its whole set, as the run's workers and a single `li agent` call already did.
  The orchestrator no longer loads the servers its own codex config declares beside the named set,
  for its planning call or any later call on that model, and a Claude orchestrator is run with
  `--strict-mcp-config`. A set found only by the `.mcp.json` lookup is still added to the servers
  the CLI finds for itself, and `--no-mcp-config` still leaves the orchestrator with none.

- The Claude Code provider writes the prompt to the CLI's standard input instead of passing it as a
  command-line argument, so a conversation whose history is longer than the operating system's
  argument limit starts instead of failing with "Argument list too long". A prompt over the CLI's
  10 MB piped-input cap, or any other argument of 1,048,576 bytes or more, is refused before
  the CLI starts with an error that names it. On Linux, the operating system can still refuse
  arguments over 128 KiB when the CLI starts. Claude text inputs must be valid UTF-8;
  filesystem paths retain their native byte representation. Argument refusals from Claude
  Code and Codex no longer repeat an unrecognized preceding value as a flag name.

- A codex run is now refused when an MCP server lionagi forwards to it has the same name as a
  server that a codex config file already declares: the system config, the user config, a profile
  file the request's `profile` option names, or a project `.codex/config.toml`. Codex merges the two key by key, so
  the file's bearer token variable, headers, `args` or `env` used to reach the forwarded server,
  and a stdio entry merged with a URL one left codex unable to load its config. The error names the
  server and the file and shows no setting from either side; rename the forwarded server, or remove
  that entry from the file. A run that ignores the user config is not refused over the user config.
  The managed config, configuration delivered by device management and an enterprise cloud
  configuration bundle cannot be read by lionagi, so a same-named server declared only there is
  not caught.

- A server a project `.codex/config.toml` declares under the same name as a server lionagi
  forwards to a codex run no longer has its settings merged into the forwarded server; that run
  is refused instead, as above. A project `.codex/config.toml` this Python's TOML parser cannot
  read also refuses a run that forwards a server, since whether it declares that name is unknown;
  a run that ignores the user config reads such a file line by line instead. A server selected by name that lionagi does not forward is not
  checked, and codex still merges a same-name project definition into it.

- Refuse invalid explicit or inherited run IDs before creating a run directory, and skip
  imported manifests whose run ID does not match their directory name.

- Reject manifest writes that would replace a run's own ID with a different ID.

- Live monitoring now reads the active run's stream buffer and displays normalized
  text chunks. A new stream clears a stale buffer, and chunks that cannot be
  serialized retain their text with a serialization error marker. For objects
  that define both methods, live-buffer serialization uses `to_dict` before
  `model_dump`.

- Normalized records reserve `_lionagi_stream_chunk: true`; a pre-existing legacy
  record with that exact key and value is interpreted as normalized. Other legacy
  records retain their previous text rendering, including text on non-text types.
  The reader examines the last five physical lines and waits for a final newline
  before showing an in-progress line. Terminated malformed lines retain the
  existing raw-line fallback.

- CLI argument errors name only recognized flags, avoiding disclosure of preceding
  argument values. Claude text inputs that cannot be encoded as UTF-8 are refused
  before starting the process.

- Keep configured test roots consistent across CI and release checks, including older release tags.

- CLI provider path and inline configuration refusals avoid exposing their values
  in request validation text, subprocess workspace errors, and model error chains.
  When a `ValidationError` reaches `iModel.invoke` or `iModel.stream` directly,
  their rethrow reports its count instead of its details, including when it was
  raised by a hook. The rethrow does not sanitize a `ValidationError` wrapped
  inside another exception.
  API events created by `iModel` also omit validation inputs when recording errors.
  Direct callers of the request models retain Pydantic's default `errors()` and
  `json()` behavior, which may include input values.
  Path resolution failures now use fixed base categories, so exceptions such as
  `PermissionError` are reported as `OSError`.
  Hook-supplied or externally constructed events keep their own error storage.
  For non-default event types, explicitly supplied `execution` arguments and
  custom constructors without a declared `execution` parameter remain
  caller-managed. Callers who rebind `event.execution` manage its error storage.
  Other exception-group members keep their own causes and contexts unchanged.

- Keep Studio responsive while stopping a run, and finish signalling and recording
  the result before propagating cancellation of the requesting task.

- Format adapter validation errors no longer expose rejected record values or
  retain the validation exception. Diagnostic data replaces keys and values,
  preserves bounded built-in container shapes, and marks truncated results.
  Pydantic diagnostics retain the error count; individual error types, field
  locations, and validation messages are omitted.
  DataFrame missing-column errors report counts and bounded placeholder lists
  rather than column names, marking when the lists are truncated.
  Parser and resource failures, registry wrappers around third-party exceptions,
  explicitly constructed adapter errors, caller-owned exception context, and
  traceback frame locals keep their existing behavior.
  A non-Pydantic exception that escapes a model validator and is not selected
  for validation handling also keeps its existing message and exception chain.
  DataFrame export propagates exceptions raised by the dump callable, including
  Pydantic validation errors, directly to the caller.

- Validate action kinds and inherited targets across reachable schedule chains.
  Existing chains are checked when edited or when their schedule's action kind
  changes; unrelated updates leave them untouched. Reconciliation can still
  enqueue branches from a legacy stored root.

- Studio keeps configured pairing credentials in session storage instead of
  persistent local storage. Existing unmarked pairing records are discarded,
  so users with those records must pair again once. Rotate a configured token
  that was paired using an older build, since it may have been stored persistently.

- API request validation refusals and recorded exception chains no longer retain
  Pydantic validation errors and their input values. Ordinary exception text and
  arguments, and caller-defined group text and attributes including `derive`
  output, remain caller-owned and are not sanitized. A custom exception-group
  subtype is preserved when its `derive` behaves correctly; a misbehaving
  `derive` can cause a fallback to a standard group. Traceback frame locals
  keep their existing behavior.

- A value-category working-directory resolution failure under Codex account
  containment now raises `CLIInputRefusedError` with a containment cause and a
  fixed message instead of exposing the path in a validation error.

- Schedules with legacy non-object chain actions now finish and reconcile
  without attempting to run the invalid chain; the scheduler logs the affected
  schedule and field and continues reconciling other runs.

- Report the failing record's shape in DataFrame batches and avoid false truncation details on conversion errors.

- Validate inherited chain action values when schedules are saved, and skip unusable stored chain actions consistently when scheduling or monitoring runs.

- Keep a fixed placeholder for cycle back edges in linked exception groups when removing validation errors from recorded failures, instead of dropping them.

- Stale sessions and invocations with repeatedly unverifiable process identities now enter a visible quarantine that operators can resolve without signalling the PID. The additive `run.failed.identity_unverified`, `run.aborted.identity_unverified`, and `run.cancelled.identity_unverified` reason codes identify those dispositions.

- Use consistent identity checks for stale-process quarantine and report unreadable records and identity probe failures clearly.

- Corrected Operator guidance to distinguish view metadata from rendered page content.

- Preserved MCP configuration origin and profile restrictions across submitted runs and resumes.

- Refreshed source references in proposed architecture records.

- Corrected historical source references in architecture records.

- Run PostgreSQL quarantine integration cases with the shared database fixture.

- Corrected schema inventory observations and identified unverified estimates in the persistence architecture record.

- Keep streaming when live diagnostic buffer setup or writes fail, while logging a warning.

- If the CLI logging setup module fails to import because a module it needs is missing, `li` exits 78 with a no-run diagnosis instead of an unhandled import failure.

- A routed Anthropic request naming claude-mythos-5-1 is priced at the Claude Fable 5.1 rates instead of being
  refused as unpriced, and its context window reads as 1M tokens instead of the 128,000-token estimate. The prices
  move to a new revision that keeps every earlier price unchanged.
  Its xhigh effort is no longer lowered to high, and a bare `mythos-5-1` under a Claude provider gets the `claude-`
  prefix like the other Claude families.

- When a CLI worker fails to register after its child has started, ending the child's process group is now shielded from the launching task's cancellation and bounded by one budget, the same as the other CLI teardown paths, so a cancellation at that moment can no longer leave the group running. The original failure is still raised, the lease is finished from the cleanup outcome, and a cancellation that arrives during the cleanup is raised rather than lost.

- Cancelling an engine run more than once while its first cancellation is still ending the run's child CLI processes no longer starts a second cleanup over the same process group. Each tracked process now has a single cleanup that every caller joins, so a caller that is cancelled while waiting leaves the cleanup running, and the engine's final cleanup waits for it instead of returning early.

- Bounded CLI provider cleanup collects process identities on a dedicated
  thread, so the event loop can keep scheduling other tasks while the walk
  shares interpreter time. The walk can finish past the first grace period
  while cleanup still reserves time for termination. If it misses that
  cutoff, cleanup signals only the direct child and keeps the group outcome
  unconfirmed.

- The test that checks a cancelled notify exec handler still reaps its child now records the child where the operating system starts it, so a budget that expires while the child is still starting is checked instead of being reported as no child started.

- A configured Python hook whose module raises `AttributeError` while loading now raises that error instead of being skipped with a warning that the hook names no attribute.

- A runtime settlement that arrives after an operator reconciled the attempt no longer blocks the account; it returns `already_settled` and changes nothing.

- A khive MCP server that `li agent`, the `li o flow` orchestrator and workers, `li o fanout`, or a reactively spawned flow node hands to a child agent now carries `KHIVE_ACTOR=agent:<profile>` (or `agent:anonymous`) in its environment, replacing any value configured there, so the child no longer acts anonymously or as whoever launched it. This includes codex workers that ignore the user config. The variable is a fallback: an actor config in the child's working directory still takes precedence. A node spawned from a branch the run did not register, such as a resumed orchestrator, acts as `agent:anonymous`. Agents built by the orchestration engines are not yet attributed: neither their khive servers nor their pre-turn khive client.

- The pre-turn khive recall, feedback, compose and writeback client registered for a profile's `khive_injection` opt-in now is given `agent:<profile>` (or `agent:anonymous`), the actor the khive servers forwarded to that agent are given, instead of as whoever launched the process. This covers `li agent -a <profile>` with or without a role, and `li o flow` orchestrators and workers, whether their branch is built from an authored body or by the agent factory. `create_agent` takes a new `khive_actor` argument for this, and `KhiveInjectionProvider` takes an optional `actor`; either sets `KHIVE_ACTOR` in the environment of the khive MCP server the provider spawns, replacing any value configured there. The variable is a fallback, as for the servers forwarded to the agent: the server starts in the launching process's working directory, so an actor config there still takes precedence, while the forwarded servers start in the agent's working directory and obey an actor config there. When the two directories hold different actor configs, the pre-turn client and the forwarded servers act as different actors. Without an actor the server is left as configured, which is still the case for agents built by the orchestration engines and by `create_agent` callers that pass none.

- Context blocks in system guidance are separated from the system text and request guidance.

- A flow node spawned after a resume, from the orchestrator copy the resume makes for a retried or
  unassigned node, now acts on khive as the profile of the branch it was copied from instead of
  `agent:anonymous`.

- `li doctor` no longer creates the default Lionagi home directory when it does not exist.

- ADR-0109 cites the monitor and agent functions that read terminal session status.

- ADR-0118 cites the current column sets, schema migration steps, and catalog replay.

- Both deep Codex profile tests pause garbage collection during the parser call.

- An agent profile whose settings block follows prompt text and names `contain_user_settings` is now
  refused, naming the block's line and asking for it to be moved to the top of the file, instead of
  running uncontained after a warning. A fenced example in the prompt is never read as such a block,
  and a block whose text YAML cannot build, such as a calendar-invalid date, is treated as prompt text.

- The Operator's view context renders each reported field on one line: a line break in a string or
  structured field (CR, LF, NEL or a Unicode line or paragraph separator) no longer adds a line, so a
  reported value cannot introduce a field the browser did not report.

- A late stream-usage estimate on an attempt that a lease closed is validated before its cost is compared with the cost already recorded, so a mismatched estimate raises `ValueError` and writes nothing even when its cost is at or below the recorded one.

- Late asynchronous delivery tests now wait for each callback to record its effect before asserting, avoiding scheduler-dependent results.

- Foreign-future watchdog tests now wait for the watchdog to start before expiring the delivery attempt.

- Read-before-edit checks avoid rescanning recorded file paths after they have been resolved.

- GitHub pull request polling no longer sends an ETag that is not stored by schedules.

- A dropped Claude MCP configuration is named in its warning only when it is a `.json` file name or a file that exists, and a long name is cut at 1024 characters; any other value, including one with a slash such as a token or header, is reported as a non-path config without its text.

- The zombie-reaping check waits for child exit instead of relying on a fixed delay.

- `li monitor`'s live stream tail now shows the last text records even when later non-text records
  fill the window, no longer stops on a legacy record whose text is not a string, and keeps zero-width
  joiners and soft hyphens. A JSON line that is not an object is skipped rather than shown raw. The
  buffer writer and reader share one record marker. The reader never reads a legacy record's
  `content` field, but when the writer cannot serialize a legacy chunk it keeps that chunk's `content`
  as the fallback record's `text`, which the tail shows, and a complete line that is not valid JSON
  is shown as written.

- `li monitor` and `li kill` now label a quarantine record whose recorded process no longer matches
  as stale, and a record whose host could not be probed as a probe failure, instead of calling both
  unreadable. A quarantine record whose host field is present but not a non-empty string is no longer
  treated as local, so it cannot be resolved or counted for this host.

- A failure to import the Anthropic rejection classifier's error names now fails at import instead of
  recording every rejected request as `other`.

- A recorded validation error no longer keeps traceback frames, or a linked cause or context that
  reaches one, so the rejected input held in those frames' locals is not retained through it. A
  non-validation error recorded with it (raised from it, or beside it in an exception group) still
  keeps its own frames; that case is tracked in #4350.

- An agent profile whose frontmatter nests collections deeper than 64 levels is refused with a `ConfigurationError` that names the bound. Before, whether such a profile was read depended on the interpreter's recursion limit: at the default limit a closed block raised `RecursionError` or was refused, and at a raised limit the same block was read, including its `mcp` setting.

- `li monitor`'s live stream tail parses the buffer's lines from the end and stops once it has the
  lines it shows, instead of parsing every line on each render, and a line nested too deeply for the
  JSON parser is shown as written instead of stopping the monitor with `RecursionError`.

- Match run IDs and their prefixes as a single path component when resolving flow checkpoints.

- Report a disconnected Claude Code stream when it closes without a result event. A streamed call keeps the partial output it already sent, and both streamed and buffered calls keep the session ID.

- Handle invalid calendar dates in YAML frontmatter through the same validation as malformed YAML.

- Keep Studio system agents protected when their frontmatter cannot be read or starts after a byte-order mark or other invisible format character.

- Preserve containment from user settings, account integrations, or a light workload when profile frontmatter cannot be read.

- Refuse profiles whose unreadable frontmatter mentions tool settings to prevent starting without those settings.

- Refuse partial Studio agent updates when the existing frontmatter cannot be read, preserving its settings.

- Emit a machine-readable error when a missing dependency prevents the CLI from starting in machine mode.

- Clean up a terminal notification's process group when cancellation arrives before the spawn returns its process handle.

- Mark incomplete GitHub flake reports and return a nonzero exit status while retaining failures from readable artifacts.

- Run the SQLite compatibility matrix when LionHub's run persistence module changes.

- Retain sessions with terminal deliveries still owed to active consumers, and clean up acknowledgements when their transitions are pruned.

- Run the Python test matrix against the runner's PostgreSQL 16 instead of pulling a PostgreSQL image from Docker Hub, so an image pull limit no longer fails the tests.

- Fix `li state prune` on PostgreSQL while preserving messages still referenced by retained sessions or branches.

- Fix Studio session pruning and scheduled retention on PostgreSQL while preserving messages still referenced by retained history.

- `li monitor run` now uses the final run's stored status for its command exit,
  including recovered runs whose subprocess exit code is unavailable.

- Compatibility CI now runs for changes to LionHub dependencies loaded through
  transitive imports, package initializers, or literal imports in test support.

- The Python CI setup only supplies runner-local PostgreSQL when the checked-out
  tests support a separate database for each worker.

- Session pruning on SQLite and PostgreSQL now preserves messages referenced by
  legacy non-array progressions. It reports non-array survivors and deferred
  message cleanup separately while continuing to remove eligible sessions.

- MCP reports CLI startup environment failures as unavailable even when the
  command cannot write a complete machine result.

- Studio now refuses unsupported schedule action kinds before saving.

- The scheduler checks raw engine kinds against the installed registry before
  starting a manual or automatic launch.

- Studio sends replayed terminal notifications to the configured global handler when session or project context is missing or ambiguous.

- `li state prune` explains which legacy progressions and messages stay in place after their sessions are deleted.

- An agent profile that does not open with its settings block now refuses a readable block after the prompt that declares `tools`, `allowed_tools` or `disallowed_tools`, and tells the author to move the block to the top.

- `li monitor run` follows the chain action selected by the scheduler, including startup recovery when there is no subprocess exit code.

- A scheduler that loses the terminal status write leaves follow-up launches to the winning writer.

- Back off repeated capped merged pull request scans so stalled schedules use fewer GitHub requests.

- `GateResult` rejects a non-boolean `allowed` or `errored`, and a result that both allows the
  action and is marked errored, when it is constructed.

- Reject non-string and empty message IDs before live or batched
  persistence appends them to a progression.

- Preserve Studio's write protection for system agent profiles whose frontmatter
  opener is malformed, including files with a leading UTF-8 BOM.

- Scheduler startup stops an interrupted chain at its recovered child and logs
  the stop. Run any remaining steps by hand.

- Notification replay summaries distinguish context budget exhaustion from
  failed reads and count optional context separately from delivery outcomes.

- Frontmatter readers handle a malformed opening delimiter consistently with or without a leading byte-order mark.

- Protect the per-run child actor configuration from file-tool edits.

- Guide MCP callers to `max_wait` when `job.wait` refuses the `timeout` argument.

- Restore two pinned benchmark instances whose patch paths were rewritten to a layout their base commit does not contain.

- `li schedule`, the machine schedule commands and `li doctor` send `LIONAGI_STUDIO_AUTH_TOKEN` as a bearer, so they work against a token-protected Studio daemon; the header is not carried across a redirect.

- The Studio CLI clients build every request through one factory that sends `LIONAGI_STUDIO_AUTH_TOKEN` only to the configured Studio origin, and warn once when that origin is plain HTTP to a non-loopback host.

- Explain how to retry an MCP agent submission with the current schema fingerprint.

- Have li doctor name the MCP extra when FastMCP is missing.

- Name the agent profile setting when a Codex run needs sandboxed file access.

- Locate the LionAGI checkout from project metadata in CLI compatibility tests.

- Help for `flow.submit`, `fanout.submit` and `play.submit` states the schema-fingerprint retry rule, as `agent.submit` does.

- Both `stale_schema` refusals (missing and outdated fingerprint) state the same retry rule as help, including the condition that the arguments match the returned schema. The MCP server reference now places that schema at `error.schema`, with `error.schema_ref` on later identical refusals in one response.

- Verify signal marker lock ordering without a fixed timing threshold.

- Cover live schedule edits and nested effective actions in scheduler chain-monitor tests.

- Restore the scheduler liveness logger name `lionagi.studio.services.admin` so existing log filters continue to match.

- Point the orchestration teardown deprecation warning to the current LionHub replacement.

- The remote legs guide starts a leg host with `li studio --host <address>`. The variable it named before was overridden by the `--host` default, so the documented command listened on `127.0.0.1` only.

- Return an MCP agent job's final reply and file path, including when the job finishes after an automatic resume.

- Report canonical destinations for moved module aliases in feature boundary reports.

- Restore historical CLI source citations to the paths and ranges at their recorded commits.

- List all ten retired MCP operation names and their replacements in the server reference.

- Keep documentation configuration from failing the nightly Python matrix's workflow checks while still checking the setup action it uses.

- Document which legacy flow checkpoint versions the single-file reader accepts and when it refuses to resume.

- Update CLI ownership citations and document the retained logger names and Studio compatibility policy.

- Give Studio run cancellation one grace period across all targets and report when a stale approval leaves the run untouched.

- Flag wheel imports that reach the Studio application through compatibility paths and restore the deprecation warning for moved module entry points.

- List the accepted object fields in review engine repair prompts.

- Align the SQLite session recency indexes across the SQL and SQLAlchemy schemas for new databases.

- Keep detached MCP jobs and final reply artifacts in the server’s configured home when a run uses a different working directory.

- Limit discarded MCP configuration warnings to safe names of existing files.

- `li kill` reports when a target exited or the kernel refused escalation, and records force kill only after a successful SIGKILL.

- Report misplaced agent-profile tool settings with their source line and
  suggest the supported underscore spelling for hyphenated setting names.

- Stop Anthropic rejection-body reads on cancellation and record the known
  HTTP outcome before propagating cancellation.

- Let `li kill` stop verified process groups owned by scheduled commands,
  and preview a single target without signalling or writing state.

- Filter more credential-shaped provider model values from durable run API usage
  records and document when the served model is null.

- Honor pending cancellation before reading an Anthropic rejection body.

- Report the source line of misplaced tool settings in nested YAML sequences.
  Warn when a YAML block bounded by two `---` lines inside a profile's final
  unclosed fence has a recognized tool key with a list value.

- Document that native stores with missing or noncanonical version stamps are
  refused without rewriting the version stamp.

- Creating a progression in a compatibility store now raises `ValueError`
  naming the progression for a malformed collection or a non-string or
  empty message ID, matching native mode. Non-string IDs previously raised
  `StateCompatibilityRefused`. Empty-string IDs are now rejected even when
  the run owns the message.

- Replacing or appending to a progression in a compatibility store now
  validates the collection or message ID first as well, and creating one
  validates before the store checks that its profile names the operation. A
  malformed input raises `ValueError` before any refusal.

- Keep service hooks importable in either package initialization order.

- Report array progressions kept by a session prune on their own line of the
  preview and apply output, counted in the prune itself, including when the
  non-array progression that keeps them is shared with a surviving session.

- Report broken MCP imports as startup failures and show the install command
  when a dependency declared by the MCP extra is missing.

- On asyncio, `run_sync` now holds its thread token until an admitted worker
  returns, and delivers a native task cancellation then. This reaches every
  caller of `run_sync`, including the credential ledger and the Studio services.
  A cancellation that arrives before the worker starts still stops it.

- A deadline around a default `run_sync` call, such as `asyncio.wait_for` or a
  coding stage limit, now ends when the in-flight worker returns, so it can end
  later than the limit. A coding stage that runs past its limit records the
  instant the limit was reached and the seconds past it in its `WorkAborted`
  event, in the run's result measurements and in one warning log line.

- Under `run_async`, SIGTERM now raises `SigtermInterrupt` after an in-flight
  default worker returns, so the cleanup the interrupt runs starts only then.
  Process exit already waited for that worker, because AnyIO's worker threads
  are not daemon threads, but the cleanup used to run while the worker
  finished. The time from SIGTERM to exit can therefore grow by up to the
  cleanup's duration. Pass `abandon_on_cancel=True` for a call that should
  return at once on cancellation.

- Keep the event loop responsive while CLI, Studio and MCP load flow
  checkpoints.

- Reject non-regular coding tool files and bound text, image, edit, navigation,
  and directory reads. A text read scans about the first 64 MiB of a file,
  reports `total_lines` and `reached_eof` as unknown past that, and returns about
  2,000,000 characters, line numbers included, ending with the line that reaches
  that; an edit refuses a file above 16 MiB; a directory
  listing that reaches its file or entry limit ends with a notice line, and a
  recursive listing skips subdirectories it cannot read.

- Apply the coding command timeout to process completion and output collection,
  keeping the final cleanup waits bounded.

- Bound Studio's graceful shutdown to 3 seconds, in `python -m lionagi.studio`,
  `li studio` and the Studio container image. One SIGTERM now stops the server even
  while a browser holds an event stream open; before, it waited for that connection
  forever and only a second signal or SIGKILL ended it. The bound applies to every
  request still in flight at shutdown, not only event streams.

- A command that exits just before its timeout keeps its return code and output when the
  output readers finish after it: they get at least one more second once it exits, instead of
  the time left before the timeout. A command whose background process still holds its output
  open after it exits is reported as timed out once the timeout has passed.

- A cancelled state store open no longer waits for, or leaves running, the copy of
  the store file that reads its lineage beside a rollback journal or write-ahead
  log: the open returns at once, and the copy of the store file stops at its next
  1 MiB chunk and removes what it copied. A copy of the journal or log already under
  way, and on Windows a copy of the store file already under way, runs to its end
  first.

- `li mcp serve` imports, before it answers anything, every lionagi and lionhub module its
  verbs import inside their functions, followed through the modules those reach. If one
  of its own modules cannot be imported or no longer parses, at start or later because
  the installed source changed under it, the server exits with code 78 and a message
  naming the module instead of answering with some verbs refused, so the client starts
  a fresh server. A module that fails for another reason, such as a rejected setting, is
  logged by name and exception type and reported by the verbs that use it. A verb that
  needs a package which is not installed is reported on its catalog entry as before, and
  `job.status` detail still reports a missing `studio` extra as
  `studio_extra_not_installed`. Loading these modules up front adds about half a second
  and 50 MB to server start.

- `GateResult` construction now also refuses a `mutated_args` that is not a dict or
  `None` and a `control`, `tool_name`, `action` or `reason` that is not a string. The
  session gate applies the same rules as the legacy-hook adapter, so a session verdict
  with a non-string reason or a list of rewritten arguments is denied as an evaluator
  failure instead of honored.

- A legacy-hook control called with a non-string `control`, `tool_name` or `action`,
  including an `action` an earlier control's rewrite set, now returns an errored deny
  instead of raising out of the gate pass. The hook is not called.

- The khive client a profile's `khive_injection` opt-in uses for pre-turn recall and
  writeback now starts in the same directory as the khive servers handed to the agent:
  a CLI agent's working directory (`--cwd`, or the directory a worker runs in), or the
  launching directory for an API agent. khive reads an actor's visible namespaces from
  the configuration in that directory even when `--actor` names the actor, so recall now
  reads what the agent itself can read.

- On macOS, a coding command that times out now ends its whole process group when the
  group's leader is a system binary such as `/bin/sh`, `/bin/bash` or `/usr/bin/make`.
  macOS discloses no environment for those binaries, so the spawn marker that proves the
  group belongs to the call could not be read and the commands the leader started kept
  running after the call returned. A leader whose marker cannot be read is now bound to
  the spawn by being a child of this process, including a shell that has already exited
  by the time it is observed, and the command's exit is observed without
  collecting the child, so the group stays provably the call's own until the timeout
  decision. This covers the coding bash tool, search and git helpers, and the local
  sandbox backend's `shell=True` cells. The other spawn paths bind such a leader the same
  way, so a group whose leader is still running at their deadline is ended too.

- An MCP request row without an `op` key is now refused with a message that names `op` and lists the keys the row had, so a caller that sent another server's row shape (`tool`) sees which key to use.

- Under a subagent cap, a CLI agent that exits before its start time can be read is now reported by its own exit status and output, and its slots are freed. It was refused as an admission failure, which hid the agent's real result. An agent that is still running when its start time cannot be read is refused and ended as before, and so is any agent whose run records its worker process, which needs that start time.

- When a CLI provider ends a turn on an error after the turn has already delivered text, `li agent` now writes that text, then one line naming the error, and exits `76` instead of losing the text behind a traceback. The run's status stays `failed`, `run.json` adds `partial: true`, and a scheduled occurrence that ended this way reports exit `76`. `ProviderError.partial_text` carries the text a turn delivered before the error, set by `run_and_collect`.

### Security

- With `cache_control=True`, the response cache key no longer contains the API credential. The cached call is keyed with a truncated SHA-256 digest (64 bits) of each credential header and of each keyword argument in place of its value, so neither is held in memory or written to a networked cache backend as part of a cache key; requests made with different keys still get separate entries.

- A `proxy`, `ssl` or `allow_redirects` keyword passed to an endpoint call is no longer copied into the JSON request body sent to the provider; it is used only for the HTTP request, as before. A proxy URL with a user and password was sent to the provider in the body.

- A heavy codex agent in its workspace-write sandbox now writes, beyond its working directory, `add_dir` and its linked worktree's git directory, only to the child sandbox's `allow_write` list: toolchain caches by default, extended under `child_sandbox.allow_write` in `~/.lionagi/settings.yaml`. Before, it inherited every `[sandbox_workspace_write] writable_roots` entry in the user's codex config, so a config that listed a home or projects directory there let any heavy agent delete files across it. Writable roots the run's own config overrides set are kept, and `child_sandbox: {enabled: false}` leaves the user config's roots in force. Network access and temporary directories are unchanged.

- The Antigravity CLI (`gemini-cli` provider) now runs under the macOS sandbox lionagi uses for its API-route tools: commands it runs can write only under the working directory, the uv cache, the temporary directory and its own state directory, `~/.gemini/antigravity-cli`. agy's own `--sandbox` restricts its terminal but not where a command writes, so before this a `yolo` child, light or not, could delete files anywhere the user could. On a host without `/usr/bin/sandbox-exec`, a `yolo` request is now refused; other requests run as before.

- Claude Code children now refuse Edit, Write, MultiEdit and NotebookEdit on any file outside the working directory and the sandbox's writable caches. A `PreToolUse` hook carried in the child's `--settings` resolves the target, following symlinks, and blocks the call; a call it cannot read, or a hook interpreter that fails to start, is blocked too. Bash writes were already confined by the sandbox; the file tools were not.

- A confined Claude Code child now loads only the user settings (`--setting-sources user`). The project's `.claude/settings.json` and `.claude/settings.local.json` belong to the working directory the child is confined to, which may be a checkout under review: hooks, MCP servers and helper commands named there ran outside the sandbox, and `disableAllHooks` there switched off the file-tool hook. A request that asks for the `project` or `local` source while the child sandbox is on is refused, as are caller settings that set `disableAllHooks`.

- The file-tool hook reads the path from the key the named tool writes (`notebook_path` for NotebookEdit, `file_path` for the others), and refuses a call that carries both, a tool it does not know, or a path that is not absolute.

- A command sandboxed with `SeatbeltPolicy(pty=True)`, as the Antigravity CLI is, can now open only the pseudo-terminals it allocated itself. Before, it could open any terminal the user owned and write into it.

- While the child sandbox is enabled, a codex request that would turn codex's own sandbox off
  (`bypass_approvals`, `danger-full-access` from the request, an override or the codex config) is
  refused before launch. With the child sandbox disabled, codex runs as before.

- While the child sandbox is enabled, a Pi request is refused before launch, since Pi has no
  sandbox lionagi can pin. With the child sandbox disabled, Pi runs as before.

- While the child sandbox is enabled, a codex `add_dir` entry or `writable_roots` override that
  is the home directory or an ancestor of it is refused before launch. Roots inside the home
  directory are kept.

- While the child sandbox is enabled, a Claude Code, codex, Antigravity CLI or API-model child whose
  working directory is the home directory or an ancestor of it is refused before launch, since that
  directory would make the whole home writable to the child.

- The home directory these checks protect, and the one the heavy codex writable-roots check
  protects, now includes the account's home from the password database, so a parent started with
  `HOME` set to a scratch directory still refuses the real home.

- A Claude Code, Gemini or Pi child process, and every command it runs, no longer inherits credential-named variables (see "What a CLI child's environment holds" in the provider internals) or any variable the declared secret lookup names from the process that launched it. It keeps only its own provider's login variables; `LIONAGI_STUDIO_AUTH_TOKEN` and `LIONAGI_REMOTE_*` are removed from every CLI child, Codex included.

- `~/.secrets` is on the child sandbox's default read-deny list.

- A Codex child process, and every command it runs, no longer inherits credential variables from the process that launched it. It keeps `OPENAI_API_KEY`, `CODEX_*` variables and the `env_key` of each model provider defined in the user's codex config or the run's `-c` overrides.

- A Studio daemon in leg-host mode no longer starts the scheduler engine or the transcript mirror. The mirror had copied the account's other Claude Code sessions into the leg host's store at start-up.

- Keep nightly Python dependency downloads local to the test job and retain the ordinary CI download cache.

## [0.37.0] - 2026-11-02

Provider integrations and LNDL move to the `lionhub` import root inside the same distribution;
the old `lionagi.providers` and `lionagi.lndl` paths keep working with a warning until 2.0.0. A
hosted Studio page paired by `li studio` with no access token configured now keeps its access
across reloads, tabs and bookmarks until the daemon restarts. The MCP server no longer accepts
the flat operation names of its earlier surface, such as `submit_agent`; if you call it with
those, read "Removed" first.

### Added

- Provider exception types are available from `lionagi.providers.errors`, so
  applications can catch them without importing a private module.

- A checked feature ownership inventory and static import report expose
  dependencies across package layers while keeping existing boundary debt
  report-only.

- Secure coding agents refuse email addresses in outbound HTTP headers in bash commands and editor writes.

- Merged pull-request schedules can persist a page limit from 5 to 100. When
  repeated scans hit the limit, schedule health explains how to recover.

- API run manifests now include response-reported cache read and write token
  counts per request when a supported non-streaming response supplies them.
  Unknown counts remain `null`; built-in local cache hits are not counted again.

- With `LIONAGI_STUDIO_TERMINAL_RECONCILE` on (default off), Studio reconciles
  eligible terminal transitions for a registered settings consumer at startup
  and on its periodic tick. Delivery is at least once;
  consumers can deduplicate by transition event ID. Operator force-transitions
  now notify terminal consumers. Per-run notification overrides and the
  no-session fallback remain push-only. Replay loads global settings only;
  notifiers configured in project settings are push-only, so a missed push
  for one is replayed through the global notifier when one is configured,
  never through the project's. Studio's consumer registers on its first pass
  with transitions that predate it acknowledged as history, never delivered.
  A pass keeps reading pages of owed transitions until it reaches the end or
  `LIONAGI_STUDIO_TERMINAL_RECONCILE_BUDGET_SECONDS` (default 10) have passed.
  The setting is off by default because the push path records nothing yet:
  with it on, a transition whose push already ran the notifier is replayed by
  the next pass and the notifier runs again for the same event. A Python hook
  can deduplicate by event ID; a shell command notifier runs twice. A pending
  ADR-0095 amendment defines what the push records. With the setting off, no
  pass runs, no consumer is registered and push delivery is unchanged.

- State schema version 6 records terminal-delivery eligibility and consumer
  registrations. After upgrading, restart every process that opens the store,
  including Studio daemons, schedulers and long-running CLI processes. Old
  already-open processes can write unclassified rows that are excluded from
  replay. Historical terminal rows with a NULL predecessor also remain
  unclassified when initialization and reaper transitions cannot be separated.
  The first open after the upgrade classifies every existing transition in one
  transaction; on PostgreSQL it holds a SHARE ROW EXCLUSIVE lock on
  `status_transitions` until it commits, so writers wait for a time that grows
  with the table's size. On SQLite the same transaction holds the database's
  single write lock for that time, so every other writer waits on it too.

- OpenAI chat prompt-cache placement keeps the system and tool instructions in
  a stable prefix. With placement on, the per-request token-usage estimate is
  no longer appended to the newest message, since it changed cached bytes.

- With `prompt_caching` on, an Anthropic request places its cache marks from the entries the
  branch's earlier requests wrote, instead of at fixed places. The branch keeps one row per entry in
  `metadata["prompt_cache"]`, keyed by a prefix certificate over the request through the marked
  block. A request marks the deepest entry known to be held on every route it can take, so a round
  that adds more than the provider's lookback still places a mark that reaches the previous round's
  entry. A `ReAct` answer request, an LNDL Middle's last round and a parse repair read without
  writing a turn entry; the context fold's summary request places only the one-hour mark on the
  tools and system blocks. Each call records the marks, the read target, whether a mark reached it,
  how the read compared with the entry's length, and which entry was hit, under `prompt_cache` in
  its metadata. With the option off, requests are unchanged.

- `AgentSpec.max_tokens` sets the output-token limit on the Anthropic model `create_agent` builds,
  `Engine(max_tokens=...)` sets it for every agent the engine makes, and
  `ReviewEngine(stage_max_tokens={...})` sets it per stage (`review`, `review_fallback`,
  `verify`, `verdict`). Without one, the Anthropic endpoint sends its default of 8192, which a
  reviewer can spend entirely on thinking and return no text. A CLI agent, any other API provider
  (the limit field is named differently there and only Anthropic's is mapped), a caller-supplied
  `chat_model`, or an endpoint that does not keep the limit is refused at build rather than sent
  the provider's default. A non-positive or non-integer limit is refused when the spec is built. The `raw_response` on emission events carries `max_tokens_configured`, the
  limit the leg's model was built with.

- Persisted CLI runs record worker spawn identities before output and drain owned work before terminal status or database close; agent resumes retain the adopted session with an execution generation.

- API-model agent runs record per-request provider, requested model, prompt character
  count and input-cap decisions in `run.json.api_usage`, together with scoped tool-policy
  refusal counts and safe routed-account selections. Decisions, API dispatches and routed
  attempts remain distinct; credentials and prompt text are excluded.

- API chat and chat-based `operate` calls can fold earlier tool records and clip
  oversized tool results under a per-request input ceiling, while retaining full
  tool content outside the request view.

- An agent profile for an API model can declare `api_tools: write`: the read set plus
  `editor` and `bash`, on macOS only. Every bash command and every editor write runs in
  a child process under a Seatbelt policy (`/usr/bin/sandbox-exec`) that allows writes
  only under the working directory, the uv cache and the temporary directory, keeps the
  working directory's `.git` read-only, and keeps the network off unless the profile
  sets `api_network: true`. On a host without `sandbox-exec` the profile is refused
  before a run starts. `AgentSpec.seatbelt` and `CodingToolkit(seatbelt=...)` carry the
  policy for other callers.

- Settings also read a user-wide `.env` under `LIONAGI_HOME` (`~/.lionagi/.env` by
  default), below the working directory's `.env`, `.env.local` and `.secrets.env` and
  below the environment. A value set there, such as `LIONAGI_STATE_DB_URL` or a provider
  key, reaches every lionagi process of that user whatever its working directory; any
  other source still replaces it.

- `AgentSpec.prompt_caching` and `Engine(prompt_caching=True)` turn the endpoint's
  `prompt_caching` option (ADR-0127) on for the model `create_agent` builds, so every
  agent an engine's `make_agent` builds on a prefix-caching provider places the prompt
  cache. A CLI model is built unchanged. The spec field is refused with a caller-supplied
  `chat_model` (set the option on that model's endpoint instead) and without a model.

- `CodexCodeRequest.exclusive_mcp_names` carries the names retained from the
  readable user, system and project MCP configuration across request serialization.
  Servers enabled by managed or cloud configuration are outside this selection.

- Pull requests add a `changelog.d/<pull request number>.md` fragment instead of editing
  `CHANGELOG.md`, and `python scripts/fold_changelog_fragments.py` folds the fragments into the
  `## [Unreleased]` block in pull request number order and deletes them. The convention is
  described in `changelog.d/README.md`.

- The credential ledger records where a conversation's stable prompt-cache prefix is warm, and a
  new conversation reserved with that prefix's certificate prefers an account holding it, as long
  as the account stays within nine tenths of its budget. Failures on an account clear its records;
  a caller's own cancellation does not. Records that expired more than a day earlier are deleted
  as new ones are written. Existing ledger files gain the new table and its indexes on open.

- `lionagi._feature_errors.MissingFeatureError` (an `ImportError`) and, in
  `lionagi._provider_errors`, `ProviderContractVersionError`, `ProviderActivationError` and
  `ProviderCompositionError`: the error types the provider discovery contract reports. Nothing
  raises them yet. None of them is a `ProviderError`.

- `lionagi.service.connections.provider_catalog`: immutable provider declarations
  (`DependencyRequirement`, `EndpointDeclaration`, `ProviderFragment`, `ProviderManifest`) and
  `compose_provider_catalog`, which checks their contract versions and returns a `ProviderCatalog`.
  Composition refuses two claimants for one provider key, provider alias or endpoint name with the new
  `ProviderCollisionError`, which names both. Nothing selects providers through it yet, so provider
  selection is unchanged.

- `lionhub.providers.manifest.get_provider_manifest()` returns the built-in providers as an
  immutable `ProviderManifest`, without importing any endpoint implementation. Each endpoint
  declaration carries a factory that imports its class on first call. Registration and discovery
  are unchanged.

- `lookup_context_window` accepts a `provider_catalog` keyword. A catalog passed there is used
  as given, and an empty one gives the 128,000-token estimate without loading the provider hub.

- `ProviderManifest` and `ProviderCatalog` accept an optional `context_window_order`, the
  order in which `ProviderCatalog.context_window` scans providers after the hinted one. When
  set it must name every provider that declares context windows exactly once.

- `match_endpoint`, `EndpointRegistry.match` and `iModel` accept a keyword-only
  `provider_catalog`. When one is supplied the endpoint is selected from that catalog alone,
  never from the bundled catalog, the registered entries or the plugin registry, and an empty
  catalog is not the same as omitting the argument. A declared endpoint whose implementation
  fails to import raises the `ImportError`. Omitting the argument keeps the existing behaviour.

- `iModel` keeps the catalog as `provider_catalog`: `copy()` and
  `from_dict(provider_catalog=...)` carry it, `to_dict()` does not write it, and
  `get_context_window` reads the chat model's catalog. Passing an `Endpoint` instance together
  with a catalog raises `ValueError`.

- `POST /api/studio/pair` returns `token_source`: `"launch"` for the daemon's per-start launch
  bearer, `"configured"` when `LIONAGI_STUDIO_AUTH_TOKEN` is set.

- A routed Anthropic request that the provider rejects with any non-200 status below 500 other
  than 401, 403 or 429 now records two names on its attempt in the credential ledger and on the routed error: the
  provider error type and a rejection class, each from a closed set. A refusal can be told
  apart without keeping any of the provider's message. A body over 64 KiB, or one that does not
  parse, is recorded as `other`. This covers the non-streamed attempt and the streamed one. A
  streamed rejection body is read for at most five seconds and no further once it passes
  64 KiB; a body that does not arrive in that time, or whose read fails, is recorded as `other`.

### Changed

- Session gate denials now store a redacted `GateDenied` signal and deliver it
  to a bound persistence subscriber before observation callbacks; the proposed
  action is no longer retained in the denial's Flow copy.

- A session tool gate sees arguments bound to a registered callable's
  signature with defaults applied when inspection and binding succeed; otherwise
  it sees the supplied arguments. Supplied arguments passed to the tool are
  structurally copied: exact `dict`, `list` and `tuple` values are copied,
  while other objects are shared by reference. Callable defaults remain the
  callable's own values, and later hooks can still change arguments. Arguments
  too deeply nested to copy are denied without running the tool.

- A `SessionObserver` gate must return a `bool` or `GateResult`. Other values,
  including `1` and `"yes"`, deny routing and subscriber delivery while the
  event is still recorded.

- Merged pull-request scans no longer send conditional requests: a first-page
  cache hit cannot establish that later pages are unchanged.

- `ReviewEngine` with `prompt_caching=True` sends the artifact once, in a turn of
  its own, before the dimension reviewers start; each dimension's request
  begins with a copy of that turn and adds its own task after it, so the
  dimensions read one cached copy of the artifact instead of each writing it.
  A dimension's cognitive mode now follows its task in that request rather than
  sitting in the system prompt, so every dimension shares one system prompt.
  Without the cache, each dimension still sends one message, now with the
  artifact before the task. If the artifact turn fails or its reply is not the
  requested word, each dimension sends the artifact with its own task, and the
  run reports `artifact_turn_failed` or `artifact_turn_unused`.

- MCP tools registered by server name now bind to the transport and effective
  security policy selected at registration, so later configuration reloads or
  policy changes cannot redirect them or change their policy. With an explicit
  configuration file, missing server names are refused before any tools are
  registered. Metadata-free registration also resolves names at registration,
  including from the default configuration file; an unknown name is refused,
  and a missing default `.mcp.json` raises `FileNotFoundError`. Registering
  again picks up changed configuration or policy. Superseded cached clients
  remain available to be closed by `cleanup()`.

  Inline transport identity accepts exact built-in `None`, `bool`, `int`,
  `float`, `str`, `list`, `tuple`, and `dict` values recursively; lists and
  tuples have distinct identities. Nested dictionary keys may be any of those
  types that Python permits as keys; transport fields may impose stricter rules.
  Other values, including `Path` and built-in subclasses, and cyclic structures
  raise `ValueError`. Convert unsupported values to strings where appropriate
  and remove cycles first. A name absent from the default configuration raises
  the loader's "not declared in the selected config" error.

- Coding commands (bash, search, check, AST search, sandbox Git, engine gates,
  repairs and auto-repair commands, and the formatter hook) remove declared
  credential names, shared sensitive-name patterns, and `BASH_ENV`/`ENV` from
  their child environments, including `GITHUB_TOKEN`. Patterns match anywhere
  in a name, so `DATABASE_URL` and `TEST_DATABASE_URL` are removed too. Restore
  a variable with `command_env_allowlist` using its exact spelling. A name in no
  declaration that matches no pattern (for example `GH_TOKEN`, `HF_TOKEN` or
  `NPM_TOKEN`) still passes. Reads are not confined.
- When `~/.lionagi/settings.yaml` cannot be read, or its `secrets.lookup`
  section is invalid, building a coding agent or toolkit raises
  `ConfigurationError` instead of running with an incomplete list of
  credential names, and so does a standalone coding tool such as `BashTool`.
  Fix or remove the file or the section.

- Application and provider module loaders use the shared `ln.import_module`
  contract, retaining relative package anchors, lazy registration and cache behavior.
  An ordinary import error from these loaders is now a plain `ImportError` whose message
  names the module path; the original error, including a custom subclass and its `.name`
  and `.path`, is kept only as `__cause__`, and the outer `.name` and `.path` are `None`.
  A missing-module error is re-raised unchanged, with its class and metadata.

- An `api_loop: lndl-calls` leg's guidance asks the model to declare in each calling round every
  read it already knows it needs, up to the round's 16 calls, and to answer only after reading what
  the answer depends on (ADR-0132 Amendment 3). An `lndl` leg's guidance is unchanged.

- Strict fenced-block extraction lives in `lionagi.libs.schema.extract_code_block`; LNDL parsing
  shares its existing fence and newline rules.

- `maybe_await` accepts a keyword-only classifier, retaining its broad awaitable
  default. Broadcaster passes the coroutine-only classifier, so its dispatch is
  unchanged: it awaits a returned coroutine and leaves returned Futures and Tasks to
  the subscriber.
- Recent Studio session pages with no filter or an empty filter use the existing
  timestamp index directly, avoiding a second sort of the selected page.

- Single-branch Studio session statistics reuse captured membership JSON for
  unescaped ASCII string collections within the canonical-size bound, avoiding
  two JSON encodes while retaining full-history SQL scans and fallback behavior.

- Security-control contracts and settings reading live in core modules; existing agent imports
  remain aliases, old pickle names still load, and new pickles name the core definitions.
  Patching names in `lionagi.agent.gate` or `lionagi.agent.settings` no longer changes core
  call sites; patch `lionagi.protocols.action.gate` or `lionagi._settings` instead.
- `LionTool` lives in `lionagi.protocols.action.lion_tool`; its old import remains an alias.
- Flow request contracts live in `lionagi.protocols.flow_requests`; existing casts imports
  remain aliases, old pickle names still load, and new pickles name the core definitions.

- Packages built on top of the core move to `lionhub`, a second top-level package
  shipped in the same `lionagi` distribution, so `pip install lionagi` installs both.
  Each old import path keeps working until lionagi 2.0: it returns the same module
  object as the new path and emits one `DeprecationWarning` naming the new path.
  Update imports to the new path; `lionagi._moved.MOVED` lists every move.
  Three things change without a warning: the moved modules and their objects report
  the new path in `__name__`, `__module__`, `__file__` and tracebacks; listing
  `lionagi.__path__` with `pkgutil` does not show a moved package, so list the new
  package instead; and a static type checker finds no module at an old path.

  | Old import path | New import path | Removed in |
  | --- | --- | --- |
  | `lionagi.orchestration` | `lionhub.orchestration` | 2.0.0 |
  | `lionagi.engines` | `lionhub.orchestration.engines` | 2.0.0 |
  | `lionagi.dispatch` | `lionhub.orchestration.dispatch` | 2.0.0 |
  | `lionagi.work` | `lionhub.orchestration.work` | 2.0.0 |
  | `lionagi.mcp` | `lionhub.serve.mcp` | 2.0.0 |
  | `lionagi.providers` | `lionhub.providers` | 2.0.0 |
  | `lionagi.lndl` | `lionhub.lndl` | 2.0.0 |
  | `lionagi.operations.lndl_middle` | `lionhub.lndl.middle` | 2.0.0 |
  | `lionagi.providers._provider_errors` | `lionagi._provider_errors` | 2.0.0 |
  | `lionagi.providers._secret_resolution` | `lionagi.service.accounts._secret_resolution` | 2.0.0 |
  | `lionagi.providers._subagent_admission` | `lionagi.service._subagent_admission` | 2.0.0 |
  | `lionagi.providers.openai._chat_schemas` | `lionagi.service.connections._chat_schemas` | 2.0.0 |

- The core no longer imports `lionagi.cli`: no import statement or literal
  `import_module` call outside `lionagi.cli`, `lionagi.mcp` and `lionagi.studio`
  names those packages. Modules loaded by a name read from data or settings are not
  covered by this. The agent-profile path resolver and
  `AmbiguousProfileNameError` move to `lionagi._paths`, and the progress, hint,
  warning and error output channels to `lionagi._log_channels`; both stay importable
  from their `lionagi.cli` modules, and the exception now reports
  `lionagi._paths` as its `__module__`. The core callers import them from the new
  modules, so a patch on the old name (for example `lionagi.cli._logging.warn`)
  no longer reaches them.

- Reuse shared module-loading, worker, delay and process start-time helpers at
  equivalent call sites, with scoped lint rules and documented native boundaries.

- `lionagi.ln.concurrency.run_sync` reserves `abandon_on_cancel` and `limiter`
  as offload controls. For a callable that takes either keyword, prebind its
  arguments with `functools.partial` and pass that callable to `run_sync`.

- `parse()` sends no reformat request for a reply with no text, or only whitespace, and
  returns its `handle_validation` outcome at once, through `operate()` and `ReAct()` too.
  An empty reply used to get up to four reformat requests, each a new answer written from
  the conversation; to keep that reach, retry the call yourself on the outcome: the
  `ExtractionError` under `"raise"`, or the `UnparsedResponse` of kind `extraction` under
  `"return_value"`, whatever the response format's required fields.

- An Anthropic API-model `li agent` leg whose model names no output limit sends
  `max_tokens=32768`, thinking included, where it sent the provider default of 8,192.

- `CodingToolkit`'s bash tool runs through the same code as `BashTool`. An explicit
  `timeout=0` is clamped to 1 ms, as `BashTool` already did; the toolkit used to read it as the
  30-second default. A timed-out command now reports its limit in milliseconds, and refusals of
  shell control operators and malformed quoting use `BashTool`'s wording.

- `load_mcp_tools(config_path=...)` without `server_names` registers the servers declared in
  that file, as `ActionManager.load_mcp_config()` already did. It used to register every server
  the process had loaded from any config file, so an earlier, unrelated config's servers were
  registered again. Pass `server_names` to choose servers explicitly.

- A tool call whose arguments nest too deeply to serialize (past 255 levels)
  still runs and returns its result. Its log entry records the arguments as
  `<arguments too deeply nested>`; any other serialization error still surfaces.
  Arguments nested past the interpreter's recursion limit run this way only when
  no session tool gate is set; a gate still denies them without running the tool.

- The transcript mirror service moved from `lionagi/cli/mirror.py` to
  `lionagi/cli/_mirror_service.py`, and its preview-size setting is read in
  `lionagi/cli/_mirror_settings.py`. `lionagi.cli.mirror` keeps `run_mirror`, the service
  names its own loop uses and those other modules import from it; the service's remaining
  private helpers are now importable only from `lionagi.cli._mirror_service`.
  `lionagi.studio.config` still exposes `MIRROR_PREVIEW_CHARS`, and importing it no longer
  loads the mirror implementation.

- The schedule command parsing shared by the Studio command module and the CLI schedule
  commands moved from `lionagi/studio/cli.py` to `lionagi/cli/_schedule_parsing.py`, and the
  CLI schedule commands import it from there. `lionagi.studio.cli` keeps
  `add_schedule_subparser`, `build_create_body`, `suggest_schedule_flag`,
  `_normalize_schedule_reason`, `_is_schedule_request_timeout` and
  `_schedule_request_timeout_message`; the parser's other private helpers are now importable
  only from `lionagi.cli._schedule_parsing`.

- `current_pid_markers` moved from `lionagi/cli/kill.py` to `lionagi/ln/_proc.py`. The kill
  module re-exports it, so existing imports keep working.

- The `li schedule` parsing module defines the chain-depth cap, the action-kind vocabulary and the
  identifier check itself, and the Studio scheduler imports them from it. Importing the parsing
  module no longer loads the Studio scheduler.

- Schedule declarations validate budgets, GitHub filters, flow YAML, and commands without importing
  the schedules router; existing router validator imports continue to work.

- The process identity, signalling and recorded-worker cleanup helpers moved from
  `lionagi/cli/kill.py` to `lionagi/cli/_kill_service.py`. The helpers used outside that
  module dropped their leading underscore (`kill_one`, `list_running_children`,
  `check_pid_identity` and others), and `lionagi.cli.kill` imports them under those names.
  The kill command's other private helpers are importable only from
  `lionagi.cli._kill_service`. The Studio cancel path and `li state doctor` import from the
  new module, so Studio no longer imports the kill command.

- Context-window tables for anthropic, claude_code, codex, deepseek, gemini, gemini_code, groq,
  nvidia_nim, openrouter, perplexity and pi now live in each provider package's `_config` module,
  so they can be read without importing the endpoint. Each endpoint module still exposes
  `CONTEXT_WINDOWS` as the same object, and the tables' contents are unchanged.

- A structured `communicate()` call whose response stopped at its output token limit, and whose
  text does not parse as it is, no longer sends a parse repair request. It fails through
  `handle_validation` at once: `"raise"` raises an error whose message names the output-limit
  stop, `"return_none"` gives `None` and `"return_value"` gives the text as an
  `UnparsedResponse` of kind `"extraction"`. `parse()` takes the new keyword-only
  `stopped_at_output_limit` flag; `Branch.parse()` is unchanged.

- Context-window lookup reads the provider catalog instead of importing each provider
  module by name. Lookup results are unchanged, and a provider hint is still used only when
  it is a provider key. When the provider hub is missing or fails to load, the lookup raises
  `MissingFeatureError`, `ProviderActivationError` or, for an unsupported manifest version,
  `ProviderContractVersionError`, instead of returning the 128,000-token estimate as if the
  model were unknown.

- `EndpointRegistry.match` with no endpoint named now resolves a provider the bundled provider
  catalog declares to its declared default endpoint, whatever was imported first. Before, the
  first registered entry won, so `openai` resolved to `OpenaiAudioSpeechEndpoint` when the audio
  module had been imported first. Named endpoints, providers the catalog does not declare, and
  lookups while the catalog cannot load keep the registry scan. An endpoint registered under a
  built-in provider before the built-ins load still resolves when no endpoint is named.

- `EndpointRegistry` now registers the built-in providers from the bundled provider catalog,
  calling every endpoint declaration's factory in catalog order, instead of importing a fixed
  list of provider modules. `match` results and each provider's endpoint order are unchanged.
  `list_providers()` lists the `codex` endpoint after the OpenAI endpoints instead of second.
  When the catalog cannot load, the registry logs one warning naming the failure and registers
  no built-in provider.

- `AccountRoutingError` now raises `ValueError` when `provider_error_type` or `rejection_class`
  is set with any code other than `request_rejected`. The message names the rule and does not
  echo either value.

- When a routed Anthropic rejection body cannot be classified, the classifier logs one debug
  record that names only the exception type, and still records `other` for both names.

### Deprecated

- Filtering emitted events through a Session gate is deprecated. Use route
  predicates or subscribers to filter observations, and `authorize` for
  decisions before an operation runs.

- `Session.remove_branch(delete=...)`, and `exclude_clone` and `exclude_load` on
  `Session.to_df()` and `Session.concat_messages()`, now emit a `DeprecationWarning` when
  passed. None of them changed the result: `remove_branch()` leaves the branch object with the caller
  either way, and the two message views never filtered on either flag. They will be removed in a
  future minor release; dropping the argument leaves the result unchanged.

- `CodingToolkit(notify_threshold=..., notify_max_tokens=...)` now emits a
  `DeprecationWarning` when either is passed. Neither value was ever read: the toolkit's nudge
  engine does not take them. The attributes keep 0.7 and 200,000 when the arguments are
  omitted. Both will be removed in a future minor release.

- `lionagi.providers._provider_errors` moved to `lionagi._provider_errors`, beside
  `lionagi._errors`, and stays in the core. The old path keeps working until 2.0.0: it warns
  once and returns the same module, so existing `except` clauses, `isinstance` checks and
  pickles written by earlier versions are unaffected. A pickle written from this version names
  the new path, which versions before the move cannot import.

- `lionagi.providers._secret_resolution` moved to `lionagi.service.accounts._secret_resolution`,
  and `lionagi.providers._subagent_admission` moved to `lionagi.service._subagent_admission`.
  Both stay in the core. The old paths keep working until 2.0.0: each warns once and returns the
  same module, so existing imports, patches and pickles written by earlier versions are
  unaffected. The secret-resolution logger keeps the name `lionagi.providers._secret_resolution`.

- `lionagi.providers` moved to `lionhub.providers`, a second import root inside the same
  distribution, so installs need nothing new. `lionagi.providers.openai._chat_schemas` moved to
  `lionagi.service.connections._chat_schemas` and stays in the core. The old paths keep working
  until 2.0.0: each warns once and returns the same module, so existing imports, patches and
  pickles written by earlier versions are unaffected. Modules that moved into the core earlier
  (provider errors, secret resolution, subagent admission) still resolve to their core homes from
  their old `lionagi.providers` paths. Logger names keep their `lionagi.providers.*` names.

- `lionagi.lndl` moved to `lionhub.lndl`, and the LNDL Middle `lionagi.operations.lndl_middle`
  moved to `lionhub.lndl.middle`, both inside the same distribution, so installs need nothing
  new. The old paths keep working until 2.0.0: each warns once and returns the same module, so
  existing imports, patches and pickles are unaffected. The nine root exports such as
  `lionagi.LNDLOutput` keep working and warn at the caller's line on first use. The Middle's
  logger keeps its `lionagi.operations.lndl_middle.lndl_middle` name.

### Removed

- The MCP server no longer accepts the flat operation names of its earlier
  one-tool-per-operation surface (`submit_agent`, `submit_flow`, `submit_fanout`,
  `submit_play`, `job_status`, `job_output`, `job_kill`, `job_wait`, `jobs_list`,
  `server_info`) inside `ops`; their removal date has passed. An op that uses one is
  refused as `not_found`. Use the namespaced verb instead, for example `agent.submit`
  for `submit_agent` and `job.list` for `jobs_list`. The catalog and `server.info`
  drop their `synonyms_removed_after` field.

- The private `_import_all_providers()` helper in `lionagi.service.connections.registry` and
  its module list. A new built-in provider is added as a row in the hub's provider manifest;
  see "Adding a new provider" in the provider reference.

### Fixed

- Importing the Claude Code, Codex, and Pi providers no longer configures the
  application's root logger.

- Successful structured-response repairs on API models now replace the invalid
  assistant text in later conversation history and run-level live persistence.
  The original text remains available in the message metadata. A branch using
  the `persist_message` hook keeps the original stored text.

- Recent Studio session pages on SQLite avoid scanning newer hidden engine
  transcripts when a compatible optional index is available. Opening an existing
  store builds the index when its session-time index has the expected shape; a
  store where it cannot be built keeps the previous listing path. The build holds
  the SQLite write lock until it completes.

- The email-in-header guard runs in linear time on long hyphenated text.

- A failed or cancelled Operator setup now makes a bounded attempt to close a
  session created before admission and logs when cleanup did not complete.
  Cancellation during cleanup still cancels the run unless the store refused a
  write, in which case the refusal is raised.
  A failed Operator turn reports an incomplete recovery lookup in its error.
  The attempt requires a recorded worker generation and a timestamp fence;
  compatibility stores without that generation cannot close this pre-admission
  candidate. A concurrent replacement or update that preserves the same timestamp
  can defeat the fence.

- Adapter error details now fully redact credential-named strings even when
  they look like URLs; location fields retain their existing URL sanitization.

- ReAct no longer sends an internal display setting in API requests.

- Restored API models use their registered request schema when a snapshot omits it, validating
  and coercing requests as fresh models do. A formerly unvalidated payload may now be refused,
  and fields outside that schema are filtered. On restored Anthropic models using the registered
  schema, with account routing and prompt caching off, `cache_control=True` no longer adds a
  five-minute mark to the last message, matching fresh models.

- Factory-built Anthropic and OpenAI agent models now carry a declared reasoning effort.
  A caller-supplied chat model keeps its own settings.
  OpenAI native tool calling remains subject to model restrictions: [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna)
  requires `none` in Chat Completions, while [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra)
  requires Responses. The agent tool loop uses prompt-rendered tools.
  Some newer reasoning models reject `temperature`, `top_p`, or `logprobs` with a
  non-`none` effort; those provider errors are surfaced to the caller.
  Repeated checks of known reasoning models keep their classification. A chat request
  for a listed non-reasoning model still drops `reasoning_effort`; a model ID lionagi
  does not list keeps it for the provider to validate, and the accepted values now
  include `none`, `minimal`, `xhigh` and `max`.

- `is_coro_func` recognizes callable instances whose class defines an async
  `__call__`, including partials of those instances. Synchronous `add_message()`
  now rejects such message hooks; use `a_add_message()` to await them.

- `li team receive` reads a stored message whose recipient is a single name written as a
  string, not a list, as that whole name, as the other team commands already did. It used
  to deliver it to any member whose name was part of the string, so `bob` received a
  message for `bobby`, and it printed that recipient one letter at a time.

- CLI stream teardown preserves cancellation while reaping helpers and draining abandoned stderr.

- The declared secret lookup no longer fills a routed account's key (`ANTHROPIC_ACCOUNTS`
  `key_env`) into CLI children; only the account router reads it, for the request it signs.

- `run_sync` rejects non-boolean `abandon_on_cancel` values before starting a worker.

- A stdio MCP server that closes its pipe on a first request other than `initialize`
  connects again under FastMCP 4. Stdio connections open with the client's default
  handshake (`server/discover`, which falls back to `initialize` on an error reply);
  when that handshake ends because the server closed the connection, the pool retries
  once with `mode="legacy"` (`initialize` only) and logs a warning naming the server.
  A server config can set `"handshake": "legacy"` to skip the first attempt; a value
  other than `"auto"` or `"legacy"` is refused at connect. A timeout or a cancellation
  is not retried, nor is an error reply, except one carrying code -32000: the SDK raises
  that same error for a closed pipe, so such a reply is retried once. The retry gets its
  own handshake timeout, so a retried connect can take about twice the configured
  `timeout`. URL connections keep the client's default.

- An API-model `li agent` run whose ReAct pass ends on a response cut off at its output
  limit with no text and no tool call, on a reply that does not parse, or on an answer with
  no text, is continued with a prompt that names what failed, at most twice, and then fails
  with `FailedRoundError`; it used to end completed with the work undone.

- `extract_json` reads a ```` ```json ```` block whose JSON holds a fenced block of its own,
  such as file content with a code fence, and a block indented in a list item; it used to
  stop at the first fence inside a JSON string. A block written on one line beside such
  blocks is read in its place among them, and a span beside them that is not JSON no longer
  turns the one block's object into a list holding it.

- Routed Anthropic responses whose usage reports `speed: "standard"` are priced again;
  every response carrying `speed` had been settled as unknown with its spending ceiling
  held. A response that still cannot be priced records why in its settlement reason:
  `unpriced_model`, `unknown_usage_key_<field>`, `unpriced_tier`, `unpriced_speed`,
  `unpriced_region` or `unpriced_server_tool`, and `usage_incomplete` for a usage report
  that cannot be read.

- Pilot summaries select reading citations from the recorded source commit and name
  task or loop subset refusals; pilot documentation records the checked historical
  source mappings.

- Engine judges accept an untyped reply only when it is the whole token `PASS`,
  ignoring letter case and surrounding whitespace. Empty, malformed and non-string
  replies stop the item and emit the existing gate notification.

- A tool call denied by an agent's security control now reaches the tool post hooks
  registered with `ActionManager.add_tool_post_hook`, including an agent's `PostToolUse`
  hooks. `GateDeniedError` could not be copied or pickled, so those hooks were skipped for
  every denied call; it now copies and pickles with its GateResult intact.

- Fenced Markdown examples in profile prompts no longer trigger a misplaced
  frontmatter warning.

- Mark GitHub schedules overdue after three settled capped polls with no dispatch or retained batch, while preserving successful-read and authentication health tracking.

- Defer every merged pull request from an incomplete GitHub poll until a complete
  scan establishes merge order, preventing the cursor from skipping older merges. (#3741)

- `parse_batch_function_calls()` decodes each call in the list once, so a string argument whose
  escapes decode to a reserved word followed by `=` (for example `"\x66rom=1"`) keeps its text,
  as `parse_function_call()` already did. The batch parser used to rewrite it to `from_=1`.

- Redaction now recognizes signing-key and HMAC-key field names, such as
  `LIONAGI_STUDIO_EVIDENCE_HMAC_KEY` and `codesigningkey`, across separator and camel-case spellings,
  so their values are masked; ordinary names such as `sort_key`, `cache_key` and `primary_key` stay visible.

- `DataLogger` no longer stays alive solely for its exit callback. Pending logs
  are saved when an unreferenced logger is collected or at normal process exit;
  if log content refers back to its logger, it remains alive until exit. An
  automatic save failure is logged and does not clear the snapshot from its pile.

- On Linux, `li kill` and `li kill --all-stale` no longer cancel a live run when its process start
  time or the boot time disagrees between readers, as can happen after a clock adjustment. The run
  is kept, and the stale sweep reports each kept run under a per-reason skip count. A run with no
  readable process ID is outside this change: a boot-time disagreement still marks it as stopped,
  as before.

- On Linux, a live process whose recorded start time disagrees is held as unknown rather than
  swept, even when its PID was reused by another process, because the two cases cannot be told
  apart from epoch times. Such runs get no automatic disposition and are counted per reason in
  each stale-sweep summary.

- When a guarded session cancellation in `li kill` runs past its deadline, the command now says
  that the cancellation did not finish before the deadline; it previously reported the cancellation
  as unavailable with an empty reason.

- A run-directory import no longer overwrites a stored message that another session or branch
  references: when any field the import would change differs, it refuses the run with
  `ImportMessageConflictError` naming the message id and the differing columns; an identical
  shared message is reused unchanged.

- Codex exclusive MCP selections recheck readable user, system and project layers at
  launch and refuse configurations they cannot safely account for. Existing
  agents retain their built selection; rebuild them to get launch-time
  enforcement. A Codex request passed to endpoint payload construction also
  retains its workspace when that request is rebuilt. If the Codex CLI was not
  discovered, the call reports that before resolving secrets or checking launch-time configuration.
  An allowlist naming no server in the readable layers now loads user config with every
  declared server disabled, where it previously skipped user config.
  A judge raises when an exclusive MCP selection cannot be enforced. Configuration may
  still change between the check and Codex reading it: a removed system server can cause
  startup to fail, while a newly added one can load. Managed and cloud configuration is
  not visible to the selection check. `CodexCodeRequest.as_cmd_args()` refuses an exclusive
  selection because only the endpoint's spawn path can check the launch configuration.
  A request carrying an exclusive selection also refuses MCP overrides that name an
  unselected server.

- Tool hook and verbose summaries no longer block dispatch when deeply nested
  arguments exceed Python's string-representation recursion limit.

- Five state lifecycle tests no longer fail on a loaded test runner: each wait ends on the
  condition the test checks instead of a fixed time bound.

- An API agent whose provider refuses a response (Anthropic `stop_reason: "refusal"`, OpenAI
  `content_filter` or a `refusal` part) now reports the refusal: the failed round names the
  provider's stop reason instead of "no JSON object could be read from it", the resume prompt no
  longer asks for the response format, and a turn that fails this way records `stop_reason` in
  its `FailedRoundError` details and in the run record.

- A routed request no longer hangs when the thread pool is saturated: each credential ledger
  call waits at most five seconds for a worker thread and is then refused as `ledger_busy`,
  while a write that already started still returns its committed result.

- A background run submitted with `notify_seat` or `notify_sender` but no delivery command
  no longer looks like a run that asked for no notice: it records a `no_delivery_command`
  failure with one console line, and the submit handle carries a `notify_warning`.

- A server set read from a file named with `--mcp-config` is the agent's whole set on every
  launch path, including a plain `li agent <model>` leg and a resumed leg: the Claude CLI gets
  `--strict-mcp-config` and the Codex CLI disables the servers its own configuration declares. A
  set found by the `.mcp.json` lookup still adds to the provider's own servers.

- Run imports preserve messages shared with other sessions and roll back incomplete runs.

- Request compilation retains supplied context blocks when prompt caching is not placed, including
  when a branch has no system message or its first instruction uses plain content.

- The scheduler service validates a schedule's `on_success` and `on_fail` chain actions at create
  and, when the update carries them, at update, with the same rules and messages as
  `li schedule --on-success` / `--on-fail`. Both now refuse a chain nested past the depth limit,
  whose deeper actions the scheduler never fires.

- Judge gates propagate deterministic request and policy refusals, including wrapped and grouped
  errors, instead of treating them as permission to expand work.

- GitHub schedule polling times out an unresponsive `gh auth token` exchange and cleans up the
  child through the shared process-group helper.

- An API agent turn that fails because the provider refused is now recorded as a non-retryable
  provider failure (`run.failed.provider_nonretryable`) on the run and in its completion notice,
  instead of `run.failed.exception`. Its `FailedRoundError` details and the run record also carry
  the provider's own refusal detail beside `stop_reason`: Anthropic's `stop_details`, or the
  OpenAI refusal text.

- Bound secret lookup cleanup after termination while preserving cancellation and output privacy.

- Record a placeholder in place of tool output nested past the serializer's depth limit,
  so the tool call is still reported as returned and its history row is kept.

- Use the argument serialization fallback only for the exact orjson depth error; other
  `TypeError` exceptions propagate.

- A job process started through the MCP server is reaped as soon as it exits. It used to stay a
  zombie of the server until another process was spawned or a status call probed its pid.

- A secret lookup whose output read raised after its child had started now kills and reaps the
  child, and a process-group terminate that raises no longer skips draining, waiting for and
  closing the child. The lookup still returns no value, and no command text is logged.

- A ReAct reply cut off at its output token limit while writing text no longer ends the turn on
  an input-cap error. The context fold now shortens such replies, and a failed round whose reply
  stopped at its output limit is reported with that reason.

- `run.json` no longer records `LIONAGI_API_ACCOUNT` as `api_account` for a run whose chat
  endpoint sends through the account router, which chooses the account itself and never reads
  that variable. The account that paid is in `api_usage`. Runs that route nothing still record
  the name.

- `gemini-2.5-pro` now has a 1,048,576-token context window on every route. The Gemini CLI
  table gave it 2,097,152, twice the Gemini API value, so a lookup with no provider hint
  returned the larger window and the answer depended on whether a hint was passed.

- Terminal attempt lifecycle tests no longer fail on a slow runner when their one-second attempt
  budget runs out during the state reads before the delivery effect starts. The first attempt of
  each such test is repeated, with a doubled budget, only when it ended without the effect having
  begun; every attempt still ends on the reconciler's own budget, and every assertion is kept.

- PostgreSQL test teardowns that delete an imported session no longer fail a passing test when
  another backend holds a conflicting table lock for an instant. The delete, which takes its locks
  without waiting, is retried for a bounded time; a lock still held after that fails the teardown
  with the holding backends listed.

- A hosted Studio page paired by `li studio` no longer loses access on reload, in a new tab or
  from a bookmark. The page keeps the daemon's launch bearer in `localStorage`, bound to the
  daemon's API base, checks it once with the daemon before the app mounts, and forgets it on the
  first 401 that carried it, so a restarted daemon asks for `li studio` again. A configured
  `LIONAGI_STUDIO_AUTH_TOKEN` is held in memory for the page load only and never stored.

- `li studio`, the `li schedule` clients and the `li doctor` daemon check reach a daemon on
  `localhost`, `127.0.0.0/8` or `::1` without going through a configured proxy
  (`http_proxy`, `https_proxy`, `all_proxy`, or the macOS system proxy settings). With a proxy
  set, `li studio` used to miss a daemon already running on its port and open the hosted page
  with a pairing code that daemon refused ("This daemon needs an access token"). Other hosts
  keep the proxy settings, and a redirect from loopback to any other host is not followed.

- `li studio` checks that it can bind its port before it issues a pairing link. When nothing
  answers as a lionagi daemon and the port cannot be bound (in use by another program, a
  `--host` this machine cannot listen on, a port that needs privileges), the launch stops with
  an error naming the cause, and no link is printed or opened.

## [0.36.0] - 2026-10-24

`httpx` replaces `aiohttp` as the HTTP client, a model or branch restored from saved data no
longer takes an API key or a local-network opt-in from that data, and several optional extras
and dependencies are removed. Schedules, Studio, the MCP server and `li agent` gain new controls
and records, with a long list of fixes. If you restore saved models or branches, read
"Upgrading from 0.35.5" first.

### Upgrading from 0.35.5

A model restored with `iModel.from_dict` or `Branch.from_dict` whose stored base URL is not
its provider's registered one is restored without a credential. A restored model takes the
local-network opt-in from its provider's registration (off for a provider that is not
registered), and a stored config can turn it off but no longer on; a stored value other than
`true` turns it off. So a model kept for a
gateway that needs a key fails at its first call, and so does one kept for a loopback
address (`localhost`, `127.0.0.1`, `::1`) whose provider does not register the opt-in. To
keep sending there, pass the key for a gateway, `iModel.from_dict(data, api_key=...)`, or the
opt-in for a loopback address, `allow_local_network=True`. The opt-in admits loopback
addresses only, so it does not go with a gateway's URL, and another private-network address
is refused either way. `Branch.from_dict` takes live models instead: a `chat_model`, and a
`parse_model` as well when one was stored. `li agent --resume` and `--continue-last` take
neither, so a branch saved against such a URL is resumed from Python instead. A restored model also keeps no
client option but its headers: one that relied on a stored `proxy`, or on `trust_env` for proxy
settings from the environment, sets it again on the live config
(`model.endpoint.config.client_kwargs`).
Nor does it keep a user and password written before an `@` in its stored base URL: for a
gateway that reads them, pass the URL, `iModel.from_dict(data, base_url=...)`. A `base_url`
stored in the config's `kwargs`, a copy no request reads, is not restored, nor is a stored
setting whose name reads as a credential or a proxy, at the config's top level or in its
`kwargs`, which the request body carries: `proxy`, `proxy_url`, `proxies`, `x_api_key`,
`authorization`, `Authorisation`, `password`, `auth_key`, `session_key`, `client_key`, `key`,
a name that begins with `x_auth` or ends in `token` (`access_token`, `accessToken`) and the
like. A setting otherwise named, such as `max_tokens`, `token_limit`, `prompt_cache_key` or
`custom_key`, is kept, and a value nested inside a kept setting is restored as written. A
stored header is dropped by the same rule and three more: `token` anywhere in its name, `Key`
as its last word (`X-Functions-Key`, `X-Cache-Key`), and `Host`. A set of headers stored
there, `headers` or `extra_headers`, loses its credential headers as `default_headers` does,
a header named with `Cookie`, `Authentication` or `Authorisation` in it (`X-Cookie`,
`Cookie2`, `X-Authentication`) among them; a stored set of headers that is not a mapping or a
list of name-value pairs, such as a string of header lines, is not restored at all. A
`provider_metadata` entry named as a credential is dropped, and stored metadata that is not a
mapping is not restored. A stored base URL is
restored only in this form, read from the stored text:
`http://` or `https://` from its first character, an optional user and password running to the
last `@` and holding no `/`, `\`, `?` or `#`, a host name of letters, digits, `-`, `.` and `_`
(outside ASCII a letter's combining marks count as letters, in the composed form, NFC) or an
IPv6 address in brackets, an optional port number up to 65535, and no `@` anywhere once the user and
password are removed, a percent-encoded or fullwidth `@` included. Any other stored base URL with a `:` or an `@` in
it raises `ValueError` when it is restored, since which part of it is a password cannot be
told; text with neither, such as `internal`, is kept as it is unless it is still
percent-encoded after 16 layers are read. That refuses some URLs the client could send: one
with an `@` in its path, query or fragment, such as `https://gateway.example/v1/@team`; one
with an `@` and nothing before it (`https://@gateway.example/v1`); one with a `\` before its host; one whose
IPv6 zone is not written after
`%25` in letters, digits and `-._~`; one whose host holds percent-encoding or other
punctuation; and one still percent-encoded after 16 layers are read, outside the user and
password that are removed. It also refuses text the client could not send, such as
`localhost:8000/v1` without a scheme, a URL that begins with a space, and one with a character
the client cannot encode. Stored bytes that do not decode as UTF-8 raise `ValueError` as well,
without their text; they raised pydantic's `ValidationError` before, whose message held part of
the bytes. A stored config that does not validate raises `ValueError` too, naming each field
and the reason and none of the stored values, and so does one holding a setting whose name is
not a string. A stored `retry_config` or `circuit_breaker` that does not build raises
`ValueError` naming only the part and the error's type, and stored `Branch` data that does not
validate raises `ValueError` naming each field and the reason, a name with no field as "a name
with no field". Pass the URL the same way, or a live model to `Branch.from_dict`. A stored
`retry_config` and `circuit_breaker` are now kept by `iModel.from_dict` and
`Branch.from_dict`, which dropped them before.

Saved data whose `lion_class` or `Pile` `item_type` names a class from a package of your own
(a dotted path outside `lionagi.`) no longer imports that class's module when it loads. Import
the module first, or allow its package with `lionagi.ln.register_type_prefix("mypkg.")`, the
prefix ending in a dot; until then the load raises `ValueError` naming both remedies. A bare `item_type` name is refused, so give
its dotted path, and `lion_class` must name an `Element` subclass.

Pair `li studio` and the daemon from the same release. Updating only the daemon leaves an older
`li studio` asking the retired `POST /api/studio/pairing-codes`, which now answers 410, so a page
opened against an already-running daemon is not paired; updating only `li studio` leaves it
asking an older daemon over a reconnect socket that daemon does not have, and it says to restart
the daemon rather than issuing a code.

`li schedule apply` now reads a member's `execution.project` written as YAML null as no
project (see Changed). A project-scoped document applied with an earlier release whose
members write their project as null plans an `UPDATE` on its next apply that removes the
project those rows ran under. To keep the project, name it in those members.

`notify_sender` on an MCP submission keeps its existing default: it is verified
against the server's own directory. A deployment that wants callers to attest
from their run directories sets `LIONAGI_MCP_SENDER_ROOTS` to an OS-path-
separated list of absolute roots; then a declared sender is verified against
the run directory, which must hold `.khive/config.toml`, and the notice is
delivered from that directory. A caller-chosen directory outside those roots is
refused.

A write-capable run does not get its own khive actor by default. Setting
`LIONAGI_MCP_CHILD_ACTOR_SUFFIX` to a non-empty suffix enables minting: the run
gets an actor named `<submitting actor><suffix>`, written to the run
directory's `.khive/config.toml` before it starts. For example, `:child` produces
`<submitting actor>:child`. Leaving the setting unset or empty keeps the previous
behaviour, including accepting a write-capable submission without `cwd`.

The `reader` extra and document conversion are removed (see Removed). `lionagi[reader]` no
longer exists: `uv sync --extra reader` fails, and pip or `uv pip install` warns and installs
lionagi without it. `lionagi[all]` no longer installs `docling`. Code that called the reader's
`open` action, built `ReaderTool(cache_ttl=...)` or `ReaderTool(allowed_url_hosts=...)`, or
passed `reader_tool="docling"` to `chunk()` converts documents itself and hands the text in:
`chunk(text=...)`, or a callable `reader_tool` that returns a file's text.

The `schema` and `sandbox` extras are removed (see Removed): `uv sync --extra` with either
fails, and pip or `uv pip install` warns and installs lionagi without it. Code that loads a JSON
schema through the `datamodel-code-generator` fallback installs `datamodel-code-generator>=0.64.0`
itself, and code that runs agents in a Daytona sandbox installs `daytona>=0.171.0`; without them
each raises an error naming the package and the version.

`lionagi[graph]` no longer installs `matplotlib` (see Removed). Code that draws a graph with
`Graph.display()`, and `li o flow --show-graph`, installs `matplotlib` beside it.

`aiohttp` is no longer a dependency (see Changed). An endpoint HTTP error that raised
`aiohttp.ClientResponseError` raises `lionagi.service.resilience.APIClientError`, with
`status_code`, `headers` and `response_data`; code that read `.status` reads `.status_code`.
`EndpointConfig.client_kwargs` go to `httpx.AsyncClient`, so an aiohttp-only option such as
`connector` raises `TypeError`. A request's `ssl`, `proxy`, `allow_redirects` and `timeout` are
still taken, with the values aiohttp took (an `aiohttp.Fingerprint` or `aiohttp.ClientTimeout`
included, and a timeout of zero or below meaning no timeout, except that a negative `sock_read`,
which aiohttp read as a read that times out at once, raises `ValueError`); any other aiohttp-only
request option raises `TypeError`. A request's `ssl=True` now verifies certificates when the
endpoint's `client_kwargs` set `verify=False`. Once a request pinned with an `aiohttp.Fingerprint`
has gone over https, a redirect to plain http raises `httpx.ConnectError` before anything is sent
there, and the endpoint does not retry it, since the pin cannot be checked on a plain connection;
aiohttp followed such a redirect. A transport failure raises httpx's error (`httpx.ConnectError`,
`httpx.ReadTimeout`, `httpx.RemoteProtocolError` and the like, all `httpx.RequestError`) where
aiohttp raised its own, so a read that stalls past the timeout raises `httpx.ReadTimeout`, which is
not a `TimeoutError`, and a certificate that does not match a `Fingerprint` raises
`httpx.ConnectError`. A 200 response is read as JSON whatever its content type, so a JSON body
served as `text/plain` returns its value; one whose body is not JSON raises `json.JSONDecodeError`,
which the endpoint does not retry. aiohttp raised `ContentTypeError`, which it retried, for any body
not served as JSON. An `Endpoint` subclass that overrides `_call_aiohttp` or `_stream_aiohttp`
raises `TypeError` when the class is defined; rename the override to `_call_http` or `_stream_http`.

### Added

- `ln.concurrency.retry` accepts an optional `exclude` tuple. Matching exceptions, including subclasses, propagate immediately without another attempt or backoff delay; existing calls keep the same retry behavior.

- Studio Operator can update its active conversation's title and persistent
  description. Omitted fields retain their values, and an applied effect is
  recorded with the saved change without duplicating the provider's tool result.
  Descriptions appear in the conversation list, and forks preserve the source
  description independently. The store adds nullable
  `studio_operator_conversations.description`. Live conversation titles and
  descriptions refresh after the tool result, or after a turn ends without one.
  List refreshes retain conversations created while the read was pending, do not
  undo a rename, pin or archive made during the read unless the server changed the
  row afterwards, and respect the current list filter. A failed send is reported
  in the conversation it was sent for: at once while it is shown, otherwise once,
  when it is shown again with no send, Stop or decision in flight or about to
  start under auto-allow and no other error showing, with its unsent text back in
  the composer ahead of any text typed there since. Auto-allow sends one
  decision per proposal, a second only when the first was refused after another
  conversation was chosen, and none while no conversation is shown. A decision
  auto-allow makes leaves an error already showing in place when it succeeds,
  except a refusal of that same proposal, which the success clears; a refused
  decision shows its own error in place of any other, and its proposal can be
  decided again by hand. A decision's error clears once its proposal is decided
  or the stream resolves it. A decision refused after another conversation was
  chosen is not shown in that one: its error is kept for its own conversation,
  one per proposal, and shown once when that conversation is shown again, after
  any kept send failure and under the same conditions, if the proposal is still
  pending there, and the proposal is offered again for a hand decision. Several
  kept refusals are shown one at a time, oldest first, each once the alert
  before it has cleared. With auto-allow on, auto-allow decides it again there
  instead, and only that decision's outcome is shown. A reported failure shows once: a later error
  replaces it, and its text stays in the composer. A draft whose conversation
  could not be
  created, including one sent while the selected conversation was still loading,
  reports it in the conversation then shown and keeps its text; if a new
  conversation was started during the send, the text comes back when the composer
  is empty. A draft's new conversation is selected only if the operator has made
  no choice of conversation (a row, a new or forked conversation, a retry) since
  the send started; otherwise it is listed and the turn is submitted there, and
  the conversation shown does not take on that turn. A fork counts as a choice
  from the click, even when it then fails. The first list read selects a
  conversation only if no choice was made while it ran, and Retry loads the
  conversation whose load failed.
- Studio sessions can set or clear an explicit display label through
  `PUT /api/sessions/{session_id}`. Labels take precedence in session list and
  detail names without changing activity timestamps; clearing a label restores
  the existing fallback name. Operator renames change this explicit label, and
  search, run references, proposals and CLI displays use it. A label is
  trimmed first, so whitespace and separators at its edges are dropped; one
  longer than 160 characters after trimming, or still holding control, format
  or line/paragraph-separator characters, is refused with a 422 that names
  `user_label`. The store adds nullable `sessions.user_label`.
- The MCP server's `agent.submit`, `flow.submit`, `fanout.submit` and
  `play.submit` accept `exclude_mcp_servers`, which removes named servers from
  the MCP config a submission resolves before its snapshot is written. Every
  name must be declared by that config; the parameter cannot be combined with
  `mcp_config` or `no_mcp_config`.
- By default a write-capable run (an agent submission whose arguments or profile
  set `yolo` or `bypass` or that resumes or continues a branch, or any flow,
  fanout or playbook submission) gets no separate khive actor. When
  `LIONAGI_MCP_CHILD_ACTOR_SUFFIX` is set, one
  submitted with a `cwd` gets its own khive actor, named by appending that
  suffix to the submitting actor and minted into the run's directory before it
  starts. The result is reported as
  `child_actor`, `child_actor_config` and `submitting_actor`.
- `job.status` reports `excluded_mcp_servers` for a submission that removed
  servers. The orphan reaper keeps `process_gone_without_outcome` as the reason
  code for a run that turned its persistence off, and adds
  `reason_detail: persistence_degraded` beside it.
- The `{reason_code}` placeholder is available to a configured terminal-notice
  command, carrying the run's terminal reason when one was recorded.
  `{reason_detail}` carries the finer orphan-reaper detail when one was
  recorded.
- A submitted run's MCP snapshot path is always absolute, so a child whose
  working directory differs from the server's can read the `--mcp-config` file
  it is handed when the jobs root itself is relative.
- `li agent --idle-timeout SECONDS` stops a run as stalled when the worker emits nothing for
  that long after it has started answering, and profiles may set the same value as
  `idle_timeout`. The default stays `LIONAGI_WORKER_IDLE_TIMEOUT` (`600`); the flag or profile
  value overrides it, `0` is refused, and the bound (`1` to `2**53 - 1`) is published as
  `minimum`/`maximum` in the `agent.submit` schema. It watches a CLI worker's streamed output;
  an API-model leg's turn is bounded by `--timeout` instead.
- `profile.list` accepts the optional `idle_timeout` key under `fields`, so a caller can ask
  for it on a profile that does not declare it and read `null` instead of a refused field name.
- Schedule definitions now retain create, enable, disable and delete events in the existing
  lifecycle history, separately from execution occurrences. Changes made through `StateDB`,
  atomic ScheduleSet applies and scheduler limits commit together with their history. The
  detail response includes `lifecycle.available` and the latest recorded definition event;
  `StateDB.get_schedule_history` can read retained events after deletion. Untouched legacy
  definitions have no invented history, and read-only stores missing the ledger report it as
  unavailable. Existing callers temporarily remain compatible without a reason or submitter
  context, explicitly recording unavailable attribution, origin and source. A definition id
  that already has recorded history, including one whose definition was deleted, cannot be
  created again: `StateDB` refuses it with `LifecycleValidationError`. Required manual disable
  reasons, client provenance transport and the browser history display are not yet implemented.
- An API-model `li agent` leg can run batched LNDL rounds in place of ReAct: a profile that
  declares `api_tools: read` may set `api_loop: lndl` (default `react`). A round either declares
  up to 16 tool calls, which run together, or writes the answer as text; the turn ends when an
  answer is accepted. A turn that uses up its rounds without an answer ends `failed` with the
  error recorded. The loop is recorded on the branch and a resume runs the recorded one.
- Every API-model `li agent` invocation records what it spent under
  `metadata["api_launch"]["spend"]` (`requests`, `tool_calls`, `wall_seconds`, for that
  invocation only) and prints it as `[api] spend: ...` after each turn.
- `build_lndl_middle(lacts_with_out=False)` keeps tool calls and the answer in separate rounds:
  a round that declares `<lact>` calls beside its `OUT{}` is refused and none of its calls runs.
  A round with neither a `<lact>` nor an `OUT{}` in an `lndl` block, or with no block at all, is
  refused too, and the next round is told that nothing in it ran, so a call written in other
  markup is not mistaken for one that returned nothing.
  From the second round on, the last round's notice says it is the last, and a refused round's
  error is shown to the next round only.
- `lionagi.lndl.Parser.parse(read_past_out=True)` reads declarations on both sides of `OUT{}`
  and raises `ParseError` on a second `OUT{}`; without it, parsing still stops at the first
  `OUT{}`.

- `lionagi.ln.short_id(n=12)` returns a UUID4 hexadecimal prefix with an explicit
  integer length from 1 to 32; boolean and out-of-range lengths raise `ValueError`.
- `lionagi.ln.parse_duration` parses positive finite durations in lowercase `s`, `m`,
  `h` and `d`, with optional fractional values, bare seconds and an inclusive maximum.
  Boolean maxima and whitespace before a unit are rejected; integer bounds are
  checked before conversion to float.
- `lionagi.ln.concurrency.temporary_signal_handlers(handler, signals=(SIGINT, SIGTERM))`, a
  context manager that installs one handler for the length of a block and restores each prior
  handler on exit. Like `run_async`, it installs nothing off the main thread and leaves alone a
  signal whose handler was installed outside Python.
- A compatibility open mode for `StateDB` (ADR-0128): `StateDB(path, compatibility=profile)`
  writes into a SQLite store whose schema another application manages without migrating,
  stamping or reconfiguring it. A `CompatibilityProfile` declares the exact structure of the
  tables it depends on, the columns it inserts and updates, and the operations it serves; the store
  is admitted only when that structure matches, every connection carries a default-deny SQLite
  authorizer, and anything outside the profile raises `StateCompatibilityRefused`. The minimum
  aiosqlite version rises to 0.22.0, the first release that exposes `set_authorizer`.
- A writable `StateDB` open refuses a store whose `schema_meta` `lineage` row names another
  application, raising `ForeignLineageError` (exported from `lionagi.state`). The row is read from
  the file the URL opens before any writable connection exists, without writing the file, its
  journal, its write-ahead log or the log's `-shm` index: beside a journal an interrupted
  transaction left, or a log with no readable index, it is read from a private copy in a temporary
  directory that is removed before the read returns; a process killed while it copies leaves the
  copy in that directory. Each copy is made through a descriptor this process keeps open on the
  store's file and never closes, since closing any descriptor of the file drops the POSIX locks
  this process's other connections hold on it: each distinct store copied keeps one descriptor for
  the life of the process, the opens are serialised by a lock, so a descriptor that stays open and
  unfiled needs the file replaced between the `stat` and the `open`, and a run that copies very
  many distinct stores can meet the process's open-file limit (`EMFILE`) there, which makes that
  copy's read fail, so the writable connection's own read of the row decides. Each writable
  connection reads the row again before its own settings, for a row written in between; a store
  refused there may have had its journal rolled back, its index
  written or its log folded into the file by that connection. The managing application writes that
  row when it creates the store, and compatibility mode admits only a store that has it, so a
  native open in another process cannot migrate a store being written in compatibility mode;
  compatibility mode in turn refuses a store this process has open natively. A store without the
  row is admitted by its other rows (see Changed). Studio's own store opener is not covered yet.
- `RunEnd` and the run usage totals report cache writes by lifetime, `cache_write_5m_tokens` and
  `cache_write_1h_tokens`, read from Anthropic's `usage.cache_creation`; `cache_write_tokens` stays
  the total. The lifetimes are reported only when they cover the whole `cache_write_tokens` total
  they sit beside; otherwise both read 0. A report that carries no split (another provider's
  shape, or an Anthropic report without `cache_creation`) reads 0 for both and stays valid, and so does a split that covers part of the total only
  because the provider left (some of) its writes unsplit -- a claude_code flat split short of a
  larger whole-tree `modelUsage` total, or a branch mixing split and unsplit messages. A split the
  provider did claim that cannot be a count, or that does not sum to the total of the same report,
  zeroes both and marks the usage invalid, as does a cache-write total that is not a non-negative
  integer (an integral float such as `200.0` included).
- An agent profile can set `contain_user_settings: true` for its Claude workers in `li o flow`
  and `li o fanout`: the CLI then loads no settings files for the worker
  (`--setting-sources ""`), so your user, project and local settings, your own hooks and
  permission rules among them, stop gating that worker. It runs the built-in tools Read, Glob,
  Grep, Edit, Write, Bash, WebFetch and WebSearch and only the MCP servers the run hands it (none
  when the run resolves no set), under `--permission-mode dontAsk`, and cannot start Agent or
  Task subagents. The files stay on disk, where its Read and Bash tools can still open them.
  An agent such a worker spawns on Claude runs the same way, whatever role it names; one on
  codex runs with `--ignore-user-config`, as every codex worker does, under its own role's
  sandbox and approval settings rather than `dontAsk` (`yolo` there is
  `--sandbox workspace-write`); one on any other CLI is refused, since that CLI would read its
  own user settings. `--retry-failed` refuses to run one again on a branch that reads settings
  files: the orchestrator's, or a role's that is neither a contained Claude worker, a codex
  worker nor a model that is not a CLI. The flag is read from the block's top-level keys as YAML
  parses them, its key matched as written, so a key nested under another setting, or spelled in
  another letter case or with dashes, is not the flag, and when no top-level key sets the flag
  such a key warns that it does not: an indented block, a quoted or `?` key and a `<<` merge key
  all count, an explicit key wins over a merged one, and a key given more than once, of which YAML keeps the
  last, warns and leaves the flag off only when every one reads `false`. A value other than `true` or `false` warns and contains: an empty one, `null`, `0`
  and the YAML 1.1 words `off`, `no`, `yes` and `on` included. A profile whose frontmatter does
  not read as YAML settings now warns that every setting in it is ignored, and contains its
  worker when the block names `contain_user_settings` anywhere, whatever value it gives; a block
  with no closing `---` runs to the end of the file. A block with no settings in it, empty or
  comments only, neither warns nor contains, even when a comment names the flag. A byte-order mark or
  another invisible format character ahead of a profile's frontmatter no longer hides it. Any
  other character on the delimiter's line hides the block and every setting in it, with a
  warning when the block reads as settings, names the flag, or does not read and ends at a
  closing `---`. Such a block contains when it sets the flag, whatever value it gives, or names
  it anywhere while reading as a list or a line of text or not reading at all, as a frontmatter
  that does not read does. A block that opens the profile was written as its frontmatter, and
  none of its settings apply, so the worker is contained rather than run on your settings, which
  is what the flag asks to prevent: the value that would turn that off is in a block that is not
  read. The cost is that your own hooks and permission rules do not gate that worker until the
  profile is fixed. Text on lines of its own ahead of the first line that is exactly `---`
  leaves the profile all prompt, as before, and nothing after it applies, the flag included, so
  its worker runs on your settings even where a block after that text sets the flag to `true`:
  containing it would drop your hooks and permission rules for a profile that earlier releases
  ran as a prompt, on a block that is not read. Every block after that text, closed or not, that
  has a line setting the flag as a key, reads as settings that set it, or does not read and
  names it, warns that its worker is not contained; a block there runs from a line of three or
  more dashes to the next such line.
  Containment is unchanged for `li agent -a`, which reads profiles the same way and so prints the
  same warnings.
- The scheduler's readiness (`/admin/readiness`, `li doctor`) reads `stalled` when a
  `github_poll` schedule's poll pass has run for more than 300 seconds. The time a process the
  pass dispatched takes to start and run is left out, so a long action does not read as a stall,
  while a poll, or a store write of the pass or of a fire it makes, that does not return makes
  the scheduler unready.

### Changed

- Lazy type resolution, provider token-window lookup and built-in role/mode loading
  use the shared import helper. Pattern loading preserves original missing-module
  errors; other import errors name the target module and retain the original cause.
- Generated schema modules now use a 16-character SHA256 suffix of the serialized generator input, giving repeated inputs stable temporary module names instead of Python's process-specific hash. Code generation remains an explicit opt-in for trusted schemas.

- Flow deserialization resolves UUIDs, UUID strings and objects exposing an id through the canonical identity helper. Objects with only a UUID-producing string representation are rejected, and unsupported ID inputs use the helper error message.

- An approved Studio Operator `rename_run` sets the run's explicit display label
  and no longer writes the run's system `name` or its `updated_at`.
- `POST /api/studio/pairing-codes` now answers 410 for every admitted request, whatever its
  headers or the admission token. `li studio` mints a pairing code in process before it starts
  the daemon, or, against a daemon already running, obtains one over the daemon's new
  same-user reconnect socket (a 0600 unix socket in a 0700 `studio/` directory beside its
  state database, created before it serves and removed at exit); the command line no longer asks any route for a code and never
  stops a running daemon. The socket also hands over a key drawn when the daemon starts, and
  `li studio --port P` pairs only when the daemon on port P answers a fresh challenge at
  `GET /health?challenge=` with an HMAC under that key covering port P; when another daemon
  shares the state directory, or a listener on P relays `/health` from another port, it exits 1
  without a link. P must be the port the daemon binds, so a forwarded or mapped port is refused
  the same way. `li studio` reads the socket only when the kernel reports that the process
  serving it runs as the same user. On a platform without unix sockets, `li studio` against a running
  daemon says to restart it. Redeeming a code at `POST /api/studio/pair` now also returns a
  decision capability (`decision_token`) bound to the page's origin; the hosted page keeps it in
  `sessionStorage` for its tab and sends it in `X-Studio-Decision-Token` on the two Operator
  decision requests only, with redirects refused so it cannot follow a 3xx elsewhere. A
  capability is kept as a hash, expires eight hours after redemption, is revoked by
  `POST /api/studio/disconnect`, and is invalidated by a daemon restart. The two Operator decision
  routes now record the decision's principal id, epoch, method, origin and
  scope on the proposal row and in its audit row when the request carries exactly one `Origin`
  and it is the capability's own (Operator store schema version 2; rows from before stay
  unattributed). Decisions themselves are admitted as before: a request without the
  header is still accepted, it is recorded unattributed, and the decision contract is still
  version 1. `LIONAGI_STUDIO_AUTH_TOKEN` no longer issues a code and is not a decision
  capability, but this release does not require one: a decision request that carries only that
  bearer is still accepted, and recorded unattributed. Every other route's admission is
  unchanged.
- `li studio --dev` prints a one-time pairing link for the page address Vite reports, and the
  daemon it starts lets a page on that origin redeem the code through Vite's proxy, whether or
  not the origin is in the default list. Bound to a wildcard address (`0.0.0.0` or `::`), the
  daemon admits only loopback names, so when Vite reports another host, such as a LAN address,
  the link is for `localhost` on Vite's port. It prints no link when the page's API calls go to
  another daemon, or when the daemon is bound to a single address and refuses the page's host
  (`docs/guides/studio-getting-started.md`).
- MCP argument validation now enforces `minimum`/`maximum`, `minLength`/`maxLength` and
  `pattern`, checks `enum` whatever the value's type, and treats `null` as a type it checks
  rather than as an absent check, so a value outside a published bound or choice is refused
  before a run is spawned instead of reaching the child. When several ops in one call are
  rejected against the same schema, the first carries it inline and each later one carries
  `schema_ref` (the holding entry's `op_index` and the schema fingerprint) instead of a repeated
  copy.
- A writable native `StateDB` open writes `lineage = 'lionagi'` into `schema_meta` when it applies
  its schema, and admits a store by its rows (ADR-0128 D7). A store whose lineage names lionagi
  opens as before. A store without the row is adopted, and the row written, when it records a
  version from 1 to the current one and holds the `sessions` table or no table lionagi never
  creates, or when it has no `schema_meta` table and every table in it is one lionagi creates (the
  Studio Operator store and Studio's approval ledger can create their tables first). Tables are
  recognized by name. Any other store raises `UnrecognizedStoreError` (exported from
  `lionagi.state`): a missing version, one no release writes, a `schema_meta` table without `key`
  and `value` columns, or a table lionagi never creates. On SQLite these rows and the version are
  read with the lineage row before any writable connection exists, so a store refused on them,
  `SchemaTooNewError` included, keeps its bytes, its journal mode and its write-ahead log whenever
  those reads can read them, and the pre-rebuild backup reads them again before its checkpoint. An open refused with
  `SchemaTooNewError` now leaves no engine, as the other refusals do. A store whose journal or
  write-ahead log is present and cannot be read is refused as `UnreadableStoreError` (exported from
  `lionagi.state`) before any writable connection, rather than opened on the file's own row, which
  can be part of an unfinished transaction or stale beside a committed log. On PostgreSQL a
  database with no `schema_meta` table is still new.

- Mirror and monitor time windows reject zero, negative, non-finite values and
  uppercase units, trim surrounding whitespace, and accept explicit seconds (`s`)
  in mirror windows. Invalid stats windows report a clear input error.
- Run, team and show imports and transcript mirrors interpret naive ISO timestamps
  as UTC and accept numeric epoch strings. Out-of-range timestamp values keep
  each importer's existing filesystem-time or missing-value fallback.
- `lionagi.ln.coerce_created_at` rejects booleans, interprets naive ISO strings as
  UTC, and accepts trailing `Z`/`z` and microsecond-normalized fractions on Python
  3.10. Numeric strings still parse as epoch seconds before ISO dates, including
  compact strings such as `"20250101"`; out-of-range strings raise `ValueError`.
- `assert_eventually` uses a monotonic clock for its timeout, so wall-clock changes
  no longer shorten or extend the polling deadline.
- CLI stream result parsers measure elapsed time with the active async backend's
  clock, so the Gemini, Codex and Pi parsers can finish under Trio. Operator
  heartbeat deadlines and scheduler recovery deadlines use the same clock helper.
- `li studio --docker` publishes the daemon's port on the address `--host` names, loopback
  (`127.0.0.1`) by default, where it published on every host interface, so with
  `LIONAGI_STUDIO_AUTH_TOKEN` unset other machines on the network could reach the API. The
  container's own bind inside the image is unchanged; the host half of the port mapping is what
  decides who can reach it. Pass `--host` an IP address to publish there, which exposes the
  daemon to that interface, or run the image with your own `docker run -p`; a name, an address
  carrying a port or an IPv6 zone is now refused before docker runs; `--host` takes the address
  and `--port` the port. The published address is passed to the container as
  `LIONAGI_STUDIO_HOST`, so the daemon admits requests to it; `0.0.0.0` and
  `::` name no single address a client connects to, so a client elsewhere reaches the daemon by
  one of the machine's real addresses and that address must be the variable's value. The daemon's
  `Host` check is a DNS-rebinding guard, not access control: it reads the header, never the source
  address, so the bearer token is the access control. When `LIONAGI_STUDIO_AUTH_TOKEN` is set in
  the environment, the container now receives it (by name, so the value stays out of the argument
  list).
- Deduplicating operation fields keeps the first of equal values. A value that can be keyed is
  grouped by its own hash and compared only inside that group, so two action outputs that
  compare equal are one value even when they print differently; a mapping or model value has no
  key and is compared pairwise with every kept value. An output whose `==` gives no single truth
  value, such as an array or a data frame, is kept as a separate value instead of raising, and so
  is an action request whose arguments hold one; an `AttributeError`, `RecursionError`,
  `TypeError`, `ValueError` or unhashable-structural error from a value's own `__eq__` reads as
  unequal the same way.
  `to_list(..., unique=True)` keeps the first of equal `DataClass` values. It groups values that
  keep the base equality by a transient hash of their declared field state, taken during
  deduplication and not stored, groups a value whose class defines its own equality by its own
  hash, and compares each value with its group and with the kept values of the other kind that
  could not be keyed, asking each pair in both directions, so a pair either side's equality
  calls equal is one value whichever value arrived first. Two values whose hashes differ are
  never compared, so equal values of a type whose `__eq__` crosses kinds without a matching
  `__hash__` are both kept, exactly as a `set` would keep them; a non-transitive `__eq__` can
  still make the result depend on the order the values arrive in. A value whose key cannot be
  taken falls back to the equality path rather than raising: a `DataClass` value whose field
  state cannot be hashed, such as one nested past the recursion limit, is compared with the
  kept values that define their own equality and is kept as a separate value unless it is the
  same object or a kept value's own equality calls it equal; a value whose own hash reports
  itself unhashable with `TypeError`, or with a `ValueError` a `memoryview` it reaches raises
  because the view is writable, holds a non-byte format or has been released, has no key and
  is compared by identity and equality. A mapping or model value in the plain
  `unique=True` branch that cannot be keyed is compared against every kept value, the keyed
  ones included, and a keyed one is compared against the keyless ones too, so a keyless and a
  keyable value that are equal are one value in either order. A mapping or model whose
  contents give no key -- a cycle a container, struct or model holds, which the content key
  reports as `TypeError`, or a value nested past the recursion limit -- is compared the same
  way, so a struct or model that holds itself no longer escapes as a serializer error. A
  `memoryview` in a mapping or model is keyed by the shape and values it compares by, because
  its string is its address: a one-dimensional view of byte values has the key of the bytes it
  equals, whatever its format, and a released view, which equals only itself, is keyed by its
  string; `hash_obj` reads it the same way. A frozen value holding a read-only view of `bytes`
  is hashable and equals one holding a view of the same shape and values; one holding a
  writable view, a read-only view of a mutable buffer or a released view refuses its hash, as
  one holding a `bytearray` does, and the base `DataClass` equality reads a one-dimensional
  view of byte values as the bytes it equals. Under the base `DataClass` equality, a field
  holding a Pydantic model or msgspec struct that holds itself compares unequal, as other
  cyclic values do, rather than raising the serializer's error; any other error from a
  model's own serializer propagates. A `DataClass` value is never compared with a plain
  mapping: the two are deduplicated in separate branches, so a pair that only the `DataClass`
  equality would join across the two stays two values. Equality-only values are compared
  pairwise, so a list of n such values costs up to n*(n-1)/2 comparisons. A value's own
  `__hash__` is read exactly as a `set` reads it: only `TypeError`, or a `ValueError` a
  `memoryview` raises refusing its hash, means the value is unhashable and takes the equality
  path, and any other error from it, such as one that reads a field the value no longer
  carries, is a bug in that `__hash__` and propagates.
- The Antigravity (`gemini_code` / `gemini-code` / `gemini-cli`) backend knows the Gemini 4 Argon
  family that `agy models` now lists: `gemini-4-argon` (and `gemini-4`, `argon`) resolves to
  `Gemini 4 Argon (High)`, the `-low` / `-medium` / `-high` suffixes and `--effort` pick the tier,
  and the exact display names pass through (earlier releases resolved an exact Argon display name to
  a 3.5 Flash name). `argon-low` / `-medium` / `-high` are aliases too. A free-form name resolves in
  this order: one naming Pro stays 3.1 Pro; one that spells out a dotted version keeps it as before
  (3.8 and 3.6 pick their family, any other, such as `gemini-3.5-flash-argon`,
  `gemini-3.5.1-flash-argon` or `gemini-4.5-flash`, resolves to 3.5 Flash); otherwise a name
  containing `argon` or a major version 4 that is not part of a longer number or followed by a
  letter or numeral of any script (`gemini-4-flash`, `gemini-v4-flash`, `argon high`, but not
  `gemini-4k-flash`, `gemini4²`, `gemini-14-flash` or `gemini-40-flash`) resolves to the 4 Argon
  family. A version has a one- or
  two-digit major, so a date such as `2026.10` or a three-digit number such as `100.5` is not one. A
  free-form name with no tier word takes Medium (Low for Pro), as free-form names did before, so
  `Gemini 4 Argon` without a suffix gives `Gemini 4 Argon (Medium)` while the `gemini-4-argon` alias
  gives High. `gemini-4-flash` resolved to 3.5 Flash in earlier releases, and a name such as
  `argon high` passed through unresolved; both resolve to Argon now. A version that follows a digit
  and a dot is part of a longer version, so `gemini-1.3.8-flash` and `gemini-2.3.6-flash` resolve to
  3.5 Flash where earlier releases gave 3.8 and 3.6 Flash; a dot after anything else separates, so
  `gemini-4-flash.3.8` keeps 3.8 as before and `gemini.4-flash` reads the 4 family. A trailing dot
  ends a version (`gemini-4-flash-3.5.` keeps 3.5 Flash), and a 4 followed by a dot and anything but
  a letter or numeral of any script reads the 4 family (`gemini-4.` and `gemini-4.-flash`, 3.5
  Flash in earlier releases, resolve to Argon), while a 4 followed by a dot and a letter or numeral
  of any script, a decimal digit included (`gemini-4.x-flash`, `gemini-4.é`, `gemini-4.²`), names
  a release this table does not list. A tier word stands alone: a letter of any script, or a
  numeral that is not a decimal digit (`²`, `½`), next to it makes it part of a longer word, which
  carries no tier, while a decimal digit does not (`argon-low2` reads Low). So `flash-highlights`,
  `flash-allow`, `flash-lowest` and `gemini-3.8-flash-maximum` read Medium where earlier releases
  read a tier from them, `gemini-allow-high` reads High where they read Low, and
  `gemini-pro-highlights` reads Pro's default Low where they read High. A combining mark is neither
  a letter nor a numeral, so `argon-low` followed by U+0301 COMBINING ACUTE ACCENT reads Low, while
  the same text composed (`argon-loẃ`) reads Medium. It is the default model for the gemini-code
  aliases and for `GeminiCodeRequest`, so a request that names no model runs `Gemini 4 Argon
  (High)` where it ran `Gemini 3.8 Flash (Medium)`, and it appears first among the Studio
  operator's gemini-code models; the 3.8, 3.6 and 3.5 Flash and 3.1 Pro entries are unchanged.
- The gemini-code context window table gains `gemini-4-argon`, `gemini-4` and `argon` rows at
  1,048,576 tokens. Rows match as substrings, longest first, and the lookup falls back across
  every provider's table, so a model name containing `gemini-4` or `argon` now reads that window
  on any provider unless a longer row matches it (for example `gemini-4.5-flash` on `gemini`,
  which read the 128,000-token default); `gemini-2.5-pro-argon` keeps its provider's 2.5 Pro
  window. The window follows these substrings, not the model resolution above, so
  `gemini-4k-flash` reads the `gemini-4` row while it resolves to 3.5 Flash.
- `resolve_agy_model` reads an effort without regard to case or surrounding spaces (`"High"` was
  read as an unknown effort and gave Medium), and a blank effort counts as none, so the model's
  default tier applies (`gemini-2.5-pro-argon` with a blank effort reads Pro's Low where earlier
  releases read High). An effort that is not a string also counts as none (earlier releases
  read a number as an unknown effort, which gave Medium, or High on Pro, and raised `TypeError`
  on a list or dict).
- `li schedule apply` reads a member's `execution.project` written as YAML null
  (`project: null`, `project: ~` or a blank `project:`) as no project. Earlier
  releases gave that member the document's `metadata.project` in a project-scoped
  document, so re-applying an export of a row stored without a project gave the
  row the export's project. An omitted project, or `project: ""`, still inherits
  the document's `metadata.project` in a project-scoped document (a global one
  has none). A project-scoped document already applied whose member writes its
  project as null in any of those spellings plans an `UPDATE` on its next apply
  that removes the project the member ran under. Such a row also loses the
  project's registered path as its fallback working directory: if its stored
  `cwd` is set and is not an existing absolute directory, and the project's
  registered path is usable, it is refused when it fires instead of running there
  (with no usable project path it was refused already). A row whose `cwd` is an
  existing absolute directory runs there, and an `agent` or `flow_yaml` run then
  takes its project from the one detected in that directory, since its command no
  longer receives `--project`. `li schedule export` writes every member's stored
  project, `null` included.
- `close_shared_db()` raises a `RuntimeError` naming each handle it could not close, with the
  error that handle's `close()` raised, instead of suppressing every error and returning as if
  the sweep were done. A handle whose close is refused by another event loop, whose close is
  cancelled (a cancellation is raised as `CancelledError`, not collected into that
  `RuntimeError`), or whose close raises any other error, stays in the shared registry so a later
  lookup or sweep still reaches it; run teardown logs the refusal as it logs a failed
  `StateDB.close()`. `register_shared_db()` raises any error the displaced handle's close raised,
  a refusal included, rather than replacing the entry over a handle that is still open.

- `httpx` replaces `aiohttp` as the HTTP client for every endpoint request, and is now a core
  dependency. The client still follows redirects, ignores proxy settings from the environment and
  verifies certificates against the trust store Python's `ssl` module loads by default,
  `SSL_CERT_FILE` and `SSL_CERT_DIR` included, rather than the `certifi` bundle httpx uses on its
  own. That store is read once, when the first client is built, as aiohttp read it once at
  import. A request still takes `ssl` (`True`, `None`, `False`, an `ssl.SSLContext` or an
  `aiohttp.Fingerprint`), `proxy` (`None` or an empty one adds no proxy of its own, so the
  client's configured proxy, if any, applies), `allow_redirects` and `timeout`, and an empty
  response body still reads as `None`. `EndpointConfig.timeout`, a request's numeric `timeout`
  and an `aiohttp.ClientTimeout`'s `total` now bound each connect, read, write and pool wait
  rather than the whole request, and a `ClientTimeout`'s `connect`, `sock_connect` and
  `sock_read` bound the waits they bounded in aiohttp, each wait taking the smallest bound set on
  it. Zero or below is still no timeout, but a negative `sock_read` raises `ValueError`. A number
  given as `client_kwargs["timeout"]`, which aiohttp refused beside the configured timeout with
  `TypeError`, is read the same way.

- `ln.import_module` resolves dotted and relative names to the leaf module and accepts a keyword-only `package` anchor. List selectors stay lists, including empty and single-item lists; only `import_name=None` selects the module. Missing modules retain `ModuleNotFoundError` and its metadata, while other import errors keep the existing prefix. Package attributes retain child-module fallback.

### Removed

- The `reader` optional dependency group and document conversion through `docling`. The reader
  tool's `open` action, its converted-text cache and its remote-URL host allowlist are gone:
  `ReaderAction` is `read` and `list_dir`, `ReaderTool` takes only a keyword `workspace_root`, and
  the coding toolkit's reader answers `open` as an unknown action. `chunk()` accepts a callable
  `reader_tool` only and raises `TypeError` for any other value, `"docling"` included. With
  `docling` go the `torch`, `torchvision`, `accelerate` and OCR packages it pulled into
  `lionagi[all]`.

- `matplotlib` from the `graph` extra, and the `imaging` extra of `mkdocs-material` from the docs
  dependency group, whose social-card plugin the docs do not enable. They were the last two
  packages that brought Pillow into `uv.lock`, so Pillow leaves the lock, with `contourpy`,
  `cycler`, `fonttools`, `kiwisolver` and `pyparsing` under matplotlib and `cairosvg`,
  `cairocffi`, `cssselect2`, `tinycss2`, `webencodings` and `defusedxml` under the imaging
  extra. `Graph.display()` and `li o flow --show-graph` still draw with matplotlib when it is
  installed, and raise `ImportError` naming it when it is not.

- The `schema` extra (`datamodel-code-generator`) and the `sandbox` extra (`daytona`, with
  `ag2[openai]` and `uvicorn`, which the `ag2` and `studio` extras still provide). With
  `daytona` go the OpenTelemetry exporter and instrumentation packages it pulled into the lock,
  and with `datamodel-code-generator` go `black` and the generator's own dependencies. The
  `[tool.uv]` constraints for packages the lock no longer contains are removed with them.

- `pre-commit` from the dev dependency group, and `virtualenv`, `nodeenv`, `identify`, `cfgv`,
  `distlib`, `filelock` and `python-discovery` with it. CI already runs the hooks with
  `uvx pre-commit`, and so do the contributing docs now.

- `msgspec` is no longer a dependency. lionagi still accepts a `msgspec.Struct` value wherever it
  accepted one before, when `msgspec` is installed; code that passes one installs `msgspec`
  itself.

- A mutable `HashableModel` or `DataClass` value, the operation field models included, now
  raises `TypeError` from `hash()`, so it can no longer be put in a set or used as a dictionary
  key. Its hash was computed from its content, which can change after the value is stored, and
  the container then fails to find it. Use a stable identifier as the key. `HashableModel`
  keeps its name, imports, value equality and serialization. The `MessageContent` types
  already raised. A frozen `HashableModel` subclass now gets pydantic's hash of its field
  values: it hashes when every field value does, so a subclass with a list or dict field now
  raises `TypeError` where it used to hash by content. Declare such fields as tuples to keep
  hashing.

### Fixed

- A CLI agent on a provider alias is treated as the provider it names: an `openai-codex` agent
  takes the MCP servers it is handed over `-c`, as a `codex` one does, where before they were
  reported as not reachable for it, and an `openai-codex` worker in `li o flow` and `li o fanout`
  runs with `--ignore-user-config`, as every codex worker does, where before it read your codex
  configuration. A `provider/model` spec on an alias also builds as its provider's does (a bare
  name such as `openai-codex` is a model name, as before): in `li agent` and
  `li o flow`, `openai-codex/<name>` resolves a codex config profile, and there and in
  `create_agent` an alias takes its provider's effort, the effort it derives from the global
  codex config, and its `yolo`, bypass and fast settings, which it lost before. The effort an
  alias session stores is the one its endpoint runs, a resume onto another model re-clamps it as
  for the provider, and an effort suffix on the model name (`gpt-5.5-high`) routes to the effort.
  An effort suffix on an alias of a provider with no effort levels, `gemini-api/<model>-high`, or
  on a letter case of its name, is refused as on `gemini/<model>-high`: such a spec, which ran
  before without the effort, now raises `ValueError` naming the suffix to remove. A letter case
  of a Claude provider name, `Claude/opus-4-7`, builds as `claude/opus-4-7` does, and the model
  an orchestrator's session row records for such a spec gains the prefix too
  (`Claude/claude-opus-4-7`, where it recorded the spec as written).

- `extract_docstring(func, style="rest")`, and `function_to_schema(..., style="rest")` with it,
  keeps a parameter's whole description. Indented lines after `:param x:` were dropped, so a
  description kept only its first line, and one that starts on the indented line below
  `:param x:` read as empty; both now read in full. A field such as `:returns:` or `:type:`
  ends the parameter before it, so that field's own continuation lines are not added to it. A
  tool schema built from a reST docstring can therefore carry longer parameter descriptions
  than before.

- Typed judge and novelty verdicts are bound to the branch that emitted them, so one agent cannot decide another item by naming its ID. Replayed or mutated novelty payloads keep distinct acceptance records for evidence reports and filing queues.

- A GitHub poll schedule on a quiet repository read `overdue` in schedule health: a poll that finds
  no new event creates no run, so its last fire aged past the cadence while the poller was working.
  Health now counts the schedule's last healthy poll as liveness, as it counts a threshold
  schedule's last evaluation; a poller whose polls stopped still reads `overdue`. A merged-PR
  poll whose later page fails (a network error or a non-200 answer) is no longer recorded as a
  healthy poll, and a 401 there counts as an authorization failure; the events fetched before the
  failure still dispatch.

- Skipped schedule runs expose their recorded `reason_code` and `reason_summary`
  through run reads and the CLI; `outcome.summary` uses that reason while
  `outcome.code` stays `skipped`. A run whose outcome is its own skip serves
  `error_class: null`. Capacity deferrals log once at INFO when an
  episode starts; the episode ends at the schedule's first due evaluation the
  cap does not defer. Schedule limits list
  `current_holders` with each holder's `schedule_id`, `path`, and `acquired_at`
  in epoch seconds. Due schedules are considered oldest due first; a GitHub
  poll schedule is due at its next poll turn, or, while the cap holds back
  events it found, at the turn that found them. A poll's events reserve slots
  only once its fetch returns, so a schedule that came due later can take a
  free slot while the fetch runs.
- A scheduled `command` child inherited the daemon's `LIONAGI_STATE_DB_URL`. When the command ran
  an interpreter with a different lionagi, that lionagi opened the daemon's store, and one on a
  newer schema migrated the file, after which the daemon could no longer open it. A command child
  now starts without the variable in any letter case, and so do notify commands, external hooks,
  MCP terminal notices, secrets lookup commands, configured stdio MCP servers, tool hooks, outbox
  delivery commands and the commands an agent runs through lionagi's shell tool; a command that
  needs the store names it itself, and an environment a caller passes explicitly is used as given.
  Agent, flow, fanout, play, flow_yaml and engine children still inherit it. A command
  running in the daemon's working directory still reads the dotenv files there, and a child
  without the variable falls back to `$LIONAGI_HOME/state.db`, so a daemon whose store is at that
  path shares it with its commands' lionagi as before.
- A `github_poll` schedule held one of the scheduler's global concurrent-fire slots for the whole
  of its GitHub poll, before it had any event to run. A slow or rate-limited poll kept that slot
  from every other schedule for as long as it ran, so under the default cap of four, two slow
  polls left due cron and interval schedules two slots to share. The poll now holds no slot: it
  polls even when the cap is full, and each event it finds reserves its own slot. Events that find
  the cap full stay ahead of the cursor and are kept with the instant their poll was due, then take
  the next free slot in oldest-due order, ahead of younger cron and interval schedules, so timed
  schedules that keep the cap full no longer hold a poll's events back indefinitely. Kept events
  the schedule's cursor, repository or filter has since moved past are dropped, and the next poll
  lists afresh.
- A manual trigger (`li schedule trigger`, `POST /api/schedules/{schedule_id}/trigger`) of a
  schedule whose command arguments, or the prompt its launch sends, name a variable a manual
  trigger has no value for, such as a `github_poll` schedule's `{{pr_number}}`, is refused with a
  400 that names the variable, before any run is recorded or slot reserved. A manual trigger
  carries no event, so the placeholder reached the run unfilled: a command argument holding it
  failed at spawn, and an agent prompt received it as written. A template that names only what a
  manual trigger fills, `{{manual}}` and `{{fired_at}}`, still fires, and so does a `flow_yaml`
  schedule, or a `play` schedule without a playbook, whatever its `action_prompt` holds, since
  neither launch sends it. The scheduler fills templates in those two fields only: others, such as
  `action_extra_args`, `action_playbook_args` or a `flow_yaml` spec, go as written and are not
  checked. A schedule whose stored fields cannot launch, such as one with an unknown action kind,
  an invalid playbook name, a `play` playbook named `list`, `check` or `status` (which `li play`
  runs as its own subcommands) or a `play` schedule with no playbook whose `action_extra_args`
  start with one of them, a command outside the allowlist, an `engine` schedule with no engine
  kind, a `play` schedule whose stored prompt, sent beside its playbook, starts with `-`, or an
  `action_cwd` or `action_project` that no longer resolves to a directory, is refused for that
  reason first, with a refusal naming that reason. A manual trigger's refusal for a root names the
  schedule and its root, never the daemon's working directory, and a project registry that cannot
  be read, or a root the daemon is not allowed to check, is refused with a 400 naming the error's
  class and logged; on a store that is not a local
  SQLite file, which cannot read the registry, the trigger answers 501, as the store's other
  local-only routes do. A value that only a filled template makes
  invalid, such as a sent prompt that renders to a flag, is still refused when the launch is
  built; a launch that sends no prompt no longer fills or checks it, and its run record no longer
  shows its `action_prompt`.
- Creating or updating a `play` schedule with a playbook is refused with a 400 when the
  `action_prompt` it sends starts with `-`: `li play` takes no `--` separator, so the prompt
  re-parsed as one of its flags at every fire. An update is checked when it sets the kind, the
  prompt or the playbook, so a row stored before the check can still be edited in its other
  fields. A manual trigger of such a row is refused before a run is recorded; when it fires on
  its schedule or as a chained run, the run is recorded, as every such fire's is, and fails
  naming the refusal (or, when `li` itself cannot be resolved, that resolution error), and no
  process starts. The same holds for a `play` schedule whose playbook is named `list`, `check` or
  `status`, and for one with no playbook whose `action_extra_args` start with one of those words,
  which the launch passes to `li play` first: creating or updating one is refused (an update is
  also checked when it sets the extra arguments), a schedule set member or a
  `li schedule create playbook` naming one is refused when the set is validated or applied, a
  stored one is refused when it fires, and the default export reports a stored member naming one
  as blocked rather than ready, since applying it again is refused.
- The store probe in `/admin/readiness` could report a store that another connection held locked
  as `unavailable` rather than `slow`. The probe sets SQLite's busy timeout to its own deadline,
  and when SQLite's wait ran out first the read raised "database is locked", which the probe read
  as a store it could not reach. A lock error now reads as `slow`; any other error still reads as
  `unavailable`.
- `/admin/readiness` and `li doctor` read a scheduler that was shutting down as ready, beside its
  `stopping` status. It now reads as not ready.
- A `github_poll` schedule counted its `poll_interval_sec` from its last fire only, so once that
  interval had passed, every poll that fired nothing (a quiet repository, events its filter left
  out, a failed request) was followed by another on the next scheduler tick, every 30 seconds.
  The interval now counts from the later of the last fire and the last poll, so the schedule
  polls once per interval whatever the poll found. The exception is a poll whose kept events are
  dropped because the schedule has moved past them: the poll that found them counts as never
  made, so the interval counts from the last fire alone, and the schedule lists afresh once that
  has passed, at the tick that drops them if it already has. A restarted scheduler polls at
  its first tick if the interval has passed since the last fire.
- `extract_lndl_blocks` read only unindented three-character fences with LF line ends, so an
  indented block, a block fenced with four backticks, or CRLF output was not read at all; it now
  reads all three. A block closes only on the fence it opened with, at the same indentation, so
  an indented fence inside a value stays content, and CRLF line ends are read as LF.
- `li schedule validate` and `li schedule apply` name every invalid schedule as `<project>/<name>`
  (`global/<name>` for a global set), in the text lines and in `--json` alike. A resolution error
  used to carry the bare member name, so `--json` reported it unqualified while plan errors were
  qualified.
- A scheduled playbook launch passes the args its schedule declares (`action_playbook_args`, or
  the args of the resolved playbook target), as in `li play audit --depth 2`. It used to launch the
  bare playbook, and adopting a declared playbook schedule with args was refused for that reason.
  An arg the launch cannot pass (a name that is one of `li play`'s own flags, such as `project`, or a
  value starting with `-`) is now refused when the set is validated or applied, rather than on every
  fire, and stored args that are not an object are refused at launch rather than dropped.
- Session health finds a stale `finalize.lock` in a run's directory and a stale `job.lock` in its
  MCP job directory. Both sit beside the `artifacts` directory a session records, which is the only
  tree the check walked, so for most runs a stale lock was never seen and the session was classified
  by its process alone.
- The Studio operator stores a proposal's outcome frame (the `confirmation`, `error` or
  `tool_result` the conversation shows for it) in the same transaction that decides, expires or
  completes the proposal. The frame used to be appended after that commit, so a turn that finished
  in between kept the decision with no record of its outcome in its frame history.
- The Studio operator's `cancel_run`, `rename_session` and `resume_run` tools refuse with
  `missing_owner_context` on a turn that has an owner but no declared project, before resolving the
  reference, a full run id and `"current"` included, as `run_control` (pause, resume, message)
  already did. They used to resolve a full id on such a turn with no project check, so the turn
  could propose changing a run in another project, and the found or not-found answer told it
  whether that id existed. The read tools still resolve a full id on such a turn.
- `li agent` warns when it hands a leg no MCP servers because no `.mcp.json` was found at or
  above its directory and none was named. That path skipped the warning, so the leg started
  without the servers its instructions assumed and nothing said so. `--no-mcp-config`, and a
  named config listing no servers, start a leg with no servers silently; the named empty config
  used to be reported as a set not carried to the provider.
- On `li o flow` and `li o fanout`, the built-in orchestrator, casts-role workers and the fanout
  synthesis branch are handed the server set the run resolved, including no set at all when the
  run found no config. A run that found none used to leave those branches to discover a config of
  their own, so the home `~/.lionagi/.mcp.json` reached them.
- A dispatch notify command that ran past its timeout was killed as a single process, so anything
  it started kept running, and nothing waited for the command to exit. On Python 3.10, where the timeout
  raises `asyncio.TimeoutError` rather than the builtin `TimeoutError`, it was not killed at all
  and was reported as an execution error with an empty message. A cancelled delivery also left it
  running. A timeout now reports as a timeout on every supported version, and a timeout, a failed
  exchange or a cancelled delivery kills the command's whole process group and waits for the
  command to exit.
- `li o ctl resolve` reports a busy `state.db` and exits unknown, as queueing a control does,
  instead of failing with a timeout traceback.
- `li monitor run` replaced the SIGINT and SIGTERM handlers with its own and never put them back,
  so in a process that called it they outlived the wait. It also replaced a handler installed
  outside Python, which can never be reinstalled. A SIGTERM that arrived during a poll escaped the
  wait as `SigtermInterrupt`, where SIGINT stopped it with the in-progress exit code. The wait now
  restores the handlers it took when it returns, leaves one it could not give back alone, and
  stops on SIGTERM as it does on SIGINT.
- A settings shell hook (`hooks.pre` / `hooks.post` with a `command`) runs in a session of its
  own, so cancelling the tool call it guards left the hook and anything it started running, and an
  error while exchanging data with it did the same. The hook's process group is now killed on
  cancellation and on any such error, as it already was on a timeout, including when the hook
  itself has exited while a process it started still holds its output open, and when the
  cancellation arrives while the hook is being started. A pre-hook payload, or a
  post-hook result, that cannot be serialized to JSON was found only after the hook had been
  started, and that hook was never stopped; it is now serialized first, so the pre-hook refuses the
  call and the post-hook is skipped without starting anything.
- A streamed HTTP call whose provider said, inside a stream it had accepted with HTTP 200, that
  the call failed (an `error` event, `response.failed` with or without a nested error, a chat
  completion chunk carrying an error) ended `COMPLETED`, so neither `iModel.stream()` nor a direct
  `APICalling.stream()` caller saw a failure. The HTTP converter now marks such a chunk
  `call_failed`; the chunk is still delivered, and once the stream ends the call fails with the new
  `ProviderStreamError` (status `FAILED`), which `iModel.stream()` raises as it does other stream
  failures. The error quotes an error chunk's text as the consumer was shown it, after any key
  redaction. An item failure inside a call (`response.mcp_call.failed`) still leaves it
  `COMPLETED`, and `Endpoint.stream()` itself still yields the marked chunk without raising.
- An SSE event whose `event:` field says the call failed (`error`, `response.error`,
  `response.failed`, `turn.failed`) was read from its data alone, so `event: error` with data
  holding only a message, an error subtype or plain text read as an ordinary event. Such a name
  now fails the call whatever the data holds: it stands in for a `type` the JSON data lacks (never
  one it carries), data that is not a JSON object becomes an error chunk, and the chunk records the
  name as `sse_event`. Any other name (`message`, `ping`) leaves the chunk exactly as before. The
  routed Anthropic stream reads names the same way, and records such an attempt's end as
  `stream_error`.
- Streamed HTTP events are framed by one reader for the plain and the routed Anthropic stream. A
  blank line ends an event, and an `event:` field names the event being assembled, before or after
  its data. In a stream without blank lines, an `event:` field after a named event's data starts
  the next event, as does a `data:` line after data that is already complete JSON. A line that is
  no SSE field is an event of its own and drops a pending name; the plain stream used to drop such
  a line when an event was waiting.
- A stream that named its served model only on the Responses API's `response.completed` event
  recorded none. That provider event is now read (other result chunks, such as a CLI run record,
  still are not), and once a stream reports a failure no later chunk restores a served model.
- A read-only `StateDB` open of a store whose path contains `#` or `%` opened another file: SQLite
  read the path as a URI, so `#` started a fragment, which also dropped read-only mode and created
  that file, and `%` started an escape. The path is now passed as a file URI, so it names the file.
- JSON Schema loading now caches generated Pydantic models by schema-node identity, keeping
  distinct definitions separate when their display names sanitize to the same name. Repeated
  references to one node still reuse its model, and a colliding definition cannot replace the
  requested root model (#3320).
- Flow synthesis now reuses the bounded observer-write drain before state storage is closed,
  including failure and cancellation paths. Branch-status and segment metadata writes created
  during synthesis receive the same cleanup as writes from the execution phase (#3211).
- A ReAct round that declares `"sequential"` runs its tool calls one at a time. `operate` reads
  the declaration from the parsed turn and runs that turn's batch in request order with one call
  in flight, under the caller's `call_params` except `max_concurrent`, which is 1 for that batch.
  Only a field the parsed turn actually set is a declaration, so a response model that defaults
  the field does not narrow a turn that omits it, while a value a validator assigns or injects
  counts. The declaration only narrows: a turn that declares nothing keeps the prepared strategy,
  and a `ReActStream` caller that passes its own `"sequential"` action parameters keeps them on
  every round. Through `ReAct()`, the first round used to run concurrently whatever it declared,
  and each extension round used to run under the strategy the round before it declared.
- A conflicting guarded transition no longer returns a generated `transition_id`. No
  `status_transitions` row is written for a conflict, so the returned id referenced nothing;
  it is now `None`. An applied transition's id is unchanged and still names the row written.
- A tool call that succeeds and returns `None` now leaves its `ActionResponse` in the branch's
  messages, linked from its `ActionRequest`, as a call that returns any other value does. It
  used to leave only the request.

### Security

- `Endpoint.from_dict`, `iModel.from_dict` and `Branch.from_dict` no longer take the API key,
  the local-network opt-in or a child process's environment from the stored data. The
  provider's credential from the environment is attached only when the stored base URL is the
  provider's registered one, and the local-network setting comes from the provider's
  registration, which a stored config can turn off but not on. `iModel.from_dict` takes
  `base_url`, `api_key` and `allow_local_network` from the caller, and `Branch.from_dict` takes
  `chat_model` and `parse_model`. A grant or an environment written as a top-level key of a
  stored config is dropped too. So is a stored header by its name: one whose
  name names a credential (`Authorization`, `x-api-key`, `api-key` and the like), one whose name
  ends in `-Key` (`Ocp-Apim-Subscription-Key`, `X-Auth-Key`), `Cookie` and `X-Auth`, and also
  `Host`, which would send the restored key to another virtual host. Only the name is read, so
  a header named otherwise, such as `X-Signature` or `Passphrase`, is kept. It is dropped from
  `default_headers` and from the client options' `headers`, where before it could replace the
  restored key, a caller's key included, and from a `headers` or `extra_headers` setting; and
  no client option other than `headers` is restored (`auth`, `proxy_auth`, `cookies` and
  `trust_env` among them). A stored setting whose name reads as a credential or a proxy
  (`proxy`, `proxies`, `x_api_key`, `password`, `auth_key`, a name that ends in `token`) is dropped
  as well, at the config's top level or in its `kwargs`, which the request body carries, and
  so is a `provider_metadata` entry so named; any other setting, `max_tokens` included, is
  restored as written. Nor is a user and password written
  into a stored base URL, which the HTTP client would send as Basic authentication to the host
  the URL names; a base URL the caller passes keeps them. A stored base URL is restored only in
  this form: `http://` or `https://`, a host name or IP
  address, an optional port number up to 65535, and no `@` anywhere once a user and password running to the
  last `@` are removed, a percent-encoded or fullwidth `@` included. Any other stored base URL
  with a `:` or an `@` in it is refused, since which part of it is a password cannot be told.
  That covers one the client reads with a password in its host or in an IPv6 zone, which it
  would send as part of the host; one it reads as a host and a port with
  the rest of the password in the path, as in `https://user:12/secret@host`; and one it cannot
  read, as in `user:secret/v1`.
  A CLI model's
  own settings are still restored as stored and read by the child process it starts: Codex `config_overrides` can name another provider URL and the
  environment variable its key is read from, Claude Code's `settings` and `permission_mode`
  set what that child may do, and a stored `mcp_servers` or `mcp_config` names the MCP servers
  it starts, so restore a CLI row only from a writer you trust.
- A class named in saved data, by `lion_class` in an element's metadata or by a `Pile`'s
  `item_type`, no longer has its module imported unless the name is under an allowed prefix
  (`lionagi.` and any added with `lionagi.ln.register_type_prefix()`). Outside them a class
  loads from a module that is already imported or from `LION_CLASS_REGISTRY`, and
  `Element.from_dict` accepts only an `Element` subclass. The lookup order is in
  `docs/internals/support-libs.md`.
- Raised the `mcp` floor in the `mcp` extra to 1.30.0 (GHSA-84m7-p3x7-pcfv: sessions accumulate
  without bound in the StreamableHTTP server transport). `li mcp` serves over stdio, so its own
  server was not exposed; the floor keeps installs off the affected releases.
- Raised the `fastmcp` floor in the `mcp` extra to 3.4.10 and `uv.lock` to 3.4.11
  (GHSA-7xgj-8392-5q4r: a component's authorization is skipped when a transformed component is
  called directly). fastmcp 3.4.11 depends on `fastmcp-slim` 3.4.11, which the lock adds.
  `li mcp` configures no component authorization; the floor keeps installs off the affected
  releases.
- `lion1/uv.lock` moves `aiohttp` to 3.14.4, which fixes eight advisories in 3.14.3
  (CVE-2026-111063 to CVE-2026-111066, CVE-2026-111748 to CVE-2026-111750 and
  GHSA-2g87-pp6c-29x5), with `yarl` 1.25.1, which 3.14.4 requires. `uv.lock` no longer contains
  `aiohttp` (see Changed and Removed).
- `lion1/uv.lock` moves `filelock` from 4.0.6 to 4.2.4 (CVE-2026-112940, CVE-2026-112913 and
  CVE-2026-112907) and `setuptools` from 84.0.0 to 84.2.1 (GHSA-xmj3-9gf7-h52w). Both reach
  lion1 only through the CLI's `voice` extra, by way of `mlx-whisper`, `torch` and
  `huggingface-hub`.
- The lockfiles move off releases with published advisories: `opentelemetry-api` to 1.45.1
  (CVE-2026-114603), in `uv.lock`, and in `lion1/uv.lock` with `opentelemetry-sdk` 1.45.1 and
  the instrumentation, semantic-conventions and util-http packages at 0.66b1, where
  `opentelemetry-proto` and the exporter packages stay at 1.45.0 and 0.66b0. `uv.lock` also
  moves `packaging` from 26.1 to 26.3. A constraint in `pyproject.toml` keeps the lock at or
  above `opentelemetry-api` 1.45.1. `virtualenv` (CVE-2026-113716, CVE-2026-113721,
  CVE-2026-113722, CVE-2026-113724 and CVE-2026-113725) and `black` (CVE-2026-114134) are no
  longer in `uv.lock` (see Removed). The studio frontend and the VS Code extension
  move their test runner to `vitest` 4.1.12 and its packages with it, `@vitest/mocker` 4.1.12
  among them (CVE-2026-112949 and CVE-2026-112950, published against `@vitest/mocker`); the
  frontend's lockfile also moves `tinyrainbow` from 3.1.0 to 3.2.0. Pillow, whose published
  advisories are fixed only in 13.0.0, a release that requires Python 3.11, is no longer in
  `uv.lock` (see Removed).
- The VS Code extension's lockfile moves `@azure/msal-node` from 5.2.5 to 7.1.1
  (CVE-2026-109461), `undici` from 7.30.0 to 7.30.1 (CVE-2026-109869) and `fast-uri` from 3.1.8
  to 3.1.9 (CVE-2026-110306, CVE-2026-110095, CVE-2026-110180 and CVE-2026-110725), all
  development dependencies. `@vscode/vsce` reaches msal-node through `@azure/identity`, whose
  newest release still requires msal-node 6, so an override in `package.json` sets 7.1.0 or
  later; the undici and fast-uri overrides raise their floors.
- An endpoint's private-address check before a request now resolves the host name as the
  HTTP client encodes it. For a name outside ASCII the resolver's encoding and the client's
  differ (`straße.example` resolves as `strasse.example` but the client connects to
  `xn--strae-oqa.example`), so the check could pass a name whose real address it never
  looked up.

### Docs

- The Studio trust texts now say what a daemon without `LIONAGI_STUDIO_AUTH_TOKEN` can actually
  promise about an Operator decision: any process that can reach the listener, other local accounts
  included, can allow or deny a pending proposal, so the permission prompt is a workflow safeguard
  rather than isolation from local programs. In open mode, do not auto-allow a tool that can make
  HTTP requests to the daemon: a run holding such a tool can approve its own proposals. Behaviour
  is unchanged.

## [0.35.5] - 2026-10-11

### Added

- An optional RuVector backend for memory and retrieval, installed with the `ruvector` extra
  (`lionagi[ruvector]`, which depends on the `ruvector` SDK and `numpy`) and imported explicitly
  from `lionagi.integrations.ruvector`; the default `import lionagi` does not load it.
  `RuVectorMemoryStore` implements the `MemoryStore` protocol for `Branch(memory=...)` over a native
  HNSW index. A text query ranks by cosine similarity, approximately through the index when no tags
  or filters are given and exactly over every eligible record when they are; tags match any
  supplied tag and metadata filters must all match. `RuVectorStore.as_tool` gives a branch a
  read-only `ruvector_search` tool. Embeddings come from the application, and the index lives in
  process memory with no persistence. Contributed by @ruvnet (#3451).
- A roadmap (`docs/roadmap.md`, linked from the README) and its design record, ADR-0125, set out
  the planned migration of lionagi's architecture towards lion1, the runtime kept in this
  repository's `lion1/` directory, in seven steps that keep public imports, call shapes and return
  types working. These are documents only; no runtime code changes for the migration in this
  release.

### Fixed

- Cancelling an engine run no longer leaves a CLI process running when it was spawned during the
  reap and given the memory address of a process already reaped: the rescan for late spawns took
  it for one it had already handled and returned with it still tracked.
- `fail_at` and `move_on_at` in `lionagi.ln.concurrency` put the deadline they are given on the
  cancel scope. They converted it to a duration and read the clock again, so the scope ended later
  than asked by however long passed between the two reads.

## [0.35.4] - 2026-10-11

### Added

- Model ids for Claude Fable 5.1, Opus 5.5, Sonnet 5.5 and Haiku 5.5; GPT-6 Sol, GPT-6.1 Sol, GPT-6
  Astra and GPT-6 Luna; and Gemini 3.8 Flash, with their context windows in each provider table that
  lists them. The Claude `xhigh` effort allow-list adds Opus 5.5, Sonnet 5 and 5.5, Haiku 5.5, and
  Fable 5 and 5.1. The Studio catalog adds the new rows and keeps every existing one, so a saved
  conversation still resolves its model.

### Changed

- Bare `sonnet` now resolves to Claude Sonnet 5.5. Bare `flash`, `gemini-flash` and the Gemini CLI
  default move to Gemini 3.8 Flash, which resolves to the Medium tier and takes `-low`, `-medium` and
  `-high` suffixes; versioned ids keep their mapping and bare `pro` stays on Gemini 3.1 Pro. On the
  GPT-6 line, codex effort `ultra` clamps to `max`.
- `li agent`, `li o flow` and `li o fanout` hand the CLI they spawn exactly the MCP server set they
  resolved. `--no-mcp-config`, or a named config that lists no servers, is a declared empty set and is
  handed over as the whole set (`--strict-mcp-config` with an empty map for Claude, each server in
  codex's own configuration disabled by name); a search that finds nothing still leaves the leg to
  what its CLI discovers. Flow checkpoints and new `li agent` branches record the MCP choice, and a
  resume that names no flag replays it, replacing the earlier run's servers rather than adding to
  them. A resume whose recorded config is missing or unreadable is refused with a message naming it.
- Workers spawned by an orchestration no longer receive lionagi's own job-control MCP server (`li
  mcp`, `python -m lionagi.mcp`, `python -m lionagi.cli mcp`, including through `uv run`, `uvx` or
  `env`), which let a worker start, inspect and kill runs out of band of agent limits, budget
  accounting and the run DAG. The orchestrator keeps the full set; an explicit `--mcp-config` is
  honoured as given.

### Fixed

- Cancelling an engine run reaps every CLI process the run owns, including ones spawned late, so a
  worker that swallows cancellation can no longer keep its child running. Each pass appends a
  `CancellationRecord` to `run.cancellation_records` counting tasks cancelled and abandoned and
  processes reaped and abandoned.
- Teardown signals a child's process group only while a member it can prove belongs to the spawn
  still pins it (the leader matched by its start time, or a member carrying the spawn's marker);
  otherwise only the direct child is ended. A late teardown can no longer signal a group that a
  reused pid now belongs to. This covers the CLI provider stream, tool and shell hooks, notification
  delivery, secret lookups, lifecycle notify handlers, the Studio scheduler and the shell and coding
  tools' command runner.
- On macOS, process start times are read without psutil's clock-slew adjustment, so a start time
  recorded at launch keeps matching the one read later by the kill path, the Studio liveness check
  and job reaping; a live run no longer reads as a recycled pid.
- A background run submitted through the MCP server with a `notify_sender` the submitting directory
  cannot sign for is refused at submit instead of failing at delivery.

### Security

- Log lines mask credentials: a URL's password (for any SQLAlchemy dialect), `password` query values
  in any case, and `user:secret@` spans outside a URL are written as `***`, overlapping spans masked
  as one. `mask_db_url` masks the text it is given instead of rebuilding the URL, `log_error` passes
  its message through the masker, a malformed `secrets.lookup` block is reported by type and position
  rather than by value, and the circuit breaker no longer logs its constructor arguments.
- The repository's lock file now requires patched releases of urllib3 (2.8.0), multidict (6.9.1),
  PyJWT (2.15.0), docling (2.132.0), virtualenv (21.7.13), fsspec (2026.6.0), cairosvg (2.9.1),
  datamodel-code-generator (0.81.0) and accelerate (1.15.0). These apply to the repository's own
  environment and do not change what installing lionagi requires.
- CI checkouts no longer persist the job token in `.git/config`.

## [0.35.3] - 2026-10-02

### Fixed

- `ReAct` no longer repeats the caller's `context`. Extension rounds, injected turns and the final
  answer no longer attach it again on top of the copy the conversation history already carries, so
  a large context no longer grows each request until the provider refuses it. The decision is made
  while each request is prepared, so a call whose rendered history shows no instruction carrying the
  context (a fixed or curated progression, an instruction the history leaves out, or messages that a
  tool, a context provider or the final answer cleared) still attaches it itself.
- The message render cache no longer serves a stale rendering for content that holds a list or dict
  inside a tuple, whose in-place changes it cannot observe; such content is rendered afresh.
- A provider error returned inside an HTTP 200 in reply to a chat request (an `error` object in
  place of `choices`, as some OpenAI-compatible gateways send) fails the call instead of reaching the
  parser as the model's reply. An embedded 429 or 5xx is retried like that status; anything else is
  raised once. Typed API objects that carry an `error` field, such as a failed Responses result, and
  replies to requests that are not chats, such as a scrape that reports `success: false`, are
  returned as before.
- The final `ReAct` turn raises a provider failure (`ExecutionError` from an API call,
  `ProviderError` from a CLI provider) instead of returning the previous round's reply.
- Type annotations corrected so the package type-checks with zero Pyright errors.

### Security

- `anyio` minimum raised to 4.14.2. The repository's lock file also now requires patched releases
  of tornado (6.5.8), GitPython (3.1.59), soupsieve (2.9.0), transformers (5.10.0) and
  mkdocs-material (9.7.7); these apply to the repository's own environment and do not change what
  installing lionagi requires.

## [0.35.2] - 2026-08-25

Also the first release published as a container image since 0.35.0; 0.35.1 reached
PyPI but never produced one.

### Changed

- `Params`, `Meta`, and `Spec` now compare through one exact-type structural projection instead of
  generated dataclass equality, string fallback hashes, or hash-as-equality. Mutable nested
  dict/list/set values remain structurally comparable but now raise
  `UnhashableStructuralValueError` when hashed, preventing shallow-frozen objects from corrupting
  set/dict membership after nested mutation. All production `Params` declarations explicitly use
  the base `eq=False` authority. Field-layout, sentinel-policy/singleton, shared `Spec`/`FieldModel`
  annotation, and Pydantic model caches now key classes by identity, distinguish typed values such
  as `True` and `1`, preserve immutable `pathlib`/UUID value semantics, and bypass mutable or
  receiver-bound metadata. Unsupported objects use identity semantics instead of trusting
  arbitrary user equality/hash implementations. The two former 10,000-entry
  annotation caches are one shared 10,000-entry cache under the same environment setting; a
  separate stable-declaration projection cache is bounded by
  `LIONAGI_STRUCTURAL_CACHE_SIZE` (10,000 by default) and, because each entry copies the projected
  primitives in, by a summed projected-size ceiling `LIONAGI_STRUCTURAL_CACHE_VALUE_LIMIT` (8,192
  by default) measured on the ordering token, above which a value is not retained but stays
  comparable and hashable. A callable's token is its identity, which that ceiling cannot price, so
  identity keys hold their target weakly wherever the runtime allows a weak reference: a cached key
  cannot outlive the function, class, or declaration it stands for. The one instance that cannot be
  keyed weakly is a frozen dataclass declared with `slots=True`, so those are admitted to the
  declaration-projection cache only when every callable they reference is already reachable under
  its own name, which keeps closures, lambdas, and `type()` results from being held by a cache
  entry. Integers are projected as width-minimal two's complement instead of decimal digits,
  so an integer wider than the interpreter's integer-to-string limit compares and hashes rather than
  raising `ValueError`. Mappings other
  than an exact `dict` are opaque and compare by identity, matching the existing treatment of
  `tuple`, `frozenset`, `pathlib`, and UUID subclasses, since a `Mapping` implementation may carry
  state that `items()` does not expose.
- Lightweight `Params`, `DataClass`, `Role`, and `InstructionContent` projections now accept a
  keyword-only `mode="json"` while preserving positional `exclude` and the existing shallow
  Python-mode output. JSON mode delegates nested LionAGI/Pydantic/dataclass values to the internal
  serializer, preserves explicit null and falsey values, and rejects unresolved sentinels in raw
  containers, non-finite numbers, and unversioned bytes instead of coercing them to null or text.
  `Spec()` now records an omitted base type as `Undefined`; explicit `Spec(None)` is rejected, while
  the legacy `FieldModel(annotation=None)` adapter normalizes its input to `Unset` before creating a
  `Spec`. Callers that previously handed an unresolved lightweight dataclass directly to
  `json_dumps()` must use its owner projection first (`to_dict(mode="json")`); raw dataclass
  traversal cannot omit a field and now fails rather than encoding absence as null. Resolved
  Python types and callable metadata also remain fail-closed until a target adapter or versioned
  snapshot reference supplies their wire identity.
- ADR-0070 now records the shipped one-shot `at` schedule trigger alongside
  `cron`, `interval`, and `github_poll`; a schema-parity guard keeps that
  persisted vocabulary and the documented trigger set aligned. It also records
  a gap it previously claimed was closed: `max_runs = 1` only guards a re-apply
  once the single fire has run, so an `at` schedule whose fire was skipped as
  missed can be resurrected by a later edit or re-enable.
- Public-surface differential capture now crosses one shared clock boundary for
  the full CLI case batch, and terminal-callback offload tests release their
  worker explicitly instead of leaving a 30-second sleeper behind.
- ADR-0120 Phase 0 now freezes the distinct HookBus, Broadcaster,
  SessionObserver, message-callback, scheduler-signal, and terminal-callback
  dispatch profiles before any shared-kernel migration. Service-hook invocation
  and streaming are characterized alongside them, but that profile's matrix is
  frozen in Phase 1, not here.
- Sentinel identity is now three-state by default: the public `is_sentinel` and
  `not_sentinel` helpers reject legacy `None`/empty collapse flags, and
  `Params`/`DataClass` subclasses may enable those flags only through the
  closed ADR-0119 compatibility inventory. Existing built-in compatibility
  adapters keep their prior omission behavior. Third-party callers that set
  either flag must replace it with an explicit domain adapter.
- The lifecycle contract suite now pins the complete seven-entity transition
  matrix independently of the production registry: every allowed edge, every
  terminal status, dispatch recovery constraints, and the selected
  same-status reason refresh have executable regression coverage.
- Resuming a flow whose checkpoint recorded any operation as failed now refuses
  and names those operations, instead of replaying them as terminal state.
  Replaying a failed operation as terminal marks it failed without running it,
  so the executor skipped it and everything downstream, and the resume finished
  nothing. `--retry-failed` on `li o flow` (and `retry_failed` on the Studio
  resume request and the Operator `resume_run` command) runs them again; it is
  an opt-in because re-running re-executes whatever side effects the first
  attempt already had. Reactive children recorded under a re-running operation
  are dropped so the new attempt derives its own.
- The notify hook's delivery timeout is derived from the handler budget, so a
  delivery now fits inside the deadline that would otherwise terminate it.
- A delivery stopped part way reports `notify_delivery_state` as `unknown`
  rather than `failed`. Whether the notice already went out is exactly what
  such a delivery cannot say, and `failed` tells a caller to send it again.
  The value appears on every job listing row, so callers switching on
  `failed` should handle `unknown` as well.
- Delivery descendants are terminated through the shared process-group helper
  on POSIX. Cross-platform descendant containment remains out of scope and is
  tracked in #2576.

### Fixed

- `li studio` and `li studio --no-frontend` start from a pip install. The
  backend app lives inside the installed package; startup no longer requires
  the repository's `apps/` tree, which the wheel never ships. `--dev` still
  requires a repository checkout. (Released as 0.35.1.)
- System timezone resolution no longer refuses to start when the
  `/etc/localtime` target sits outside every `TZPATH` root — a Python whose
  `TZPATH` points elsewhere (conda-style builds), or macOS mid tzdata-update
  with the localtime chain and the `/usr/share/zoneinfo` chain in different
  versioned trees. The zone name is read from the link path itself and
  accepted only when the stdlib can load it; unloadable or lookalike
  (`zoneinfo.backup`) targets still refuse, and `LIONAGI_SCHEDULER_TZ` still
  wins. (Released as 0.35.1.)
- The hosted Studio page accepts a `?api=` query parameter naming a loopback
  daemon origin (for example `?api=http://127.0.0.1:8766`), so a daemon on a
  non-default port is reachable without a rebuild. Non-loopback origins are
  ignored; the override persists per tab. (Released as 0.35.1.)
- The studio scheduler's tick loop is now supervised rather than merely guarded. It caught
  `Exception`, which does not include `asyncio.CancelledError`, so a cancel escaping from anything
  the tick awaited ended the loop permanently while the process and its HTTP surface kept
  answering; startup recovery ran outside the guard, so one failing pass took the loop with it; and
  the inter-tick sleep was unguarded. Only `stop()` ends the loop now: a cancel arriving at any
  other time is absorbed in place, a failing recovery pass is logged and skipped, and any exit that
  is not a stop restarts the loop on a bounded backoff with the reason and a restart count recorded
  on the engine. Startup recovery absorbs a non-stop cancel the same way, so one cancelled pass no
  longer costs the passes after it, and the inter-tick wait is measured against its own deadline so
  a stream of cancels cannot drive the tick in a tight loop or skip the delay on the error path. A
  cancel aimed at the loop itself no longer tears a recovery pass in half either: the pass in
  flight is allowed to finish, because a pass interrupted after it has finalized a schedule_run has
  no successor to complete the job, every later scan selecting rows that are still running. A stop
  still interrupts it, since a shutdown that cannot interrupt recovery is one that hangs.
- A GitHub-triggered schedule permanently lost the second of two events sharing a cursor
  timestamp. The scheduler advances `github_cursor` per dispatched event, writing that event's
  raw timestamp, and the poller drops anything at or below the stored value, so two pull
  requests updated in the same second were indistinguishable to the filter and the one that
  had not dispatched yet was dropped on every later poll. GitHub timestamps have one-second
  resolution and a merge queue lands batches inside one, so this needed no race, only a single
  interruption between the two dispatches. The cursor now carries the pull request's number
  after its timestamp and is compared as a pair, and merged-mode paging goes on past a page
  whose oldest item sits in the cursor's own second. A cursor stored before this change still
  claims its whole second, so an upgrade re-dispatches nothing. The schedule PATCH validator
  accepts the same grammar, imported from the poller rather than restated: it previously
  spelled a form the engine had stopped writing, so the system persisted a cursor its own API
  then refused, and an operator replaying a stored value got an error on the scheduler's own
  output.
  The number's width caps the writer as well as padding it. Lexical order matches numeric order
  only at a fixed width, so a pull request number too large to fit the padding cannot be placed
  within its second and is clamped instead of widening the value, which would have written a
  cursor the same validator refuses.
  The comparison that decides whether an event is already past the stored cursor clamps through
  the same helper as the writer. A value one of them capped and the other did not would never
  compare as past the cursor written for it, so the event would be offered again on every poll.
- The schedule list surfaces no longer carry record content. They served every column of the
  schedule row, including the command a schedule runs and its arguments, its authored spec, its
  notify command and owner key, and they served `trigger_context`, which holds whole external
  event payloads, and `error_detail`, which holds subprocess stderr and exception text, on an API
  that answers without a token when `LIONAGI_STUDIO_AUTH_TOKEN` is unset. Each surface now serves
  a named set of fields, so a column added later stays private until someone names it. The
  schedule's prompt text and its success and failure policies are served by the single-schedule
  route, which the edit form reads, and by no list surface. A failed run is described by
  `error_class`, a translatable classification the client renders; a failure the server cannot
  classify is reported as such rather than by falling back to the last line of its traceback.
  Reconciled outcomes are classified whichever layer reported them, since a run's outcome summary
  can come from its session, its invocation or the occurrence row, and the first two take
  precedence over the third. `error_class` describes that same winning layer, on every surface
  that serves a run including the slice nested in a schedule record, so it can no longer name a
  different failure than the summary printed beside it. The full text stays available through the
  run detail view, which reads a different endpoint and asks for it explicitly.
- The rule keeping a declaration-projection cache entry from outliving what it references now
  reaches through wrappers. It was applied to a callable a declaration held directly, but a
  projection that rebuilt its key from a child value forwarded every other projected field and
  dropped that one, so a closure, lambda, or `type()` result behind an `Enum` member value was
  admitted and held alive by the entry. Mapping values, Pydantic model fields, and msgspec
  struct fields rebuilt their keys the same way and now carry the flag as well.
- The shared annotation and model caches now decline to key a declaration whose projection
  reports that it holds a callable nothing else keeps alive under a name. Keying on the
  projection rather than the instance does not bound those two on its own, because each entry
  holds a built annotation or model that refers to the declaration's callables: the entry's own
  value keeps its weak key resolvable, so a closure validator or a dynamically created type
  stayed reachable through the cache after the name it was declared under was withdrawn, along
  with whatever it captured. Such declarations are now rebuilt on each use instead of cached.

- Two studio schedulers running against one database could each dispatch the same occurrence.
  The tick selects due schedules and fires them in separate statements, and every admission gate
  between the two lives in the firing process's own memory, so both processes committed, each with
  its own run id and each launching a child. The occurrence write now claims the cursor it was
  selected on: the advance runs first with a compare-and-swap on `next_fire_at`, the occurrence is
  written only if the claim holds, and the scheduler that loses it writes nothing and cancels its
  own invocation with a reason naming what happened. The same claim refuses a fire whose cursor an
  operator moved between selection and dispatch. Fires that do not stand for a due instant, such as
  chain children and manual triggers, say so explicitly and keep the guarantees they already had.
  A GitHub poll batch claims `github_cursor` per event rather than `next_fire_at`, because every
  event of one batch resolves to the same `next_fire_at` and a claim on an unchanging value matches
  twice; `github_cursor` advances per event and is what separates them, so a second scheduler that
  polls after this one commits an earlier event can no longer dispatch a later one twice.
- `Params` subclasses now receive their declared dataclass defaults, including a fresh value
  from each `default_factory`, instead of replacing every omitted field with `Unset`. `Params`
  and `DataClass` now discover inherited instance fields through one ordered dataclass path,
  exclude `ClassVar` declarations, expose immutable `allowed()` membership views, and preserve
  `Unset`/explicit-null in-memory state across `with_updates()` instead of round-tripping it
  through the omission-oriented wire projection.
- `Operable` selection and legacy `OperableModel` materialization now retain declaration order
  for every supported membership collection and across hash seeds. Multiple unnamed `Spec`
  values no longer collide; concrete duplicate names still fail, and name-required Pydantic
  materialization now rejects unnamed fields instead of silently dropping them. Legacy
  `FieldModel` materialization uses the owning field key rather than emitting a second field.
  An explicit empty `include` or `use_fields` collection now selects no fields, unknown
  exclusions fail instead of being ignored, and `Operable.allowed()` returns an immutable
  membership view.
- Writable StateDB migration now fails closed when a table's columns cannot be
  inspected, preserving the prior schema-version stamp instead of recording an
  upgrade whose additive column reconciliation did not complete.
- The single-run route `GET /api/schedules/runs/{run_id}` now serves an allow-list
  instead of the joined row. It was the last schedule surface returning every column
  the join carries, including the action arguments, resume packets, lease holders and
  capability references the list surfaces already withhold, and its nested chain
  children carried the same columns again. The raw failure text stays: reaching it is
  the reason this route exists. The trigger payload that produced the run is no longer
  served at all, and is dropped from the client's declared run type, since nothing read
  it and it carries whole external event bodies.

### Deprecated

- `--resume-on-timeout` on `li o fanout` and `li o flow`. The flag is accepted
  and listed in the help output of both commands but neither ever read it, so
  passing it changes nothing. Both commands now say so at parse time instead of
  accepting it silently, and will keep accepting it until it is removed in a
  later release. It remains available and functional on `li agent`, which is
  the surface that implements it.

### Removed

- `trigger_context` from every run object the schedule surfaces serve, and from the
  run type the web client declares. It held the whole external event body that
  produced a run, no client read it, and the single-run route was the last surface
  still sending it.

## [0.35.0] - 2026-08-12

A broad correctness release across the orchestration engine, the MCP surface,
CLI providers, and Studio, plus the first Rust workspace in the tree.

### Added

- The run detail page opens on its execution graph, the canvas shows live
  per-node activity, and nodes are drawn at the ranks the rank function
  assigns.
- Run details show total token usage (input and output) for agents and
  orchestrations.
- Team coordination verbs are exposed over MCP.
- Operator: fleet inspection and a run-detail read tool, with the execution
  root resolved once at startup from a shipped default.
- The Rust tree opens: a `lionrs` workspace importing lion-core 0.4.0, with
  workspace checks gated in CI.
- CLI runs record what an agent did, bounded and without quoting it.
- Fleet's live list separates orchestrations from single agents.

### Fixed

- Orchestration engine: a failed fanout leg reads as a failure at every
  surface; refused reactive spawns are surfaced and zero spawn capacity is
  honored; escalation retries get unique references; assignment-shaped
  synthesis is rejected; planner assignment contracts are delivered to
  workers; emission repair failures are isolated to the op that failed; a
  resumed run no longer reports a permanently-failed op as completed; a
  gate-skipped node is announced as skipped, not failed; op budgets are sized
  by sequential depth and dated from when their timeout starts.
- MCP: detached agents are grounded against undeliverable notification waits
  instead of waiting forever; declared and effective server sets are
  distinguished; unselected servers are rejected before connection; terminal
  notification attempt state is retained; degraded persistence carries its
  reason.
- Prompt admission: agent and scheduled prompts are bounded by the shared
  character cap — inline, from files (reads capped at the bound), and after
  schedule template rendering — with the cap disclosed in the MCP schema.
- Codex CLI provider: emits `--sandbox workspace-write` in place of the
  removed `--full-auto` flag, preserves approval modes via config, and grants
  linked worktree git stores.
- Agent runtime: MCP reachability is reported accurately, zero-rate peers no
  longer skew heartbeat stall thresholds, and routing-pack role models are
  honored.
- Studio: Operator run targeting, terminal DAG reconciliation, and extra MCP
  grants; terminal runs no longer show a `healthy` badge; runs without a
  project can be renamed and cancelled, and an exact run id passes the
  project fence; cron schedules report an overdue health state; branch
  duration is measured from lifecycle timestamps; the playbook editor
  preserves canonical fields it does not edit; engine-definition writes
  reject unsupported stage overrides with a 422 instead of silently dropping
  them; the dev proxy routes to the backend the CLI selected; a schedule
  request that times out is reported as a timeout with unknown completion,
  never as an unreachable daemon.
- CLI: `li kill` confirms process identity before signalling, playbook specs
  are validated before job creation (unknown fields rejected, real fields
  accepted), and the daemon check reads the readiness endpoint so a serving
  daemon stops reading as down.
- Service layer: a vendor model id ending in an effort word is kept whole,
  and the Opus line accepts `xhigh` instead of silently downgrading it.
- State: mirrored provider refusals are recorded as failed, and an imported
  session's role field no longer receives an engine label.
- Protocols: Progression's permutation mutators are synchronized.
- ReAct: the first analysis round receives the branch's tools.

### Security

- Raised the `gitpython` floor to 3.1.58.
- The Operator no longer leaks credentials spelled with separators, and both
  redaction layers read a field name the same way.

### Changed

- Inline prose across the tree was trimmed to working density, with rationale
  relocated to `docs/internals/`.
- Orchestration documentation explains playbooks, plans, and operations as
  three distinct tiers, and ships play, fanout, and flow skills.

## [0.34.1] - 2026-08-07

0.34.0 was tagged but never published to PyPI: its release build stopped on a
public-surface contract test, so this is the first 0.34.x on PyPI. The library
and Studio changes are the same as 0.34.0; only the fix below is new.

### Fixed

- Recorded the `GET /api/shows/gated-plays` endpoint in the public HTTP surface
  baseline. The endpoint shipped in 0.34.0, but the frozen route baseline and
  its expected route count were left at the previous 134 routes, so the surface
  gate failed against the live 135. The baseline now matches the shipped app:
  one route added, none removed or changed, and no schema changes.
- Stopped the HTTP surface gate from comparing the application's own version
  string, which every release bump changes by design. It described the build
  rather than the shape of the surface, so it coupled two unrelated things: a
  release that changed no route still had to carry a regenerated baseline, and
  that regenerated diff was indistinguishable from a real surface change. The
  route set, schemas, and title are still compared.

## [0.34.0] - 2026-08-07

A Studio-heavy release. Most of the work is in the local Studio daemon and its
surfaces, plus a set of correctness fixes in state persistence, the scheduler,
and run reporting.

### Security

- Bumped `js-yaml` to 4.3.1 for GHSA-5p4m-2wfm-xmqj, where `!!omap` resolves in
  quadratic time so a small crafted document can consume disproportionate CPU.
  The dependency is development-only and transitive, reached through frontend
  tooling; it is not part of the published Python package.

### Added

- Studio gains Teams, Engine runs, Definitions, and Attention spaces, plus an
  admin action log.
- Skills are now first-class editable definitions.
- Operator: run inspection, cancellation, and resume with strict ownership
  scoping; one conversation is now one branch; sessions can be renamed; the
  Operator reads where the human is now rather than where they were.
- A needs-attention discharge lifecycle with durable dispositions.
- Aggregate cost visibility across fleet and history, and a fleet project
  filter with server-backed counts.
- Schedule card health derived from run evidence.
- Sensitive fields are redacted from library and agent definition reads.
- `job.status` over MCP now exposes execution-graph, artifact-contract, and
  stall detail.
- Clean review verdicts now carry verification evidence.

### Fixed

- Execution graphs render readably instead of collapsing into a vertical
  strip, with honest edge reduction, edge-aware folding, and a fixed node card.
  An operation's lifecycle signals stay under one name.
- Run state reporting matches what actually happened: flows no longer report
  success when terminal nodes never ran, dependents of a rejected gate node are
  short-circuited, and default run names reflect what a run actually is.
- Cost that was never reported is surfaced as unreported rather than counted as
  zero spend. Cache tokens and whole-tree CLI usage are counted, and retries no
  longer duplicate creation POSTs.
- State persistence: plain reads no longer reserve the writer lock, teardown no
  longer claims an unrecorded status, `insert_artifact`'s natural-key upsert is
  atomic, and invocation linkage is backfilled on a resumed session.
- Scheduler keeps the tick unblocked, admits ad-hoc work through the global
  limit, and reconciles dispatched orphans.
- CLI providers survive stream reconnects and orphan-held pipes.
- Escalation-leg CLI transcripts link to their parent run.
- Four correctness gaps closed in Progression membership, graph conformance,
  marketplace validation, and reservation rollback.
- Assorted Studio fixes: continuing a conversation from a finished session no
  longer 405s, the definitions save route validates agent role and mode like
  the agents API, MCP server args and env validate independently of transport,
  artifact verification is labelled with when it was taken, Operator failure
  messages point at evidence that exists, and the dev-mode Vite URL resolves
  honestly across bind failures and LAN hosts.

### Changed

- Public surfaces are registered through an auto-registration seam
  (`lionagi/_auto.py`), with CLI declaration markers across 17 command modules
  and the casts CLI and HTTP surfaces consolidated into
  `lionagi/casts/surfaces.py`.
- `Progression` membership is now O(1), with lazy cold imports.
- State hot-path index, bounded mirror ingestion, and safe chunked retention.
- A frontend consistency pass across the main Studio surfaces.
- A contract-oracle test suite pins the public CLI and HTTP surfaces against
  committed baselines. Captured fixtures are redacted, keep host-specific state
  out of the repository, and normalize interpreter-version-dependent argparse
  rendering so a baseline cannot be broken by a CPython patch release.

## [0.33.0] - 2026-08-04

### Upgrading from 0.32.0

**There was no 0.32.1 release.** A version bump to 0.32.1 was committed on
2026-07-31 and never tagged or published, so 0.32.0 remained the latest release
on PyPI while the repository read 0.32.1 for four days. The fix it documented
ships here, in Fixed below, and no `0.32.1` section is retained: a changelog
heading for a version that never existed on PyPI is a false record. If you
installed from a git checkout during that window you were running code that
reported itself as 0.32.1; nothing else about it differs from what is released
here.

Separately, `v0.23.3` has been tagged retroactively. That release was published
to PyPI on 2026-05-03 with no corresponding git tag. The tag was created only
after verifying that all 314 Python files in the published sdist are
byte-identical to the commit it names, and its tag message records that it was
applied on 2026-08-04 rather than at release time.

Four changes are visible to existing callers.

**A Claude Code session that ends in error now raises on the streaming path.**
Previously the terminal error flag was recorded on the session object and read
by nothing on the stream, so a session that failed after producing partial text
returned that text as an ordinary result, indistinguishable from success. The
stream now yields an error chunk, which is treated as a real failure
downstream: already-delivered text is flushed and then a classified provider
error is raised through the run, collect and operate paths. If you were relying
on the partial return, that is the change. The non-streaming path is unchanged,
and `ReAct`'s final-answer turn still returns partial text because it catches
broadly, which predates this and is not altered.

**A denied tool permission is now its own error type.** A headless CLI cannot
prompt for a tool permission, so an ungranted tool call is denied and the turn
returns empty. That used to arrive as a bare `ProviderError`, which is also
what an unclassified provider failure arrives as, and the two demand opposite
responses: one is worth retrying, the other reproduces exactly and forever.
`ProviderPermissionError` carries `retryable = False`. Callers branching on
`ProviderError` still catch it.

**Operator controls are admitted by declared drain capability rather than by
run ownership.** A runner now declares whether it consumes operator controls
when it starts a session, and admission asks for that declaration. Absence of a
declaration is refused, which does refuse one case that used to be admitted and
would have worked: a CLI agent run whose session row predates the declaration.
That is deliberate, because no field on a pre-existing row says what its runner
will do. Controls already queued are not rewritten.

**A store URL with credentials and no scheme is now refused.** A value like
`user:secret@db.internal/lionagi` has no `://`, so it used to resolve as a
filesystem path: a SQLite file appeared at a path built out of the credential,
the server it named was never contacted, and every command downstream reported
on an empty store as though it were the store. It is refused rather than
warned about. The message names the target host, carries no part of the
credential, and names the `./` prefix for a path that really does look like
this.

Also removed: `wal_pending` from the `db_health` response and the Studio System
panel. It returned a second copy of `wal_bytes`, and a field named for pending
WAL frames cannot be answered by the WAL file's size — SQLite leaves a
checkpointed WAL at its allocated size, so a fully checkpointed store reported
a large pending count forever, in the alarming direction. It is dropped rather
than populated because the only source for the number is `PRAGMA
wal_checkpoint`, which does not read the pending count, it performs a
checkpoint, turning a health read into a writer against the store it reports
on.

### Added

#### Studio

- **Agent create and delete**, with role and mode validated against the cast
  catalog and the validated value being the value stored. The system agent
  cannot be edited or deleted and the default agent cannot be deleted, enforced
  on the existing `lion_system` flag rather than a second notion of "system",
  so the guard and the runtime cannot disagree about what a system agent is.
- **MCP servers as a first-class Library resource**: register, edit, enable or
  disable, remove, and test a connection, with the registry kept in step with
  the standard `.mcp.json` that CLIs read. The registry and the generated
  `.mcp.json` are written with private permissions since they hold secret env
  values. Env values are never returned to the client, so a save merges onto
  the stored config key by key and deleting a displayed key is an explicit null
  rather than an omission. A stored connection result always describes the
  configuration it was obtained for: the check re-reads the registry after
  probing and writes its result only if the configuration is still the one it
  probed. Switching a server between stdio and http drops every field belonging
  to the transport being left.
- **Rename, pin, archive, and fork for Operator conversations.** They could be
  created but never managed.
- **Search, project scoping, and cursor-paged history for the fleet session
  list.** Conversation scrollback pages backward by the stable cursor the
  backend already returned; the previous offset paging repeated or skipped rows
  on a live session.
- **A stable creation-ordered mission board** with a bounded table view. Cards
  reshuffled while being read, because the board inherited `ORDER BY
  updated_at DESC` and `updated_at` bumps on every message while the page
  polls.
- **The Operator model catalog is served by the backend**, so the picker offers
  exactly the providers, models, and effort levels the daemon can run instead
  of a hardcoded frontend list that could disagree with it. A selection pins
  provider and model as one pair on the conversation.
- **Optional periodic all-thread stack dump**, off unless
  `LIONAGI_STUDIO_TRACEBACK_DUMP` names a path. A daemon that stops answering
  on one route is asking a question only a stack can answer, and the usual
  instrument needs root on macOS, which makes it unavailable at exactly the
  moment the process is wedged. This answers it from inside the process with no
  attach and no privileges. It refuses out loud, naming the reason, for a path
  inside a git working tree, an unwritable path, or an unusable interval.

#### CLI and orchestration

- **`li o ctl msg <id> "text"` now steers a running `li agent` leg**, draining
  at the next turn boundary as a warm continuation turn rather than a context
  merge. Targets resolve by run id as well as session, invocation, play or
  branch id. Delivery is at most once. Whether a claimed message reached the
  model is not recoverable from anything the system keeps, so a claim whose
  consumer died is left standing rather than guessed at: `li agent status`
  shows the owner and the age, and `li o ctl resolve <id> --as
  applied|abandoned [--by <who>]` is how a person who has found out closes it.
  The command is deliberately absent from the MCP surface, where a machine
  caller has exactly the knowledge the row is missing.
- **`li state null-content --older-than DAYS [--role ROLE] [--dry-run]`**
  reclaims message bodies on the axis the bytes are actually on. `li state
  prune` selects sessions, and a message any surviving progression still names
  is kept whatever its age, so a store can be almost entirely message content,
  have every message inside the keep-window, and give the prune nothing to
  delete. Measured read-only on a 6.8 GiB store of 1,685,541 messages: at the
  prune's default `--keep-days 30` it reaches zero bytes of message content,
  while 3.06 GiB of bodies are older than seven days. The row, its id, role,
  timestamp, sender and every progression reference survive; only the body
  goes, and reclaiming is not reversible. A reclaimed body is replaced by a
  marker rather than emptied, because an empty body is exactly what a turn that
  genuinely produced nothing writes and nothing downstream has a second source
  for that distinction. The command is excluded from the MCP surface as an
  irreversible write.
- **`li state prune` and `li state stats` report what a retention window can
  actually reach**, including a per-role and per-age breakdown of message
  bodies, so the gap between what the window selects and where the bytes live
  is visible before running anything.
- **Manifest schema v1 loader** for declarative round fan-out, per ADR-0110.
  Unknown keys are refused by name at every mapping level and `manifest_version`
  is required as the exact integer, using a strict YAML loader that refuses
  merge keys, duplicate mapping keys and unhashable keys at construction, with
  a matching JSON duplicate-key hook — so the schema validates what the author
  wrote rather than what the parser produced. Every brief is read once through
  a single descriptor with `fstat` binding the device and inode identity to the
  bytes actually read.
- **A manifest round is proven quiet before anything publishes it complete.**
  Finishing used to mean the legs had returned, and a leg that returned can
  still have left a process group running, so "complete" was a statement about
  the runner's bookkeeping rather than about the machine. Quiescence is
  established against the process groups the round actually recorded, with
  durable per-leg and per-round records written as the round happens.
- **A caller can hand lionagi the identity of a CLI process it started
  itself**, instead of that identity being available only to the code that
  spawned it. Cancelling such a leg ends the whole process group, identified by
  evidence both ways it can be established rather than assumed from the leader
  pid.
- **`secrets.lookup` in `~/.lionagi/settings.yaml`** resolves declared secrets
  into a spawned CLI leg's environment from a keychain or vault, for the case
  where a CLI provider authenticates from its child's own environment and the
  value is not exported. It is wired at the single spawn seam shared by all four
  CLI providers. Global settings only: a repository must not get to name the
  program that reads this machine's secret store. Purely additive, an exported
  value always wins, and the value reaches the child's environment and nowhere
  else — never a file, never an argv, never a log line.
- **A failed job record now carries why**, not just that it failed. The
  exception class that ended the run reaches the record as `failure_cause`. The
  message is deliberately not carried: provider messages quote whatever the
  provider said, which routinely includes an API key, and copying that into a
  file the observer verbs read and forward opens a second channel onto the same
  secret. A run whose cause file is absent leaves the field off entirely, so a
  caller can tell a run that reported no typed cause from one that predates the
  field.

#### Configuration

- **`LIONAGI_SQLITE_BUSY_TIMEOUT_MS`** makes the SQLite busy timeout a
  deployment property. The 5000ms constant was chosen so tests holding a write
  lock fail fast, and it was also, with nothing deciding it, the production
  value on every connection any process opens. Unusable values fall back to the
  default with a warning naming the rejected value; `busy_timeout=0` means
  never wait, which no deployment that bothered to set the variable wants.
- **Each process says once which busy timeout it is actually using and where
  that came from** — the built-in default, the environment variable, an
  unusable value, or an in-process override. Previously the only way to find
  out was to read the config that launched the process, from outside it.

#### CI

- A **CVE audit gate** exporting the fully-pinned runtime dependency closure and
  failing on any advisory, with a second non-blocking job over the wider dev and
  extras closure that distinguishes "audited and clean" from "did not
  complete".
- **Import guards** on the merge-blocking aggregate. They previously ran in
  their own workflow, so `import lionagi` staying light and free of eager heavy
  imports was measured on every PR and blocked none of them.
- A **frontend formatting gate**, and a **durable 14-day traffic ledger** on its
  own long-lived data branch, since GitHub retains that data for only 14 days.

### Changed

- **`codex/<name>` names a codex config profile.** A profile at
  `$CODEX_HOME/<name>.config.toml` names a model and the provider that serves
  it, and is how the codex CLI reaches models from other vendors. The name used
  to be passed to codex as a model id, so the profile was never consulted and
  codex ran something else — silently, since the leg succeeds and answers from
  a model nobody chose. Only a bare name is looked up, table-valued keys are
  not adopted, and a profile that exists but declares no usable model raises
  rather than falling back to the name. Resolution runs on the request model,
  so library callers (`Branch(chat_model="codex/<profile>")`) get it as well as
  CLI callers.
- **A model configured behind codex may bring its own effort vocabulary.**
  `reasoning_effort` and `plan_mode_reasoning_effort` were a closed set of the
  eight words lionagi itself produces; codex and the provider behind it are the
  authority on what is valid, and a closed set here rejected working
  configurations before the CLI ever saw them.
- **An engine can grant its CLI legs the tools they were given.** The
  per-provider permission table was reachable only under `spec.yolo`, which the
  engine never passed, so a leg spawned this way was denied every tool call and
  returned success carrying nothing. The default stays off: what was broken is
  that asking was impossible from this path, not that the answer was no.
- **Long narrative comment blocks move into a `docs/internals/` reference set**,
  leaving a short summary and a cross-reference at each site. The executable
  code is unchanged, verified by comparing the parsed syntax tree of every
  touched file against its previous version. Docstrings read at runtime are
  excluded, since the MCP request tool's docstring is published as that tool's
  advertised description.
- **Parameter annotations admit their `None` defaults** across `lionagi/`, with
  `RUF013` enabled so the simple form cannot come back. No behaviour changes;
  every edit widens an annotation to match a default the code already had.
- **Dependency floors raised** on four advisories: `cryptography` to 50.0.0,
  `GitPython` to 3.1.57, `aiohttp` to 3.14.3, and in the VS Code extension an
  `undici` override at 7.29.0 with `fast-uri` at 3.1.5. `brace-expansion` moves
  to 5.0.9, and that one was not reported: the override written to remediate its
  advisory was pinned at `^5.0.8`, inside the affected range, so the pin was
  resolving to a vulnerable version.

### Fixed

#### Studio and mirroring

- **One agent run no longer shows up twice.** The codex mirror imported every
  rollout under `~/.codex/sessions`, including the rollouts written by headless
  `codex exec` runs that lionagi itself had spawned as agent legs, so a single
  run appeared once under its agent's name and again as an extra "Codex
  session". Rollouts whose originator marks them as headless are no longer
  imported. Interactive Codex history (desktop app, TUI, IDE) mirrors exactly as
  before. Rows imported by earlier versions are absorbed on the mirror's next
  start, so existing double entries heal on upgrade, and the removal is scoped
  to importer-written rows and can never touch a live run's session.
- **An unreadable definition history is no longer reported as an empty one.**
  Definition reads answer from two places at once, current content from disk and
  version history from the store, and history was read from SQLite directly
  while saves go through StateDB — so a server-backed deployment had its writes
  land in the server while reads fell back to an old local file, reported as
  this definition's versions over content read live from disk. An empty history
  is a claim about the definition and a caller told there are no versions
  concludes nothing was ever saved; the true statement is about the store.
- **Data routes a server-backed store cannot answer now return 501** instead of
  an empty list indistinguishable from "genuinely no rows". Not 503, because the
  backend does not change while the process runs, so retrying should not be
  implied. `/admin/readiness` is deliberately unguarded, since the store's
  condition is that route's subject.
- **The store is resolved once, where the services open it.** Every Studio
  service named the default path directly, which is right exactly when nothing
  has moved it; with `LIONAGI_STATE_DB_URL` pointing elsewhere a route read a
  database the daemon never opens and reported on rows nobody is serving.
- **Schedule reads no longer take a write lock.** Seven read routes opened the
  store the ordinary way, reconciling the schema and taking a `BEGIN IMMEDIATE`
  write lock once per request.
- **Studio and the state engine wait the same time on a store lock.** Each set
  its own `busy_timeout` from a number written out by hand.
- **A WAL checkpoint records what it actually drained.** `PRAGMA
  wal_checkpoint(TRUNCATE)` returns zeros on every success by definition, so the
  audit event could only say that a checkpoint succeeded; someone investigating
  a stall read it as "there was nothing to drain", which the row does not say
  and cannot say. The WAL size going in and the elapsed wall time are now
  recorded alongside.

#### State and persistence

- **Store credentials are masked in every operator-facing string.** A store URL
  is a credential when the store is a server, and every command reporting which
  store it consulted printed it whole into terminal scrollback, CI logs and
  machine-mode JSON. Two channels carried it: the URL field, and an exception's
  own message, which is separate code unaffected by masking the field beside it.
  The masker also grows the arm it was missing, where a value with no scheme
  parses as a path so the function whose whole job is to remove credentials
  returned one verbatim.
- **The read-only open is taken only where the backend supports it.** Read-only
  mode is a SQLite URI open of an existing file, so an unconditional request
  does not degrade on a server-backed store, it fails at open — which would have
  turned seven call sites asking for it as an optimisation into hard errors the
  moment the store moved to a server.
- **The imported-session teardown is locked against concurrent writers.** Its
  retention check and the deletes it authorises could straddle a concurrent
  writer committing a new reference on PostgreSQL.
- **A late writer can no longer overwrite a session-control outcome someone
  else recorded**, which used to turn a delivery an operator had resolved into
  one the record said never arrived. A refused finalize is now reported rather
  than discarded.
- **The steer tombstone is given a database handle that is still open.** The
  sweep that closes controls at run teardown was handed a connection the
  teardown had already closed, on every ordinary agent run, and it swallows its
  own errors so bookkeeping cannot fail a finished run — leaving the whole path
  collapsed to one logged line while the controls it exists to close stayed
  pending.
- **A threshold-metric comment claimed an invariant the code does not hold**,
  sending a reader auditing it to look for a bug that was not there.

#### Providers and runs

- **A codex session failure is reported once, and the chunk carries
  `is_error`.** Two objects described one failure and disagreed about whether it
  was one: a real `turn.failed` reached a consumer twice, and neither chunk set
  the flag, so a consumer reading the flag instead of the type saw no failure at
  all. The flag follows the classification rather than the type, because a
  resumed session that ends normally emits an error-typed chunk with an empty
  payload that has to keep reading as success.
- **A resumed provider session follows what actually ran.** A session belongs to
  the provider and model pair that created it, and only a caller changing the
  pin invalidated one — so an unpinned conversation ran on whatever the
  environment resolved to and then resumed that session under a different pair
  once the default moved.
- **A run that asked for a terminal notice it can never get now says so.**
  `--notify` fires on a session entity's terminal transition, so when
  persistence setup failed there was no entity, the registration was skipped,
  and the run did all of its work and finished in silence — which is exactly
  what a run that never asked for a notifier produces. Consumers here are
  automated: the MCP server takes the notice as the run's end and otherwise
  publishes `outcome=indeterminate`, so a run that completed and wrote its
  report read to the caller as a run that vanished. 44 job records on one
  machine carried that outcome.
- **A child that lost its persistence now delivers its own terminal notice**,
  directly against a synthesized envelope once the run's real terminal status is
  known, rather than registering for a transition that can never happen.
- **A spawn going ahead without its declared secrets is now said out loud.** A
  configured-but-refused lookup returned the environment unchanged and said
  nothing, and an absent lookup returns the same value, so someone who
  misconfigured a lookup saw only their child dying on a missing key with
  nothing pointing back at their own configuration.
- **A control that cannot answer is no longer reported as a policy verdict.** A
  denial means the policy is working and a fault means the policy is not
  running, and an operator does entirely different things about them.
  `ControlUnavailableError` subclasses `PermissionError`, so everything already
  failing closed on that keeps doing so. It also separates a handler that ran
  and declined from no handler being configured, which used to be reported as
  the latter.
- **Messages a teardown flush could not save are now reported.** The last
  attempt reported failure only by returning a boolean that every caller
  discarded, and the state log stays quiet when nothing changed, so the last
  attempt those events ever got was exactly the attempt that emitted nothing.
  The count is included because it is the part nobody can reconstruct
  afterwards.
- **A notify refusal caused by a sender-identity mismatch has its own class**,
  rather than being stored as `unknown` and indistinguishable from a genuinely
  novel failure, though it is a configuration fact with exactly one fix.
- **Recalled memories are dated and name the serving profile** in the block
  injected into an agent's prompt. That block is deliberately wrapped as
  untrusted context, but an undated bullet inside it gives the reader no way to
  tell a genuine record written a year ago from something invented, so a true
  old memory read as suspect.

## [0.32.0] - 2026-07-30

### Upgrading from 0.31.1

**The browser-credential system is gone.** Studio is a single-user tool that
binds to loopback by default, and before the Operator workspace landed its only
access control was the optional bearer token set through
`LIONAGI_STUDIO_AUTH_TOKEN`. The credential system introduced alongside that
workspace is removed again, so there is no login step, no stored browser
credential, and nothing to rotate. The bearer token is unchanged and is still
the way to protect a Studio you bind to a non-loopback host with `--host` or
`LIONAGI_STUDIO_HOST`. Anything that worked before the Operator arrived is
unaffected. If you stored a credential during that window, discard it.

**The Studio marketplace bundle now leads with its MCP server** and no longer
ships a `.mcp.json`. The manifest declares the server inline, so there is no
precedence question between two carriers. `uv` on PATH is the only prerequisite.
The bundle version moves to 1.1.0, which is what makes an already installed
plugin pick any of this up. A plugin-provided server's tools are namespaced, so
the tool a plugin user calls is `mcp__plugin_orchestrate_lion__request` rather
than the unscoped name. The `li` CLI stays documented as the path for someone
working inside a lionagi checkout.

### Added

- **An Operator workspace in Studio.** A conversational way to ask for work,
  watch it run, and approve what it proposes, without having to learn the rest
  of the Studio UI first. Everything that changes state is permission gated: the
  Operator proposes, and the change happens when you approve it.

- **The Operator keeps its session and can answer questions about the app.** A
  conversation persists its provider session id and resumes it, so the second
  message no longer meets a stranger and continuity is no longer faked by
  replaying earlier frames as prompt text. The id is re-read every turn rather
  than pinned on first write, because a resumed session is free to hand back a
  new id and pinning would silently stop resuming the moment it did. The page
  snapshot the browser already sent with every turn is now rendered into the
  prompt, bounded per value the same way history frames are. Five read-only
  tools answer questions the panel previously could not: run statistics over a
  window, the current view, the schedule list with next fire and recent health,
  the agent library, and the playbook names that launching one requires. Each is
  a bounded, explicitly projected read, and project paths go through the same
  leaf-name redaction as the existing run list.

- **A model selector in the Operator header.** Switching models starts a fresh
  provider session for that conversation, because a provider session belongs to
  the model that opened it and resuming one under a different model is
  undefined. Tool calls render compactly instead of dominating the transcript,
  and agent definitions render as markdown rather than raw preformatted text.

- **Codex sessions appear in Studio.** `~/.codex/sessions/**/rollout-*.jsonl` is
  mirrored into StateDB the way `~/.claude/projects` already was, and enough
  import provenance is recorded that a mirrored row can be told apart from a run
  lionagi executed itself.

- **khive context-injection counters in session detail.** A bare agent run
  recorded no context-injection telemetry, so the counters lived only as long as
  the process and `li monitor` had nothing to show.

- A run reports which MCP servers it gave its workers. `mcp_config_servers` names
  them on the submit handle, and `job.status` now carries the whole `mcp_config`
  group, so a run that has already finished answers the question without anyone
  opening its record on disk. An empty list and a null say different things: the
  list means the question was settled and the answer was none, which covers both
  a caller disabling MCP for the run and a config that was found and declares no
  servers. The null means no set was resolved, which happens three ways: a caller
  named their own config file, which this run does not read; no config was found
  at or above the launch directory; or the record predates the field. The field
  reports what was resolved, which is not a claim that the child's provider then
  started each server.

### Changed

- **The Studio marketplace bundle's primary interface is its MCP server.** The
  nine skills and the README lead with it, and the manifest carries the server
  declaration inline. See the upgrade note above for what an installed plugin
  needs in order to receive this.

- Markdown artifacts render through a guard that replaces an absolute or
  protocol-relative image target with a visible placeholder naming the alt text.
  Opening an artifact could otherwise issue requests to hosts named inside it.
  Markdown rendered elsewhere is unchanged.

### Removed

- **The browser-credential system.** See the upgrade note above.

### Fixed

- Resuming a codex agent that was given MCP servers with `env` or `http_headers`
  no longer fails before spawn. Those fields are handed to codex through a
  generated config profile rather than the command line, and codex takes one
  profile per invocation, so the code refuses to add a second one when the
  caller already asked for a profile of their own. A resumed agent re-spawns from
  its persisted request, which carries the profile the first run generated, and
  that was being read as a caller's profile. A profile named in the generated
  shape, `lionagi-mcp-` followed by 32 hex characters, is now replaced instead,
  which is also what the resumed agent needs: the first run deleted its profile
  file on the way out, so the inherited name pointed at nothing. That shape is
  reserved. Any other profile name, including another name under the same
  prefix, is the caller's and is still refused.

- **A spawn that never resolved is no longer reported as still running.** A job
  record whose spawn phase is still preparing names a spawn that was never
  attempted, or one whose result was never written. The classifier makes no
  claim about its fate, because no bound on the record can tell a loaded machine
  from a dead spawn, and it now says so instead of presenting the row with the
  signature of a live one. The job listing likewise says which running rows
  never started, and no longer lists a directory that was reserved but whose
  record has not been published: reserving a directory happens before the
  command is prepared, and publishing the record is the boundary that turns a
  reservation into a job. A record that exists but cannot be read is still
  listed, along with the state of that read, rather than hidden.

- **A spawn command rejects excess positionals before it submits.** These
  commands take at most a model and a prompt positionally. An extra value used
  to be accepted at the request layer and to fail later during argument parsing,
  after a job record and a child process already existed, with the error visible
  only in a console log rather than in the response.

- **The fingerprint a help surface quotes is the one the call can send.** A
  spawn verb's `schema_fingerprint` hashes the schema the call resolves, and for
  the playbook and flow submissions that schema includes the named playbook's
  own declared arguments, so the fingerprint is a function of the playbook. Two
  surfaces disagreed about that.

- **A terminal notice is signed by the seat that submitted the run.** The
  delivery command was spawned without a working directory and inherited the
  caller's, so a notifier that resolves its own identity from its working
  directory signed with whoever owns the directory the run executed in.
  Separately, a failed terminal notice is now classified without storing what it
  said.

- **Worker artifact directories are described only where they exist.** The
  initial worker setup set CLI-only endpoint settings for every worker, so an
  API-backed worker was told in its prompt that the artifact directory was its
  working directory, which is not true for it. Reactively spawned workers on
  non-CLI providers get an output-only artifact path for the same reason: tools
  falling back to their own default working directory could otherwise write
  relative output outside the named path.

- **A generated profile name is matched at both ends.** A prefix match treated a
  caller-supplied name that merely started like a generated one, such as one
  with a trailing newline, as this code's own to overwrite.

- **A job lock reports a release that did not happen.** Release failures were
  suppressed unconditionally. Suppression now applies only when the protected
  section itself failed, where a release failure must not answer in place of the
  real one. When the section succeeded, a failure to unlock or close is the only
  failure there is, and it reaches the caller.

- **A caller-supplied working directory is resolved before it is checked.** The
  directory check answers about the submitting process's own directory, and the
  value was recorded unresolved, so a relative path was checked against one
  directory and read back against whatever directory a later reader was in.

- **Provider capability tables are complete and guarded at import.** The
  per-provider yolo and bypass tables are keyed by provider spelling and were
  maintained by hand, so they had drifted: three CLI provider spellings were
  absent from both. Naming MCP servers for a gemini provider now raises rather
  than being silently dropped, since the CLI behind it cannot carry them, and a
  spawn is refused only when servers were actually named. Explicit MCP
  configurations that are not supported are rejected outright. The agy print
  mode gets a cap derived from the caller's timeout, validated before it reaches
  argv, and an unrepresentable Antigravity deadline is rejected rather than
  encoded.

- **Scheduler and Studio startup.** Studio inspected Git state on the event
  loop, so a slow repository read blocked the loop before the server began
  serving; the inspection now runs in a worker thread and is still awaited in
  place, which keeps the guarantee it exists for. A scheduled run exported an
  invocation id to its children, but the child CLI had no way to read it, so
  budget accounting saw zero spend for work that had really run. The one-time
  dispatch-timestamp backfill ran in the same transaction as the statement that
  added the column, so a database that gained the column in an earlier release
  without the backfill never got one; it is now gated on a durable marker
  claimed with an insert-if-absent, so it happens exactly once per database
  regardless of when the column arrived. A failing scheduler subprocess now
  carries its diagnostic instead of discarding stdout. Claim-time candidates
  sort duration-valid first, so a row that can never run no longer consumes a
  cap slot ahead of a valid one.

- **A declarative command target's arguments are held to their own field's
  contract.** They were validated against a different field's validator and
  persisted to a destination whose imperative path validates it differently.

- **State persistence backlog.** Standard-library `default=` conversions are
  honored while non-finite values are still refused on the durable JSON path.
  Schema inspection and migration are serialized under backend-appropriate
  locks. Messages referenced only by owners that were deleted are pruned.
  Inherited run identity is consumed after a single child allocation. Session
  retention is based on the latest update and rechecked under the prune lock.
  Float-list message embeddings are encoded as little-endian float32 blobs with
  parity across backends.

- **Concurrent streams no longer report each other's ending.** A stream's
  terminal state was held in a plain attribute on the event, so two streams
  running concurrently on one event overwrote each other and a post-stream hook
  could be told how the other stream ended. The state now lives in a per-event
  context variable for the duration of that hook, and is retained on the event
  afterwards so a parent reading the property later still sees the last terminal
  state.

- **An explicitly supplied model that happens to be falsy is preserved.**
  `chat()` resolved its model with an `or`, which discarded it. It now asks the
  parameter class whether the argument is a sentinel, which is the policy that
  decides every other omitted field on that class.

- **The public message projection is nullable again.** `Message.chat_msg` is
  documented to contain any projection failure and return `None`. A prior change
  removed that guard, so a failure while reading the role or rendering content
  escaped to callers that rely on the nullable result to skip an unrenderable
  message.

- **An artifact verdict that was never recorded is distinguishable from one that
  failed.** Verification carried a single shape for three situations: checked
  and passed, checked and failed, and never checked. Consumers indexed the
  failure fields unconditionally, so a session with no stored verdict read as a
  session that had missed its artifacts.

- **`li kill` recognizes macOS framework Python launchers.** Framework builds
  present argv[0] with a capital P, and the match was case-sensitive, so a
  shebang-launched `li` started by a framework interpreter was not recognized as
  ours and `li kill` declined to act on its own process. Team wakeup rounds are
  also now told the artifact contract their result has to meet.

- **The full-page graph editor's MiniMap uses its default dimensions.** It
  rendered at a fixed size intended for a compact embed that no surface actually
  renders.

- **The served OpenAPI document states the running version.** The Studio app was
  built without one, so the framework supplied its own default and every release
  served the same string. A client reading that document to decide what the
  server supports was reading a constant, which made two servers on different
  releases indistinguishable and left a version-keyed feature gate unable to
  move. Note that the published Python package carries the backend only: the
  browser interface ships in the container image and in the hosted deployment,
  both built from the same release.

- **Packaging.** The VS Code extension no longer ships a source map that a
  negation had re-included after `.vscodeignore` excluded it. The marketplace
  manifest lint accepts only frontmatter a YAML parser can read, so a file can
  no longer pass the lint and still fail to load in a plugin host.
  `datamodel-code-generator` is floored at the patched release.

### Internal

- Two consecutive releases published no container image. Buildx setup is now
  retried, since it pulls from a registry outside this project,
  and the release now reads the tag back from the registry rather than trusting
  the push step. Workflows also run when a draft pull request is marked ready,
  which raises no event under GitHub's default activity types, and a pull
  request's own in-flight runs are superseded instead of queueing beside them.

## [0.31.1] - 2026-07-28

### Upgrading from 0.31.0

**Durable JSON now refuses non-finite floats.** Writing `NaN`, `Infinity`, or
`-Infinity` through the paths that persist state to disk previously produced
output that is not JSON, or a value that reads back as `null` with no way to
tell it from an absent one. Those writes now raise, with the path to the
offending value named in the error.

Migration: if you persist computed floats, guard them at the point you build the
record (`math.isfinite(x)`) and decide what a non-finite value should mean in
your data, rather than letting it reach the writer.

A database stamped with a newer schema version is also refused when it is opened
for writing, rather than being migrated down to the shape this release applies.
Read-only opens apply no schema and are unaffected, so such a database can still
be inspected.

### Added

- A resolved MCP server set is handed to every CLI provider that can carry one,
  rather than only to Claude providers. A codex agent that was given servers
  previously lost them: on two of the three spawn paths silently, and on the
  third with a message reporting a refusal while the set was dropped anyway. The
  decision is now one capability check applied in one place, so the paths cannot
  disagree. Fields carrying secrets are written to a private profile file
  instead of the command line.
- A flow or fanout run can choose the MCP servers its agents receive, including
  deliberately handing over none instead of arriving there by an empty search.
- A flow that names neither an agent nor a model orchestrates by default rather
  than being refused.
- `StreamTerminalState` is public. A streamed event now records how its stream
  ended, as completed, closed early, cancelled, or failed, and exposes it as
  `stream_terminal_state`.
- `profile.list` takes `names` and `fields`, so a caller asking whether one
  profile exists and what model it runs no longer pays for the whole roster.
  Given neither, the reply is what it was.
- Studio shows artifacts as they arrive instead of waiting for the run to end.

### Changed

- Non-finite floats are rejected where durable JSON reaches the filesystem, and
  where a JSON `null` would be undetectable. See the upgrade note above.
- A database stamped with a newer schema version is refused on a writable open.
  Read-only opens are unaffected. See the upgrade note above.

### Fixed

- A fanout with no declared dependencies runs its workers concurrently again. An
  empty dependency list was being read as "unspecified", which chained the
  workers into a sequence, so a fan of N workers took roughly N times longer
  than it should. It still completed, which is why nothing caught it: it was
  only slow, and no test measured speed.
- Cleanup failures in the job store no longer answer for the failures underneath
  them. A release that fails cannot replace the error the caller raised, and an
  interrupt arriving during release is neither swallowed nor allowed to skip the
  close.
- An expected artifact named by a bare filename matches the file a worker
  produced in its own directory. Verification joined every declared path
  directly under the artifacts root, where in a multi-worker run the file never
  lands, so a run that had completed successfully was rewritten as failed. An
  entry that names a directory still matches exactly.
- The diagnostics for MCP passthrough describe the branch they observed rather
  than the whole run, and name the provider actually in hand. One branch's
  inability to carry a server set read as a verdict on every worker in a flow,
  and a codex agent was told the message was about the Claude CLI.
- The post-invocation hook on a streamed event runs however the stream ends,
  not only when it runs to completion. A source error, a consumer that stopped
  early, and a cancelled consuming task each bypassed it before. Whatever ended
  the stream still reaches the caller unchanged.
- A run whose process is conclusively gone gets an attributable end instead of
  staying open, and `job.wait` stops holding its window open for it.
- A terminal notice that could not be delivered is reported where callers wait,
  and the run's log keeps the line saying so.
- A submission naming no model is refused instead of returning a run id for
  something that will not start. A spawn that fails is one failed operation
  rather than a lost batch. `help` and `ops` in one request is refused instead
  of silently dropping the ops.
- Run records report what happened rather than what was asked for: the profile
  the run used, the dependencies it has, the prompt that ran, and the artifact
  directory each orchestration worker was given.
- `li kill` reaches a play's workers when the row records them, and says so when
  it cannot. A play awaiting a gate decision is no longer reported as running,
  and a kill that performed no termination exits non-zero.
- One prompt-length limit for orchestration specs, raised from 8,192 to 262,144
  characters. The check lived in three places, each with its own copy of the
  number, so a spec the CLI accepted could still be refused by a schedule. They
  now read one constant, and the refusal names the limit it enforced.
- The planner roster carries each role's description. A role sharing its name
  with a user profile showed the profile's line instead, which with the default
  profiles present was every role. Roles whose two spellings differ only by `-`
  or `_` are one entry rather than two, and a plan may still name either.
- Profile lookup reports only the profiles that shadow the name asked for,
  rather than every profile declared.
- A model supplied for a single call chooses the transport for that call. A
  CLI-backed branch given an API model for one call routed it into the CLI
  streaming path, which rejects it, and was left holding the rejected model.
- The terminal envelope a flow emits when finalization fails reports the
  resolved outcome when resolution got that far, instead of restating the
  flow's coarser status, and no longer labels an interrupted run a user abort.
- Agent profile names treat `-` and `_` as the same spelling.
- Long codex conversations can spawn: the prompt is passed over stdin rather
  than as a command-line argument.
- `Pile` and `Progression` are iterables rather than iterators, so iterating one
  twice works.
- Messages that fail to render are no longer dropped, and an arbitrary payload's
  `allowed()` is not called.
- A pre-dispatch failure no longer consumes its `github_poll` trigger.
- The schema stamp moves with the migrations, and SQLite is checked before WAL
  is enabled.
- `li state prune` reclaims message rows and previews a measured count.
- Studio renders markdown artifacts as markdown, and spaces execution-graph
  nodes by their real height.

### Docs

- ADR coverage for attributable run ends, and for four `job.wait` properties
  that were previously left to the reader.
- Corrected the provider path and list in the architecture guide.
- Two tool docstrings that described behaviour the code refuses.

## [0.31.0] - 2026-07-26

### Upgrading from 0.30.2

0.30.2 does not contain the MCP server. Its published wheel has no `lionagi/mcp/` files and its
`li` entry point registers no `mcp` subcommand, so installing `lionagi[mcp]` at that version
installs `fastmcp` and no server: the extra appears to succeed while `li mcp` fails with an
invalid-choice error. The MCP client wrapper under `lionagi/service/connections/` is a separate,
long-standing feature and is unaffected. 0.31.0 is the first release that ships the server.

### Added

- `li mcp` serves an MCP server (over stdio) that submits `li` runs — agent, flow, and fanout —
  as detached background jobs and answers questions about them. The server advertises a single
  tool, `request`, and every operation is a namespaced verb passed to it. A submit returns a
  `run_id` immediately while the run continues in its own process group, so it survives an
  MCP-server restart. `fastmcp` stays behind the optional
  `[mcp]` extra; importing `lionagi` never pulls it, and the job engine plus terminal notify hook
  are standard-library only. Terminal notices are delivered through a configured command
  (lionagi's own `notify.on_terminal` setting, a per-submit override, or an environment default),
  never a hardcoded one, and the delivery outcome is recorded on the job and surfaced by the
  `job.status` operation. See `docs/reference/mcp-server.md` for the verb catalog and `.mcp.json`
  registration.
- `/api/admin/health` reports `code_identity`: which commit the Studio daemon's code was loaded
  from, whether that checkout has since moved or been edited, how far behind its comparison ref it
  is, and a `drift` verdict over all of it. Under an editable install the code being served is
  whatever commit the working tree sits on, and it keeps being served after the tree moves — a
  state the version string cannot show, since it is identical between a current checkout and one
  many commits behind. A reading that cannot be taken is reported as `unknown` with the reason
  rather than omitted, because an absent key is indistinguishable from a healthy one to anything
  scanning the response. The reading runs off the event loop, so a daemon never stalls on its own
  health check.

### Fixed

- The Studio daemon no longer reports a commit it never loaded. `code_identity` reads its git
  position once and keeps it, initialising lazily, and the daemon left that initialisation to the
  first `/api/admin/health` request. A checkout moved after startup but before that request — an
  ordinary deploy or branch switch — was then read as the position the process had loaded from, so
  the response named the new commit with `checkout_moved` false and a clean `drift` verdict, which
  is the exact condition the field exists to detect. The daemon now takes the snapshot in its
  lifespan, before the scheduler starts and before it serves anything, as the MCP server already
  did.
- The built-in provider collision filter no longer misses a plugin entry whose endpoint class
  comes from a helper module. `_reject_builtin_collisions` identified an activation's entries by
  requiring the class to be defined in the activated provider module, but a provider module may
  register a class supplied by a helper or generated module. Such an entry carries the same
  provenance `register` already records while its `__module__` differs, so it stayed registered
  and silently took over a provider name a built-in serves, with no rejection diagnostic. The
  filter now identifies activation entries by that recorded provenance alone.
- The studio scheduler no longer silently runs a scheduled action in the daemon's own working
  directory when the schedule's configured execution root is unavailable. A subprocess started
  without an explicit `cwd` inherits the daemon's directory, and `_resolve_action_cwd` fell through
  to that inherit whenever a schedule's `action_cwd`/`action_project` could not be resolved to an
  existing directory (e.g. after a worktree was pruned). When the daemon's own directory resolves
  to a project, the spawn does not fail — it succeeds and runs the action in the wrong directory,
  substituting the working directory (and anything a tool derives from it) for the one the schedule
  configured. The resolver now fails closed for any schedule that carries an execution root, raising
  `SchedulerCwdInheritRefusedError` (recorded as `run.failed.cwd_inherit_refused`) instead of
  inheriting. Pre-migration rows that configured no execution root keep the legacy inherit-and-warn
  behavior and are backfilled on daemon restart.
- `Observable` is a structural protocol again, restoring duck-typed Pile admission. A prior
  change made admission nominal: `isinstance(item, Observable)` required inheriting the ABC, so
  an object exposing an `id` was rejected by `Pile`. `Observable` is now a single
  runtime-checkable `Protocol` — any object with an `id` conforms, and `Element` satisfies it
  through its `id` field rather than by inheritance. Identity resolution (`ID.get_id`,
  `validate_order`) is structural to match, so an admitted duck-typed item can also be found,
  retrieved, and removed by identity instead of being admitted but unreachable. `item_type`
  normalizes the classes it is given without judging conformance, since a class that assigns
  `self.id` in `__init__` declares nothing at class level while its instances conform; the check
  belongs at admission, where a real object can be inspected. Serializing a Pile still requires
  items to provide `to_dict()`.

## [0.30.2] - 2026-07-23

### Fixed

- `to_list(..., unique=True)` no longer drops unequal items whose structural hashes collide.
  When the input holds an unhashable value, deduplication falls back to hashing; that fallback
  compared by hash alone, so two unequal mappings with colliding hashes (e.g. `{"x": -1}` and
  `{"x": -2}`, since `hash(-1) == hash(-2)`) were treated as duplicates and the second was lost.
  Hashable items now stay on the native set, and only genuinely unhashable values are bucketed by
  structural hash and confirmed by identity-or-equality, so a collision keeps both items while a
  repeated same instance (such as `NaN`, which is unequal to itself) still collapses to one.

- `lcall` / `alcall` no longer ignore input transforms when `flatten`/`dropna` are unset.
  `input_use_values` now extracts a mapping's values, and `input_unique` without flatten raises the
  documented `unique=True requires flatten=True` instead of being silently dropped. The
  no-transform path is unchanged, so ordinary calls behave exactly as before.

- `aterminate_process_group` enforces its grace timeout on the Trio backend. The post-`terminate`
  wait was bounded with `asyncio.wait_for`, which raises `RuntimeError: no running event loop` on
  an AnyIO/Trio task before the timeout policy could apply, so a process that ignored `terminate`
  was never force-killed. The wait now uses an AnyIO cancel scope, preserving the `SIGKILL`
  escalation on both the asyncio and Trio backends.

- `FieldModel` metadata survives `to_spec()`, and spoofed union types are rejected. Unknown
  metadata keys and an explicit `None` default are no longer dropped when a field model is
  converted to a `Spec`, and a type that merely imitates `types.UnionType` (for instance by
  stringifying to the same repr) no longer passes the base-type validity check that real unions
  satisfy.

- `OperableModel` captures `FieldModel`s supplied as constructor extra fields. The extra-field
  validator discarded them before the after-validator could record them in `extra_field_models`,
  so a model built with field-model extras lost that structure.

- `Session` mail is no longer dropped when a delivery fails. Both the async and sync exchange
  collect paths cleared in-flight state even when the inbox write raised, losing the message from
  every recovery surface; a failed delivery now stays recoverable via `drain_pending()`. A cloned
  branch also re-serializes idempotently, so a branch restored from a clone can be saved again.

- `Flow` and `Pile` no longer mutate caller-owned state or disagree on ordering. `Flow.from_dict`
  copies caller metadata before popping `lion_class` rather than mutating a reusable snapshot;
  `Flow.add_item` resolves progressions through the owned pile so an unowned `Progression` raises
  before any mutation (the operation fails atomically); and `Pile.to_df` serializes in progression
  order, matching iteration and every other ordered dump path.

- Provider and reader fixes: reading `OllamaConfigs.CHAT.options` no longer eagerly registers the
  Ollama chat endpoint (the request schema resolves off the decorator-free schema module, restoring
  the lazy-import contract); `gemini-3.6-flash` resolves to its High-effort model id by default with
  a version-aware fallback that neither silently downgrades an explicit `3.6` id nor false-upgrades
  an unrelated number containing `3.6`; an Antigravity CLI turn that reports `SUCCESS` with empty
  content is now surfaced as an error instead of silence stamped success; and `get_run_file` rejects
  a file whose bytes are malformed UTF-8 at the read-cap boundary instead of serving it as truncated
  text.

## [0.30.1] - 2026-07-21

### Changed

- Restored the foundational name `Observable` for the nominal Pile-admission ABC that
  0.30.0 had briefly renamed to `PileItem`. `Observable` is core lionagi ontology — the
  observer/observable concept the `Session`, `SessionObserver`, `Communicatable`, and event
  layers are built on — and names a thing with durable identity that a `Pile` can hold, not a
  container-membership role. The nominal-only admission behavior introduced in 0.30.0 is
  unchanged: `isinstance(item, Observable)` still requires inheritance rather than a bare `id`
  attribute, the structural `ObservableProto` split stays deleted, and `Pile` admission remains
  nominal. `PileItem` is removed with no compatibility alias (own-use scope). Every in-tree
  caller (`Element`, `Pile`, `Communicatable`, `SessionObserver`, `validate_sender_recipient`)
  and the public `lionagi.protocols.types` facade use `Observable`.

### Fixed

- The `li agent` codex file-access hint now recommends `--yolo` (the sandboxed default) rather
  than `--bypass` (which disables the sandbox) when a codex leg would otherwise hang on its first
  tool call. `--bypass` is still noted as the sandbox-disabling escape hatch.

## [0.30.0] - 2026-07-20

### Removed

- `lionagi._paths.clear_lionagi_dirs_cache` — `find_lionagi_dirs()` no longer caches the git-root lookup (it now calls `git rev-parse --show-toplevel` directly on every call), so there is no cache to clear. `_paths` is a private module (never re-exported from `lionagi/__init__.py` or any public package); this removal is internal-only, no consumer alias needed.
- `ObservableProto` and `LegacyObservable` (`lionagi.protocols.contracts`, previously
  re-exported from `lionagi.protocols.types`). Neither had an in-tree caller. Removed outright
  per the own-use scope in `docs/governance/standards/deprecation-policy.md` section 0, with no
  compatibility alias.
- `Observable` (`lionagi.protocols._concepts`, `lionagi.protocols.types`), renamed to
  `PileItem`. The name previously pointed at a structural protocol and now had to point at the
  nominal admission ABC Pile actually enforces; rather than let the same name's `isinstance`
  answers invert under existing callers, the nominal contract ships under a new name and every
  in-tree caller (`Element`, `Pile`, `Communicatable`, `SessionObserver`,
  `validate_sender_recipient`) was updated in this change.

### Added

- `PileItem` (`lionagi.protocols._concepts`, `lionagi.protocols.types`): the nominal Pile-item
  admission contract, renamed from `Observable`.

### Fixed

- API hook emit sites (`API_PRE_CALL`/`API_POST_CALL`/`API_STREAM_CHUNK`, `operations/_api_hooks.py`)
  hardened: a non-finite provider usage count (`NaN`/`inf`) is dropped from the typed usage
  summary instead of raising on `int()` coercion and aborting an otherwise-successful call; the
  `log_api_metrics` built-in reports the real `input_tokens`/`output_tokens` instead of an
  always-`None` `total`; `_safe_identifier` now redacts credential-shaped model/provider values
  that satisfy the identifier allowlist; and the stream `chunk_type` (provider-sourced, unlike
  model/provider) is validated against the closed `StreamChunk` vocabulary so a prefixless
  credential cannot reach telemetry.
- Endpoint provider registry no longer swallows bundled-module import errors or mis-routes
  unknown providers: a genuinely-absent optional dependency is now distinguished from a broken
  bundled module (the latter surfaces its `ImportError` instead of masquerading as "not
  installed"), and an unknown provider name is refused rather than silently mis-resolved.
- A failure in the post-DAG finalize step (synthesis-artifact write, team-inbox post, run-metadata
  build, branch-snapshot and resume-pointer writes) is no longer reported as a DAG failure. The DAG
  result is already complete when finalize runs, so a finalize side-effect error is surfaced
  distinctly instead of masking an otherwise-successful run.
- MCP client recovery no longer lets a policy-omitted re-entrant `get_client` inherit an earlier
  caller's trust: the transport-recovery path (which must recover the policy the transport was
  already authorized with) and the genuine no-policy path are disambiguated, so an omitted policy
  cannot silently reuse a prior caller's security capability.
- Agent `--resume`/`--continue-last` no longer silently drops an explicitly requested role.
  create_agent provenance is read only from the immutable branch-origin marker, never re-derived
  from persisted system-message content, so a markerless branch given a role gets that role's
  system prompt rather than having it skipped.

## [0.29.1] - 2026-07-15

### Added

- Typed schedule quick-create commands: `li schedule create <agent|flow|playbook|command> <name> ...` compile straight into a `ScheduleMember` and run through the identical `resolve_member`/`create_quick_schedule` path a ScheduleSet member uses — no forked validation. Command-kind actions are gated by a `LIONAGI_SCHEDULER_COMMAND_ALLOWLIST` env allowlist (empty means refuse all), accept bare PATH-resolvable executable names only, and reject leading-dash argument tokens.
- Versioned ScheduleSet declaration layer: `li schedule apply/plan` reconcile a committed `ScheduleSet` YAML document against owned rows (omitted owned rows are disabled, never deleted), and `li schedule export` converts existing rows back into documents — legacy rows via typed reconstruction through the same static resolution an apply uses, declaration/cli rows via authored-spec re-export. Conversion blocks (never half-emits) rows it cannot represent faithfully: chained follow-up actions, unsupported action kinds, flow-YAML rows carrying a model, launch-time extra args, and github triggers whose effective poll cadence differs from the default. Mixed-project exports write one document per effective project with collision-checked sibling filenames. Exported flow snapshots are referenced relative to the output directory so document and sidecar commit and move together; absolute working directories are kept verbatim but flagged on the export report.
- Schedule observability: run rows join schedule metadata in a `RunView`, `li schedule runs/status` output is enriched, and `li schedule trigger --wait` follows the fired run to its terminal state.
- Terminal notify forwarding for declared schedules, and a per-invocation `--notify` on `li agent` and `li o fanout`, both riding the generic on-terminal callback layer (ADR-0095).
- `li kill` reaps detached-play workers transitively (ADR-0104, now marked Accepted/Implemented).
- khive context injection active on the agent spawn path and the bare `li agent` path (ADR-0008).
- Mirrored sessions stored and resolvable by `cc_session_id`; inherited agent-depth env marker `LIONAGI_AGENT_DEPTH`.
- lionbench v0 record schemas and campaign config.

### Fixed

- Schedule row reads decode `authored_spec`/`resolved_target`; schedule rolling-window cap, github 403 no-poison-cache, outbox durability contract, and scheduler cancel routing.
- Live-persist teardown drain, terminal-notify `previous_status`, run manifest lifecycle, and fanout partial durability; state lifecycle batch covering transition rejection precedence, initial-state history, and the terminal-write chokepoint; `cc_session_id` backfill preserves reconcile CAS.
- Hooks: permanently-invalid messages are dropped instead of blocking the retry queue; gate action re-derivation and denial-signal audit.
- MCP: explicit transport-trust decision at load time; the permission chain now applies to MCP-discovered tools.
- Provider batch: replayable no-buffer fast path, bounded MCP arrays, OpenAI Batch endpoint routing, gemini teardown retry, and case-fold provider routing.
- Operations: FAILED action error path, first-chunk cancel cleanup, the `suppress_errors=False` captured-failure path, and context-provider registry coverage.
- Plugins: restored cross-plugin tool-name collision check, targeted single-plugin rescan, and a win32 platform guard.
- CLI: restored the available-profiles hint on a plugin-scoped profile miss, unconditional bypass warning, settings ancestor-walk, and resume system-prompt backfill.
- Protocols: Node admission, Graph/Edge round-trip, processor capacity and queue bounds, and `gather_writeback` treating a non-int writeback return as success.
- LNDL batch: round-outcome policy, per-round-shape rule, numeric coercion, and multi-block extraction.
- Studio: honest fleet stats totals, minimap sizing, a show-level lifecycle reaper for phantom active shows, and a soft watchdog bounding coding-engine plan/verify stages.

### Docs

- Practical operator guide for scheduling workflows (typed quick-create per kind, ScheduleSet declarations, triage, stopping and misbehaving-schedule playbooks); stale recurring-runs cookbook rules rewritten.
- Benchmark-gate contributing docs aligned with the same-machine A/B contract; ADR cross-reference and numbering fixes.

## [0.29.0] - 2026-07-13

### Added

- Dispatch outbox retention and auditable purge (ADR-0059 delta 3): `dispatch_outbox` rows now expire automatically, riding the existing `prune_old_data` maintenance sweep — terminal-success rows (`delivered`/`acked`) after `LIONAGI_STUDIO_DISPATCH_RETENTION_SUCCESS_DAYS` (default 7 days), dead-lettered/expired rows after `LIONAGI_STUDIO_DISPATCH_RETENTION_DEAD_LETTER_DAYS` (default 30 days); `pending`/`delivering` rows are never eligible for the automatic sweep. `li dispatch purge` now writes an `admin_events` audit row on every delete (single-row and bulk) and gains bulk criteria: `li dispatch purge --status STATUS [--before EPOCH] [--dry-run]`, requiring an id or explicit criteria so a bare invocation cannot mass-delete. An explicit `--status` is honored exactly as given, including `pending`/`delivering` (naming an in-flight status is deliberate operator intent); a bare `--before` with no `--status` defaults to terminal statuses only and never implicitly sweeps `pending`/`delivering` rows. `status_transitions` history for purged dispatch rows is preserved, not cascade-deleted. `deliver_due_dispatches` now tolerates a row being purged out from under it mid-scan (an operator purge racing the scheduler tick): that row is skipped and the rest of the due batch still delivers, instead of the whole tick aborting on `LookupError`.
- A directory-bundle plugin system (ADR-0088): a `plugin.yaml` manifest schema, filesystem discovery scoped to `.lionagi/plugins/`, a content-pinned trust model (sha256 over the manifest plus every declared capability file), a lazy two-stage activation registry (discovery is a data-only parse; bundle code is imported only on first actual use), and a `li plugin` CLI surface (`list` / `info` / `trust` / `enable` / `disable`). Four runtime consumers are wired end to end: a trusted, enabled plugin's agent profiles and playbooks resolve as `<plugin>/<name>` (bare-name resolution when unambiguous, with a shadow warning against a same-named local profile, and `li play list` now merging local + plugin playbook names), its provider modules are consulted on an `EndpointRegistry` match miss before falling back to the generic OpenAI-compatible endpoint, and its tools are consulted on an `ActionManager` tool-name miss. A plugin that shadows a built-in provider or tool name is now rejected outright with a named, explicit error rather than silently winning or losing the collision. Plugin discovery never fires on a bare `import lionagi`.
- A generic on-terminal callback layer for run-terminal events (ADR-0095/ADR-0060), plus `--notify` and a `notify.on_terminal` settings contract: `li agent`, flow/play runs, schedule runs, and Studio launches now all emit the same versioned `RunTerminalEnvelope` from the one guarded lifecycle transition every entity status write already funnels through, instead of each CLI command needing its own notification plumbing. `notify.on_terminal` is authorable as a shell command string (no-shell, `shlex`-split) or a mapping (`{enabled, adapter: {kind: exec|python}, filter}`), resolved per-run override > project settings > global settings > disabled, and never raises on malformed settings. A `terminal_deliveries` reconciliation ledger gives consumers that need a durable "have I seen this terminal event yet" query an idempotent-ack alternative to the fire-and-forget in-process push.
- Team-lifecycle orchestration primitives: a code-level done/finished signal (`li team send --kind done|finished`, or the messenger tool's bound actions) that never depends on an LLM formatting JSON correctly, wakeup rounds that inject one bounded follow-up round of operations for workers with unread mail once every live worker has signaled done (capped by `--team-max-rounds`, default 2), and a pure `compute_quiescence` predicate declaring a run settled once every worker is done and no unread mail remains. Team mode also gains in-process messaging: API-model worker branches share an `Exchange` and get a bound `LionMessenger` tool (send/receive) at creation, so peers on the same run can message each other without round-tripping through the file-based team channel; CLI-driven workers keep using that file channel unchanged.
- A unified lifecycle transition service (ADR-0058, phases 1-2): `StateDB.update_status()` and `transitions.transition()` now delegate their guarded read/CAS/edge-validation/history-append algorithm to one shared service (SQLite `BEGIN IMMEDIATE` / PostgreSQL `FOR UPDATE`) backed by a self-validating policy registry covering all seven lifecycle-bearing entity types (session, invocation, show, play, team, schedule_run, dispatch), instead of two independently-drifting implementations of the same guarantee.
- Interoperable external hooks (ADR-0048): tool events now route through the `ActionManager.invoke` chokepoint — `add_tool_pre_hook`/`add_tool_post_hook` run outermost around every tool call the manager mediates (plain function tools, `Tool` objects, and MCP-discovered tools alike), implementing the allow/deny/ask/rewrite decision vocabulary with deny/ask/unrecognized all failing closed. `USER_PROMPT_SUBMIT` joins `TOOL_PRE` as the second blocking hook point, gated by a tri-state turn-origin token that guarantees it fires exactly once per user-originated turn no matter how many internal chat/parse/ReAct calls that turn triggers underneath.
- Studio scheduler platform depth: a claim-time admission seam (ADR-0071 D3) rejects a job over its per-concurrency-key waiter cap or whose declared max duration exceeds the worker's lease TTL, with a submit-time fast-fail path (`AdmissionRejectedError`) mirroring the authoritative claim-time gate; an allow-listed `command` action kind runs templated argv through a re-validated allow-list immediately before spawn (no intervening await can smuggle a revoked command through); a stable execution root now persists per schedule; a nullable `resume_packet` JSON column on `schedule_runs` carries resumable-run metadata; GitHub triggers now expose `head_repo`/`head_repo_is_fork`/`is_same_repo` with a `same_repo_only` filter (fail-closed on a missing/null head repo) and self-report poller health (healthy-age and consecutive-401 count); and per-run coordination telemetry (signals emitted/received/acted-on, plus a files-read overlap indicator) is surfaced in `li monitor` and the run-wait one-liner.
- Opt-in agent-profile role wiring with fail-closed policy binding: a profile's frontmatter `role` key (never defaulted from the profile name) routes `li agent -a <profile>` through `AgentSpec.coding()`'s policy-rendering path, and a role that resolves but has no entry in the active policy pack now raises instead of silently rendering an unconstrained policy block. `AgentSpec.mcp_servers`/`mcp_config_path` are now forwarded into the `claude_code` CLI provider's own per-turn MCP request (previously they only reached `branch.acts`, which CLI providers never consult); `codex`/`gemini_code` legs log a warning and no-op since neither request model carries an MCP field yet.
- A nudge engine with declarative JIT guidance rules and model-operated context-management activation, giving agent runs a rule-based post-hook plane for firing bounded, capped guidance messages (once/cooldown semantics) in response to tool results, independent of any single feature's own hook.
- A pre-turn `ContextProvider` injection seam (ADR-0100): an ordered provider registry on `Branch` renders into the system-guidance fold ahead of chat/run calls, with per-turn budget enforcement (lowest-priority providers dropped first) and full failure containment (a provider exception is reported, never raised, and injected text never enters the durable message record). `KhiveInjectionProvider` implements it against a live khive daemon over the existing MCP transport: it issues a `memory.recall` (+ optional `knowledge.compose`) built from the turn's own rendered instruction and the branch's declared name/role, emits `brain.auto_feedback` in the same round-trip, and an opt-in post-turn writeback hook FIFO-pairs tool errors with their resolving response into a capped, low-provenance `memory.remember`.
- A server-side Studio approval ledger (`approvals` table, CAS `pending -> granted/denied -> consumed/expired`, 5-minute lazy expiry, single-use params-hash matching) with a `/api/approvals/*` route surface; grant/deny routes structurally refuse an operator/service-principal bearer, so an automated driver can never self-approve its own proposed action through the human confirm path. An append-only `approval_evidence` table hash-chains every lifecycle event (`chain_hash = sha256(content_hash + previous_hash)`) with an optional HMAC-signed variant (`LIONAGI_STUDIO_EVIDENCE_HMAC_KEY`) and a `GET /api/approvals/evidence/verify` endpoint that replays and validates the chain.
- A durable task-queue substrate for Studio: `schedule_runs` is generalized into a shared task entity (nullable `schedule_id` for ad-hoc task applications, a widened lifecycle-status set, and queue/lease/concurrency columns), a submit surface writes durable queued rows, and a `workers` registry with a declarative capability-class map (eligibility/serialization/affinity) drives capability-aware claiming with bounded-lease recovery — replacing the prior capability-free-only worker exclusion.
- `lionbench`: a harvested-PR benchmark harness with pluggable agent adapters, a cross-repo instance index (lionagi in-repo source plus lattice bench data pinned at merge commit), M0/M1/M2 arm configs with khive-namespace pinning for injection-enabled arms (so a benchmark run can never contaminate the live posterior store), and additional harvested Python-framework instances. The shared cost meter also gained a fourth pricing dimension for cache-write tokens (previously mispriced into the cache-read bucket or dropped entirely) and launch pricing rows for the GPT-5.6 model tiers.
- Studio scheduler signal bus: typed run/schedule lifecycle signals with per-handler predicates and committed-write minting (a failing predicate can't starve sibling handlers; ordinary handler failures aggregate into an `ExceptionGroup` while cancellation still propagates). A companion casts help-signal escalation protocol adds an urgency-typed (`fyi`/`blocked`) escalation request, with `fyi` routed to a non-terminal notify lane and only `blocked` reaching the terminal escalated lane; the messenger tool gains a fire-and-continue `help` action.
- Studio: file references in rendered agent messages (markdown links and bare inline-code filenames pointing at a known run file) now resolve to clickable in-Studio artifact links, backed by a read-only file-serving endpoint hardened against traversal, symlink escape, and protected filenames.
- MCP tool registration now refuses, at registration time, any discovered/configured tool whose name, description, or input schema exposes a caller-controlled command/process/script executor — across discovery descriptors, raw config dicts, prebuilt `Tool` objects, and the metadata-free `tool_names` shortcut — with no configuration opt-out.
- Model-aware codex reasoning-effort tiers (`max`/`ultra`); `li stats runs`, a read-only aggregate reporting subcommand over the runs substrate (`--since`, `--group-by`, `--json`); and a `bypass` agent-profile frontmatter field (mirroring the existing `yolo` field) so a codex profile can opt into bypass without passing the CLI flag on every invocation.

### Changed

- `AgentSpec.coding(secure=True)`'s built-in guards (`guard_destructive`, `guard_paths`) now register in the same `security_pre` bucket as an explicit `PermissionPolicy`, so they get the same security -> user -> security recheck: a user pre-hook that rewrites a command or path argument into a destructive/out-of-workspace one after the guard already passed is now denied, where it previously slipped through unrechecked. Every security control evaluation (`PermissionPolicy`, the built-in guards, and the session gate) is now expressed as one immutable `GateResult` (`lionagi.agent.gate`); an evaluator that raises unexpectedly now produces a recorded, fail-closed deny instead of an uncaught exception.

### Deprecated

- `Step.request_operative`'s ignored-parameter warning (`parse_kwargs`, `exclude_fields`, `field_descriptions`, `config_dict`, `doc`, `new_model_name`, `parameter_fields`, `request_params`) now names v0.29.0 as the removal target, replacing a stale v0.21.0 promise.
- The free `lionagi.protocols.messages.create_message` function (also exported as `lionagi.create_message`) now emits a `DeprecationWarning` at call time; use `MessageManager.create_message` instead. Behavior and signature are unchanged.
- `lionagi.ln.to_uuid` now emits a `DeprecationWarning` at call time. It is not equivalent to `lionagi.protocols.ids.to_uuid` or `lionagi.protocols.ids.canonical_id`; use `lionagi.protocols.ids.to_uuid` for raw UUID/string values and `lionagi.protocols.ids.canonical_id` for generic Observable-like objects.
- `lionagi.cli._runs.teardown_orchestration_persist` is now an async wrapper that emits a `DeprecationWarning` and delegates unchanged to `teardown_persist`; use `teardown_persist` instead.
- `lionagi.cli.orchestrate._common.TEAM_WORKER_SYSTEM` is deprecated; use `TEAM_COORD_SECTION` appended to a worker's own system prompt instead.
- `lionagi.operations.select.select.select` now emits a `DeprecationWarning` at call time; use `Branch.operate()` with an explicit caller-owned response model instead. Behavior and signature are unchanged; `select_v1` remains undeprecated for internal use.

### Removed

- Studio's operator panel and its abandoned Designer page (`routes/designer.tsx`, `WorkflowDesigner`, and the nav/command/rail entries and dead i18n keys pointing at them) have been removed; the shared flow-canvas editor those pages used is still reachable (and unaffected) from the Library page's inline workflow viewer.
- Internal dead code: the AST filesystem-scan class registry (an import-time `os.walk` + `ast.parse` over `protocols/{generic,graph,messages}`) is gone in favor of a direct registry lookup with a dotted-path-import fallback, and the unused `can_transition` lifecycle helper has been dropped.

### Fixed

- `guard_paths()` now delegates workspace containment to the canonical `lionagi.libs.path_safety.resolve_workspace_path` helper instead of its own parent-walk check: a direct symlink under an allowed root is refused before it is followed (even when its target is inside the workspace), an intermediate directory symlink that resolves outside the workspace is denied on containment, and a fixed set of protected basenames (`.env`, `.netrc`, SSH private keys, `.htpasswd`) is denied even when the caller supplies no `denied_paths`. This closes a gap where only caller-supplied deny rules were enforced and symlink escapes were not checked at all. Multi-root and custom `denied_paths` composition, the `guard_paths()` signature, and deny-only behavior when no `allowed_paths` are configured are unchanged.
- The same canonical path-safety containment is now applied uniformly to `create_path`, sandbox inputs, and artifact file references — closing the same class of symlink-escape and traversal gap on surfaces outside `guard_paths()` itself.
- Run-terminal notification reliability: terminal notify now fires even when invocation finalize raises, instead of being skipped; a worker-liveness watchdog now fails a flow loudly instead of hanging it indefinitely behind a zombied worker process.
- Team-lifecycle correctness: round-2 wakeup operations now carry proper attribution and thread context, the team-mode coordination prompt is reconciled with the actual delivery channel, and a stopped `Exchange.run()` now raises instead of silently no-op'ing.
- Hook-chokepoint correctness: the `USER_PROMPT_SUBMIT` guard now runs before context-provider side effects fire (a rejected prompt leaves no persisted instruction and no provider side effects), a tool post-hook's reason notes are surfaced instead of discarded, a tool-pre-hook denial is now captured as a `FAILED` event with post-hooks skipped during cancellation, and preprocessor-added keys survive post-preprocessor revalidation instead of being dropped.
- State and scheduler reliability: `dispatched_at` is backfilled for pre-existing running `schedule_runs` rows, chain-child rows are excluded from `schedule_run_exists_since`, the working GitHub poll token is now cached instead of shelling out to `gh` on every tick, `list_schedules` N+1 queries are batched, `branches.status` is finalized at teardown via the `BRANCH_END` hook, the WAL is checkpointed before a rebuild backup with a hardened `transition()` column allowlist, and schedule occurrence recording/recovery-scan/reaping is now atomic.
- Sandbox worktree safety: `create_sandbox` now records the base branch's commit SHA at creation time; `sandbox_diff` no longer stages anything or otherwise mutates the worktree index while computing a diff; `sandbox_merge` refuses to run against a detached HEAD or a `repo_root` not checked out on the session's recorded base branch, and refuses to merge into a protected branch name (`main`, `master`, `release*`) without an explicit `allow_protected=True`; `sandbox_discard` only marks a session inactive once both the worktree removal and branch deletion actually succeed.
- Branch snapshots (both the pre-stream and post-turn writers) are now written atomically via a sibling temp file plus `os.replace()`, so a process kill mid-write leaves the prior complete snapshot intact instead of a torn, unparseable one that made the branch unresumable.
- Telemetry and provider-failure reliability: token/cost capture is now wired for the `claude_code` and `codex` CLI paths (previously only `gemini-cli` re-surfaced real usage, so `total_cost_usd` silently read `0.0` for every other CLI session); provider failures are now classified into retryable/non-retryable reason codes instead of one generic bucket; the OpenAI system-to-developer role rewrite is now gated by model family; and custom provider calls route through the native retry path.
- Orchestration and CLI planning fixes: `flow.py`'s `plan()` now enforces its `max_tasks` constraint with a backstop raise (an over-limit plan previously escaped as a bare, uncaught `ValueError` instead of the CLI's normal `FlowPlanError` exit path) and the planner prompt now explicitly maximizes DAG width instead of collapsing into a near-linear chain; a reactive flow resume can now replay reactively spawned nodes; a reactively spawned node's `spawn-N` id is now stamped at construction time (previously minted post-run by completion order, so an unrelated sibling could "become" spawn-1) and told its own required artifact directory before it runs; per-role mode allowlists now surface correctly in the planner's mode roster instead of silently dropping at execution; tool docstrings no longer drop operational content meant for the LLM; `li agent` fails fast on a nonexistent `--cwd` before spawning; and the plain-profile system prompt reapplies correctly on resume/continue.
- Studio run and session observability: `NodeEscalated` now routes as a non-terminal notify (not a terminal state); truncated run-file reads correctly distinguish a boundary-split UTF-8 character from binary content; the fleet run-detail execution graph falls through gracefully on an edgeless graph with a more compact MiniMap; run-DAG edges are transitively reduced with honest node status; fleet page legibility is improved (day-scale durations, labeled counts, tool-row output previews); and session message polling no longer binds every progression id as its own SQL bind variable.
- Studio frontend resilience: stale JS chunks are excluded from the SPA rewrite and the page reloads once on a chunk-load failure; a hosted API base is now injected on Vercel builds so the local-first SPA still works; a wrong-app-on-port condition is now distinguished from an unreachable daemon; and chat nodes now apply `config.model` and reject bare model strings instead of silently misapplying configuration.
- Message and action rendering correctness: the per-message render cache is now bypassed for content holding untracked-mutable objects, and multi-turn result-chunk deltas are summed instead of overwriting each other.
- `soupsieve` bumped from 2.8.3 to 2.8.4, addressing published ReDoS and memory-exhaustion advisories.

### Performance

- Flow execution hot path: adjacency edge lookups, a predecessor cache (moved onto `Graph` itself), and an `alcall` fast path speed up DAG execution; an identity-keyed cache for `Operative` model types avoids rebuilding structurally-identical response models on repeated calls.
- Messaging and state hot path: a revision-keyed per-message render cache avoids re-rendering unchanged prepared history; live message persistence is now bundled into a single transaction instead of one write per message; and a session's action-message stats query now forces a primary-key probe instead of a slower scan.
- CLI and service startup: the command registry and `lionagi.state` export are now lazy-loaded, and `EndpointConfig` kwarg validation no longer rebuilds its JSON schema on every call.

## [0.28.0] - 2026-07-08

### Added

- `lionagi.operations.lndl_middle` — an LNDL seam `Middle`, importable from the package itself (`from lionagi.operations.lndl_middle import lndl_middle, build_lndl_middle, DEFAULT_ROUND_BUDGET`): `lndl_middle` (ready to use) and `build_lndl_middle(round_budget=3)` (custom round budget). Opt in per call with `branch.operate(instruction=..., middle=lndl_middle)`; advances one LNDL round per inner chat call, renders the target model's field names into round-1 guidance (native `response_format` is stripped from the per-round chat call, so the model is told what to fill via an LNDL `Specs:` line instead), bridges `<lact>` calls through the branch's normal `act()` path (existing permission policies and hooks apply unchanged), and classifies each round into a `RoundOutcome` (`Success`, `Continue`, `Retry`, `Exhausted`) to drive repair — a parse/assemble/validation failure re-prompts the model with the typed error instead of surfacing a raw traceback. Round-budget exhaustion raises `LNDLError` rather than returning a raw error string or `None`.
- `lionagi.lndl.build_action_call` — parses a lact node's call text into an `ActionCall` placeholder; factored out of `assembler._alias_value` so callers (like the new LNDL middle) can build placeholders for lacts with no `OUT{}` to gate against yet.
- Studio scheduler — metric threshold alerts: a schedule carrying a `threshold_config` (`{"metric": "failed_sessions" | "total_cost_usd" | "p95_latency_ms", "op": "gt" | "gte", "value": N, "window_minutes": N}`) evaluates the metric on each tick of its own cron/interval cadence and only fires its action when the threshold is breached, with a cooldown of `window_minutes` so a sustained breach alerts once per window instead of every tick. Authorable via `li schedule create --threshold-config '<json>'`.
- Studio scheduler — per-schedule token/spend budgets (`--max-cost-usd`, `--max-tokens`) and a daemon-wide global concurrent-fire cap, so scheduled work cannot exhaust budget or overwhelm the host.
- Studio scheduler — GitHub triggers are now authorable directly from `li schedule create --trigger-type github --github-repo OWNER/NAME --github-filter '<json>'`, fire once per GitHub event (not once per poll), support a `pr_merged` mode that dispatches on merge, and filter on `draft` state; `head_sha` and `draft` are emitted on each event.
- Studio workflows — `WorkflowDef`s compile and run on `Session.flow`, emit per-node lifecycle signals for live run observability, carry many-to-many run tags with tag filtering, support condition authoring on workflow edges in the designer, and split `playbook` into its own library kind alongside built-in playbook templates surfaced on the Workflows page.
- Studio UI — a three-question Mission Control overview, schedules table and card views, and internationalization covering the top-16 world languages with RTL support.
- `EngineResult` and a budget-degrade contract for engines, so a run that exhausts its budget degrades to a typed result instead of a bare failure.
- Reactive flows surface dropped `SpawnRequest`s in the flow result for observability instead of discarding them silently.
- `li agent --context-from` for cross-agent context handoff, and `li studio` frontend modes (`--web` hosted default, `--docker`, `--no-frontend`).

### Changed

- `lionagi.lndl.assembler.assemble()` now raises `MissingLvarError` when `OUT{}` references an alias that's declared nowhere (previously the field was silently dropped from the assembled dict); an alias executed in an earlier round now resolves via `action_results` without redeclaration, so a later round's `OUT{}` can reference it directly.
- `lionagi.lndl.assembler.assemble()` now raises `MissingFieldError` when the target model has required fields absent from `OUT{}`, rather than deferring the failure to a downstream `pydantic.ValidationError` with no LNDL-level context.
- Studio run and verdict state derivation is unified on a single code path (the standalone verdict sniffer is gone), so run status and verdict are reported consistently across the run list, run detail, and the run DAG.

### Deprecated

- `li studio --no-docker` — the Docker frontend is now selected explicitly with `--docker`; the hosted `--web` frontend is the default.

### Removed

- `lionagi.lndl.MissingOutBlockError` and `lionagi.lndl.AmbiguousMatchError` — retired, unused error classes. A response with no `OUT{}` block is classified as `Continue` (the model is still thinking), not an error; ambiguous-match scoring was never wired to a real assembly path.
- A sweep of internal dead code with no public surface: a deprecated `protocols` structure re-export shim, the unused `AccessError` and hook `registered_handlers`, three unused CLI helpers, `providers/config.py`, the studio `status_mapping.py` and a runs read-path adapter, and a dead state `persist.py` module with its legacy reason-code resolver.

### Fixed

- Studio scheduler GitHub triggers no longer collapse a burst of merged PRs into a single fire or lose events behind pagination: polling returns structured per-event items, dispatches each exactly once, advances its cursor only past events it actually dispatched, and bounds merged-PR pagination so the cursor can never move past an unfetched merge (no permanent skips, no duplicate reviews). A deleted action working directory now fails the run with a clear reason instead of a generic spawn error. A GitHub `401` (typically a `GITHUB_TOKEN` that was valid at daemon launch but has since expired) now falls through to a fresh `gh`-CLI token and retries once, instead of pinning the poller to the dead credential and going silently blind on every subsequent poll; a 401 that survives the retry logs at ERROR.
- Studio run and session observability corrections: run-health and status misreporting fixed across the app, phantom `failed`/terminal classification gated behind a liveness-and-staleness check, stale in-flight play rows and null-status rows reaped to a terminal state on runner death (honoring the recorded pid and a staleness grace), engine sub-agent branches and chat-node turns persisted, and run-DAG edges rendered from `depends_on`/`parent_id`.
- Studio run and session detail read-paths are paginated with corrected message and action aggregates; long message lists are windowed and no longer flash on update.
- Studio frontend clears a misleading error when a static SPA rewrite masks a missing API base, and ships a frontend backlog cluster of redirect, API-base, pulse, overflow-accessibility, and calendar fixes.
- State and scheduler terminal-status-integrity floor: a cluster of terminal-transition correctness issues resolved so a terminal status is authoritative and cannot be silently overwritten.
- `li agent` resolves a bare model name to its provider from settings and surfaces total sub-agent failure instead of reporting a false success; `li agent --resume` and auto-resume no longer race the terminal-status guard.
- The NLIP provider's retries route through `retry_with_backoff` (the two retry loops are deduplicated), and reactive `Pattern.load` errors list the valid roles and modes instead of failing opaquely.
- Path-traversal checks across the codebase are consolidated onto a single `has_traversal` helper.

## [0.27.2] - 2026-07-02

### Added

- `SESSION_START`, `SESSION_END`, and `BRANCH_CREATE` hook emissions wired in `lionagi/cli/_runs.py`. The built-in handlers in `lionagi.hooks.builtins` (`persist_session_start`, `persist_session_end`, `persist_branch_provenance`) are now called at the correct lifecycle moments. Both `persist_session_start` and `persist_session_end` guard against double-fire: a second emit for an already-started or already-terminal session is a no-op and does not insert a duplicate `status_transitions` row.
- `log_tool_call` in `lionagi.agent.hooks` and `lionagi.hooks.builtins` — canonical name for the tool-call observability post-hook, replacing `log_tool_use`. Also name-addressable via `lionagi.hooks.loader` registry as `"log_tool_call"`.
- `lionagi.testing` is now documented as a supported public surface. Register `lionagi.testing.pytest_plugin` in your `pytest_plugins` to get the bundled fixtures.
- `StateDB` is now backend-pluggable on a single SQLAlchemy-Core implementation: the default embedded SQLite backend needs no configuration, and an optional PostgreSQL backend is available via `pip install lionagi[postgres]` with a `postgresql+asyncpg://…` URL.
- `li agent` gains `--prompt TEXT` and `--prompt-file PATH` (`-` reads stdin) for scripted callers, alongside the existing positional prompt.

### Changed

- The Gemini CLI provider now targets Antigravity (`agy`), Google's successor to the standalone Gemini CLI, via its headless JSON print mode. Streaming persistence reaches parity with the codex and claude CLI providers: the conversation id is captured as the session id (enabling native resume) and usage, turn count, and duration are recorded.
- Default Gemini models track the newest families served by `agy`: `gemini-3.5-flash` (default) and `gemini-3.1-pro`. Legacy preview names remain aliases.
- The bare `sonnet` model alias now resolves to `claude-sonnet-5`.
- `li agent` argument parsing now accepts flags before the prompt (for example `li agent codex/model --effort high "prompt"`); previously a flag ahead of the prompt raised an "unrecognized arguments" error.
- `sqlalchemy[asyncio]>=2.0.0` is now a core dependency — the `StateDB` state layer (used by `li agent`, `li play`, and the lifecycle hooks) runs on SQLAlchemy-Core for both the SQLite and PostgreSQL backends. The `[postgres]` extra now carries only the PostgreSQL driver stack (`pydapter[postgres]`, `asyncpg`).
- `EndpointConfig` gains a `serialize_by_alias` flag (default `False`); the Exa and Firecrawl endpoints set it to `True`, removing six identical per-file `create_payload` overrides whose only purpose was alias-serialization.
- Provider endpoint files no longer resolve `api_key` individually; `EndpointMeta.create_config` reads the appropriate settings field automatically when `api_key_env` is declared on the provider config, removing 21 identical boilerplate blocks while preserving per-provider env-var names and the Ollama no-key path.
- Studio engine-runs service (`lionagi.studio.services.engine_runs`) now delegates to `StateDB.list_engine_runs` / `StateDB.get_engine_run` instead of duplicating raw SQL; fresh-DB empty-list behaviour is preserved by an upfront path-existence guard.
- The CLI, studio, and operations boundaries now raise typed `LionError` subclasses (`ConfigurationError`, `OperationError`, `ExecutionError`) instead of bare `ValueError`/`RuntimeError`. These subclasses also inherit from the corresponding builtin, so existing `except ValueError` / `except RuntimeError` handlers keep working.
- Studio services `engine_runs`, `sessions`, and `invocations` no longer import `fastapi.HTTPException` in their logic functions; not-found conditions raise `NotFoundError` (status 404) instead, and the `app`-level `LionError` exception handler translates domain errors to HTTP responses at the route edge.
- `lionagi.hooks.builtins` persistence handlers now share a single open `StateDB` connection per DB path (via `get_shared_db()`) instead of opening a fresh connection on every hook firing, eliminating the per-firing connect + pragma + schema-check cost.

### Deprecated

- `log_tool_use` in `lionagi.agent.hooks` and `lionagi.hooks.builtins` — use `log_tool_call` instead. Will be removed in a future minor release.
- `CLIEndpoint` in `lionagi.service.connections` — use `AgenticEndpoint` instead. The alias now emits `DeprecationWarning` at import. Will be removed in a future minor release.

### Removed

- The unused `lionagi.outcomes` package (dead code, never part of the public surface) has been removed.
- `request_fields` phantom param dropped from `MessageManager.create_instruction`, `create_message`, and `add_message` (was accepted but silently ignored); `parse_lndl_fuzzy` removed from `lndl.__all__` (Phase-2 feature, not yet shipped).
- Internal `_get_oai_config` alias in `lionagi.testing._legacy` removed (was never public; callers within the module now call `oai_chat_endpoint_config` directly).
- `LogManager`, `LogManagerConfig`, and `to_list_type` removed from the public `lionagi.protocols.types` surface (back-compat aliases and an internal Pile helper that inflated the curated re-export set); import them from their canonical modules `lionagi.protocols.generic.log` and `lionagi.protocols.generic.pile` instead.

### Fixed

- A degraded CLI termination (for example a timeout that arrives after a complete final message) no longer discards the delivered response or surfaces successful output as an error. `li agent` flushes already-streamed text into the transcript before raising, and the agy wrapper leads error chunks with the terminal status instead of impersonating the response as the error message.
- Python 3.14 compatibility: `FieldModel.annotated()` and `Spec` materialized `Annotated` types via the `Annotated.__class_getitem__` attribute, which 3.14 removed from typing special forms (raising `AttributeError: __class_getitem__`). Both now use canonical subscription `Annotated[tuple(args)]`, valid on 3.10–3.14.
- CI now tests every Python version in the matrix. A committed `.python-version` was overriding the matrix interpreter for `uv venv`/`uv sync`/`uv run`, so every leg silently ran on 3.10; the `test` job now sets `UV_PYTHON` to the matrix version.
- `ReactiveExecutor.execute()` / `execute_stream()` subscribe to the bus via the public `session.observer` property instead of the private `_observer` attribute, which is `None` until first accessed — reactive `SpawnRequest` events were liable to be silently dropped.
- `Engine.cancel_active()` now bounds task cleanup with a configurable `cancel_timeout_s` (default 30s): non-cooperative tasks that ignore cancellation are abandoned with a warning instead of hanging the run indefinitely.
- `li kill` recognizes shebang-launched console-script runs (where `argv[0]` is the Python interpreter and `argv[1]` is the `li` script path).
- `li agent --resume` fails loudly (non-zero exit) when a resume produces an empty stream — typically an expired session — instead of exiting `0` silently.
- Studio `PUT /engine-defs/{id}` returns `404` only when the definition is absent, not when the request body is empty (an empty patch is now a no-op that returns the existing definition).

## [0.27.1] - 2026-06-16

The studio desktop substrate (Vite SPA + Tauri 2 macOS shell), custom engine
definitions driven from the frontend, a hardened launch API, and the
`AgentConfig` removal — fourteen commits since v0.27.0.

### Added

- **Studio desktop substrate** — Vite SPA migration with single-process serving
  (#1430) and a Tauri 2 desktop shell for macOS (#1431).
- **Studio custom engines** — create, save, and launch custom engine definitions
  from the frontend (#1441).
- **Studio launch API** — `POST /api/launches` fires runs through the
  scheduler's hardened spawn path (#1434).
- **Casts catalog** — read-only catalog API and CLI (#1433).
- **Live run streaming** — persist engine-run signals for live Studio streaming
  (#1432).

### Changed

- **Python 3.14 compat** — bump pyupgrade to v3.21.2 (#1442).

### Fixed

- **CI diagnostics** — fail fast with the crashed test's name when an xdist
  worker dies (#1437).
- **Studio frontend** — restore Tailwind content paths after the Vite migration
  (#1435).

### Removed

- **`AgentConfig`** — the deprecated `lionagi.agent.config` module is removed
  (#1449). Use `AgentSpec` (`lionagi.agent.spec`) instead:
  `AgentSpec.compose(role, ...)` for the general case and
  `AgentSpec.coding(...)` for the coding preset. `create_agent()` now takes an
  `AgentSpec`. The `HooksMixin` and secure-guard wiring previously in
  `config.py` now live in `spec.py`.

### Docs

- Trim verbose docstrings and comments across the codebase and relocate
  load-bearing reference material to `docs/` (#1450, #1451, #1452).

## [0.27.0] - 2026-06-11

Phase C control center (engine runs, CLI coding presets, studio maintenance),
a studio lifecycle-signal layer with live Kanban/playfield views and en/zh
i18n, inline-flow scheduling, the ADR-0079..0082 orchestration substrate
cluster, and an eight-issue security/bug discovery sweep.

### Added

- **Phase C control center** — `li engine run` + `engine_runs` visibility
  (#1415); `li agent --preset coding` + `--form spec.yaml` (#1418);
  `POST /api/admin/maintenance` (vacuum / checkpoint / prune) with page
  wiring (#1417).
- **Scheduler inline flow** — `flow_yaml` schedule action kind runs an inline
  YAML flow (#1265).
- **Studio lifecycle & live views** — canonical lifecycle-signal contract +
  lane projection (#1396); SSE lifecycle-signal stream + run event log (#1403);
  self-healing session/invocation lifecycle reapers (#1260); Kanban lifecycle
  view over run status (#1268); cross-project live playfield page (#1266);
  action panel, filter counts, play-graph color/click/zoom + a11y perf
  baseline (#1258).
- **Internationalization** — next-intl pipeline with en/zh catalogs + locale
  switcher (#1401); page conversions for kanban/playfield/dashboard + nav
  keys (#1402).
- **Orchestration substrate cluster** — ADR-0079..0082 + routing slice (#1267).
- **Work system re-cut** — `WorkForm` + `Rule` / `RuleSet` (#1386).
- **Coding-agent feedback surface** — guidance + ruff diagnostics (#1400).
- **Class-registry test suite** (#1375).

### Changed

- **Engine layering** — extract `ChainRun` intermediate base + research
  per-stage repair (#1385).
- **Module relocation** — `protocols/structure` → `operations/schema` (#1378);
  consolidate `Operative` construction + document HookPoint dispatch (#1377);
  split CLI spec-validation and state-db into dedicated modules (#1376); dedup
  `CodingToolkit` schemas to the tools/file canon + add the missing open
  action (#1372).
- **CI** — serialize gh-pages deploys with a concurrency group (#1395).

### Fixed

- **Registry fallback** — `LION_CLASS_FILE_REGISTRY` fallback now actually
  loads classes via package-context import, with a package-boundary guard
  against path escape (#1422).
- **Provider / engine diagnostics** — typed provider errors + emission
  diagnostics surface CLI worker failures (#1419); export a partial report on
  budget/deadline cancellation (#1399); deadline watchdog, normalize-before-gate
  and CLI-aware emission repair (#1371); gate runs on workspace ground truth
  despite implementer emission failure (#1365); fan collected chain events to
  `on_event` once across engines (#1362); honor `backoff_factor` in retry
  (#1370).
- **CLI providers** — map gemini NDJSON tool payloads + assistant answer into
  session state (#1390); gemini-cli env trust, oauth model set, clearer
  endpoint errors (#1374); codex surfaces the top-level error message instead
  of an empty-dict `str()` (#1388).
- **Session** — emit run lifecycle signals from `Branch.run`, fix ReAct
  double-wrap, fix resume empty stream (#1373).

### Security

- **Studio** — startup warnings for unauthenticated mode + a bounded CORS
  method allowlist derived from the route table (#1423).
- **Scheduler hardening** — reject flag injection in
  `action_model` / `action_extra_args` (#1414); validate `github_repo` format
  before GitHub API URL construction (#1420).
- **Bash tool** — remove the `allow_shell` bypass to close CWE-284 (#1421).
- **Dependencies** — urllib3 2.6.3→2.7.0, authlib 1.7.0→1.7.2 (#1384);
  codecov-action 6→7 (#1368); actions/cache 4→5 (#1369).

## [0.26.18] - 2026-06-09

Engine layer expansion — hypothesis and coding engines with autonomy
protections (ADR-0077), the casts module-coherence pass (ADR-0078), a
15-PR bug/security sweep, and a codebase-wide trim/consolidation.

### Added

- **HypothesisEngine** — hypothesis-driven development engine (Chain shape):
  frame → question → evidence → analyze, with per-run chain export (JSON +
  markdown evidence files). (#1358)
- **CodingEngine** — gated plan/implement/test/fix loop with a ground-truth
  subprocess test runner (pass = exit code 0, never an LLM claim), judge-gated
  fix rounds, and a `to_hypothesis_seeds` bridge into HypothesisEngine. (#1358)
- **Engine autonomy protections** (ADR-0077) — run-level resource budgets,
  judge gates, emission repair/retry for weak models, per-stage model routing,
  generation caps. (#1358)

### Changed

- **Module coherence pass** (ADR-0078) — normative casts model (pattern /
  role / mode / profile are configuration; agent is a runtime concept):
  single capability-grant source via `AgentSpec.emits`; CLI orchestrator and
  casts-role workers route through `create_agent` (one construction stack);
  provider tables moved down to `service/providers.py` and path constants to
  `lionagi._paths` (no more upward imports into `cli`); `AgentConfig`
  deprecated by delegation onto Profile/AgentSpec; plane-distinct vocabulary
  (`outcomes.Finding` → `ReviewFinding`, `ReviewVerdict` → `ReviewOutcome`);
  curated `casts` public surface; `EngineEvent` forbids extra fields. (#1358)
- **Docstring/comment trim** across session, models, service, providers,
  adapters, cli, operations, state, studio, hooks, engines, casts, tools,
  libs, config. (#1340–#1344)
- **Utility consolidation** — shared path-safety, `_io`/`_subprocess`, and
  NDJSON/CLI subprocess primitives; `ln.concurrency` adoption; render
  consolidation; CLI lifecycle/concurrency primitives + `last_response`.
  (#1345, #1346, #1351–#1355)
- **CI** — coverage on one version, uv caching, perf-test gating. (#1349)

### Fixed

- **ModelParams global cache** cross-wired distinct types — dropped. (#1356)
- **Pile set ops** — `items=` kwarg and `dict_values` crash. (#1316)
- **`iModel(model=...)`** resolves default provider from settings. (#1317)
- **PyYAML as core dependency** — `lionagi.agent` imports on base install.
  (#1315)
- **Studio run detail** reads StateDB like the list endpoint (was silently
  null for post-migration runs). (#1358)
- **ReviewEngine** uses structured concurrency instead of `asyncio.gather`.
  (#1322)
- lndl bool coercion (#1320), `CommonMeta` key-presence validation (#1325),
  `fuzzy_match_keys` Sequence handling (#1318), StateDB orjson serialization
  (#1326), `guard_destructive` default hook in coding presets (#1324), ruff
  format gate stragglers (#1314).

### Security

- **Studio API auth** — `GET /api/invocations` and `/api/sessions` gated
  behind bearer token. (#1319)
- **Docker symlink mounts** constrained to an allowlist. (#1323)
- **SSRF guard** — local-address allowlist for Ollama loopback endpoints.
  (#1327)
- **Credential redaction** across all URL schemes and nested dict details.
  (#1321)
- **Agentic-CLI path grants** validated against repo containment. (#1328)

## [0.26.17] - 2026-06-07

Security-hardening pass: fail-closed boundaries across MCP transports, file/exec
paths, and CLI providers, plus SSRF and credential-leak guards — alongside
the #1257 bug sweep.

### Security

- **Fail-closed MCP transports** — full inline MCP transport now fingerprinted
  into the policy key (closes a trust-leak where differing transports could share
  a policy entry); MCP transports fail closed under threaded access, with
  rate-limit deferral and processor-join fixes. (#1285, #1279)
- **Image-URL SSRF guard** — outbound image-URL fetches are validated and
  message construction hardened. (#1280)
- **Fail-closed path/exec boundaries** — tool path and exec boundaries reject on
  ambiguity instead of proceeding. (#1281)
- **CLI provider validation** — async correctness fixes plus fail-closed CLI path
  validation. (#1278)
- **Auth gating + credential redaction** — agent auth gating, spawn-constraint
  enforcement, and credential redaction across adapters/models. (#1282)
- **Artifact auth + input validation** — status-history integrity, artifact
  authorization, and input validation across state/cli/studio. (#1283)
- **Dependabot** — resolved 6 dependency vulnerabilities. (#1274)

### Fixed

- **Bug sweep** — pi-CLI parser events, SIGINT reason code, `li kill`
  PID-identity guard against recycled PIDs, lndl export. (#1257)
- **`os.killpg` on non-Unix** — guarded for platforms without process groups.
  (#1286)

### Changed

- **`lionagi/` ruff gate enabled** plus Studio UI alignment. (#1284)
- Ruff format + mechanical lint cleanup, no behavior change. (#1277)

### Docs

- README CLI section, ADR taxonomy, deprecation purge, migration-guide extract,
  DeepWiki integration. (#1259)
- Forbid internal audit/review references in committed code comments. (#1287)
- Align AGENT.md + CONTRIBUTING.md with actual tooling. (#1275)

## [0.26.16] - 2026-06-06

### Fixed

- **Codex silent failures** — `turn.failed`/`error` events were swallowed;
  now yield `StreamChunk(type="error")`. (#1272)
- **Codex `fast_mode`** — `service_tier=flex` → `service_tier=fast`. (#1272)

### Changed

- **Unified CLI provider types** — remove `ClaudeChunk`/`CodexChunk` and
  `ClaudeSession`/`CodexSession`; shared `CLISession` + `StreamChunk`
  passthrough. −255 lines. (#1272)

## [0.26.15] - 2026-06-02

Reactive orchestration, domain engines, observer-as-hook-transport.

### Added

- **Reactive self-expanding flow** — `SpawnRequest` injects nodes into a
  running DAG; CLI rewired onto casts + emissions.
- **Domain engines** (ADR-0075) — `PlanningEngine`, `ResearchEngine`,
  `ReviewEngine`; `li o flow` routes through `run_dag`.
- **Observer-as-hook transport** (ADR-0076) — emission/control/lifecycle
  extracted to `_observe.py`; API-model agents drive the bus.
- **Hook bus persistence** (ADR-0023b), pre-invoke governance gate,
  `li o flow --workers`, compositional filter DSL.
- **SWE-bench harness** — real instances, deterministic oracle, blind
  judge, per-dollar verdict.
- **Daytona sandbox** — isolated containers + context tool + tool guidance.

### Fixed

- **Roled agents lost tool-use** — `with_updates` dropped response schema.
- **Studio show-detail 404** in Docker + stale frontend build.
- **Daytona shell injection** — cwd now shell-quoted.
- **Codex `skip_git_repo_check`** defaulted to `True`.

## [0.26.14] - 2026-05-30

### Fixed

- **Dockerfile CMD target** — Docker image CMD still referenced the old
  `apps.studio.server.app:app` after the backend moved to `lionagi/studio/`
  in v0.26.13. Updated to `lionagi.studio.app:app`. Also added
  `MARKETPLACE_MANIFEST` fallback for pip-installed environments.
- **Dropped `[nlip]` optional dep group** — removed from pyproject.toml;
  users who need nlip install `ag2[nlip]` directly. Starlette pinned
  `>=0.46.2,<1.0` for FastAPI 0.115 compat.

## [0.26.13] - 2026-05-30

Universal AgentSpec, inline emission contracts, loop control, Studio in-wheel, and a large CLI/Studio bug-fix sweep.

### Added

- **Inline-Python roles/modes + emission contracts** — roles and modes are now a
  closed, built-in set defined in Python (`casts/roles/*.py`, `casts/roles/modes/*.py`),
  replacing the `.md` files and the string-keyed `ROLE_CAPABILITIES` dict. Each
  `Role` co-locates its emission contract (`emits`) with a 22-model emission
  ontology in `casts/emission.py`. Bad references are import errors, not silent
  `None`. (#1224)
- **Universal AgentSpec** — `AgentSpec` replaces `AgentConfig` as the primary
  agent creation surface. Composes `Profile` (frozen `Role + tuple[Mode]` with
  mode conflict detection) + model/tools/permissions/pack/emission grant.
  `from_legacy()` bridge preserves backward compatibility. Pack policy block
  rendered into system prompt. (#1227, closes #1212, #1213)
- **Loop control** — `LoopDirective` enum (CONTINUE/CANCEL/BREAK),
  `Branch.control()`/`poll_control()` one-shot API, `_check_control` seam in
  the `run()` stream loop. Observers can cleanly stop a running stream. (#1226)
- **`li schedule` CLI** — `li schedule list/get/create/enable/disable/trigger/
  delete/runs` wired to Studio REST API. Stdlib `urllib` only — no new deps.
  (#1218, closes #1165)
- **`li play` heartbeat/watchdog** — per-op heartbeat every 60s so flow.log
  never goes silent; 10-min idle stall warning; smart staleness for
  `li kill --all-stale` (child-derived sweep for plays/shows). (#1217,
  closes #1150, #1144)
- **`li play --help` common flags** — shows `--bypass`, `--team-mode`,
  `--timeout`, `--save`, `--cwd`, `--effort`, `--yolo`. (#1218, closes #1194)
- **Observe-by-role** — `RoleFilter` and `role=` keyword on
  `SessionObserver.observe`/`Session.observe`; subscribe to "anything emitted by
  role X" without enumerating types. `Signal.emitter_role` field. (#1219,
  closes #1208)

### Changed

- **Studio backend moved into `lionagi/studio/`** — ships with the Python wheel;
  `pip install lionagi[studio]` now includes the backend. `li studio` uvicorn
  target updated. Frontend stays in `apps/studio/`. (#1228, supersedes #1201)
- **Non-blocking observer dispatch** — `_emit_message_signal` scheduled as
  background `asyncio.Task`; all tasks drained in `finally`. Async handlers in
  `observer.emit()` run concurrently via `ln.gather` (structured concurrency)
  instead of serially. (#1219, closes #1214)
- **CLI orchestration wiring** — `FlowAgent` gains `modes`/`permissions`;
  planner roster built from casts ontology; plan validation for unknown
  roles/modes/permission presets; permission translation for claude_code
  provider. (#1227)
- **Dropped `[nlip]` optional dependency group** — `ag2[nlip]` removed from
  optional deps and `[sandbox]`; users who need nlip install `ag2[nlip]`
  directly. Starlette pinned `>=0.46.2,<1.0`. (#1218, closes #1133)

### Fixed

- **Codex stdin hang** — both codex and claude_code subprocess providers now
  redirect `stdin` to `DEVNULL`, preventing fd contention when multiple agents
  run concurrently. (#1216, closes #1158)
- **`--bypass` silently ignored** — `bypass=True` now injects provider-specific
  kwargs (codex: `bypass_approvals`; claude: `permission_mode`). (#1216,
  closes #1158)
- **Timeout discards partial output** — `_extract_partial_output()` preserves
  the last assistant message on hard timeout. (#1216, closes #1152)
- **Progress heartbeat** — 60s heartbeat when `--timeout` is set. (#1216,
  closes #1154)
- **`response_format` serialization** — `InstructionContent.to_dict` now
  includes `response_format` when it's a plain dict. (#1219, closes #1160)
- **Studio API_BASE 404** — `resolveApiBase()` fallback changed from `""` to
  `http://localhost:8765`. Fixes empty playbooks/skills pages. (#1220,
  closes #1215, #1157, #1156)
- **Studio MODEL column** — runs table cell count matched to header; Model
  column now renders. (#1220, closes #1167)
- **Studio dashboard staleness** — stale card hint corrected; show-status synced
  from filesystem; orphaned Health column removed; Projects breadcrumb and
  favicon fixed. (#1221, closes #1162, #1161, #1176, #1168)
- **`li monitor` type filter** — `--type play` now queries sessions with
  `invocation_kind='play'`; AGENTS column shows actual branch count;
  play↔monitor correlation via pre-generated UUID. (#1223, closes #1192,
  #1193, #1191)
- **Studio cwd** — `li studio` works from any directory (superseded by
  in-wheel move). (#1218, closes #1201)
- **Codex `service_tier`** — changed from `priority` (unsupported, caused
  hangs) to `flex`.

## [0.26.12] - 2026-05-29

Reactive capability bus + casts Role/Mode composition.

### Added

- **Reactive capability bus** (ADR-0072) — an agent's turn becomes an
  observable, typed event stream. A *capability* is a named, typed
  structured-output field an agent may emit inline as a fenced ```json block in
  its ordinary text; a `SessionObserver` dispatches each to handlers in real
  time, mid-run, without a dedicated emit tool. Built on lionagi's own
  primitives (`Element`/`Pile`/`Flow`/`Observer`). (#1204, #1206, #1207)
  - `Signal` / `StructuredOutput` envelopes, plus run-lifecycle
    `RunStart` / `RunEnd` / `RunFailed` signals.
  - **Filter DSL** (`lionagi.ln.types`): `TypeFilter`, `SpecFilter`,
    `FieldRef` (via `Spec.q`), composable with `& | ~`. Subscribe by type
    (`session.observe(Finding)`) or by named-field value
    (`session.observe(flower.q == "rose")`).
  - `branch.grant_capabilities(operable)` opts a branch into per-message
    emission and injects a schema-derived instruction block; the legality rule
    is `set(keys) ⊆ grant`, with over-grant attempts surfaced as an observable
    `CapabilityViolation`. `response_format` (strict final parse) and
    capabilities (per-message emission) remain orthogonal knobs.
- **Casts Role/Mode pattern** — a thin `Pattern` dataclass with a dense
  built-in role roster and a default operational pack; `AgentConfig` composes
  `role` + `modes` into the system prompt. (#1200, #1202, #1205)
- **`Structure` / `JsonStructure`** (`protocols/structure/`) — composable
  schema builders wrapping `Operable`, handling both `BaseModel` and `dict`
  response formats as first-class citizens. Wired through `ChatParam` /
  `ParseParam`; `communicate()` and `run_and_collect()` extract the structure
  from the instruction as the single source of truth for rendering + parsing.
  (#1159)
- **`lionagi.testing`** module — test infrastructure shipped with the library
  so the CLI and downstream consumers can be tested without real API calls:
  `ScriptedEndpoint` (`provider="scripted"`), `ScriptModel` (YAML/JSON/dict
  fixtures with positional + `when:` matching), and `TestBranch` factories.
  Consolidates 20+ ad-hoc inline mocks. (#1151)

### Changed

- **`InstructionContent` refactored** to delegate rendering/parsing to an
  auto-created `JsonStructure` when `response_format` is set. Removes the
  internal `_schema_dict`, `_model_class`, `custom_renderer`,
  `structure_format`, `render()`, `response_model_cls`, and `schema_dict`
  members. Public `branch.operate`/`communicate` behavior is unchanged. (#1159)

### Fixed

- **`Pile.include` dropped falsy `Observable` items** — items whose truthiness
  is `False` were silently skipped on include. (#1203)

### Docs

- Governance ADR series 0053–0070, charter DSL v0, and governance standards;
  OSS-purity cleanup of the ADR corpus. (#1185, #1190)

## [0.26.11] - 2026-05-25

### Fixed

- **`li play` AttributeError on artifact contract resolution** — `flow.py`
  referenced `env.agent_profile` in two places (lines 643 + 648) but the
  `OrchestrationEnv` dataclass field is named `orc_profile`. The bug was
  introduced by #1083 (ADR-0029 artifact contract). It only triggered when
  an explicit agent name was passed via `--agent`, so the orchestrator
  tried to look up artifact defaults on the orchestrator profile. Now
  references the correct `env.orc_profile`.
- **Regression test added** — `tests/cli/orchestrate/test_orchestration_env_attrs.py`
  parses `flow.py` for every `env.<public_attr>` access and asserts each
  matches a real `OrchestrationEnv` field or method. Prevents future typos
  of this exact shape.

## [0.26.10] - 2026-05-25

Studio launcher: auto-mount symlink targets in `~/.lionagi/*/` so the Library tab works for users with symlinked content.

### Fixed

- **`li studio` launcher — dangling symlinks inside container** — many power-user
  setups symlink `~/.lionagi/agents/*.md`, `~/.lionagi/skills/*`, etc. to
  content living elsewhere on the host (e.g. a `firm/` content repo). When
  `~/.lionagi` is bind-mounted into the container, those symlinks point at
  paths the container can't see — ENOENT → empty Library / Agents / Skills /
  Playbooks / Teams views. The launcher now walks `~/.lionagi/{agents,skills,
  playbooks,teams}`, resolves any symlinks via `Path.resolve(strict=True)`,
  and adds read-only bind mounts for each unique target parent directory so
  the symlinks resolve identically inside the container.

## [0.26.9] - 2026-05-25

Hotfix for empty Studio Library / Skills / Agents views in the Docker image.

### Fixed

- **Studio Docker image — empty Library tab** — `apps/studio/server/services/plugins.py`
  resolves `MARKETPLACE_DIR = _REPO_ROOT / "marketplace"` and
  `MARKETPLACE_MANIFEST = _REPO_ROOT / ".claude-plugin" / "marketplace.json"`,
  where `_REPO_ROOT` is `/app` inside the container. The Dockerfile previously
  COPYed only `lionagi/`, `apps/studio/server/`, and the built frontend — the
  bundled marketplace and plugin manifest were missing from the image. Now
  copied at `/app/marketplace/` and `/app/.claude-plugin/`.

- **`li studio` launcher — third-party plugins** — also mounts
  `~/.claude/plugins:/root/.claude/plugins:ro` (when the host directory exists)
  so Studio can enumerate Claude Code third-party plugins from the user's
  cache, not just the bundled marketplace.

### No Python package changes

The Python package surface is identical to v0.26.7. This bump exists only to
publish a corrected Docker image and an updated `li studio` launcher.

## [0.26.8] - 2026-05-25

Hotfix for the Lion Studio Docker image.

### Fixed

- **Studio Docker image — `/api/*` 404s** — the v0.26.7 image baked
  `NEXT_PUBLIC_STUDIO_API_BASE=""` into the client bundle at build time. Because
  `NEXT_PUBLIC_*` vars are resolved during `next build`, the empty string
  became the literal URL prefix in production — `fetch('/api/runs')` hit the
  Next.js server on `:3000` (which has no `/api` route) and returned 404 for
  every backend call. The Dockerfile now bakes
  `NEXT_PUBLIC_STUDIO_API_BASE="http://localhost:8765"` so the browser reaches
  the FastAPI backend through the host port mapping.

- **`lib/api.ts::resolveApiBase()`** — defense in depth: treat empty string as
  "not configured" (`if (env)` instead of `if (env !== undefined)`) so the
  runtime port-based fallback can recover if the env var is ever accidentally
  baked as empty again.

## [0.26.7] - 2026-05-25

Issue-sweep release. 16 issues closed, 14 PRs merged this cycle.

### Added

- **CLI: `li kill`** (#1094) — terminate runs/sessions/plays with SIGTERM→SIGKILL escalation,
  `--recursive` cascade, `--all-stale` sweep (sessions + invocations; plays/shows are
  orchestrators with no direct PID — use `--recursive` for explicit cleanup).
- **CLI: `li monitor`** (#1089) — table + detail + `--watch` for play/agent/run progress.
  Filters: `--since`, `--type`, `--project`.
- **CLI: `--timeout` deadline awareness** (#1087) — when `--timeout N` is set, a deadline
  preamble is injected as a leading user message so agents (codex/claude-code/etc.) can
  ration reasoning instead of running until guillotine.
- **Orchestrator: FlowOp budget propagation** (#1091) — total budget split across ops by
  `FlowOp.budget_weight`; each worker receives a BUDGET preamble with its share + deadline.
- **LNDL Phase 1** (#966) — opt-in structured-output formatter ported from beta:
  `LNDLOutput`, `LNDLError`, `get_lndl_system_prompt`, `extract_lndl_blocks`,
  `normalize_lndl_text`. `parse_lndl_fuzzy` stubbed pending Phase 2.
- **Custom render/parser protocols Phase 1** (#1092) — `CustomRenderer`, `CustomParser`,
  `StructureFormat`, `validate_image_url`, pure-function `prepare_messages_for_chat`.
  Phase 2 (manager.py refactor + `branch.operate(renderer=...)` wiring) deferred.
- **Studio: project chips on invocations rows** (#1081). Schedules + runs already had them.
- **Studio a11y baseline (4 of 6 tracks)** (#1020):
  - Track 1 — programmatic labels + `aria-describedby` on form inputs
  - Track 2 — `--content-muted` and `dag-assign-text` contrast lifted to WCAG AA (4.5:1)
  - Tracks 3-4 — skip-to-main link, `aria-live` on status/loading regions, `aria-busy` on
    skeleton tables, `aria-pressed`/`aria-expanded` on toggle widgets
  - Tracks 5-6 — global `prefers-reduced-motion` guard, `eslint-plugin-jsx-a11y` installed
    (13 findings deferred via `TODO(#1020 follow-up)`).
- **Studio: ARIA tabs keyboard model** (#1040) — `RunStepCard` gains ArrowLeft/Right/Home/End
  with roving `tabIndex` per WAI-ARIA Tabs Pattern.
- **CI: marketplace skill validation** (#1031) — 175 parameterized tests across 35 marketplace
  MD files: canonical khive verbs, valid CLI subcommands, no banned models, no `nohup`.
- **API: public exports** (#1122) — 19 lndl + adapters symbols now importable from package root.
- **Tests: public-API smoke test** (#1134) — fails loudly on broken `lionagi/__init__.py`
  (no `importorskip` on the package under test).

### Fixed

- **`li kill --all-stale` scope** (#1117, codex-iter ×3) — was iterating only sessions+invocations
  despite docstring claiming all entity types. Now correctly limited to sessions + invocations
  (plays/shows excluded — orchestrators with no direct PID). Follow-up #1144 tracks smart
  child-derived staleness for plays/shows.
- **`anyio.NoEventLoopError` on resumed-codex teardown** (#1082) — cancelled-exception class
  cached at session start so the error path survives loop exit.
- **SIGINT bypassed shielded teardown in `run_async()`** (#1055) — signal-aware handler
  installed in parent thread; child loop is canceled cleanly so structured `finally:`
  finalizers run before exit.
- **Test timing-race patterns** (#1090, codex-iter ×3) — replaced `anyio.sleep(<small>)` sync
  points with `anyio.Event` and `TaskGroup.start(...)` `task_status.started()`. Behavioral
  assertions added alongside CI-tolerant relative timing bounds.
- **SSRF guard missed `::169.254.169.254`** (#1125, CWE-918) — IPv4-compatible IPv6 form was
  bypassing block-net check; now unmapped before lookup, same treatment as IPv4-mapped.
- **Hook subprocess errors silently swallowed** (#1127) — `B904`/`S110`: traceback chain
  preserved on `PermissionError`; warning logged in place of bare `except: pass`.
- **State layer imported CLI internals** (#1119) — `LIONAGI_HOME` extracted to
  `lionagi/_paths.py` leaf module; state no longer transitively pulls in CLI code.
- **Studio: 501-stubbed Run/New controls** (#983) — disabled in UI with hold-message
  pointing to CLI until backend implementation is designed.
- **CLAUDE.md described `li schedule` as shipped** (#1121) — reference removed; ADR-0027
  itself correctly remains "Proposed".

### Changed

- **Removed `pydapter` core dependency** (#1044) — `Adaptable`/`AsyncAdaptable`,
  `AdapterRegistry`, `JsonAdapter`/`CsvAdapter`/`TomlAdapter` inlined into
  `lionagi/adapters/`. `DataFrameAdapter` is now opt-in via `lionagi[pandas]`.
  `AsyncPostgresAdapter` retains `pydapter[postgres]` (it inherits from a substantial
  SQLAlchemy stack) and is opt-in via `lionagi[postgres]`.
- **Asyncio sweep Phase 1** (#1043) — `asyncio.Lock` → `lionagi.ln.concurrency.Lock` (×6
  call sites), `asyncio.sleep` → `anyio.sleep` (×1), `asyncio.gather` → anyio task group
  (×1). 9 Phase 2/3 sites tagged with `TODO(#1043 Phase 2)` for next pass.
- **CI matrix split** (#1069) — `pull_request` runs Python 3.10 + 3.14; `push` to main
  runs the full 3.10–3.14 matrix. ~60% PR wall-time reduction.

### Security

- **#1125** — IPv4-compatible IPv6 IMDS bypass in `lionagi/ln/_ssrf.py`. Cloud envs with
  IPv6-reachable IMDS could have been reached via `http://[::169.254.169.254]/…`.
- **#1127** — broken hooks now logged instead of silently swallowed.

### Internal

- **Polish**: Studio microcopy centralized in `lib/copy.ts` (#1088 merged pre-cycle).
- **Discovery**: `/discover-issues` filed 19 follow-up issues (#1117–#1135) — 8 resolved
  this cycle; the remainder live for the next sweep + decisions on canonical SIGINT
  reason code (#1118), README scope (#1120), ADR status taxonomy (#1129), custom render
  Phase 1 integration (#1130), and v0.21.0 deprecation purge strategy (#1131).

### Patch releases 0.26.1–0.26.6

These were Docker-distribution iteration releases:

- 0.26.1 — initial Docker release
- 0.26.2 — Docker fix iteration
- 0.26.3 — `fix(docker): use --legacy-peer-deps for npm install in Dockerfile` (#)
- 0.26.4 — `fix(docker): remove non-existent public/ dir from COPY step` (#)
- 0.26.5 — Docker build verified locally
- 0.26.6 — minor fixups + ADR-0028 Phase 1 (#1073), marketplace consolidation (#1070),
  ADRs 0028-0032 proposed (#1072), multi-arch Docker amd64+arm64 (#1080/#1093)

## [0.26.0] - 2026-05-21

### Added

- **Lion Studio** — first public release of the operational UI for lionagi.
  Dashboard with system health, runs/shows/agents inventory. Four new pages:
  Runs (paginated, filterable by status/playbook, provenance badges), Teams
  (read-only viewer), Admin (phantom session doctor + prune), Stats (DB health).
- **State persistence** — `lionagi/state/` with SQLite-backed session, branch,
  show, and definition tracking. Forward-only migrations via `StateDB.open()`.
- **Studio security** — optional bearer auth (`LIONAGI_STUDIO_AUTH_TOKEN`),
  path sanitization, plugin path bounds, `PRAGMA foreign_keys = ON`,
  TOCTOU-safe admin prune.
- **Studio a11y** — WCAG AA contrast, skip-to-main, ARIA labels/roles,
  keyboard-navigable tables.
- **CI** — unified `scripts/ci.sh` + `Makefile`, frontend lint/typecheck/build
  job, marketplace content lint, Python 3.14 in test matrix.
- **Marketplace** — LICENSE, `.gitignore`, manifest validation, lint CI,
  root README install instructions.

### Fixed

- 45 issues from discover-2026-05-21 audit (#984–#1031): N+1 queries, SSE
  races, dead code (−1787 LOC), broken ESLint baseline, data-loss chain in
  migrate-memory, dead khive verb syntax in 6 skills, shell injection in
  show redo path, stub manifests, stale repo refs, private IP leaks.

### Changed

- ag2 0.12.2 → 0.13.0
- Pre-commit: black + isort → ruff

### Security

- Bump `idna` 3.15, `pymdown-extensions` 10.21.3
- Starlette CVE fix blocked upstream — [ag2#2894](https://github.com/ag2ai/ag2/issues/2894)

## [0.25.1] - 2026-05-12

### Added

- **Lion Studio apps** — FastAPI backend + Next.js 16 frontend (`apps/studio/`),
  17 ADRs, SSE streaming, SQLite-backed runs provenance.
- **Marketplace** — Claude Code plugin system (`.claude-plugin/marketplace.json`),
  7 plugins (show, play, orchestrate, research, memory, devx, kg-bridge).
- **Codex fast mode** — `fast_mode` for OpenAI priority tier routing.
- **AG2 passthrough** — `pre_built_agent` param on `AG2BetaEndpoint`.

## [0.25.0] - 2026-05-08

### Changed

- 0.24.0 yanked — LNDL reverted, will return once spec stabilises.

### Fixed

- SSE parser rewrite — multi-line events, `[DONE]` frames, Anthropic deltas.
- Handler leak in CLI providers, `messages` default, `call_kwargs` transport.
- Request model wiring for embed/response endpoints.

### Security

- Bump `python-multipart>=0.0.27`, `gitpython>=3.1.49`

## [0.23.1] - 2026-05-02

### Added

- Provider registry (`EndpointRegistry`, `@register` decorator)
- AG2 GroupChat endpoint
- `Note` model with `deep_update()`

### Changed

- Provider modules reorganized to `providers/{company}/{endpoint}/`
- `CLIEndpoint` → `AgenticEndpoint`

## [0.23.0] - 2026-04-27

### Added

- Agent infrastructure (`AgentConfig`, `create_agent()`, `PermissionPolicy`, hooks)
- `SandboxSession` — git-worktree isolation for speculative edits
- DeepSeek native provider, Pi CLI endpoint
- `li play NAME --help`, 250+ tests

### Fixed

- `li o flow --save` regression, flaky timing tests

## [0.22.9] - 2026-04-24

### Security

- Symlink containment, flow-id validation, `--max-ops` enforcement, save-path containment
- Pin `lxml>=6.1.0`, `python-dotenv>=1.2.2`

### Added

- `li skill`, `li play`, playbook args, `--team-attach`, `--bypass`, `--add-dir`

## [0.22.8] - 2026-04-21

- Fix `StreamChunk` propagation through iModel layer

## [0.22.7] - 2026-04-20

- `li --version`, `--background` flow, docs overhaul (74% reduction)
- Fix `--show-graph` macOS, codex `reasoning_effort` clamping

## [0.22.6] - 2026-04-20

- Two-level flow DAG (`FlowAgent` + `FlowOp`), run persistence, `Middle` protocol
- Team file locking, per-agent artifact dirs
- `branch.operate()` absorbs `branch.instruct()`

## [0.22.2–0.22.5] - 2026-04-19

- `li o flow` DAG orchestration, stream persist, unified operate routing
- Security: authlib, python-multipart, pillow bumps

## [0.22.0–0.22.1] - 2026-04-18

- `branch.run()` async generator, agent profiles, `li team`, `--team-mode`

## [0.21.1] - 2026-04-17

- `li orchestrate fanout` — parallel fan-out with synthesis

## [0.21.0] - 2026-04-15

- `li` CLI with `--theme`, `--yolo`, `--verbose`; model spec parsing

## [0.20.2–0.20.4] - 2026-03-16 to 2026-04-11

- Firecrawl, Tavily search, event lifecycle, CLI provider updates, 20 fixes

## [0.20.0–0.20.1] - 2026-02-13

- `NodeConfig`/`create_node`, `Flow`, `Broadcaster`, graph algorithms, 187 doc tests

## [0.19.0–0.19.2] - 2026-02-11

- Native Gemini API, `CLIEndpoint`, async context managers

## [0.18.0–0.18.6] - 2025-10-09

- `ChatParam`/`ParseParam`, `LION_SYSTEM_MESSAGE`, AnyIO structured concurrency

## [0.17.0] - 2025-09-14

- Remove deprecated `ClaudeCodeEndpoint`

## [0.16.0] - 2025-09-02

- V1 Observable Protocol, `CompletionStream`

## [0.15.0] - 2025-08-16

- Structured concurrency (`CancelScope`, `TaskGroup`), `Pile` generics

## [0.14.0] - 2025-07-22

- `DependencyAwareExecutor`, `Session.flow()` DAG execution

## [0.13.0] - 2025-07-13

- Claude Code provider with session management

## [0.12.0] - 2025-05-14

- XML/JSON parsing, async file I/O, adapter registry

## [0.11.0] - 2025-05-01

- `Research` models, `concat` utility

## [0.10.0] - 2025-03-19

- Pandas adapters, `BaseForm`/`FlowDefinition`/`Report`, `ln` namespace

## [0.9.0] - 2025-01-24

- `Analysis` class, `as_readable` YAML formatting

## [0.8.0] - 2025-01-18

- `FlowStep`/`FlowDefinition`, Exa search, action batching

## [0.7.0] - 2025-01-13

- `interpret`/`select`/`translate` ops, Groq/Perplexity/OpenRouter

## [0.6.0] - 2025-01-04

- `MailManager`, Branch serialization, `LiteiModel`

## [0.5.0] - 2024-12-16

- LION2 protocol, class registry, `ReactInstruct`

## [0.4.0] - 2024-10-30

- `lion-core` integration, LangChain/LlamaIndex adapters

## [0.3.0] - 2024-10-06

- `uv` replaces Poetry, pre-commit hooks, CI with dependabot

## [0.2.0] - 2024-05-28

- Ollama integration, token compressor (experimental)

## [0.1.0] - 2024-04-10

- `Branch` + tree-node architecture, tool manager, async queue, knowledge graph

---

See git history for the 0.0.x series (v0.0.102–v0.0.316).
