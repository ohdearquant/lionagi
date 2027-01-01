# Concepts

**Branch.** One conversation: its messages, the model that answers it, the tools it may offer and the calls it
made. Calls on one Branch run one at a time, in the order they were made, so a Branch each is what lets work run at
the same time.

**Model.** An [`iModel`](api/imodel.md) names a provider and a model. In its place a Branch takes any function from
the messages to a reply, which is also how a program is tested without a provider.

**Operation.** What a Branch does with its model. They differ in how often they ask and in whether tools are
called:

| | asks the model | calls tools | returns |
|---|---|---|---|
| `chat` | once | no | the answer; the Branch does not keep it |
| `communicate` | until the answer has the form, five times at most | no | the answer, as text or as an object |
| `operate` | the same | before it answers, with `actions=True` | the answer and what the tools gave |
| `ReAct` | in rounds, up to `max_extensions` more | in each round | the last answer |
| `run` | until it answers, within limits | in each turn | every message, as it comes |

Without a form `communicate` and `operate` ask once. `response_format` gives one, and so do `reason=True` and
`field_models` of `operate`. Five is what an operation does unless you say otherwise: see
[Branch](api/branch.md#ask-and-keep-it).

**Tool.** A Python function with named, annotated parameters. The model is shown its name, its docstring and its
parameters. Tools on files and on the web are in `lionagi.handlers`, and an MCP server's come from
`load_mcp_tools`.

**Session.** Several Branches together, one of them the default. They share observers, hooks, a memory and a store.
What one is to know of another is given to it, as the `context` of a call or by a flow.

**Flow.** Operations that wait for each other. `Session.flow` runs each once those it depends on are over, and as many at the same
time as you allow.

**Store.** Every run is recorded: what was asked, what the model said, each call and its result. The record is in
memory unless you give a file, and what was recorded can be read back later.
