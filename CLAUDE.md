# CLAUDE.md

Claude Code guidance. Read AGENT.md first (commands, workflow, standards). This file adds architecture depth.

## Architecture

```text
Session (several Branches, their hooks and one bus of events)
  └─ Branch (one conversation)
       ├─ msgs / messages  → Messages (msgs), whose tuple of RoledMessage in order is messages
       ├─ tools            → the functions and handlers the model may call
       ├─ chat_model, parse_model → iModel, which names a backend and its options
       ├─ actor            → the runtime actor that runs the model with its tools
       └─ logs             → one Log per call of a model
```

### Conversation (`conversation/`)

- `branch.py`, `session.py`, `model.py` hold the three public classes; every other module is private to the package.
- `branch.chat()` / `communicate()` — one call of the model, without tools.
- `branch.run()` — an async iterator over the messages of a run: the model calls tools until it answers.
- `branch.parse()` — text into a Pydantic model.
- `branch.operate()` — structured output and tool calls in one operation. `middle=<callable>` takes the place of the model's turn (`Middle` in `operations/types.py`).
- `branch.ReAct()` — think-act-observe rounds.

### Runtime (`runtime/`)

An `Actor` runs a model against `Handler`s and keeps a record of what was asked and answered. The record goes to a store: in memory, or `SqliteStore` on disk, from which a run is continued. The package depends on nothing else in lionagi.

### Backends (`backends/`)

One module per API (`anthropic`, `gemini`, `openai_responses`, `openrouter` for every chat-completions server) and per command-line agent (`claude_code`, `codex`). A backend turns the runtime's request into the provider's and the answer back. `credentials.py` reads keys; a key is never written to a record, a log or `to_dict()`. The providers of 1.x are on the `release/1.x` branch.

### Core Primitives (`protocols/`)

- **Element** (`protocols/generic/element.py`): UUID + timestamp + metadata. Base for all objects.
- **Node** (`protocols/graph/`): Element + content + embedding.

### Message Types (`protocols/messages/`)

```text
RoledMessage
├── System, Instruction, AssistantResponse
├── ActionRequest (tool call from LLM)
└── ActionResponse (tool result back to LLM)
```

### Flow (`conversation/_flow.py`)

`Session.flow()` runs the operations of a `Builder`, each of which names those it waits for; `Session.flow_stream()` yields each result as it comes. The same `branch=` reuses the Branch without cloning, so its conversation goes on.

### Tools / Utilities / Config

- **Tools** (`protocols/action/`): `Tool` derives a schema from a function, registered with `branch.register_tools()` and called with `branch.act()`. Sync, async and MCP.
- **Utilities** (`ln/`): `alcall()` · `fuzzy_json()` for malformed LLM JSON · `Undefined`/`Unset` sentinels (`is_sentinel()`).
- **Config** (`config.py`): `AppSettings` from env. Defaults: `LIONAGI_CHAT_PROVIDER=openai`, `LIONAGI_CHAT_MODEL=gpt-4.1-mini`.

## Key Design Patterns

- **Lazy imports**: `__init__.py` uses `__getattr__`, so a name is loaded when it is first used.
- **Collections are Python's own**: a DataLogger keeps its items in a dict by id, and a flow takes a list of operations; a Branch and a Session give tuples. An order of items is a list of ids.
- **Observable** (`protocols/_concepts.py`): a runtime-checkable **Protocol**. Any object with an `id` satisfies `isinstance(item, Observable)`; it need not inherit anything, and `Element` conforms through its `id` field. `ID.get_id` and `validate_order` read an item by its `id` in the same way. `tests/protocols/test_observable_protocol.py` holds the contract.
- **Serialization**: `element.to_dict(mode="python"|"json"|"db")`.

## Code Conventions

- **No internal references in code comments or docstrings.** Never embed internal audit IDs, review-bot mentions, PR/issue numbers, or finding labels (e.g. `AUDIT-005`, `Codex #1278`, `Finding 4`, `fixed in #887`) in committed source. These are internal tracking artifacts — describe *what the code does and why* in plain terms instead. Commit messages and PR descriptions are the place for tracking references, not the code. (Provider/product names like the Codex or Claude CLI are fine — those describe the code, not an audit.)
