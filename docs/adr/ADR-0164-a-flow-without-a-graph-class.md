# ADR-0164: A flow without a graph class

- **Status**: Accepted; that `Graph`, `Edge` and `Node` leave (D4 and D8) waits for the maintainer's word before a
  release, a pre-release included, carries it
- **Kind**: Aspirational
- **Implementation-status**: implemented: both steps of D9 are done
- **Area**: operations
- **Date**: 2026-12-31
- **Relations**: amends [ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) D7 with Amendments 3 and 13,
  [ADR-0162](ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) D2 and D7,
  [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md) D2 (one kind of event) and
  [ADR-0001](ADR-0001-element-identity-and-polymorphic-serialization-envelope.md) D3 and D4; on the 2.0 line takes the place of
  [ADR-0004](ADR-0004-directed-graph-structural-invariants.md),
  [ADR-0023](ADR-0023-dependency-aware-operation-graph-execution-kernel.md) and
  [ADR-0033](ADR-0033-operation-graph-orchestration-boundary.md);
  holds in D5 the rule of placement that [ADR-0145](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0145-lionagi-2-0-0-compatibility.md)
  Amendment 3 decided

## Context

The facts below were read, and the small ones run, at commit `85b790d89168a1fac12e7a2789cadc6394f7b483`.

The maintainer has decided three things. A flow keeps operations that depend on each other, and the code under it is rewritten. What a
program writes with `operate`, `ReAct`, `run` and `flow` does not change much. The idea of a graph has moved on from lionagi to another
project. This record says what follows from them.

**P1. A graph is kept so that each operation can know what it waits for.** The builder makes a `Graph` of `Node`s and `Edge`s, and the flow
asks it two things: which operations come before this one, over which edges, and is there a cycle. Everything else `Graph` does (paths,
sorting, replacing and splicing nodes, a cache of neighbours, drawing) has no reader in lionagi, except the splice, which P3 is about.

**P2. There are two executors and a layer between them and the runtime.** `DependencyAwareExecutor` and `ReactiveExecutor` have about 1,700
of the 2,049 lines of `operations/flow.py`. The flow over the runtime puts what they do on the record of the runtime, from outside. Much of the
first serves the command line of 1.x, which 2.0 does not have: a flow restored half done, a flow that a person pauses and steers, a
result kept for a command that failed.

**P3. The flow changes the graph while it runs.** An operation may ask to be tried again. The second try is then spliced between it and what
depends on it. Tasks that already wait hold the old edges, so a chain of replacements is kept beside the graph and followed wherever an
operation looks at what came before it.

**P4. Part of the builder does not work.** Each of these was run with a scripted model:

| Method | What happens |
| --- | --- |
| `expand_from_result` | every operation that asks a model fails: the ids it adds go into the model's request |
| `add_conditional_branch` | both branches run, since its edges have no condition, and both fail on an argument given twice |
| `add_aggregation` | works, and sends the provider two fields of its own, `aggregation_sources` and `aggregation_count` |
| `add_operation(inherit_context=True)` without `depends_on` | the conversation is not inherited, and nothing says so |
| `flow(verbose=True)` | shows no progress: only a failure is written at a level the logger is set to |

**P5. `Session` and `Message` are graph nodes.** From `Node` they get `content`, `embedding` and a registration of every subclass by its full
name. No code in lionagi reads `embedding`. A `Session` has no use for `content` either. The registration is needed for one case only, a class
made inside a function or inside another class. Any other is found in the module its name gives, once the program has imported that module or
allowed it, as a subclass of `Element` is.

**P6. Some of what a flow does is wrong or is not told.** Each of these was run with a scripted model:

| Case | What happens |
| --- | --- |
| a condition raises | the operation counts as failed, but keeps the status `PENDING`, no event says that it is over, and the stream calls it completed |
| an operation names a Branch the Session does not have | it runs on the flow's Branch, and a line at debug level says so |
| a second flow of a builder whose first had an operation with `inherit_context` that ran on a clone | it is refused, for the operation that has already run |
| a gate is tried again | the second try is no gate, so its refusal closes nothing |
| a second reactive flow of a builder | what an operation asked for in the first is done again: it is tried again, and what it added is added and run once more |

| Concern | Decision |
| --- | --- |
| What a program writes | D1: the builder, `flow` and `flow_stream` as they are |
| What the builder gives the flow | D2: the operations; each names those it depends on |
| A condition | D3: `when=` of the operation |
| The classes | D4: `Graph`, `Edge`, `EdgeCondition` and `Node` leave; `Session` and `Message` are `Element`s |
| How a flow runs | D5: one implementation, in the Session, on the runtime's record |
| An operation that is tried again | D6: before anything that depends on it goes on |
| The arguments of `flow` | D7: eight stay |
| What leaves | D8 |
| Order | D9: two changes |

Out of scope:

- Where `lionagi.operations` and the rest of `lionagi.protocols` live in the end.
- The runner of flow files in `lionagi.runtime.flow`. It runs the steps of a file in order, with none that joins two others, and stays.
- Choosing a model for a second try (ADR-0038, proposed). It goes to the same model, as today.
- Going on with a flow in another process. A flow of 2.0 is over when it returns.

## Decision

### D1: what a program writes stays

```python
builder = Builder()
costs = builder.add_operation("communicate", instruction="Summarize the costs.", depends_on=[])
sales = builder.add_operation("communicate", instruction="Summarize the sales.", depends_on=[])
report = builder.add_operation(
    "communicate", instruction="Write one sentence on both.", depends_on=[costs, sales]
)

result = await session.flow(builder.get_graph(), max_concurrent=2)
```

This program and those of the documentation run unchanged. These stay with the meaning they have:

- `add_operation(operation, node_id, depends_on, inherit_context, is_gate, branch, **parameters)`, which returns the id. `depends_on` left out
  chains the operation after the one added before it, `[]` is no dependency, and an id the builder does not know is an `OperationError`.
- `Session.flow`, `flow_stream`, `operation`, `register_operation` and `run_operation`.
- What a flow returns, key by key, and `FlowEvent`. The key `run` is new
  ([ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) Amendment 2).
- `SpawnRequest` and `EscalationRequest`, returned by an operation of a reactive flow.
- A second flow of the same builder runs what was added since the first. Results of the first are given to the new operations.
- What came before an operation reaches the model as today: the `context` of its instruction has `<id>_result` for each operation it depends on
  that succeeded, and what the flow shares. A failed or skipped one is left out.

### D2: the graph is its operations

`get_graph()` returns the builder's own list of `Operation`s, in the order they were added, so what is added later is in a list that a program
already has, as it is in a `Graph` today. `flow` takes any iterable of them and reads it once, when it begins. An `Operation` says itself what it
depends on:

```python
class Operation(Element):
    operation: str  # the name of a method of the Branch, or of a function the Session knows
    parameters: dict[str, Any]
    name: str | None  # node_id of add_operation; the beginning of the id is shown when there is none
    depends_on: tuple[UUID, ...]
    when: Callable[[Mapping[UUID, Any], Mapping[str, Any]], bool | Awaitable[bool]] | None
    branch_id: UUID | None
    inherit_context: bool  # the conversation of the first of depends_on
    is_gate: bool
    execution: Execution  # with status and response, as today
    retry: Operation | None  # the try that followed this one (D6)
```

- A program that makes its operations by hand writes `Operation(operation="chat", parameters={...}, depends_on=(first.id,))`.
- `parameters` also takes a pydantic object, whose fields are the arguments. Today such an operation fails.
- The flow checks its operations before it starts one. An id in `depends_on` that is not among them, an id that comes twice, a cycle and a
  `branch_id` the Session does not have are each an `OperationError` that names the operation. So is `inherit_context` on a Branch that is not the
  one to inherit from, as today, but only of an operation that has not run.
- An operation that another flow has under way is an `OperationError` too, in the flow that is started second. Once the first is over, any flow
  may have it.
- The flow does not change `parameters`. What came before an operation is added to what it is called with. Today it is written into them.
- An operation that is chained inherits from the one before it. The first of a chain has nothing to inherit, and that is no error.
- What the flow needs is in fields. `metadata` is the program's own. The keys `reference_id`, `display_name`, `is_gate`, `inherit_context`,
  `primary_dependency`, `branch_id`, `parent_id`, `escalated_from`, `aggregation` and `runs_on_any_outcome` have no meaning in it any more, and
  the flow writes none. The last lets an operation run whatever became of those before it. Nothing in 2.0 sets it.
- Why an operation was skipped is its `response`, the dictionary the flow returns for it. Today it is in `metadata`, under `skip_reason_` and
  more. So a later flow knows of a gate that refused in an earlier one, as it does now. One skipped because `when` was false has none.
- The flow writes the Branch an operation ran on to `branch_id`, as today. One that a later flow adds can so inherit from it.
- The state of an operation stays on it, so it runs once, whichever flow it is given to.

`Operation` stays at the path it has, and so does `Builder`, now under that name only.

### D3: a condition belongs to the operation

In place of a condition on an edge, `add_operation` and `Operation` take `when=`:

```python
builder.add_operation(
    "communicate",
    instruction="Explain the loss.",
    depends_on=[profit],
    when=lambda results, context: results[profit].total < 0,
)
```

- It is called with the results of the operations it depends on that succeeded, by id, and with the context the flow shares. It may be async.
  The id is the one in `depends_on`, and of an operation that was tried again the result is that of the last try.
- It is asked last: after a gate that refused, and after operations that failed or were skipped have closed the way. When it is false the
  operation is skipped, and what depends on that alone is skipped with it, as for an edge today.
- An error in it is that operation's failure. It has the status `FAILED`, and its event and the stream say so. Today they do not (P6).
- It is given the results as the flow returns them. A condition on an edge was given them turned into dictionaries.
- An edge's condition closed one way of several. A program that used that writes the choice out in `when`, where it can see all of them.
- A function of the program's own with a parameter called `when` is added with `Operation(parameters={"when": ...})`.

### D4: the graph classes leave, and `Node` with them

- `Session` and `Message` are `Element`s, as `Branch` is. `Message` keeps `content`, with how it is read and saved.
- No class is registered any more. A program that had a subclass of `Node` makes it one of `Element` with a field `content`.
- Saved data has the full name of its class, and that name is not trusted, since importing a module runs its code. Loading looks for the class in
  the modules that are already imported. It imports a module only when the name begins with `lionagi.` or with a prefix that the program allowed
  with `lionagi.ln.register_type_prefix()`. Any other name is refused before anything is imported. A class that is found and is no `Element`
  is refused too. This is the rule of ADR-0001 Amendment 1, and it holds today.
- One case is lost: an object of a subclass of `Node` that was made inside a function or inside another class loaded from its saved data in the
  process that had made the class. It is an error now, which says that the class has to be at the top of a module.
  `from_dict` of that class itself still loads it, since no name has to be looked for.
- A Session or a message that 1.x saved still loads. What it holds in `embedding`, and a Session in `content`, goes to its `metadata` under the
  same key when it is not empty, and under that key with `_1x` after it where the program's own metadata has the key.
- A saved `Node`, `Edge` or `Graph` of the program's own is refused. The error names the guide, which shows how to read one with `json`.

`Graph`, `Edge`, `EdgeCondition`, `Node` and the package `lionagi.protocols.graph` leave, with `RelationError`, which only they raised, and
the base classes `Condition` and `Relational`.

### D5: one implementation, on the runtime's record

`Session.flow` and `flow_stream` run the same code. It lives in `lionagi.conversation`, takes the place of both executors and of the layer
between, and has no public name of its own.

1. It checks the operations (D2), opens the flow's row in the Session's store and holds the flow's Branch.
2. It gives each operation its Branch, once and before any starts, from the operations and `max_concurrent` and never from what happens to
   overlap. An operation that names a Branch runs there. One that names none and waits for nothing runs on the flow's Branch when it is the
   only one of its kind or `max_concurrent` is 1. Every other gets a clone of the flow's Branch: two or more that could run at once, and one that
   waits for others. The Session holds the clones, and `operation_branches` in the result says which Branch each operation had.
   The clone of an operation that inherits is filled when it starts. Any other clone holds the conversation as it was when the flow began, and that of an operation
   added later the conversation at that moment.
3. Each operation is a task. It waits until all it depends on are over, decides whether it runs (gates, failures, `when`), waits for its turn
   on its Branch and for a place among `max_concurrent`, and runs as a step of the flow.
4. A reactive flow, and `flow_stream`, then reads what it returned for requests. It adds the operations asked for, which depend on this one
   unless they were asked for as independent, and tries again what asked for that (D6). An added operation is checked as in D2. One that does not
   pass is not run and is in `dropped_spawns` with the reason, as today; an id in `depends_on` that is not in the flow is a new reason.
5. Only then is the operation over for those that wait on it.
6. The row is closed with how the flow ended, and with the names of the operations that completed, failed and were skipped.

These stay as they are, and the tests that say so stay with them:

- An operation that fails does not end the flow. One that depends on it runs while another way is open, or not at all with
  `needs_all_success`. The reasons in the results of skipped operations keep their codes.
- A gate that refuses closes everything after it. So does a gate that fails.
- An operation that is cancelled ends the flow, and so does a store that does not take a write. Nothing more is started.
- Every operation that was told as queued is told as over, however the flow ends.
- What an operation returned under `context` is merged into the context the flow shares. If it is not a mapping the operation has failed.
- An added operation runs on a clone, also when it names a Branch, and may not ask for `inherit_context`.
- Closing `flow_stream` early cancels what is under way and waits until it has stopped.

These change, beside what D2, D3 and D6 say:

- An operation that is added while the flow runs, without one it follows, is given a clone of the flow's Branch and not of the Session's
  default one.
- The operations a flow adds are not put into the program's builder. An operation that has run is not asked again what it wants added or tried
  again, whichever flow it is given to.
- An operation that an earlier flow left cancelled opens no way to what depends on it, as a failed one does not. Today it opens one unless
  `needs_all_success` is set, and the dependent runs without its result.
- An event has the operation's name from beginning to end. Today it changes to the name of the Branch, when that has one, once the operation
  starts. The Branch's id is in the event.
- When a flow ends with an error of its own, what was told as queued is told as cancelled. Today a reactive one leaves it queued, unless it was
  cancelled or the store refused a write.

### D6: trying again comes before going on

An operation that returns an `EscalationRequest` with `urgency="blocked"` is tried again with the reason in its instruction, as today, and
`context["route"]` of the request goes before the urgency, as today. The second try runs before the first is over for those that wait (step 4
above), and is the first's `retry`. If it asks again, a third follows, up to `max_spawn`. Several such requests in one result give one try after
the other.

**The second try** is an operation of its own, with an id, a name, events and a step on the record:

- It waits for no operation. It does wait for a place among `max_concurrent` like any other. The first has given up its own, and its turn on its
  Branch.
- It runs on a clone of the first's Branch, made at that moment. So it has the tools of the first and no others, and its conversation.
- It has the parameters of the first, with the context the first was given. The request is added to that as `<first id>_result`. This is as today.
- It is a gate if the first is. Today it is not (P6).

**What those that wait are given** is the last try. Everything D3 and D5 say of an operation one depends on is asked of its last try: whether it
failed or was refused as a gate, and what its result is. The result has the first's id, in `when` and in the context, where it is
`<first id>_result`. Today the context has it under the id of the last try, which the program does not know. An operation that inherits the
conversation takes that of the last try. Today it takes that of the first.

So nothing that waits has to be told of a replacement, and no operation is moved. In what the flow returns each try is under its own id, and the
result under the first id is the request, as today. An operation that a later flow adds behind the first is given the last try as well, since
`retry` is on the first. Today the later flow tries the first again and asks the model once more (P6).

### D7: the arguments of `flow`

| Argument | In 2.0 |
| --- | --- |
| `context`, `parallel`, `max_concurrent`, `default_branch`, `needs_all_success`, `reactive`, `node_builder`, `max_spawn` | stay; `flow_stream` has them all but `parallel` and `reactive`, and so gains `needs_all_success` |
| `verbose` | leaves; `session.on("flow.operation.")` tells of each operation |
| `on_progress`, `on_op_complete`, `on_branch_created` | leave; `session.on("flow.operation.")`, whose events name the operation, its state and its Branch. An error in one that listens is kept in `session.bus.errors` and stops nothing, and an async one is not waited for |
| `on_operation_starting`, `on_operation_ended` | leave; what has to happen between two operations is an operation of its own between them. It is skipped when the one before it failed, and cannot be put around an operation that is added |
| `spawn_branch_setup` | leaves; the event `flow.operation.queued` names the Branch of an added operation before it starts, with the same limits |
| `spawn_type` | leaves; a subclass of `SpawnRequest` is found as one is |
| `executor_ref`, with `pause`, `resume` and `inject` | leaves; a `before_model` hook of the Session that waits holds every request to a model back, and an operation adds others by returning a `SpawnRequest` |
| `merge_response_context` | leaves; a result is merged only under the key `context`, so another key keeps it out |
| `alcall_params` | leaves; `max_concurrent` says how many run at a time. The timeout, retries and pace it gave each operation of a flow that is not reactive are written in the operation: `call_params` for tools, those of the model for requests, or a function of the program's own |

Left out, `max_concurrent` is 5, for `flow` and for `flow_stream`. `None` is no limit. The variable `LIONAGI_MAX_CONCURRENCY`, read for that case, leaves.

The event `flow.operation.paused` leaves with `pause`. The text a person sends to a running flow (`operator_messages` in the context) was
put into the next instruction. It becomes an entry of the context like any other.

### D8: what leaves

| Name | Use instead |
| --- | --- |
| `Graph`, `Edge`, `EdgeCondition` of `lionagi` and `lionagi.protocols.graph` | the operations, `depends_on=` and `when=` |
| `Node` | `Element`, with the field `content` in a class of your own |
| `OperationGraphBuilder` | `Builder`, the same class |
| `Builder.graph` | `Builder.get_graph()` |
| `Builder.add_aggregation` | `add_operation(..., depends_on=[...])` |
| `Builder.expand_from_result`, `ExpansionStrategy` | a loop that calls `add_operation` for each item, then a second flow; or an operation that returns `SpawnRequest`s |
| `Builder.add_conditional_branch` | `when=` |
| `Builder.get_unexecuted_nodes`, `mark_executed`, `get_node_by_reference` | a comprehension over `get_graph()` with `status` or `name`; a second flow skips what has run without being told |
| `Builder.visualize`, `visualize_state`, `Graph.to_networkx`, `Graph.display` and the extra `graph` | the guide has a function that writes the operations as a Mermaid diagram |
| `create_operation` | `Operation(...)` |
| `Operation.invoke`, `request`, `graph_id`, `completion_event` | `branch.communicate(...)` and the others, or `session.run_operation(...)`, for one operation without a flow |
| `flow`, `flow_stream`, `DependencyAwareExecutor`, `ReactiveExecutor` of `lionagi.operations` | `Session.flow` and `Session.flow_stream` |
| `cleanup_flow_results` | a comprehension over `operation_results` |
| `EscalationRequest.blocking` | `urgency == "blocked"` |
| `RelationError` | nothing raises it; a flow raises `OperationError` |

Each has a row in the guide, and so has each argument of D7.

### D9: order

1. The flow: D2, D3, D5, D6 and D7, with the rows of D8 about the builder and the executors. `Graph`, `Edge` and `EdgeCondition` leave here,
   because nothing reads them after it.
2. `Node`: D4 and its row.

The warnings of 1.x are a change of their own on that line.

## Required checks

- The programs of `docs/api/flow.md` run as they are.
- For every behaviour listed in D5, the tests that hold it today pass with no change but how a graph is made and how an event is heard. The pull
  request lists each test that is removed, with the row of D7 or D8 that removes it. A test that fails for another reason is a defect of the
  change.
- The same flows, run before and after with a scripted model, give the same results, requests, order of events and rows in the store. They cover
  a chain, two that join, a gate that refuses, a failed operation with and without `needs_all_success`, added operations, a second try, an
  inherited conversation and two flows of one builder. They are run with `flow` and with `flow_stream`. Ids are compared by the order in which
  operations were added, and the order of events for each operation and between operations that depend on each other. A difference is one that
  this record names.
- The same for these together, in one flow and across two flows of one builder: a second try before a join, a gate that is tried again and
  refuses, a gate that refused in the first flow, an operation of the second that inherits from one of the first, and one behind an operation
  that was tried again. The second flow adds and tries again nothing that the first did.
- A test that holds a behaviour of D5 through `on_operation_ended` or another argument that leaves is written anew and not removed.
- `when` that is false, that is async, that raises, and that reads two results. A cycle, an unknown id and an id given twice are refused before
  a model is asked.
- A flow that is given an operation of a flow under way is refused before it starts anything, and the first flow goes on as if alone.
- What waits for an operation that is tried again starts after the last try, with `max_concurrent=1` too, and the test reads what `when` and the
  model were given: the result of the last try, under the first id.
- An added operation with an id in `depends_on` that the flow does not have is dropped, and the flow ends.
- A flow that is cancelled, or whose stream is closed, while an operation is being tried again leaves no task behind and closes its row.
- A Session, a Branch and messages that 1.x saved load, one of them with an `embedding`.
- A program's subclass of `Element` loads by its name once its module is imported or its prefix is allowed. A saved name in any other module is
  refused and that module is not imported, which the test reads in `sys.modules`. The name of a class that is no `Element` is refused, and so is
  one made inside a function, each with the reason.
- `import lionagi` loads no module it did not load before, and `networkx` is in no requirement.
- The test of a large flow's time passes with the limit it has.

## Consequences

- What an operation waits for is read off the operation. A reader needs one class to follow a flow.
- A flow has one implementation, and the layer in `conversation` that joined the two halves is gone.
- **A program that builds a `Graph` by hand has to write its operations with `depends_on` instead.** Its import fails, and the guide shows the
  same graph both ways.
- **A program that pauses, steers or injects from outside loses that.** The guide shows the hook that waits and the operation that adds others.
  The hook holds back requests to a model, and not an operation that asks none.
- **`on_operation_ended` and `on_branch_created` could stop a flow by raising. Nothing in their place does.** A gate closes what depends on it, and
  the rest of the flow goes on. A program that has to stop all of it cancels the task that awaits `flow`, or closes `flow_stream`.
- lionagi draws no picture of a flow.
- Undoing step 1 before a release is a revert. After a release it means giving programs their graphs back.

## Alternatives considered

- **Keep `Graph` and rewrite only the executors.** Programs that build one by hand keep working. The flow would go on asking two questions of a
  class of 574 lines, and the second try would go on changing it while it is read, or need a second way beside it.
- **Keep `Graph` for programs and turn it into operations at the door of `flow`.** Nothing breaks and the flow is as simple as here. lionagi then
  keeps a general graph class that nothing in it uses, which is what the maintainer has given to another project.
- **An ordered list of steps in place of dependencies.** The runner of flow files works so. Two operations that join in a third, each as early as
  it can, is what programs use a flow for.
- **Coroutines and `asyncio.TaskGroup` in the program.** Python does the waiting, and there is no builder. A flow would lose its record, its gates,
  its events and the rule for Branches, or each program would write them.
- **A condition for each dependency**, as `depends_on={profit: lambda result: ...}`. It is closer to an edge. With two dependencies a reader has to
  know whether one open way is enough or both are needed. DEFERRED until a program shows a case that `when` makes worse.
- **Keep `pause` and `resume`.** Small to write in the new code. Only the command line of 1.x used them, and they stop nothing that is under way.
  DEFERRED until a program asks.
- **Leave `Session` and `Message` on `Node`.** It saves a change that few programs see. Then the graph package stays for the sake of two fields.
