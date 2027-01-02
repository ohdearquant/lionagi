# Flows

A flow is a list of operations, some of which wait for others. A `Builder` makes the list, and `session.flow` runs each
operation once those it depends on are over:

<!-- the model answers: ["Costs fell.", "Sales rose.", "Costs fell and sales rose."] -->
```python
from lionagi import Branch, Builder, Session

session = Session(default_branch=Branch(chat_model="openai/gpt-4.1-mini"))

builder = Builder()
costs = builder.add_operation("communicate", instruction="Summarize the costs.", depends_on=[])
sales = builder.add_operation("communicate", instruction="Summarize the sales.", depends_on=[])
report = builder.add_operation(
    "communicate", instruction="Write one sentence on both.", depends_on=[costs, sales]
)

result = await session.flow(builder.get_graph(), max_concurrent=2)
assert result["operation_results"][report] == "Costs fell and sales rose."
```

An operation is the name of a Branch's method, such as `communicate`, `operate` or `ReAct`, and its arguments. `run`
gives messages one at a time and cannot be one: call it in [your own operation](#your-own-operations). What the
operations it depends on gave is in the `context` of its instruction, for each that succeeded.

`depends_on` left out chains the operation after the one added before it. `depends_on=[]` says it depends on
nothing, which is what lets several start together. An id the builder does not know raises an error.

Five operations run at a time, or as many as `max_concurrent` says. `None` is no limit. Their calls also wait for the
`concurrency_limit` of their model, which is 3 for a [command-line agent](imodel.md#command-line-agents) unless you set it.

What you add after a flow is over runs in the next one. An operation runs once: the next flow gives its result to the new
operations and does not call it again. An operation that is under way in one flow is refused by another.

## Which Branch an operation runs on

`branch=` takes a Branch of the Session, or its id. Operations on the same Branch share its conversation and run one at a time. Without it, an
operation that depends on others runs on a clone of the flow's Branch. With `inherit_context=True` it begins with the
conversation of the first one it depends on. Of several that depend on nothing and may run at once, each has a clone.

## What the operations share

`session.flow(..., context={...})` gives every operation these keys in its `context`, beside the results it depends on. An
operation whose result is a dict with a `context` of its own adds to them for those that start later:

```python
from lionagi import Builder, Session

session = Session()


@session.operation()
async def measure(**_):
    return {"length": 3, "context": {"unit": "cm"}}


@session.operation()
async def write(context, **_):
    return f"{context['length']} {context['unit']}"


builder = Builder()
builder.add_operation("measure")
step = builder.add_operation("write", context={"length": 3, "unit": "inch"})
result = await session.flow(builder.get_graph(), context={"unit": "m"})
assert result["operation_results"][step] == "3 cm"
```

Where an operation was given a key that is shared as well, as `unit` here, it sees the shared one.

## Whether an operation runs

`when=` is a function that is asked once the operations before are over. It is given their results by id, and the context
the flow shares. When it says no, the operation is skipped:

```python
from lionagi import Builder, Session

session = Session()


@session.operation()
async def total(**_):
    return -5


@session.operation()
async def explain(**_):
    return "The costs rose."


builder = Builder()
profit = builder.add_operation("total", depends_on=[])
loss = builder.add_operation(
    "explain", depends_on=[profit], when=lambda results, context: results[profit] < 0
)
result = await session.flow(builder.get_graph())
assert result["operation_results"][loss] == "The costs rose."
```

It may be async, and only operations that succeeded are in the results it is given. An error in it is a failure of its operation.

An operation added with `is_gate=True` can stop what comes after it. When its result has `"gate_verdict": "reject"`, or
when it fails, everything that depends on it is skipped, also over another operation. A `"gate_reason_code"` beside the
verdict is the reason in the results of those.

## What a flow returns

| Key | Holds |
|---|---|
| `operation_results` | each operation's result, by its id. One whose `when` said no may have none |
| `completed_operations` | the ids of those that ran, the failed ones too |
| `failed_operations`, `skipped_operations` | ids |
| `final_context` | the context the operations shared |
| `operation_branches` | the id of the Branch each one ran on, for `session.get_branch` |
| `run` | the id of the flow in the Session's store: `await session.store.steps(result["run"])` gives its operations |

An operation that fails does not end the flow. Its result is `{"error": "..."}` and its id is in
`failed_operations`. An operation that depends on it runs as long as something else it depends on succeeded, and is
skipped otherwise. With `session.flow(..., needs_all_success=True)` one failure is enough to skip it. That is an
argument of the flow: `add_operation` takes it for one of the operation's own.

## Read events as they come

`flow_stream` gives an event for each operation when it is over. Its `operation_id` is the id `add_operation` returned,
as text, and `status`, `result` and `ok` say what came of it:

<!-- the model answers: ["One.", "Two."] -->
```python
from lionagi import Branch, Builder, Session

session = Session(default_branch=Branch(chat_model="openai/gpt-4.1-mini"))
builder = Builder()
builder.add_operation("communicate", instruction="Name a number.")
builder.add_operation("communicate", instruction="Name the next one.")

over = [event async for event in session.flow_stream(builder.get_graph())]
assert len(over) == 2
```

`session.on("flow.operation.")` also tells when one is queued and when it starts: see
[the kinds of events](../reference/agent-hooks.md#the-kinds).

## Your own operations

An async function can be an operation:

```python
from lionagi import Builder, Session

session = Session()


@session.operation()
async def load(path: str, **_):
    return f"the text of {path}"


builder = Builder()
step = builder.add_operation("load", path="report.txt")
result = await session.flow(builder.get_graph())
assert result["operation_results"][step] == "the text of report.txt"
```

It is called with the arguments you gave, and `**_` takes what the flow adds: `context`, a dict with the result of each
operation it depends on under `"<id>_result"`, and `instruction` when it is tried again.

## An operation that asks for more

With `reactive=True`, and always in `flow_stream`, an operation adds others by returning a `SpawnRequest` for each, alone, in a
list or in a field of its result:

<!-- the model answers: ["Part one is on costs.", "Part two is on sales."] -->
```python
from lionagi import Branch, Builder, Session
from lionagi.protocols.flow_requests import SpawnRequest

session = Session(default_branch=Branch(chat_model="openai/gpt-4.1-mini"))


@session.operation()
async def plan(**_):
    parts = ("one", "two")
    return [SpawnRequest(instruction=f"Read part {n}.", operation="communicate") for n in parts]


builder = Builder()
builder.add_operation("plan")
result = await session.flow(builder.get_graph(), reactive=True)
assert result["spawned_operations"] == 2
```

An added operation follows the one that asked for it and is given its result, unless the request says `independent=True`.
`node_builder` is a function that makes the operation from the request and the one that asked. The `assignee` of a request
is for that function: without one it is told in the event `flow.operation.spawned` and changes nothing.

An operation that returns an `EscalationRequest` is tried again, with the reason in its instruction. What depends on it
waits for the last try and is given that result. In `operation_results` each try is under an id of its own: the first
under the id of the operation, and the later ones under ids that are in `spawned_ids`. With `urgency="fyi"` it is only told as an event, unless its `context` has `"route": "higher_tier"`. A flow adds at most `max_spawn`
operations, 50 unless you say otherwise, tries included.

The result has four keys more: `spawned_operations`, how many were added, `spawned_ids`, `escalated_operations`, and
`dropped_spawns`, the requests that were not followed, each with its `reason`.

## Reference

::: lionagi.Builder

::: lionagi.Operation
