# ADR-0011: Function tool descriptor and Branch registry

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: tools
- **Date**: 2026-07-09
- **Relations**: how a call is made, and what a model may call, is in [ADR-0159](../011-operations/ADR-0159-the-operations-and-a-flow-over-the-runtime.md) D4. The handler a function becomes is in
  [ADR-0157](../008-backends/ADR-0157-backends-and-integrations-on-the-runtime.md) D13. The names of the tools of an MCP server are in [ADR-0112](ADR-0112-mcp-tool-registration-naming-and-collisions.md), and those
  of a plugin in ADR-0088 D3. The text of 2026 is [this file before
  2027-01-01](https://github.com/ohdearquant/lionagi/blob/e6b6d6e0e61b461954276df052ea0badc7b4b68a/docs/adr/ADR-0011-function-tool-descriptor-and-branch-registry.md)

## Context

A program gives a Branch functions, and a model asks for calls of them. Between the two stands a description: a name, what the function does, and a JSON schema of its arguments.
Three things can go wrong there.

- **The description and the check disagree.** When the schema a model reads and the check of its call are made apart, a model that follows the schema is refused, or gives a value
  it could have left out.
- **The description outlives the function.** A schema can be saved and read again. A function, with the values it closed over, can not.
- **A name leads to another function.** A call has only a name. Two functions of one name on a Branch, or a function asked for that is not the one of that name, and the program
  runs what it did not mean.

## Decision

### D1: a tool is a function with its description, and is not read back

`Tool` has three fields: `func_callable`, the function; `tool_schema`, what a model is told of it; and `request_options`, a pydantic model for its arguments, where the program
gives one.

- **Its name is the one in the schema**, `tool.function`. It is the name of the function, unless the program gives a schema with another. What has no name, such as a
  `functools.partial` or an object with `__call__`, is refused.
- **A schema the program gives is told as it is.** It changes nothing of what the function takes, so a call is checked as without it.
- **`to_dict` writes the schema and the name.** The function and `request_options` are no data and are left out. `Tool.from_dict` raises `NotImplementedError`, and a saved Branch
  has no tools in it: the program gives them again.
- **A Branch takes as a tool** a function, a method, a pydantic class, a `Tool`, a `Handler`, and a `LionTool` or its class, whose `to_tool` gives the `Tool`. A call of a
  pydantic class gives the object.
- A `Tool` can be on several Branches, as it is after `clone`. A change of its schema is then a change for all of them, and is told from the next run on.

- **Violated when**: a function or a class is in the saved form of a tool, or a tool is made from saved data.
- **Tests**: `tests/conversation/test_tool.py`, `tests/conversation/test_action_manager.py`, `tests/test_core_tool_interface.py`, `tests/conversation/test_tools.py`.

### D2: one model of the arguments is told to the model and checks its calls

`Tool.spec` is that pydantic model: `request_options`, or the function when it is a pydantic class, or `function_handler(f).spec`, which has a field for each parameter. It is
made once. The schema is written from it, and the actor checks each call against it once, when it runs the function.

- **Of a function's signature** a parameter with a default is optional and its default is told. A bound or a description in an `Annotated` type is told, a pydantic model is told
  by its fields, and `additionalProperties` is false. So an argument the function does not have is refused.
- **Of its docstring** the first paragraph is the description of the function. What it says of a parameter stands in place of a description in the annotation.
- **An annotation that is a text** is evaluated in the function's own module. It is code of whoever wrote the function.
- **What JSON has no word for** is left out of what is told, be it a type or a default. The parameter stays.
- **A function gets the arguments that were given**, checked and converted: `"3"` is `3` for an `int`. One that was left out is the function's own default. With `request_options`
  it gets those that were given as the plain data of `model_dump`, and the class says whether it takes others than it names.
- **No schema can be made** of a function with `*args`, `**kwargs` or a positional-only parameter, with an annotation that does not resolve, or with a parameter whose name no
  field of a pydantic model can have, which is `model_config` and each that starts with an underscore. Its `Tool` raises `TypeError`.
  With `tool_schema` the `Tool` is made and a Branch refuses it all the same, since its calls could not be checked. With `request_options` it is a tool.
- **`function_to_schema(f, strict=True)`** gives the form that providers want who hold a model to a schema: every field is required, at every level, no default is told, and
  `additionalProperties` is false. A mapping whose keys are not known, such as `dict[str, int]`, is told as it is. Those providers have no form for it and refuse it, and closed
  it would take only an empty one. A schema given as a dict is not changed.
- **In a run** the model is told of the tool by a class derived from `Tool.spec`, with the words of the schema. It is made once for a tool, and again when those words change. The
  run hands on what the model wrote and does not check it. `operate` that is told not to make the calls checks them as it reads them, since nothing does after it.

- **Violated when**: a call that fits the schema written from a function is refused for its arguments, other than by a validator of the function's own types; a parameter that
  can be left out is told as required without `strict=True`; or a call is checked twice.
- **Tests**: `tests/libs/schema/test_function_to_schema.py`, `tests/conversation/test_optional_parameters.py`, and `test_a_tool_has_one_model_and_each_call_one_check` in
  `tests/conversation/test_tools.py`.

### D3: a Branch has its tools by name, and a name means one tool

Each Branch has its own registry, in the order the tools were registered. A clone begins with the same tools and has a registry of its own.

- **A name that is taken is refused** when a tool is registered. With `update=True` the new tool takes the place of the old one. Of several that are registered together, those
  before the refused one stay.
- **`tools=` of `run`, `operate` and `ReAct` takes the same things**: `True` for all the Branch has, nothing for none, or one or several, each by its name or as it was
  registered. They are offered in the order they are given, and each once. What an operation does when `tools=` is left out is in ADR-0159 D4.
- **A tool that is asked for by itself is that tool or an error.** One that is new to the Branch is registered. Another tool under a name that is taken is refused.
- **A name** is looked for on the Branch and then among the tools of the plugins that are on. One that neither has is an error that lists the tools of the Branch.
- **A call that was matched with its tool runs that tool**, whatever is registered under the name by then.

- **Violated when**: an operation offers or runs another function than the one it was given, or takes a form of `tools=` that another operation refuses.
- **Tests**: `tests/conversation/test_action_manager.py`, `tests/conversation/test_registration_lifetime.py`, `tests/conversation/test_tools.py`,
  `tests/conversation/test_run.py`.

## Alternatives considered

- **Save a function with its tool.** A Branch could then be read back whole. What a function closed over, and the version of the code it came from, are in no data, so what came
  back could do something else.
- **A model for the arguments of every tool, written by hand.** There would be no signature to read. A small function is a tool because it needs nothing beside itself.
- **Read the annotations for the schema, and check the call with pydantic.** It was so until 2.0. Each type pydantic learns has to be taught to the second reader, and where it
  was not, the two disagreed.
- **One registry for the process.** What a model may call differs from one conversation to another, and a shared registry would need a second list for each.
- **Offer a function under a name that is taken, for that one operation.** Nothing would have to be refused. The Branch would have two functions of a name, and the record of a
  call says only the name.

## Amendment 3 (2027-01-01): what holds for 2.0

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice. This text
replaces the record of 2026-07-09 and its first two amendments.

- **One way to choose the tools of an operation.** `run` took names and no functions, `operate` and `ReAct` took functions and refused the name of a plugin's tool, and a tuple of
  one tool was taken where a tuple of two was not. There is one way now, D3.
- **Another function under a taken name is refused** in `tools=`. The registered one was offered and run in its place, and the program was not told.
- **A `Tool` with `request_options` can be written as JSON.** The class was among what was written, and the writing failed.
- **Left with nothing that used them**: `schema_list` and `get_tool_schema` of the registry, and `is_lion_system_tool` and `system_tool_name` of `LionTool`.
- **Has another place**: the tools of an MCP server (D4), in ADR-0159 D4 and D11, ADR-0157 D12 and ADR-0112. The first amendment (D5) and the second (D6) are D2.
- **Left with what they were about**: `mcp_config`, the functions run before and after a call, and `strict_func_call` of a `Tool`, and what was said of the pool of connections,
  its capabilities and its cache.
- **Left without another place**: the consequences, the table of deltas, and the alternatives for MCP.
