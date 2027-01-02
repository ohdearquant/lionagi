---
adr: ADR-0164
status: accepted
kind: retrospective
implementation: implemented
area: flow
date: 2026-12-31
---

# ADR-0164: A flow without a graph class

**Status**: Accepted; that `Graph`, `Edge` and `Node` leave (D4) waits for the maintainer's word before a release, a pre-release included, carries it

**Relations**: beside [ADR-0159](../011-operations/ADR-0159-the-operations-and-a-flow-over-the-runtime.md), which has the record of a flow. On the 2.0 line it takes the place of
[ADR-0004](ADR-0004-directed-graph-structural-invariants.md), [ADR-0023](ADR-0023-dependency-aware-operation-graph-execution-kernel.md) and
[ADR-0033](ADR-0033-operation-graph-orchestration-boundary.md). The text of 2026, with the defects that were found in 1.x, the order of the work and its required checks, is
[this file before 2027-01-01](https://github.com/ohdearquant/lionagi/blob/ff24026d6428ce869185711e2ebc73be3bc5d646/docs/adr/ADR-0164-a-flow-without-a-graph-class.md)

## Context

The maintainer decided three things in December 2026. A flow keeps operations that depend on each other, and the code under it is rewritten. What a program writes with
`operate`, `ReAct`, `run` and `flow` does not change much. The idea of a graph has moved on from lionagi to another project.

In 1.x the builder made a `Graph` of `Node`s and `Edge`s. A flow asked that graph what comes before an operation, and whether there is a cycle. Nothing in lionagi read the rest of
it. Two executors with about 1,700 lines ran it. To try an operation again they changed the graph while it was read.

Three words are used below. An operation is *over* when it has completed, failed, been skipped or been cancelled. A *gate* is an operation whose result can refuse what comes
after it. A *clone* is a new Branch with the tools, the model and the conversation of another.

Out of scope: the runner of flow files in `lionagi.runtime.flow`, which runs the steps of a file in order, and going on with a flow in another process.

## Decisions

### D1: what a program writes

```python
builder = Builder()
costs = builder.add_operation("communicate", instruction="Summarize the costs.", depends_on=[])
sales = builder.add_operation("communicate", instruction="Summarize the sales.", depends_on=[])
report = builder.add_operation(
    "communicate", instruction="Write one sentence on both.", depends_on=[costs, sales]
)

result = await session.flow(builder.get_graph(), max_concurrent=2)
```

- This is written as in 1.x. `depends_on` left out chains the operation after the one added before it, and `[]` is no dependency. An id the builder does not know is an
  `OperationError`, and nothing is added.
- What came before an operation reaches the model in the `context` of its instruction: `<id>_result` for each operation it depends on that succeeded, and what the flow shares.
- What is added to a builder after a flow is over runs in the next one, which is given the results of the first. An operation runs once, whichever flow it is given to.

- **Violated when**: the program above does not run, or an operation that has run is called again.
- **Tests**: `tests/docs/test_examples.py`, `tests/operations/test_builder.py`, `tests/operations/test_flow.py`.

### D2: the graph is its operations

`get_graph()` gives the builder's own list of `Operation`s. `flow` takes any iterable of them and reads it once, as it begins. An `Operation` says itself what it depends on:

```python
class Operation(Element):
    operation: str  # the name of a method of the Branch, or of a function the Session knows
    parameters: dict[str, Any] | BaseModel  # of a pydantic object, its fields
    name: str | None  # node_id of add_operation; the beginning of the id is shown when there is none
    depends_on: tuple[UUID, ...]
    when: Callable[[Mapping[UUID, Any], Mapping[str, Any]], bool | Awaitable[bool]] | None
    branch_id: UUID | None  # the Branch to run on, and then the one it ran on
    inherit_context: bool  # begin with the conversation of the first of depends_on
    is_gate: bool
    execution: Execution  # with status and response
    retry: Operation | None  # the try that followed this one (D6)
```

- The flow checks its operations before it starts one. Each of these is an `OperationError` that names the operation: what is no `Operation`, one that is given twice, one that another
  flow has under way, and, of those that have not run, an id in `depends_on` that is not among them, a cycle, a `branch_id` the Session does not have, and `inherit_context`
  on a Branch other than that of the operation to inherit from, or when that Branch is gone.
- The flow changes neither `parameters` nor `metadata`.
- Why a gate or a failure skipped an operation is its `response`, the dictionary the flow returns for it. So a later flow knows of a gate that refused in an earlier one. One whose
  `when` was false has none.
- An `Operation` can be saved, without its arguments and its `when`, and is not loaded again.

- **Violated when**: a flow that is refused has started an operation, or what an operation waits for is kept anywhere but on the operation.
- **Tests**: `tests/operations/test_operation_node.py`, `tests/conversation/test_flow_tries_and_conditions.py`.

### D3: a condition belongs to the operation

```python
builder.add_operation(
    "communicate",
    instruction="Explain the loss.",
    depends_on=[profit],
    when=lambda results, context: results[profit].total < 0,
)
```

- `when` is called with the results, by id, of the operations it depends on that succeeded, as the flow returns them, and with the context the flow shares. It may be async.
- It is asked last, after a gate that refused and after failures that closed the way. When it is false the operation is skipped, and so is what depends on that alone.
- An error in it is a failure of that operation.
- A function of the program's own with a parameter called `when` is added with `Operation(parameters={"when": ...})`.

- **Violated when**: an error in a condition is told as anything but the failure of its operation.
- **Tests**: `tests/conversation/test_flow_tries_and_conditions.py`, `tests/operations/test_flow_outcomes.py`.

### D4: the graph classes leave, and `Node` with them

- `Graph`, `Edge`, `EdgeCondition`, `Node` and the package `lionagi.protocols.graph` leave. `Session` and `Message` are `Element`s. They were `Node`s, which gave them an `embedding` that
  nothing in lionagi read.
- No class is registered. Which class a saved element may become is [ADR-0001](../002-data/ADR-0001-element-identity-and-polymorphic-serialization-envelope.md) D3 and
  [ADR-0166](../002-data/ADR-0166-what-class-a-saved-element-may-become.md). One case of 1.x is lost by it: a subclass of `Node` made inside a function or another class, loaded by its name in
  the process that made it.
- A Session or a message that 1.x saved loads. Its `embedding`, and the `content` of a Session, go to its `metadata` when they are not empty. A saved `Node`, `Edge` or `Graph` is
  refused, and the guide to stored data shows how to read one with `json`.

- **Violated when**: lionagi has a class of nodes or edges, or a Session that 1.x saved does not load.
- **Tests**: `tests/test_lazy_names.py`, `tests/conversation/test_saved.py`, `tests/conversation/test_message.py`.

### D5: how a flow runs

`Session.flow` and `flow_stream` run one implementation, `lionagi/operations/flow.py`.

1. It checks the operations (D2), holds the flow's Branch and opens the flow's row in the Session's store.
2. It gives each operation its Branch before any starts, from the operations and `max_concurrent`, and never from what happens to overlap. One that names a Branch runs there. One that
   waits for nothing runs on the flow's Branch when it is the only one of its kind or when one runs at a time. Every other gets a clone of the flow's Branch, with the
   conversation as it was when the flow began. The clone of one that inherits is filled as it starts.
3. Each operation is a task. It waits until all it depends on are over, finds whether it runs, waits for its turn on its Branch and for a place among `max_concurrent`, and runs as a
   step of the flow. What is on one Branch runs one at a time.
4. In a reactive flow, and always in `flow_stream`, its result is then read for a `SpawnRequest` and an `EscalationRequest`, alone or in its lists and fields, however deep.
   The operations asked for are added, and depend on this one unless they were asked for as independent. What is to be tried again is tried (D6).
5. Only then is the operation over for those that wait on it.

Whether an operation runs:

- A gate that refuses or fails closes everything after it, also over another operation.
- An operation that fails does not end the flow. One that depends on it runs while another way is open, and with `needs_all_success` not at all. One that an earlier flow
  left cancelled counts as failed.
- An operation that is cancelled ends the flow, and so does a store that does not take a write. Nothing more is started, and every operation that was told as queued is told as over.

What an operation gives:

- What it returned under `context` is merged into the context the flow shares. Something else than a mapping there is a failure of the operation.
- An added operation runs on a clone, also when it names a Branch: a clone of that one, of the Branch of the operation that asked, or of the flow's Branch when it is independent. It
  may not ask for `inherit_context`. One that cannot be added is not run, and is in `dropped_spawns` with the reason. It is not put into the program's builder.
- An operation that has run is not asked again what it wants added, in no flow.
- Closing `flow_stream` early cancels what is under way and waits until it has stopped.

- **Violated when**: a task of a flow lives on after the flow has returned or raised, which Branch an operation gets depends on timing, or the operation of a gate that refused is
  followed by one that depends on it.
- **Tests**: `tests/conversation/test_flow.py`, `tests/conversation/test_flow_tries_and_conditions.py`, `tests/operations/test_flow_outcomes.py`, `tests/operations/test_reactive_flow.py`,
  `tests/operations/test_flow_perf_smoke.py`.

### D6: trying again comes before going on

An operation that returns an `EscalationRequest` with `urgency="blocked"` is tried again, with the reason in its instruction. `context["route"]` of the request goes before the urgency:
`"higher_tier"` is another try, and `"notify"` an event alone. The second try runs before the first is over for those that wait, and is the first's `retry`. If it asks again, a third follows. Several such requests in one result give one try after
the other.

- **The next try** is an operation of its own, with an id, a name, events and a step, and waits for a place like any other. It has the parameters of the one before, with
  the request in its context, and runs on a clone of that one's Branch, so with its model, its tools and its conversation. It is a gate if the first is.
- **What those that wait are given** is the last try: whether it failed or refused, what its result is, and its conversation for one that inherits. The result has the first's id, in
  `when` and in the context, since that is the id the program knows. An operation that a later flow adds behind the first is given the same.
- In what the flow returns each try is under its own id, and under the first id is the request.
- A flow adds at most `max_spawn` operations, tries included.

- **Violated when**: something that waits starts before the last try is over, or is given the request in place of the last result.
- **Tests**: `tests/conversation/test_flow_tries_and_conditions.py`, `tests/operations/test_escalation_routing.py`.

### D7: the arguments of `flow`

| Argument | Says |
| --- | --- |
| `context` | what the flow shares from the beginning |
| `max_concurrent`, `parallel` | how many run at a time: 5, any number with `None`, one with `parallel=False` |
| `default_branch` | the flow's Branch |
| `needs_all_success` | that one failure is enough to skip what depends on it |
| `reactive` | that operations may ask for others; `flow_stream` is always so, and has neither this nor `parallel` |
| `node_builder` | a function that makes the operation from a `SpawnRequest` |
| `max_spawn` | how many operations a flow adds: 50, so that a model that always asks for more comes to an end |

What happens in a flow is told by `session.on("flow.operation.")`, under the name the operation has from beginning to end. An error in one that listens stops nothing. What has to
happen between two operations is an operation between them. A hook that waits, `before_model`, holds back each request to a model, and not an operation that asks none. A program that has to stop a flow cancels the task that awaits it.

- **Violated when**: a flow takes an argument that one of these does already.
- **Tests**: `tests/conversation/test_flow.py`, `tests/conversation/test_hooks_and_events.py`.

## Alternatives considered

- **Keep `Graph` and rewrite only the executors.** Programs that build one by hand keep working. The flow would go on asking two questions of a class of 574 lines, and a second
  try would go on changing it while it is read.
- **Turn a `Graph` into operations at the door of `flow`.** Nothing breaks. lionagi then keeps a general graph class that nothing in it uses, which is what the maintainer has given to
  another project.
- **An ordered list of steps in place of dependencies.** Two operations that join in a third, each as early as it can, is what programs use a flow for.
- **Coroutines and a task group in the program.** A flow would lose its record, its gates, its events and the rule for Branches, or each program would write them.
- **A condition for each dependency**, as `depends_on={profit: lambda result: ...}`. With two of them a reader has to know whether one open way is enough or both are needed.
  DEFERRED until a program shows a case that `when` makes worse.
- **Keep `pause` and `resume`.** Only the command line of 1.x used them, and they stop nothing that is under way. DEFERRED until a program asks.

## Amendment 1 (2027-01-01): what holds for 2.0

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself, and replaces the text of 2026-12-31. What takes their place is
the project's own choice.

- **Changed in D5**: a request was looked for five levels down in a result, and one below that was ignored without a word. No failure had asked for the limit. There is none now.
- **Left without another place**: what was wrong in 1.x (P1 to P6), the order of the two steps (D9), the required checks, and the keys of `metadata` that have no meaning any more.
- **In the migration guide**: the names that left and what to use instead (D8), and the arguments of `flow` that left (D7).
