# Flows

A flow is a graph of operations. A `Builder` makes the graph, and `session.flow` runs each operation once those it
depends on are over:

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
operations before it gave is in the `context` of its instruction.

`depends_on` left out chains the operation after the one added before it. `depends_on=[]` says it depends on
nothing, which is what lets several start together. An id the builder does not know raises an error.

## Which Branch an operation runs on

`branch=` takes a Branch of the Session, or its id. Operations on the same Branch share its conversation and run one at a time. Without it, an
operation that depends on others runs on a clone of the flow's Branch.

## What a flow returns

| Key | Holds |
|---|---|
| `operation_results` | each operation's result, by its id |
| `completed_operations` | the ids of those that ran, the failed ones too |
| `failed_operations`, `skipped_operations` | ids |
| `final_context` | the context the operations shared |
| `operation_branches` | the Branch each one ran on |

An operation that fails does not end the flow. Its result is `{"error": "..."}` and its id is in
`failed_operations`. An operation that depends on it runs as long as something else it depends on succeeded, and is
skipped otherwise. With `needs_all_success=True` one failure is enough to skip it.

## Read events as they come

`flow_stream` gives an event for each operation when it is over:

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

## Reference

::: lionagi.Builder
