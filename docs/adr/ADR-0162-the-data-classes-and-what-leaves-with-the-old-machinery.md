# ADR-0162: The data classes that stay, and the old machinery that leaves

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: partial: steps 2 and 3 of D8 are done. `Messages` replaces `MessageManager` and the tools of a
  Branch stand alone without `ActionManager` (D3); `FunctionCalling` is a record and `Event` leaves (D3, D4); the messages
  between Branches leave (D5); `Pile` and `Progression` leave (D2, Amendment 2); what Python 3.11 has is used from
  Python (Amendment 3); the logs of a Branch leave (Amendment 4); `httpx` is required (Amendment 5)
- **Area**: core-data-model
- **Date**: 2026-12-27
- **Relations**: amends [ADR-0145](ADR-0145-lionagi-2-0-0-compatibility.md) D1 and
  [ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) D3 and D8; extends
  [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md)

## Amendment 1 (2026-12-27): the settings of a project directory are not read

This changes D7 as signed: the settings layer of a project directory is removed and not converted, because nothing in 2.0 calls it.
Its readers are the hooks, the notification commands and the child processes of 1.x, and they stay on 1.x.

- 2.0 reads one settings file, the user's `settings.toml`. Only `lionagi.plugins` reads it, for which plugins are off and which are
  trusted. 1.x took neither from a project's file.
- A project's `.lionagi/settings.yaml` or `.lionagi/settings.toml` is never passed over in silence. When plugins are looked up, a
  warning names the file, once in a process, and says where a plugin is turned off now.
- The project directories a user trusted in 1.x stay recorded. The converter carries the records over, and nothing deletes them.
- `load_settings`, `settings_layers`, `load_project_settings_layer` and `find_project_settings_file` leave with the layer, and with
  them the other names of `lionagi.settings` that served it. Each has a row in the guide, and 1.x warns of it before the final 2.0.0.

It also says when the second row of D7's table applies. 2.0 stops at a `settings.yaml` that is alone when it needs the file, which is
when a plugin with a valid `plugin.toml` is installed. A program without one uses nothing in it, and would otherwise fail at its first tool call on every
machine that has the file. Where 2.0 stops, the error ends the operation whose tool call asked, and is not given to the model as
the answer of a tool.

PyYAML reads the old file, and 2.0 does not install it. The converter says so when it is missing.

Required checks, besides D7's:

- A project's settings file that turns a plugin off: the warning names it, and the plugin is on.
- A 1.x settings file alone, without a plugin: a tool call works. With one: `act`, `operate` and `run` end with the error, and no
  message holds it.
- A plugin trusted by 1.x, with the hashes 1.x recorded, is trusted once both files are converted.

## Amendment 2 (2026-12-28): the collections are Python's own types

D2's open rows are answered with form A. `Pile` and `Progression` leave lionagi 2.0 and stay in 1.x. They are not in
2.0.0b1.

- `branch.messages`, `branch.logs` and `session.branches` are tuples, `branch.progression` is a tuple of ids, and a graph keeps
  its nodes and edges in dictionaries by id, as form A says. Adding and removing go through `branch.msgs`, and a Branch of a
  Session is found with `session.get_branch`.
- What 1.x saved still loads: the saved form of a `Pile` is read by a function, without the class.
- D3's `Messages` has form A's types, and D8's steps 2 and 3 may start.
- The two rows in bold in D2's table each get a row in the guide and a warning in 1.x before the final 2.0.0, as D2 says.

Required checks, besides D2's:

- No module of lionagi 2.0 imports `Pile` or `Progression`, and importing either from `lionagi` or `lionagi.protocols.generic`
  raises `ImportError`.
- A Branch, a Session and a graph saved with 1.x load, and their messages, Branches, nodes and edges keep their order.

## Amendment 3 (2026-12-28): what Python 3.11 has is used from Python

lionagi 2.0 needs Python 3.11. This changes D6 as signed, by D1's rule: a helper that only names something of Python's leaves,
and so does one that nothing in lionagi calls now that `Pile` is gone.

- `lionagi.ln.concurrency` keeps `CancelScope`, `move_on_after`, `TaskGroup`, `create_task_group`, `Lock`, `Semaphore`,
  `CapacityLimiter`, `run_sync` and `is_coro_func`. Its other names leave: `fail_after` is `asyncio.timeout`, and
  `gather`, `sleep`, `current_time`, `Event`, `ConcurrencyEvent`, `get_cancelled_exc_class`, `is_cancelled`, `non_cancel_subgroup`,
  `maybe_await` and the two exception groups are `asyncio`'s, Python's, or one line.
- `asyncio.TaskGroup` does not take the place of `TaskGroup`. On Python 3.11 and 3.12 a failure in it leaves its host counted as
  cancelled, and a timeout around it no longer knows its own cancellation. It also goes on when one of its tasks is cancelled by
  itself. `asyncio.Lock` and `asyncio.Semaphore` stay with the first event loop that waited on them, and a `Session` outlives one.
- `compute_hash`, `hash_file`, `HashAlgorithm` and `MAX_HASH_INPUT_BYTES` leave for `hashlib`, whose `file_digest` is new in 3.11.
  The hashes recorded for trusted plugins stay the same.
- `async_synchronized`, `union_members`, `is_union_type`, and the filters of `lionagi.ln.types` with `Spec.q`, leave.
- `lionagi/_toml.py` leaves. `tomllib` reads TOML and does not write it, so a writer is still needed to record a trusted plugin.
  The data converter has the same one, and that one is used.

Required checks, besides D6's:

- Each name has a row in the guide, and 1.x warns of it before the final 2.0.0.
- A plugin trusted before the change is trusted after it.
- A flow that is cancelled, paused, or stopped by its deadline ends as before. (ADR-0159 Amendment 13: a flow has no deadline
  of its own.)

## Amendment 4 (2026-12-31): the logs leave, and what was left beside them

This changes the row of `lionagi.protocols.generic` in D2, by D1's rule. The store of a Branch (ADR-0157) records each call of
a model: the model, its input tokens, cost, time, and its error. The answer holds what the provider said of the reply, its usage
among it. A `Log` held both a second time, in memory, for the last 50 calls.
The maintainer decided on 2026-12-31 that the record of runs takes its place.

- `Log`, `DataLogger` and `DataLoggerConfig` leave, with `lionagi/protocols/generic/log.py`. So do `logs`, `dump_logs` and
  `adump_logs` of a Branch, its arguments `logs` and `log_config`, `async with branch`, which only wrote the logs, `include_logs`
  and `include_log_config` of `to_dict`, and the settings that begin with `LOG_`. An argument that left is refused by its name.
- What takes their place: `store.runs()` and `store.calls(run)` of the two stores of the package, `metadata["model_response"]` of an
  answer, and the messages for the tool calls. A store of the program's own need not have `runs` or `calls`: they are for reading.
- A Branch that 1.x saved loads, and the logs saved with it are left out. This replaces "and logs" in the second required check
  below. A `Log` or a `DataLogger` saved by itself is not read.
- `create_path` leaves, with the check of its paths. Only `dump_logs` called it.
- `use_lion_system_message` and the prompt it added leave. The maintainer found no effect that is worth its length. A Branch
  has the system message that the program gives, and no other.
- `lionagi.session` leaves. `LoopControl`, `LoopDirective` and `LoopBreak`, the last names in it, are in
  `lionagi.conversation`, and `Branch.control` also takes a directive by its word.
- `lionagi.testing` keeps what scripts a model: `TestBranch`, `scripted_imodel`, the script and its entries, the environment
  functions, and three fixtures. The helpers, the loader and the sample data leave: they test nothing of lionagi's, and Python
  or pytest has an equal for each. This changes the groups that
  [ADR-0052](ADR-0052-supported-validation-and-testing-surfaces.md) D4 lists.

Required checks:

- Each name has a row in the guide, and 1.x warns of it before the final 2.0.0.
- A Branch saved by 1.x with logs loads, keeps its messages in order, and writes no logs.
- For a model that answers and for one that fails, `store.calls(run)` gives one row each, with the status, and the error of the second.
- Each argument that left is refused by its name.

## Amendment 5 (2027-01-01): `httpx` is required

This changes the row of `httpx` in D7. The maintainer chose `httpx` for the requests of the model backends on 2026-10-22, over a
design on the standard library alone. D7 made it an extra without naming that choice, and the choice stands.

- The model backends send with `httpx.AsyncClient`, one for each event loop, and it keeps its connections for a minute. A client on
  `urllib` opened a connection for each call of a model. To a provider nearby that is 30 to 45 ms a call, measured on 2027-01-01.
  It also needed a thread for each call, and code of our own for a time limit that `urllib` has for one read only.
- `httpx` is in the dependencies, and the extra `mcp-http` leaves. `httpx` installs `anyio`, which lionagi does not import.

Required checks:

- Two calls in one event loop use one connection, and it is closed when the loop ends.
- An answer that is sent slowly is cut at the time limit of the request, in its headers and in its body.
- A redirect is a failed attempt, and the key goes to no other address.

## Context

The runtime of lionagi 2 (`lionagi/runtime`) imports nothing of the older packages. `Branch`, `Session`, the operations and
a flow run on it, and still take their data classes, and part of their machinery, from three packages of 1.x. The lines are
counted without what ADR-0161 D5 removes:

| Package | Lines | What it holds |
| --- | --- | --- |
| `lionagi/protocols` | 9,858 | messages, `Pile`, `Progression`, `Graph`, tools, logs, events, a rate-limited executor |
| `lionagi/ln` | 8,996 | helpers: JSON, concurrency over anyio, fuzzy matching, `Spec` and `Operable` |
| `lionagi/libs` | 2,430 | schemas of functions, validators, paths, a YAML writer |

- **P1: code nothing reaches.** Starting from every other package of lionagi and following names, 912 lines of `libs`, 1,132 of
  `ln` and 704 of `protocols` are never reached. Names were matched without regard to their module, so the real figure can
  only be higher. `Executor` and `Processor` queued the model calls of 1.x. `prepare_messages_for_chat` compiled its prompts.
  Each has a successor in 2.0 and no caller.
- **P2: two of a thing.** `lionagi.Event` is something that is invoked and has a status. `lionagi.runtime.bus.Event` is what a
  subscriber is given. `ActionManager.invoke` and the actor both run tools, and `Tools` of a Branch is a subclass of the first
  that sends each call to the second. `Exchange` carries messages between Branches with mailboxes of its own.
- **P3: classes that carry another's work.** `MessageManager` can create, add, remove and compile messages. Branch and the
  operations use nine of its names. `ActionManager` runs hooks before and after a tool that `Session.before` and `after`
  replaced (ADR-0161).
- **P4: dependencies for helpers.** `anyio`, `sniffio` and `orjson` are installed for `ln` and for two places in `operations`.
- **P5: collections of our own.** `Pile` and `Progression` do what a dictionary and a list do, with locks, operators and
  filters added. On 2026-12-27 the maintainer said that 2.0 should not need heavy data types of its own, and asked which of
  these packages it still needs. For the collections that is a choice between a smaller core and an edit in some programs.
  D2 sets out both forms and what each costs, and the choice is the maintainer's.

The deprecation policy calls every name in a package's `__all__` public. So what leaves needs a decision, a row in the
migration guide and a warning in a release of 1.x (ADR-0145 D3). This record is the decision.

| Concern | Decision |
| --- | --- |
| What decides whether a class stays | D1: a user holds one, and Python has no type that does its work |
| The classes that stay, and where | D2: messages, graph, tools and logs, at their paths |
| `Pile` and `Progression` | D2: **open**; recommended: Python's own types take their place |
| Messages and tools of a Branch | D3: one class each in `lionagi/conversation`, no manager under it |
| `Event` | D4: its state goes to `Operation`, and the name leaves |
| Messages between Branches | D5: `Exchange` leaves, with the methods of a Session over it |
| `ln` and `libs` | D6: what is not reached leaves; the rest stays where it is |
| Dependencies | D7: `httpx`, `pydantic` and `tiktoken` |
| Order | D8: four steps, each a pull request into a beta |

Out of scope: the runtime, the backends and the handlers. They import nothing of the three packages.

## Decision

### D1: the rule

A class of the three packages stays public when both are true:

- a program that uses `Branch`, `Session` or a flow is handed one or hands one in;
- Python has no type of its own that does the same work.

A helper stays when lionagi calls it. Everything else leaves.

### D2: the classes that stay, and the collections

**Answered: form A, by Amendment 2.** The logs leave (Amendment 4). [ADR-0164](ADR-0164-a-flow-without-a-graph-class.md) D4 proposes that the row of
`lionagi.protocols.graph` leaves.

These stay at the path the migration guide gives. A second move would cost each program another edit and give it nothing.

| Path | Names |
| --- | --- |
| `lionagi.protocols.messages` | `Message`, `RoledMessage`, `System`, `Instruction`, `AssistantResponse`, `ActionRequest`, `ActionResponse`, `MessageContent` and the contents of each, `MessageRole`, `SenderRecipient`, `MESSAGE_FIELDS`, `validate_image_url` |
| `lionagi.protocols.generic` | `Element`, `ID`, `EventStatus`, `Execution`; `Log`, `DataLogger` and `DataLoggerConfig` leave (Amendment 4) |
| `lionagi.protocols.graph` | `Node`, `Edge`, `EdgeCondition`, `Graph` |
| `lionagi.protocols.action` | `Tool`, `LionTool`, `MCPSecurityConfig`, `ActionGovernanceDeniedError` |
| `lionagi.protocols` | `ContextProvider`, `ContextProviderRegistry`, `ProviderReport`, `MemoryStore`, `InMemoryStore`, `MemoryItem`, `MemoryQuery`, `SpawnRequest`, `EscalationRequest` |

The message classes stay: which kind of message it is, its content and how a model is shown it are not in a type of Python.

`Pile` and `Progression` are collections: a dictionary by id with an order, and a list of ids. Two forms are possible.

- **Form A, recommended: Python's own types.** `branch.messages` and `branch.logs` are tuples, `session.branches` too,
  `branch.progression` is a tuple of ids, and a graph keeps its nodes and edges in dictionaries by id. `Pile` and `Progression`
  leave. A tuple and not a list, because a program that still appends to it then gets an error, where a list would take the
  message and the Branch would never see it.
- **Form B: `Pile` and `Progression` stay**, without the methods that neither lionagi nor its documentation uses. The operators
  and `to_dict`, `from_dict` and `to_df` stay.

What each costs a program written for 1.x:

| The program | Form A | Form B |
| --- | --- | --- |
| loops over `branch.messages`, takes its length, `messages[-1]`, `messages[1:3]` | unchanged | unchanged |
| takes a slice that holds one message, or none | gets a tuple of one, or an empty one | gets the message itself, or an error, as today |
| reads `messages[id]` or `session.branches[id]` | `TypeError`; `branch.msgs.get(id)`, `session.get_branch(id)` | unchanged |
| asks `id in branch.messages` | **`False`, and no error**; asking with the message works | unchanged |
| filters with `messages[Instruction]`, a function or `filter_by_type` | an error; a comprehension | `messages[Instruction]` unchanged; `filter_by_type` may leave |
| adds or removes on `branch.messages`, or takes its lock | an error; `branch.msgs.add` and `remove` | unchanged |
| loops over `graph.internal_nodes` | **gets ids**; `.values()` gives the nodes in 1.x and in 2.0 | unchanged |
| reads `graph.internal_nodes[id]` | unchanged | unchanged |
| makes a `Pile` or a `Progression` | `ImportError` | unchanged |
| loads what 1.x saved | unchanged: `from_dict` reads the saved form of a `Pile` | unchanged |

The two rows in bold give another answer and no error at that line. Each gets its own row in the guide and a warning in 1.x.

What each costs lionagi: B keeps most of 1,520 lines (`Pile` 1,056, `Progression` 464), with locks of their own for threads and for
tasks. A takes them out, rewrites their uses in `Branch`, `Session`, the flow and `Graph`, and needs the reader for saved data. Of
the documentation, twelve places read `branch.messages`, ten of them whole and two by position. One example is about `Pile`.

A is recommended because the common uses keep working, and what breaks has an equal in Python. It is the larger change for a
program that used a `Pile` for data of its own.

### D3: a Branch's messages and tools

**`Messages` has the types of form A (Amendment 2).**

`MessageManager` and `ActionManager` are replaced by one class each, which is what `branch.msgs` and the tools of a Branch are:

```python
# lionagi/conversation/_messages.py, in form A
class Messages:
    messages: tuple[RoledMessage, ...]
    progression: tuple[UUID, ...]
    system: System | None
    last_instruction: Instruction | None
    last_response: AssistantResponse | None
    instructions: tuple[Instruction, ...]
    assistant_responses: tuple[AssistantResponse, ...]
    action_requests: tuple[ActionRequest, ...]
    action_responses: tuple[ActionResponse, ...]

    def get(self, message_id: UUID | str) -> RoledMessage: ...
    def add(self, message: RoledMessage) -> RoledMessage: ...
    def remove(self, message_id: UUID | str) -> RoledMessage: ...
    def set_system(self, system: System) -> None: ...
    def clear(self) -> None: ...

# lionagi/conversation/_tools.py
class Tools:
    registry: dict[str, Tool]

    def register_tool(self, tool: Any, update: bool = False) -> None: ...
    def register_tools(self, tools: Any, update: bool = False) -> None: ...
    def get_tool_schema(self, tools: Any = False, auto_register: bool = True, update: bool = False) -> dict[str, Any]: ...
    async def invoke(self, action_request: Any) -> FunctionCalling: ...
```

In form B the tuples of messages are `Pile`, and `progression` is a `Progression`. ADR-0158 D3 lets a caller read, add to, edit
and remove from the messages of a Branch. That holds in both forms. In form A adding and removing go through `branch.msgs`, and
a message is edited as today, on the message itself.

- A message is made with its class (`Instruction(...)`), as the operations do after this. `create_instruction` and the other
  makers of `MessageManager` leave.
- `Tools.invoke` keeps what it gives back. `FunctionCalling` moves beside it. It is the record of one call: function,
  arguments, result, status.
- `add_tool_pre_hook` and `add_tool_post_hook` leave with `lionagi/protocols/action/tool_hooks.py`, except
  `ActionGovernanceDeniedError`, which a refused call still raises. `before` and `after` take their place.
- A tool of a plugin is found as today.

### D4: `Event`

`Operation` is the one class left that is an `Event`, once `FunctionCalling` is a record. The execution, its status and `invoke`
go to `Operation`. `EventStatus` stays, because a program compares the status of an operation with it.

`lionagi.Event`, `Processor` and `Executor` leave. The name is then free, and is not given to the runtime's event: a program
that still imports it is told so by an `ImportError` and not by an object of another class.

### D5: messages between Branches

`Session.send`, `receive`, `pop_message`, `collect`, `sync`, `register_participant` and `exchange` leave, with
`lionagi.session.Exchange` and `lionagi.protocols.generic.Flow`, which only it uses. Nothing in lionagi sends one.

| A program that | does |
| --- | --- |
| hands one Branch's answer to another | gives it as `context` of the next call, or as an edge of a flow |
| lets a model ask another | delegates between actors (ADR-0160) |
| wants a queue between two tasks | uses `asyncio.Queue` |

### D6: `ln` and `libs`

- What P1 counted leaves. `lionagi.ln.to_uuid` stays through 2.0.0, as ADR-0145 D1 says. `nget`, `nset` and `npop` of
  `lionagi.libs.nested` stay, because the guide sends users of `Note` to them.
- The eleven names `lionagi` itself exports from `ln` stay: `alcall`, `lcall`, `to_list`, `to_dict`, `json_dumps`, `DataClass`,
  `Operable`, `Params`, `Spec`, `Undefined`, `Unset`.
  ([ADR-0163](ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) D1 proposes that `Operable` and `Spec` leave.)
- `lionagi.ln.concurrency` is written over `asyncio`. The runtime calls `asyncio` directly, so a Branch runs on nothing else
  today. The names Amendment 3 lists stay.
- `__all__` of `lionagi.libs` packages is emptied: what is left there serves lionagi, except the three names above.

### D7: dependencies

| Dependency | After |
| --- | --- |
| `pydantic`, `tiktoken` | stay |
| `typing-extensions` | may stay; `pydantic` installs it |
| `anyio`, `sniffio` | leave with D6 |
| `orjson` | leaves; `json_dumps` and `json_loads` use `json`, with the text `orjson` gives for the same value |
| `pydantic-settings` | leaves; `lionagi/config.py` reads the environment and `.env` itself |
| `pyyaml` | leaves; a settings file and a plugin's manifest are TOML, and what a model is shown is written by a writer of our own, equal byte for byte for the shapes it knows |
| `packaging` | leaves; a plugin's version bound is compared by a small function |
| `httpx` | stays (Amendment 5) |

The writer knows text, numbers, `true`, `false`, `null`, lists, and mappings with text or whole numbers as keys. For these the
output of PyYAML in 1.x is the reference. Anything else is written in its place, at whatever depth, as the JSON text `json_dumps`
gives for it, and bytes as base64 text. The rest of the document keeps its form, so one date in a context does not turn the whole
prompt into JSON, and a tool result reads the same alone and among others. For `json_dumps` the output of `orjson` is the
reference. Where `json` cannot give it, the check below puts the difference in the guide.

The settings file is the one change here that a user has to act on. 1.x reads `settings.yaml` in the same directory and may be
installed on the same machine, so 2.0 reads `settings.toml` beside it and never changes the YAML file:

| In the directory | 2.0 |
| --- | --- |
| `settings.toml`, with or without a YAML file | reads the TOML file |
| `settings.yaml` alone | stops with an error that names the file and the command of the data converter that writes the TOML |
| neither | has the defaults |

It stops because the file also holds which plugins and which project directories the user trusts. Going on without it would
read as if nothing had been decided. The converter carries those records over unchanged. `tomllib` reads and does not write, so
the function that records a trusted plugin gets a small writer for the shapes the file has.

### D8: order

1. What P1 counted, in all three packages. No behaviour changes. P1 counted by name. Before a file
   goes, it is also shown that no module left imports it, and the pull request says so.
2. D3 and D4: `Messages`, `Tools`, `Operation`.
3. D5, and the collections as D2 is answered.
4. D6 over asyncio, and D7.

D2 is answered (Amendment 2), so steps 2 and 3 may start. Step 4 may come before them.

Each step is in a beta before the final 2.0.0. A release of 1.x warns of the names first, as ADR-0145 D3 asks; until it is out,
the final 2.0.0 waits.

## Required checks

- Step 1: every module that is left imports in an installation of the wheel alone, no import in the tree names a file that went,
  and the whole suite passes.
- For each step, `operate`, `ReAct`, `run` and a flow send the model what they sent before, compared request by request.
- Branches, Sessions, graphs and logs saved with 1.x load, and what 2.0 saves loads again.
- Each name that left has a row in the guide. A test compares the public names of 1.x with those of 2.0 and the guide.
- `json_dumps` over `json`: the recorded outputs of the tests for `orjson` are equal, `NaN`, large integers, `datetime` and
  bytes included. Where they cannot be, the difference is in the guide.
- The YAML a model reads is equal for a corpus of values with nested lists, multi-line text, quotes, numbers in text and
  non-Latin text. A part with a shape the writer does not know comes out as the text
  `json_dumps` gives for it, and bytes as base64, with the rest of the document unchanged.
- An installation without extras runs a chat, a tool call and a flow, and imports none of the packages that left.
- `settings.yaml` alone, `settings.toml` alone, both and neither: each does what D7 says, and a plugin trusted in the YAML file is
  trusted after the conversion and at no time before it.
- No module under `lionagi/runtime`, `lionagi/backends` or `lionagi/handlers` imports one of the three packages.

## Consequences

- One place runs a tool, one holds a Branch's messages, and `Event` means one thing.
- A program that reads `branch.messages` in order, or uses a `Graph` or a `Tool`, keeps its code. What else it has to change is the
  table in D2.
- `lionagi/protocols` stays as a package of data classes. Its name says more than it holds, and renaming it is not worth an edit in
  every program.
- `json` is slower than `orjson`. The cost is measured at step 4 on a long conversation before `orjson` leaves. If a chat gets
  slower in a way a user can notice, `orjson` stays as an extra that is used when it is installed.
- A program that sent messages through a Session has to write that part anew.

## Alternatives considered

- **A light message class as well.** `branch.messages` would hold plain records of a role and a text. Every program that reads
  `message.content.instruction`, or tells a tool's answer from a model's, would change, and data saved by 1.x would need a
  conversion. The rendering of a message, which decides what the model reads, would move and not shrink.
- **A read-only collection of our own that also takes ids.** It would close the row `id in branch.messages`. It is again a
  collection of our own, for one use that the message itself answers.
- **Move the classes to `lionagi/conversation` and delete `lionagi/protocols`.** Cleaner to read. The guide has just sent
  users to the present paths, and forwarding modules are not wanted.
- **Keep `Exchange`.** It works and is tested. Nothing in lionagi uses it, it brings `Flow` with it, and ADR-0160 gives
  delegation an answer and a record, which a mailbox has not.
- **Keep `anyio`, for programs on trio.** The runtime uses asyncio directly, so a Branch does not run on trio today.
- **An estimate in place of `tiktoken`.** DEFERRED. A limit on the input that is wrong by a tenth fails a request at the provider.
  It is taken up again when a tokenizer of our own can count for these models.
