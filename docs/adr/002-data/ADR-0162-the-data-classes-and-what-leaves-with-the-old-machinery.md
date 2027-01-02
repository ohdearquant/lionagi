# ADR-0162: The data classes that stay, and the old machinery that leaves

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: data
- **Date**: 2026-12-27
- **Relations**: under [ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md); beside [ADR-0161](../006-command/ADR-0161-hooks-and-events-of-a-session.md), which has the hooks.
  The classes of a graph are [ADR-0164](../012-flow/ADR-0164-a-flow-without-a-graph-class.md)'s, `Spec` and `Operable` are
  [ADR-0163](../011-operations/ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md)'s. The text of 2026, with the forms that were weighed and the order of the work, is
  [this file before 2027-01-01](https://github.com/ohdearquant/lionagi/blob/0f1dcbe55c5a236e33c79cc7f013171fc956aacd/docs/adr/ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md)

## Context

`Branch`, `Session`, the operations and a flow run on `lionagi/runtime`. Their data classes and helpers come from three packages that 1.x had: `lionagi/protocols`,
`lionagi/ln` and `lionagi/libs`. In 1.x those held much that the runtime does now: queues for model calls, managers of messages and of tools, mailboxes between Branches,
logs. They also held collections of lionagi's own, and helpers that needed `anyio`, `orjson` and `pyyaml`.

On 2026-12-27 the maintainer said that 2.0 should not need heavy data types of its own, and asked which of these packages it still needs. This record is the answer.

## Decision

### D1: the rule

A class of the three packages is public when a program that uses a `Branch`, a `Session` or a flow is handed one or hands one in, and Python has no type that does the same
work. A helper stays when lionagi calls it. Everything else leaves, and the
[migration guide](../../migration/1.x-to-2.0.0-code.md) says what takes its place.

- **Violated when**: one of the packages keeps a name that no program is handed and lionagi does not call.
- **Tests**: none of its own. D2 to D7 are what it comes to, and have theirs.

### D2: the classes that stay, and Python's collections

| Path | Names |
| --- | --- |
| `lionagi` | `Element`; `Message`, `System`, `Instruction`, `AssistantResponse`, `ActionRequest`, `ActionResponse`; `Tool`, `LionTool`, `MCPSecurityConfig`, `ActionGovernanceDeniedError`; `ContextProvider`, `ContextProviderRegistry`, `ProviderReport`; `MemoryStore`, `InMemoryStore`, `MemoryItem`, `MemoryQuery`; `SpawnRequest`, `EscalationRequest` |
| `lionagi.conversation.message` | `RoledMessage`, `MessageContent` and the contents of each, `MessageRole`, `SenderRecipient`, `MESSAGE_FIELDS`, `validate_image_url` |
| `lionagi.conversation.element` | `ID`, `EventStatus`, `Execution` |

- Each class is defined beside what uses it: in `lionagi/conversation`, and the two requests of a flow in `lionagi/operations/node.py`. There is no package `lionagi.protocols`.
  What was saved under a path of it loads, because a class of lionagi is looked up by its name.
- The message classes stay because no type of Python says which kind of message it is, what it holds and how a model is shown it.
- `branch.messages` and `session.branches` are tuples, and `branch.progression` is a tuple of ids. `Pile` and `Progression` have left: they did what a dictionary and a list do.
- **A tuple and not a list.** A program that appends to it gets an error. A list would take the message, and the Branch would never see it.
- A program adds and removes with `branch.msgs`, and finds a Branch with `session.get_branch`. `id in branch.messages` is `False` and raises nothing, where a `Pile` knew
  its ids. The guide says so beside what to write instead, `id in branch.msgs`.
- A Branch or a Session that 1.x saved loads, with its messages and Branches in order. A function reads the saved form of a `Pile`, without the class. Logs saved with a
  Branch are left out.

- **Violated when**: appending to `branch.messages` raises nothing, or a saved Branch comes back with its messages in another order,
  or data saved under `lionagi.protocols` does not load.
- **Tests**: `tests/conversation/test_messages.py`, `tests/conversation/test_saved.py`, `tests/conversation/test_branch.py`, `tests/test_class_registry.py`, `tests/test_lazy_names.py`.

### D3: one class has a Branch's messages and one its tools

`branch.msgs` is a `Messages`:

```python
class Messages:
    messages: tuple[RoledMessage, ...]
    progression: tuple[UUID, ...]
    system: System | None
    instructions: tuple[Instruction, ...]  # and assistant_responses, action_requests, action_responses
    last_instruction: Instruction | None  # and last_response

    def get(self, message_id: RoledMessage | UUID | str) -> RoledMessage: ...
    def add(self, message: RoledMessage) -> RoledMessage: ...
    def remove(self, message_id: RoledMessage | UUID | str) -> RoledMessage: ...
    def set_system(self, system: System) -> None: ...
    def clear(self) -> None: ...
```

- A message is made with its class, `Instruction(...)`, and edited on itself.
- The system message is the one the program gives. 2.0 has no prompt of its own to put before it: on 2026-12-31 the maintainer found that the one 1.x had took its length and
  showed no effect.
- The tools of a Branch are in a `Tools`, which the Branch keeps to itself. It gives the model the schemas and sends each call to the actor. `FunctionCalling` is the record
  of one call: the function, the arguments, the result and the status. It runs nothing.
- What runs before and after a tool are the hooks of the Session (ADR-0161). A tool has none of its own.

- **Violated when**: a second class adds to the messages of a Branch, or a tool runs without the actor.
- **Tests**: `tests/conversation/test_messages.py`, `tests/conversation/test_tools.py`.

### D4: no `Event` to invoke, and no log beside the store

- `Event`, `Processor` and `Executor` have left. What is invoked and has a status is an `Operation` of a flow. `from lionagi import Event` is an `ImportError`: the name is not
  given to the runtime's event, or a program of 1.x would get an object of another class.
- The logs of a Branch have left, as the maintainer decided on 2026-12-31: the record of runs takes their place. `store.calls(run)` gives each call of a model with its tokens,
  cost, time and error, `store.runs()` the runs, and `metadata["model_response"]` of an answer what the provider said of it. Both methods are for reading. A store of the
  program's own need not have them.

- **Violated when**: a call of a model that failed is in no row, or a Branch keeps a second record of its calls.
- **Tests**: `tests/runtime/test_runstore.py`, `tests/runtime/test_plain.py`, `tests/conversation/test_saved.py`.

### D5: no mailbox between Branches

A Session sends no messages from one Branch to another. Nothing in lionagi did.

| A program that | does |
| --- | --- |
| hands one Branch's answer to another | gives it as `context` of the next call, or as an edge of a flow |
| lets a model ask another | delegates between actors ([ADR-0160](../004-actor/ADR-0160-delegation-between-actors.md)) |
| wants a queue between two tasks | uses `asyncio.Queue` |

- **Violated when**: a Session has a queue of messages between its Branches.
- **Tests**: `tests/conversation/test_session.py`.

### D6: the helpers

- `lionagi` itself gives `alcall`, `lcall`, `to_list`, `to_dict`, `json_dumps`, `DataClass`, `Params`, `Undefined` and `Unset` of `ln`. `lionagi.libs` gives `nget`, `nset` and
  `npop`, which the guide names to users of `Note`. The rest of `libs` serves lionagi.
- `lionagi.ln.concurrency` is written over `asyncio`: `CancelScope`, `move_on_after`, `TaskGroup`, `create_task_group`, `Lock`, `Semaphore`, `CapacityLimiter`, `run_sync` and
  `is_coro_func`. What only named something of Python's has left.
- **Why not `asyncio.TaskGroup`.** On Python 3.11 and 3.12 a failure in it leaves its host counted as cancelled, and a timeout around it no longer knows its own cancellation. It
  also goes on when one of its tasks is cancelled by itself.
- **Why not `asyncio.Lock` and `asyncio.Semaphore`.** They stay with the first event loop that waited on them, and a `Session` outlives one.
- `lionagi.testing` scripts a model and has nothing else ([ADR-0052](../013-testing/ADR-0052-supported-validation-and-testing-surfaces.md)).

- **Violated when**: a failed group leaves its host counted as cancelled, or a lock that one event loop waited on cannot be waited on in the next.
- **Tests**: `tests/libs/concurrency/`.

### D7: the dependencies, and what is written without the others

lionagi requires `httpx`, `pydantic`, `tiktoken` and `typing-extensions`.

- **`httpx`** sends the requests of the model backends. The maintainer chose it on 2026-10-22 over a design on the standard library alone. Each event loop
  has one client, which keeps an unused connection for a minute and is closed when the loop ends. The time limit of a request is for the whole answer, its headers and its
  body. A client on `urllib` opened a connection for each call, which is 30 to 45 ms to a provider nearby, measured on 2027-01-01.
- **`tiktoken`** counts the input. An estimate in its place is DEFERRED: a limit that is wrong by a tenth fails a request at the provider. It is taken up again when a tokenizer
  of our own can count for these models.
- **`orjson`** has left because `orjson.dumps` can overflow the heap on nested arrays (PYSEC-2026-4406), and no release of it had a fix.
- `anyio`, `sniffio`, `pydantic-settings`, `pyyaml` and `packaging` have left because little of each was used. That is the project's own choice. `httpx` installs `anyio`, and lionagi does
  not import it.

**JSON is what Python's `json` writes and reads.** `json_dumps` first turns a value into what `json` takes: a date and a UUID into text, a dataclass, a pydantic model and a
`Mapping` into an object, a set into a list, a key into its text. What has no form is a `TypeError` that names the type.
A key comes back as text, then, and of two keys with one text, `1` and `"1"`, the later one stands. An integer may have as many digits as Python converts, which is 4,300
unless the program changes it. A longer one is a `ValueError` when it is written and a `JSONDecodeError` when it is read.

- `NaN` and the infinities are written as `null`, and a `ValueError` with their place when `check_non_finite=True`, as it is for everything that is saved.
- `json_loads` takes one document in UTF-8. It refuses `NaN`, `Infinity`, a float too large for a double and half of a surrogate pair, none of which could be written again. Each
  refusal is a `JSONDecodeError`.
- How deep a value may be nested is what Python can follow. Past that, writing raises a `TypeError` and reading a `JSONDecodeError`, and never a `RecursionError`. The two
  depths differ, and both differ between releases of Python.
- `json` is slower than `orjson`.

**YAML is for a model to read.** lionagi writes text, numbers, `true`, `false`, `null`, lists, and mappings with text or whole numbers as keys as PyYAML does. Anything else is
written in its place as the JSON text, and bytes as base64 text, so one date in a context does not turn the whole prompt into JSON.

**The settings are TOML.** 2.0 reads the user's `settings.toml`, and only `lionagi.plugins` does: which plugins are off and which are trusted. It reads no file of a project
directory and no `settings.yaml`, and does not say so when one is there. A plugin that only a `settings.yaml` names as trusted does not run. `tomllib` does not write, so
a small writer records a plugin that the user trusts.

- **Violated when**: a value under text keys is saved and comes back as another one without an error, a package outside the four is imported without its extra, or a plugin that only a
  `settings.yaml` names as trusted is used.
- **Tests**: `tests/libs/test_json_text.py`, `tests/libs/test_json_load.py`, `tests/libs/schema/test_minimal_yaml.py`, `tests/test_dependencies.py`,
  `tests/backends/test_transport.py`, `tests/plugins/test_trust.py`, `tests/plugins/test_toml.py`.

## Alternatives considered

- **Keep `Pile` and `Progression` without the methods nobody uses.** Programs that read `branch.messages[id]` would keep their code. It kept most of 1,520 lines, with locks of their
  own for threads and for tasks. The common uses, a loop, a length and a place, work the same on a tuple.
- **A read-only collection of our own that also takes ids.** It would close the case `id in branch.messages`. It is again a collection of our own, for one use.
- **A light message class.** `branch.messages` would hold records of a role and a text. Each program that reads `message.content.instruction`, or tells a tool's answer from
  a model's, would change, and how a model is shown a message would move and not shrink.
- **Move the classes to `lionagi/conversation`.** Cleaner to read, and one more edit in each program for nothing it gains.
- **Keep the mailboxes.** Nothing used them, and delegation (ADR-0160) gives an answer and a record, which a mailbox has not.
- **Keep `anyio` for programs on trio.** The runtime uses `asyncio` directly, so a Branch does not run on trio with it either.

## Amendment 1 (2027-01-01): what holds for 2.0, and JSON without the limits of `orjson`

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice. This text
replaces the record of 2026-12-27 and its six amendments.

- **Changed in D7**: the output of `orjson` was the reference for `json_dumps`, byte for byte, with its refusals, and it no longer is. No failure had asked for it. The reason
  given was that a hash of a saved text stays the same, and nothing in 2.0 compares such a hash with one of 1.x. Its cost was data that could not be saved: a Branch whose
  metadata held an integer past 64 bits, a number as a key or a `time` with a time zone raised a `TypeError`. An integer past 64 bits in a document was read as a float,
  and so lost its last digits. Each float was also checked for how its exponent is written.
- **What that gives up**: a float below 0.0001 has another text than in 1.x (`1e-07` for `1e-7`), so a hash over such a text differs. The guide says so.
- **Left without another place**: the lines counted in each package, the table of what two forms of the collections cost a program, the order of the work and its required
  checks, and the lists of the names that left. The guide has those names.

## Amendment 2 (2027-01-02): the package `lionagi.protocols` leaves

On 2027-01-02 the maintainer asked whether the package is still needed, and said that its old import paths need not be kept. That it leaves, and where each class goes, is the
project's own choice.

- **Changed in D2**: the classes that stay are in `lionagi/conversation`, the one part that makes and reads them, and the two requests of a flow are beside `Operation`. 24 files
  became six and two additions to files that were there. The classes a program is handed most are imported from `lionagi`.
- **No module passes the old names on.** An import from `lionagi.protocols` is a `ModuleNotFoundError`, and the guide has a row for each name.
- **What that costs**: a program that imports a message class from its 1.x path changes that line. `message.py` has all kinds of message in one file of some 950 lines.
- **Left without another place**: `to_uuid` and `canonical_id`, which nothing in lionagi called. `ID.get_id` takes an id, its text or an object with an `id`. It does not look at
  an attribute `_id`.
