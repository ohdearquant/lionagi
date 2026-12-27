# ADR-0162: The data classes that stay, and the old machinery that leaves

- **Status**: Proposed
- **Kind**: Aspirational
- **Implementation-status**: not-started
- **Area**: core-data-model
- **Date**: 2026-12-27
- **Relations**: amends [ADR-0145](ADR-0145-lionagi-2-0-0-compatibility.md) D1 and
  [ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) D8; extends
  [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md)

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

The deprecation policy calls every name in a package's `__all__` public. So what leaves needs a decision, a row in the
migration guide and a warning in a release of 1.x (ADR-0145 D3). This record is the decision.

| Concern | Decision |
| --- | --- |
| What decides whether a class stays | D1: someone who uses a Branch, a Session or a flow holds one |
| The classes that stay, and where | D2: at their paths, with the methods nothing uses taken out |
| Messages and tools of a Branch | D3: one class each in `lionagi/conversation`, no manager under it |
| `Event` | D4: its state goes to `Operation`, and the name leaves |
| Messages between Branches | D5: `Exchange` leaves, with the methods of a Session over it |
| `ln` and `libs` | D6: what is not reached leaves; the rest stays where it is |
| Dependencies | D7: `pydantic` and `tiktoken` |
| Order | D8: four steps, each a pull request into a beta |

Out of scope: the runtime, the backends and the handlers. They import nothing of the three packages.

## Decision

### D1: the rule

A class of the three packages stays public when a program that uses `Branch`, `Session` or a flow is handed one or hands one
in. A helper stays when lionagi calls it. Everything else leaves. How heavy a class is does not decide. What it costs a
program to lose it does.

### D2: the classes that stay

They stay at the path the migration guide gives. A second move would cost each program another edit and give it nothing.

| Path | Names |
| --- | --- |
| `lionagi.protocols.messages` | `Message`, `RoledMessage`, `System`, `Instruction`, `AssistantResponse`, `ActionRequest`, `ActionResponse`, `MessageContent` and the contents of each, `MessageRole`, `SenderRecipient`, `MESSAGE_FIELDS`, `validate_image_url` |
| `lionagi.protocols.generic` | `Element`, `ID`, `Pile`, `Progression`, `Log`, `DataLogger`, `DataLoggerConfig`, `EventStatus`, `Execution` |
| `lionagi.protocols.graph` | `Node`, `Edge`, `EdgeCondition`, `Graph` |
| `lionagi.protocols.action` | `Tool`, `LionTool`, `MCPSecurityConfig`, `ActionGovernanceDeniedError` |
| `lionagi.protocols` | `ContextProvider`, `ContextProviderRegistry`, `ProviderReport`, `MemoryStore`, `InMemoryStore`, `MemoryItem`, `MemoryQuery`, `SpawnRequest`, `EscalationRequest` |

`branch.messages` stays a `Pile` of these messages, and the statement of ADR-0158 D3 on the message types holds.

What the classes lose are methods that neither lionagi nor its documentation uses. Each is listed in the guide. A method that
makes the class a collection in Python (`__iter__`, `__getitem__`, `__len__`, `__contains__`, the operators) stays, and so do
`to_dict`, `from_dict` and `to_df`.

### D3: a Branch's messages and tools

`MessageManager` and `ActionManager` are replaced by one class each, which is what `branch.msgs` and the tools of a Branch are:

```python
# lionagi/conversation/_messages.py
class Messages:
    messages: Pile[RoledMessage]
    progression: Progression
    system: System | None
    last_instruction: Instruction | None
    last_response: AssistantResponse | None
    instructions: Pile[Instruction]
    assistant_responses: Pile[AssistantResponse]
    action_requests: Pile[ActionRequest]
    action_responses: Pile[ActionResponse]

    def add(self, message: RoledMessage) -> RoledMessage: ...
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
- `lionagi.ln.concurrency` is written over `asyncio`. The runtime calls `asyncio` directly, so a Branch runs on nothing else
  today. The names lionagi uses stay.
- `__all__` of `lionagi.libs` packages is emptied: what is left there serves lionagi, except the three names above.

### D7: dependencies

| Dependency | After |
| --- | --- |
| `pydantic`, `tiktoken` | stay |
| `typing-extensions` | may stay; `pydantic` installs it |
| `anyio`, `sniffio` | leave with D6 |
| `orjson` | leaves; `json_dumps` and `json_loads` use `json`, with the same text for the same value |
| `pydantic-settings` | leaves; `lionagi/config.py` reads the environment and `.env` itself |
| `pyyaml` | leaves; a settings file and a plugin's manifest are TOML, and what a model is shown is written by a writer of our own, equal byte for byte |
| `packaging` | leaves; a plugin's version bound is compared by a small function |
| `httpx` | an extra, `lionagi[mcp-http]`, for a remote MCP server |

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

1. What P1 counted, in all three packages. No behaviour changes.
2. D3 and D4: `Messages`, `Tools`, `Operation`.
3. D5, and the unused methods of D2.
4. D6 over asyncio, and D7.

Each step is in a beta before the final 2.0.0. A release of 1.x warns of the names first, as ADR-0145 D3 asks; until it is out,
the final 2.0.0 waits.

## Required checks

- For each step, `operate`, `ReAct`, `run` and a flow send the model what they sent before, compared request by request.
- Branches, Sessions, graphs and logs saved with 1.x load, and what 2.0 saves loads again.
- Each name that left has a row in the guide. A test compares the public names of 1.x with those of 2.0 and the guide.
- `json_dumps` over `json`: the recorded outputs of the tests for `orjson` are equal, `NaN`, large integers, `datetime` and
  bytes included. Where they cannot be, the difference is in the guide.
- The YAML a model reads is equal for a corpus of values with nested lists, multi-line text, quotes, numbers in text and
  non-Latin text.
- An installation without extras runs a chat, a tool call and a flow, and imports none of the packages that left.
- `settings.yaml` alone, `settings.toml` alone, both and neither: each does what D7 says, and a plugin trusted in the YAML file is
  trusted after the conversion and at no time before it.
- No module under `lionagi/runtime`, `lionagi/backends` or `lionagi/handlers` imports one of the three packages.

## Consequences

- One place runs a tool, one holds a Branch's messages, and `Event` means one thing.
- A program that used `branch.messages`, a `Pile`, a `Graph` or a `Tool` keeps its code, except for the methods listed.
- `lionagi/protocols` stays as a package of data classes. Its name says more than it holds, and renaming it is not worth an edit in
  every program.
- `json` is slower than `orjson`. The cost is measured at step 4 on a long conversation before `orjson` leaves. If a chat gets
  slower in a way a user can notice, `orjson` stays as an extra that is used when it is installed.
- A program that sent messages through a Session has to write that part anew.

## Alternatives considered

- **Plain lists and a light message class instead of `Pile` and the messages.** The core would be smaller, and
  `branch.messages` an ordinary list. Every program that reads a message by its id, filters by role or reads
  `message.content.instruction` would change, and the data saved by 1.x would need another conversion. The rendering of
  a message, which decides what the model reads, would move and not shrink. Lost on what it costs users for what it saves here.
- **Move the classes to `lionagi/conversation` and delete `lionagi/protocols`.** Cleaner to read. The guide has just sent
  users to the present paths, and forwarding modules are not wanted.
- **Keep `Exchange`.** It works and is tested. Nothing in lionagi uses it, it brings `Flow` with it, and ADR-0160 gives
  delegation an answer and a record, which a mailbox has not.
- **Keep `anyio`, for programs on trio.** The runtime uses asyncio directly, so a Branch does not run on trio today.
- **An estimate in place of `tiktoken`.** DEFERRED. A limit on the input that is wrong by a tenth fails a request at the provider.
  It is taken up again when a tokenizer of our own can count for these models.
