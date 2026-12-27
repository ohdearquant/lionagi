# CLAUDE.md

Claude Code guidance. Read AGENT.md first (commands, workflow, standards). This file adds architecture depth.

## Architecture

```text
Session (several Branches, one observer, one hook bus)
  └─ Branch (one conversation)
       ├─ msgs / messages  → MessageManager over Pile[RoledMessage] + Progression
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
- **Pile** (`protocols/generic/pile.py`): O(1) UUID-keyed. Thread/async-safe.
- **Progression** (`protocols/generic/progression.py`): Ordered UUID deque, decoupled from Pile.
- **Node/Graph** (`protocols/graph/`): Node = Element + content + embedding. Graph = directed.

### Message Types (`protocols/messages/`)

```text
RoledMessage
├── System, Instruction, AssistantResponse
├── ActionRequest (tool call from LLM)
└── ActionResponse (tool result back to LLM)
```

### Flow (`operations/flow.py`)

`Session.flow()` runs a graph built with `OperationGraphBuilder`; `Session.flow_stream()` yields each result as it comes. The same `branch=` reuses the Branch without cloning, so its conversation goes on.

### Tools / Utilities / Config

- **Tools** (`protocols/action/`): `Tool` and `FunctionCalling` derive a schema and call the function, registered with `branch.register_tools()`. Sync, async and MCP.
- **Utilities** (`ln/`): `alcall()`, `bcall()`, `race()`, `retry()` · `fuzzy_json()` for malformed LLM JSON · `Undefined`/`Unset` sentinels (`is_sentinel()`).
- **Config** (`config.py`): `AppSettings` from env. Defaults: `LIONAGI_CHAT_PROVIDER=openai`, `LIONAGI_CHAT_MODEL=gpt-4.1-mini`.

## Key Design Patterns

- **Lazy imports**: `__init__.py` uses `__getattr__`, so a name is loaded when it is first used.
- **Pile + Progression**: Storage (dict) and ordering (deque) are independent. Multiple orderings over same Pile.
- **Observable** (`protocols/_concepts.py`): runtime-checkable **Protocol** — admission is **structural**. Any object exposing an `id` satisfies `isinstance(item, Observable)` and is admissible to a `Pile`; inheritance is not required and `Element` does *not* inherit it (a Protocol cannot be a pydantic base — Element conforms via its `id` field). Id resolution (`ID.get_id`, `validate_order`) and `item_type` validation are structural to match, so a duck-typed item can be admitted, found, and removed by identity. **This is intentional, not a defect** — a 2026-07 change briefly made admission nominal (inheritance-only) and that was a regression. Do not "harden" it back to inheritance; the contract is guarded by `tests/protocols/test_observable_protocol.py`. (Serializing a Pile still requires items to be Element-shaped, since dumping calls `to_dict()`.)
- **Serialization**: `element.to_dict(mode="python"|"json"|"db")`.

## Code Conventions

- **No internal references in code comments or docstrings.** Never embed internal audit IDs, review-bot mentions, PR/issue numbers, or finding labels (e.g. `AUDIT-005`, `Codex #1278`, `Finding 4`, `fixed in #887`) in committed source. These are internal tracking artifacts — describe *what the code does and why* in plain terms instead. Commit messages and PR descriptions are the place for tracking references, not the code. (Provider/product names like the Codex or Claude CLI are fine — those describe the code, not an audit.)
