# ADR-0159: The operations and a flow over the runtime

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: implemented; the operations are on the `Branch` of `lionagi.conversation`, with
  `on_turn` and the tools of MCP servers, and the flow and the registered functions on its `Session` (D1 to
  D7), 1.x warns of each row of D8 and of Amendments 1, 4, 5, 7 and 8 (`lionagi/_removed.py::REMOVED`), and the
  change of D9 is in: the 1.x classes, the hub, Studio and `li` are on the `release/1.x` branch. The parts of an
  answer (Amendment 19) are in `lionagi/runtime/parts.py` and the HTTP backends
- **Area**: operations
- **Date**: 2026-12-25
- **Relations**: decides step 5 of [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D6, under its
  D4, and the change that ends the 1.x implementation on the main line; amends
  [ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) D1 and D8,
  [ADR-0149](ADR-0149-the-run.md) D1; takes the place of
  [ADR-0145](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0145-lionagi-2-0-0-compatibility.md)
  D1 and D6; keeps
  [ADR-0022](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0022-composed-branch-operation-pipeline.md) and
  [ADR-0023](ADR-0023-dependency-aware-operation-graph-execution-kernel.md)

## Amendment 1 (2026-12-26): what writing the operations on the new Branch settled

`act`, `communicate`, `parse`, `interpret`, `operate`, `ReAct` and `ReActStream` were written on the new
Branch and run against the tests 1.x has for them. The decisions below leave seven points open or put them
another way.

**A run the program drives is given a profile (D2).** It is `actor.work(profile, request)`. The request says
what was asked (`inputs`) and what the store is told (`trigger`, `step`). One that says more, such as a bound
or an earlier run to go on from, is refused, because no model takes a turn in this run.

**An operation called inside a chat is a step of it (D2).** A hook or a context provider may call an operation
on the Branch whose request it is helping to prepare. A chat's run takes no tool call, so the operation gets a
run of its own, a step of the chat's. It does not wait for the Branch, since the chat waits for it.

**An operation that gives items one at a time holds the Branch (D2).** `ReActStream` does, from its first item
until the last is given or the iterator is closed. Closing it early cancels what is running and ends the row
`cancelled`; for `run`, D5 stands. While the program handles an item, the operation waits for the program. A
call the program makes on the Branch then, from whichever task, is part of the operation and runs at once. If
it waited for the operation, neither would go on, and 1.x runs such a program today. Calls made in two tasks
while one item is handled take turns among themselves, as independent calls on a Branch do.

**The tools stay on the Branch (D4, ADR-0158 D8).** They are not registered on the actor. The Branch keeps
them, under any name 1.x allows, and hands the actor what runs with each call:
`actor.call(run, name, arguments, handler=...)`. The path is D4's. The arguments are validated, the privileges
checked, the actor's hooks heard, and the result is on the run. `Branch.actor` is the way to those hooks. The
caller of `act` receives the object the tool returned, and the run holds a copy. The tool gets its own copy of
the arguments, and arguments nested too deeply to copy are refused as invalid. What lies deeper than 100
levels in a value is written to the store as a marker. A `Tool` still describes a function, so the row of
ADR-0158 D9 that names it is about `Branch.acts` and `ActionManager` only.

**What `on_turn` is told (D6).** A turn also has `message`, the message the Branch keeps, with its guidance,
context and images. `text` is what was asked in the caller's own words, or the answer as the Branch keeps it:
where an answer was written again in the form asked for, that is the second one. `usage` and `cost` are of the
call that answered, and the call that wrote it again is a step with its own. The callback is given to one
Branch. A clone, and a Branch read from a saved form, have none.

**The two timeouts of D8's third row** are refused on every operation and on a model, not only on `run`.

**Four more rows for D8**, on the terms of the others. 1.6.0 warns of each.

| Removed in 2.0.0 | Use instead | 1.6.0 warns |
|---|---|---|
| a Session's observer of `APICalling`, which hears each model call | `Session.on("model.answered")` ([ADR-0161](ADR-0161-hooks-and-events-of-a-session.md)), or `Branch.logs` | when `Session.observe` is given `APICalling` |
| `operative=` and `exclude_fields=` on `operate` | `response_format=`; 1.x made an operative of its own and left no field out | when `operate` is given either |
| `verbose_analysis=` and `verbose_action=` on `ReAct` and `ReActStream` | `verbose=` | when either is given |
| a tool whose annotations cannot be resolved or have no JSON schema | annotations that resolve, or `Tool(request_options=...)` with a pydantic model, which also serves a function that takes `**kwargs` | when the tool is registered, naming the function and the parameter |

## Amendment 2 (2026-12-26): what writing `Branch.run` settled

`Branch.run` does what D5 says. Five points were open.

**One message for each of the model's turns.** An acting run records each turn as one `AssistantResponse`, which
also keeps what the call used. A turn that held calls and no text has a message without text, and a later
request leaves that message out. A command-line agent makes its calls while its turn is under way, so its
requests and responses come before the text of the turn.

**A call is made once the program asks for the message after its request.** A program that closes the iterator
at an `ActionRequest` ends the run with that call not made, as one that closes it at the instruction ends it
with the model not asked. Closing it during a command-line agent's turn ends the turn.

**Each call is an `act` of the Branch, and a step of the run.** What is around a call is D4's, and its result is
on the step. The acting run's own record holds the command and what the model read of the result. A call for a
name the model was not offered, or with arguments that are not valid, reaches no tool. It is on the Branch as a
request and a response that says why, as in the other operations.

**How a run ends without an answer.** `run` takes `max_turns`, 100 when it is left out. A run also ends after
three turns in a row that gave neither a call nor an answer. That is an empty turn, one with text that may have
been meant as a call, which the model is asked about once, and such a turn cut off at the output limit. And it
ends when the conversation is over the tokens it may hold: the model's `max_input_tokens`, or 200,000 when it
names none. The count is the runtime's own estimate. A program on a wider window sets `max_input_tokens`, and on
a narrower one the provider may refuse first. Each raises an `ExecutionError` that says which. A conversation
that is over them from the start is refused before the model is asked. A tool that fails is a result the model
reads. A callback that raises, and a store that does not take a write, end the run with that error.

**A command-line agent's turn holds its place in `concurrency_limit` until it ends**, also while it waits for a
tool or for the program. It lends that place to one call at a time to the same model that one of those tools
makes, or the program, on any Branch, as it handles a message of the run. The others take places of their own, so
the limit holds and `concurrency_limit=1` is enough. On the run's Branch the program's call is known by the
Branch. On another it is known by the context it is made in, which is lost in two cases: on Python 3.11 a program
reads the messages through `asyncio.wait_for`, or it hands a message to a task it started before. Its call on
another Branch then takes a place of its own. With a limit of one it waits for the run, and the run for the
program, until the model's `timeout` ends the agent's turn: an hour unless it is set. The call is answered then,
and the next message the program asks for raises the agent's error, which says that it did not answer in time. A
program that bounds its own call sees a `TimeoutError` before that. So such a program needs a limit of two or
more. The test is `test_a_call_that_has_lost_the_run_waits_for_the_agents_time_to_be_up` in
`tests/conversation/test_run.py`.

## Amendment 3 (2026-12-26): what writing a flow on the new Session settled

`Session.flow` and `flow_stream` do what D7 says. Five points were open.

**Where a program hears what a clone says (D6).** `on_turn` belongs to one Branch. An operation that runs on the
flow's Branch, or on a Branch it names, is heard by that Branch's callback. A clone the flow makes has none: what
it was asked and what it said are in its store, the flow's. They are written before the operation ends, so before
`on_operation_ended` is called for it and before an operation that depends on it begins. When the store does not
take a write the flow stops with a `StoreError`: what is under way is cancelled and nothing else begins. So a
program that must not go on unrecorded gives the Session a store that lasts.

**Which Branches keep their runs in the Session's store (D7).** D7 names those the Session makes. A Branch the
program made without a store shares it too from when it joins the Session, as it shares the Session's memory. If
it has run before that, it keeps the store those runs are in. A clone the caller makes has a store of its own
until it joins a Session, so one that `Session.split` makes shares the Session's. A Branch that leaves a Session
keeps the store its runs are in.

**A call that a hook of the flow makes on the flow's Branch is a step of the flow.** The flow waits for the hook,
so the call does not wait for the flow. A call made inside an operation is a step of that operation, and a flow
run inside one is a flow with a row of its own.

**A program that reads `flow_stream` is not part of the flow.** What D2 says of an operation that gives items
one at a time does not hold here, because a flow goes on while its events are read. A call the program makes on
the flow's Branch meanwhile waits until the flow is over, like any other.

**What the row of a flow holds.** Its output is the names of the operations that completed, that failed and that
were skipped. An operation has the name its graph gives it, or the beginning of its id.

## Amendment 4 (2026-12-26): what writing `load_mcp_tools` settled

`load_mcp_tools` does what D4 says and takes 1.x's arguments. Seven points were open.

**A tool has the name and the schema it has in 1.x**, `mcp__<server>__<tool>` with the server's own JSON schema,
so a request that offers it is the one 1.x sends. The rule on which tools of a server are taken is 1.x's too (now
Amendment 17). When one tool of a server is refused, the server is.

**What a tool returns is its text.** Structured content is returned when there is no text. 1.x reads one part of
text in the same way. Of several parts it returns a list of objects of a package that 2.0 does not have; here
they are one text.

**What is allowed is said in the call.** Without `mcp_security` nothing is started or reached, as in 1.x. There is
no policy for the whole process, and no pool of connections that two callers share. Every server the call names is
checked before any is started. They are started together, and when one fails none is left running. What a server
the program starts finds in its environment is decided as in 1.x: the program's own variables without the
credentials of other services, those named in `pass_env`, and `env`. A name that looks like a credential
(`MCPSecurityConfig.env_denylist_patterns`: `API_KEY`, `PASSWORD` and others) is then left out wherever it came
from, `pass_env` and `env` included, unless `filter_sensitive_env` is false. So `pass_env` can give a server
`HF_TOKEN` and cannot give it `SOME_API_KEY`.

**A server runs until the caller closes it.** The call returns a list with a `close`, which is also an
`async with`. Without either, the server is stopped when the event loop it was started in ends. A server that
ended by itself is started again by the next call of one of its tools. The call that was under way fails and is
not sent again, because it may have run.

**A configuration is not a tool.** D4 names an MCP server's configuration among what `tools=` and
`register_tools` take. Neither has a place to say what is allowed, so a configuration given there is refused with a
`TypeError` that names `load_mcp_tools`.

**What is read of a configured server** is `command`, `args`, `cwd`, `env`, `pass_env`, `url`, `headers` and
`timeout`. 1.x does not send `headers`. An address must be https, so `headers` are sent over nothing else. It is
spoken to over streamable HTTP. 1.x speaks the older HTTP with server-sent events to an address whose path has the
segment `sse`.

**The class that says what is allowed** is `lionagi.MCPSecurityConfig`. 1.x has it in `lionagi.service.connections`,
which 2.0.0 does not have. 1.6.0 has it at the root too, so the call can be written there as 2.0.0 takes it.

**Four more rows for D8**, on the terms of the others:

| Removed in 2.0.0 | Use instead | 1.6.0 warns |
|---|---|---|
| an MCP server's configuration given as a tool: a dict, or `Tool(mcp_config=...)` | `load_mcp_tools` | when it is registered |
| `MCPConnectionPool`, with its policy for the whole process, and `create_mcp_tool` | `load_mcp_tools(mcp_security=...)`, and `close` on what it returns | when a program calls `create_mcp_tool` or the pool's `set_security_config`, `load_config`, `get_client` or `cleanup` |
| `MCPSecurityConfig` of `lionagi.service.connections` | `lionagi.MCPSecurityConfig` | when it is imported from there |
| an MCP server that speaks only HTTP with server-sent events | the server's streamable HTTP address, or its command | when 1.x connects to one |

## Amendment 5 (2026-12-26): what the warnings of 1.x still left out

Every public name of 1.x that 2.0.0 does not have was compared with what 1.x says when a program uses it. Two
groups of names and one property said nothing, one name gave a later release, and the messages about the hub were
still those of two distributions.

**The names of `lionagi.service`.** D1 removes the package. 1.x warned of what a program does with an `iModel`, and
said nothing to one that imports `Endpoint`, `EndpointConfig`, `RetryConfig` or another name to write a provider
of its own. It now says each public name of the package and of its modules, at the line that takes it. `iModel`
keeps the paths `lionagi.service` and `lionagi.service.imodel` (D9) and is not said. A name that already warns when
it is called, such as `create_mcp_tool`, is said there and not twice.

**`CLIEndpoint` leaves in 2.0.0.** D1 of this record removes its package. The warning names 2.0.0.

**Three more rows for D8**, on the terms of the others:

| Removed in 2.0.0 | Use instead | 1.6.0 warns |
|---|---|---|
| every name of `lionagi.service` and its modules but `iModel` | `iModel`, or a `chat_model` that is a function from messages to a reply | when it is imported or read from its module |
| `IModelKwargCaptor` and `MockClaudeCode` of `lionagi.testing.helpers`, and the pytest fixtures `mock_factory`, `mocked_branch`, `make_mocked_branch` and `mocked_error_branch` | `TestBranch`, `ScriptModel` and `scripted_env`, which stay | when the class is imported, or a test asks for the fixture |
| `SessionObserver.persist_refusal`, the refusal of a 1.x state store | nothing: a run whose record cannot be written fails | when the observer it is read from is, as `Session.observer` |

**Where the hub, Studio and `li` are said to stay in 1.x (D9, Messages).** At each old path of a module that moved to
`lionhub`, the nine LNDL names of the root, the PostgreSQL adapter of a graph, `li studio`, and at the end of
`li --help`. The sentence is the same at each: "lionhub, Studio and li ship with lionagi 1.x: a program that needs
them stays on lionagi<2." Importing `lionhub`, and running any other `li` command, says nothing. Every `li` command
imports `lionhub`, so its user would read the warning at each one and could do nothing about it. The release notes
of 1.6.0 and of 2.0.0 say it to them.

## Amendment 6 (2026-12-26): what of the runtime a Branch had left out

**The tools lionagi ships.**

D4 keeps a Branch's tools on the Branch, and `builtin` and `web` of `lionagi.handlers` put theirs on an actor only.
So a Branch could not offer its model the file and web tools lionagi ships, though they are what D9 of ADR-0158
names for a search provider made as an `iModel`.

Both functions now take a Branch as well: `builtin(branch, "src", enable=["read", "search"])` and
`web(branch, Brave(key))` put on it the tools they would put on an actor. They return the names, which `run` and
`operate` take as `tools=`. The rules of ADR-0157 D9 and its Amendment 3 hold there too: a Branch has exactly the
tools that are named, there is no default set and no wildcard, and `bash` comes only by its name.

A name that another tool of the program holds is refused, and then nothing is registered. `builtin` did this on an
actor and `web` did not: it took the name over. Now both refuse on both. A second call points the tools of the first
at its own tree or provider, as before.

Four things the runtime decides were lost between it and a Branch. D1 to D10 did not mean to leave them out, and a
Branch now has them:

- **What a handler says of its effect** (ADR-0152 C6). Every tool ran as one that writes, so three files read in one
  turn were read one after the other. A `Handler` with `effect="read"` keeps it in `Branch.run`: the reads of a turn
  are made together, and a write waits for the calls before it. The program is given the requests first and then the
  responses as they land. `Turn.calls` has them in the order they were asked for. A function and an MCP server's
  tool say nothing of it and are writes, as before.
- **Privileges** (ADR-0148). A handler that requires one was refused on every Branch, and nothing could grant it.
  `Branch(privileges=...)` names what the Branch may do. Its operations and runs have those and no other, a clone has
  the same, and they are not saved with the Branch. A Branch that names none has none.
- **The commands that move the view** (ADR-0154). A run that has shown its model more than about 60,000 tokens
  (**Amendment 9:** or half of what the model may hold, when that is less) takes the oldest results out and tells the model that `context.show` brings one back. That command was not offered, so what
  was read early could not be read again. `run` with tools offers `context.hide`, `context.show` and
  `context.summarize` beside the tools. They act on what the model is shown and on nothing else, so this does not
  change what D5 says of tools. The run's record has them, and the messages of the Branch do not.
- **The bounds of time and cost** (ADR-0150). `Branch.run` takes `time_budget`, in seconds, and `cost_budget` beside
  `max_turns`. The error of a run that spent one has its name in `details["reason"]`.

One defect is mended with them. A clone of a Branch, as a flow makes for each of its first operations, had a
handler's name and schema and not its function: the call succeeded and its result was nothing. A tool taken from one
Branch to another now does there what it did.

The rest stays with the runtime's own `Actor.run`, on purpose: a program for a whole turn as the form of a reply
(ADR-0155), the output a program accepts or refuses, and `run.more`, with which a model asks for more than its
bounds. A Branch's bounds are the program's to raise.

## Amendment 7 (2026-12-26): what the change of D9 settled

**A run heeds an order to stop.** In 1.x a program, or an observer that has seen enough, leaves an order with
`Branch.control`, and `run` reads it before it gives the next message. D5 did not name this. The `run` of 2.0 took the
order and did nothing with it. It now reads one before a message is given, a call is made or the model is asked:

- `CANCEL` ends the run as closing it does.
- `BREAK` raises `LoopBreak` with the reason that was given. What a subscriber hears of both is in
  [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md) D2.
- A call the model asked for and that has not begun is not made. In 1.x the agent had made it by then.

An order is read once. When it is found as a message is recorded, that message is on the Branch and is not given to
the program. A chat and the other operations do not read an order, as in 1.x.

**`scripted_imodel` returns an `iModel`**, over a backend that plays the script. D8 said it returns the backend. A test
passes it where its program passes a model, and reads the model's name from it.

**An answer in the wrong form is asked for again at once.** 1.x waited between those attempts, as it does when a
provider refuses: 6.3 seconds in all for a `parse` that used every one. A backend of the runtime waits for its
provider by itself, so this wait served nothing.

**2.0.0 runs on asyncio alone.** 1.x never asked a model under Trio: its HTTP client and its queue were asyncio's.
What did run there is a flow whose operations are the program's own functions. That leaves, and is a row of D8:

| Removed in 2.0.0 | Use instead | 1.6.0 warns |
|---|---|---|
| `flow` and `flow_stream` under Trio | the same flow under asyncio | when the flow starts |

**What nothing in the core reads leaves with the rest.** D9 names the extras that go. These go on the same ground:

- The requirements no module imports: `aiocache`, `tomli`, `python-dotenv` and `tqdm`, and the `mcp` extra. What the
  core imports and did not declare, `typing-extensions`, is declared. A test compares the two lists in both directions.
  A dotenv file is still read (ADR-0158 Amendment 2): `pydantic-settings` reads it, which is declared and itself requires
  `python-dotenv`. No module of lionagi imports `python-dotenv`, so it is not declared a second time.
- The errors only the hub raised: `HookRefusedError`, `RequireHooksRefusedError`, `ContainmentRefusedError`,
  `CLIInputRefusedError` and `FailedRoundError`. A program that catches one runs the hub, and stays on 1.x with it.
- The settings of the state store, of worker processes, of an embedding store and of a default OpenAI model, which only
  1.x and its hub read. The guide to 2.0.0 lists each. A variable that is still set is ignored, as any other is.

## Amendment 8 (2026-12-26): two parts only 1.x used

D9 takes away what only the hub and the 1.x model layer ran. Two parts of it were still on the main line, with no
caller in the package:

- `lionagi/ln/_proc.py`, which ends a process group for the hub's commands and for the 1.x command-line endpoints. The
  runtime ends the programs it starts by itself (`lionagi/ln/_child.py`).
- `OperationManager`, of which the 1.x Branch and Session kept one each. A Session keeps the operations registered on it
  without the class (D7).

Nothing else in the package used `psutil`, so it is no longer required. Both are rows of D8:

| Removed in 2.0.0 | Use instead | 1.6.0 warns |
|---|---|---|
| `prepare_process_group_env`, `observe_process_group_leader`, `capture_group_witnesses`, `terminate_process_group` and `aterminate_process_group` of `lionagi.ln` | a command started with `start_new_session=True`, whose group ends with `os.killpg` | when it is imported or read from `lionagi.ln` |
| `OperationManager` of `lionagi.operations.manager` | `Session.register_operation` | when it is imported or read from its module |

## Amendment 9 (2026-12-27): small models, cancelled runs and a store that is full

Three things the record says did not hold in every case. None changes what a 1.x program loses.

**A run on a model with a small limit folds in time (ADR-0154).** The view was folded past 60,000 tokens whatever the
model may hold. A model whose `max_input_tokens` is less than that ended the run before anything was taken out.
`Branch.run` now folds past half of the model's limit when that is less than 60,000. The runtime's own default is
unchanged.

**What ends is closed in its store, whatever cancels meanwhile (D2, D7).** A cancelled run waited for its commands
through a second cancel (ADR-0149 C4), and the write that closes its row did not. A cancel scope of `anyio`, which a
flow uses for its operations, cancels again at every wait. So a cancelled flow had its own row closed and left the
rows of its operations open. The runtime now sees these writes through as it does the commands: the row is written
first and the cancel is raised after it. A cancel that comes as a run or a flow closes no longer cuts the write.

A cancel that came as a row was opened left it open too. `SqliteStore` writes on a thread, which a cancel does not
stop: the row was written and nobody closed it. The write that opens the row of a run, a flow or a model's call is now
seen through as well, and the row is closed as cancelled before the cancel is raised. A store that never answers
holds the caller for as long, so a store over a network has a time limit of its own.

**What a store does not take is a `StoreError` (Amendment 3).** `SqliteStore` raised `sqlite3.OperationalError` when
its file was locked or the disk was full, and a flow read that as the failure of one operation and went on. It raises
`StoreError` with the kind `unavailable`, which is new, so the flow stops. A store of a program's own does the same:
any other error it raises is the operation's.

## Amendment 10 (2026-12-27): no module only passes on names

D9 and ADR-0158 D8 kept the 1.x import paths of `Branch`, `Session` and `iModel` as modules that import the class from
`lionagi.conversation`. They leave, with the other modules that defined nothing of their own: `lionagi.session.branch`,
`lionagi.session.session`, `lionagi.service`, `lionagi.utils`, `lionagi.types` and `lionagi.protocols.types`, and the
second names `UNDEFINED` and `hash_dict`. `lionagi.session` keeps the signals, the observer, control and the exchange.
The public classes are imported from `lionagi`, any other name from the module that defines it, and
`docs/migration/1.x-to-2.0.0-code.md` lists them.

**Saved data still loads.** A Branch or a Session that 1.x saved names its class by the old path.
`Branch.from_dict` and `Session.from_dict` know that name, and `lionagi._class_registry` finds the class by its short
name where the path is gone, so a collection that holds one loads too. Tests hold both.

**The warning.** 2.0 waits for no warning of 1.x ([ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) Amendment 3).

## Amendment 11 (2026-12-27): a field is a `Spec`, a form is a pydantic model

`lionagi.models` leaves, with every name in it: `FieldModel`, `OperableModel`, `HashableModel`, `SchemaModel`
and `Note`. The runtime never used them. The operations did, for things pydantic, `Spec`
and a `dict` already do, so a reader had two ways to declare a field and four base classes for a form.

- **A field** is a `Spec`. `get_default_field` returns one, and `field_models=` takes nothing else: any other entry is a
  `TypeError`. `Step.request_operative` used to leave such an entry out without a word.
- **A form** (`Reason`, `ActionRequestModel`, `ActionResponseModel`, `FunctionSchema` and those of `ReAct`; `Instruct` was one until
  [ADR-0163](ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) Amendment 4) is a
  `pydantic.BaseModel` with the settings `HashableModel` gave it. Its fields and its JSON schema are as before, so a model is
  asked the same. `to_dict`, `from_dict`, `to_json` and `from_json` leave with the base class.
- **A flow's context** is a `dict`.

**What shows that a model is asked the same.** The schemas of 105 declarations were recorded before the change and compared
after it. 87 are equal, among them each one that `operate`, `Step` and `ReAct` make. The other 18 are
`get_default_field(kind, listable=True)`: for the two kinds that are lists already it gave a single value, and for
`action_required` it raised. It gives a list now.

**Records this changes.** `FieldModel` and `OperableModel` leave in 2.0.0. ADR-0119 D4
kept `HashableModel` under its name, and ADR-0050 describes it and `Note`: both now hold for `DataClass`, `Params`, `Meta` and
`Spec` only. Where ADR-0011, 0012, 0022 and 0086 show a form on `HashableModel` or `SchemaModel`, read `BaseModel`, and for
`list[FieldModel | Spec]` read `list[Spec]`. In ADR-0023 the shared `Note` is a `dict`.

[ADR-0163](ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) D1 and D2 propose that a field is declared with a
pydantic class as well, and that this `Spec` leaves.

## Amendment 12 (2026-12-27): no capability grant, and no adapters

**The capability grant leaves**: `Branch.capabilities`, `grant_capabilities` and `revoke_capabilities`, `CapabilityViolation`,
`EmissionRejected` and `render_capabilities_prompt`. A grant wrote into the system message which JSON blocks a model might put
in a reply, looked for them in each one, and emitted what it found on the Session's bus. The model never learned whether a
block was taken. A tool does the same work through the actor: the model calls it by name, the arguments are validated, the
privileges are checked, the model reads the result, and the call is on the run's record. Two mechanisms for one purpose is one
too many, and the runtime has the better one. A reply still reaches the bus, as the `MessageAdded` it always was.

**The adapters leave**: the registries keyed by a format's name, the JSON, CSV, TOML and DataFrame adapters, and the methods of
`Node` and `Pile` that looked them up. Nothing in the core used one except `Pile.to_df`, which now asks pandas itself.
`Pile.dump` keeps JSON, CSV and Parquet. The requirement on `toml` leaves with its only user.

**`Spec` to pydantic** was the one adapter the operations needed, and there was never a second kind. It is
`lionagi/ln/types/_pydantic.py` now, beside `Spec`, and `Operable.create_model` is the way to it. `adapter=` leaves
`Operable.create_model`, `Operative` and `Step.request_operative`. It took one value.

**What shows that a model is asked the same.** The 105 declarations of Amendment 11, recorded before and after this change, are
equal: each schema, and what each accepts and refuses.

**Records this changes.** D1 kept the capabilities among the parts of `lionagi.session` that stay, and ADR-0158 step 4c kept
them on `Branch`: neither holds. The capability contract in ADR-0016 D3 and the adapters of ADR-0050 D4 describe 1.x. In ADR-0050
D3 and ADR-0119, for `PydanticSpecAdapter.create_model` read `Operable.create_model`. ADR-0002 and ADR-0129 name
`Pile.adapt_to_async` as a holder that awaits under a lock: one such holder is left, `Session.asplit`.

## Amendment 13 (2026-12-28): no operation with a name of the Branch, and no deadline in a flow

**What went wrong (D7).** `Session.register_operation` took any name. An operation is looked up on the Branch first, so a
function registered as `clone` never ran: `Branch.clone` was called, and the operation failed with an error about that call,
which does not name the cause. 2.0.0 adds `actor`, `after`, `before`, `before_model` and `model_befores` to `Branch`, and
`after` is a likely name for a step: three tests of the flow itself had one.

**What it does now.** `register_operation` and `operation` raise a `ValueError` for a name `Branch` has, whether it is a
method, a property, a field or private, and `update=True` does not change that. D7's sentence that they keep their meaning
holds for every other name.

**The warning.** 1.x keeps what it does. It warns when a function is registered under one of those five names, which runs
there and is refused here.

**A flow has no deadline of its own (D7).** The executor could be told a time after which it started no operation and left the
rest pending. Only the `li` command of 1.x told it one, through a private class, so nothing in 2.0.0 could reach that code.
It leaves. `asyncio.timeout` around `flow` cancels the flow and what runs in it, and its row ends `cancelled`.

## Amendment 14 (2026-12-29): `max_turns` is refused with a command-line agent

**What went wrong (D5, Amendment 2).** A command-line agent calls the run's tools over MCP while its turn is under way, one
response of its model after the other, and the runtime counts all of it as one turn. `Branch.run(..., max_turns=1)` over
Codex was measured on 2026-12-29: the agent called both tools, answered, and the run's row says one turn and success. A
program that set the bound to hold the agent held nothing and was told nothing. Claude Code is offered the same tools the
same way. The run measured on it did end at the bound, because its model wrote the call as text that time, which ends the
turn; nothing makes it do so.

**What it does now.** `run` with `tools=` raises a `ValueError` when it is given `max_turns` and the model is a command-line
agent, before anything is recorded or asked. It names the model's `timeout`, which ends the agent's turn. Without the
argument the runtime's own 100 stands, for an agent that writes its calls as text. `time_budget` and `cost_budget` are
taken: they are read between turns, as for any model, so after the agent's turn and not during it, and the page of `run`
says so.

**What was not done.** Counting the rounds of calls at the turn's tool server would be a guess: neither program says there
which calls came in one response of its model. Claude Code has a bound of its own for its model's turns, which Codex lacks.
Passing it on would hold one of the two and needs a way for a backend to say how many turns its call took; it can be added
later without breaking a program, since it takes what is refused today.

## Amendment 15 (2026-12-31): a run with tools begins with the earlier results as entries of its record

**What went wrong (D5, ADR-0154 C2).** A run with tools takes its oldest results out of what the model is shown once the view
is over its budget, so one run can read far more than its model holds. The compile of ADR-0158 D3 then put all of them into
the context of the next instruction, as 1.x does. An instruction is never taken out. The next run on the Branch was refused
before the model was asked: 40 pages of 5,000 characters, read by a model that may hold 20,000 tokens, made an opening of about
50,600.

**What it does now.** The opening of a `Branch.run` with `tools=` holds each earlier result as an entry of its own, where it
came in the conversation:

- The entry is a RESULT of the run's record. It shows the call it is of with its arguments, since the words the model called in are
  not kept in the conversation. Its name is `earlier` and its place on the record. A call that failed is shown with its error. Once
  the result is out of view, the line that names it shows the call cut at 80 characters.
- The view treats it as a result of the run. An opening over the view's budget has its oldest results out before the first
  turn, `context.show` brings one back, and a call may point at one.
- The store keeps the row once, however many runs begin with it (ADR-0158 D5).
- The system text is the system message, as in every request (**Amendment 18**), so no tool's words are read ahead of it.
- A call that the model gives the name of an earlier result is refused, as one is that takes the name of any other entry.
- This holds whatever the size of the conversation. One form for a short one and another for a long one would change what a
  model reads at a size nobody chose.

Since **Amendment 18** every other call sends each earlier result as a message of its own too. They have no command to bring a result
back, and are refused when the conversation is over what the model may hold.

**A cut result says that it is cut (ADR-0130 Amendment 3).** `iModel(tool_result_max_chars=N)` cuts a longer result in its
middle. The line put there told the model to read the rest with `context(action="read_result", ...)`, a tool of the hub, which
2.0.0 does not have. A model that followed it called a tool nobody offers. The line now says how many characters the whole
has. A model without that setting is sent what it was.

With it leaves what only the hub's folding used: the positions of a cut in the original, its copies of cut results, and what
`Branch.clone` wrote again in the metadata of a Branch for them (`clipped_from`, `context_delivered`,
`context_restored_results`, `context_read_results`, `context_fold_calls`). A Branch that 1.x saved with such data loads, and
shows the copies as they are. The view a Branch has in `current_progression` stays.

**Records this changes.** ADR-0130, which describes 1.x.

## Amendment 16 (2026-12-31): a call that was cut off has a result

**What went wrong (D5).** A tool can be cancelled while it works: the task that reads the run is cancelled, or the
`time_budget` is over. The Branch then held the request of the call and nothing after it. The compile of ADR-0158 D3 shows a
model results and no requests, so the next run told it nothing of the call. A model that had asked for a mail to be sent
could ask for it again and not know that the first may have gone. In `operate` and `ReAct` not even the request was kept.

**What it does now.** A call that had begun when it was cancelled is recorded as any other is, with a request and a result.
The result is an error that says it was cancelled before it ended and may have done its work or a part of it.

- This holds for the calls a model makes as commands in `run`, `operate` and `ReAct`. `Branch.act` is a call of the program, which
  knows that it cancelled it, and records nothing, as before. The calls an answer of `operate` holds in an `action_requests`
  field of the program's own form are made by `act` after the answer, and are as that has them.
- A tool that had ended when the cancel was raised keeps what it came to, its result or its error. One that is not async cannot
  be cancelled, so it does too. This holds for `Branch.act` as well. There is one exception: a cancel that is raised while an
  async `after` hook looks at the result. What the hook would have put in its place is not known then, and it may be what hides a
  secret. The call is recorded as cut off, and the result of the tool is in no message.
- A call that waits in a `before` hook has begun. It is recorded like the others, and the words "may have" hold for it.
- `on_turn` is told of the call with the turn that made it, so a history kept elsewhere has it too. What `on_turn` raises while the
  run is being cancelled is logged, and the cancel goes on.
- A run that the `time_budget` ends gives the result to its program before it raises. A run whose reader was cancelled has no
  one to give it to.
- A call that had not begun is not recorded. Nor is one that `call_params` of `operate` gave up on: what they say is then the
  result of the call, or the error that the operation raises.
- A tool that ends although an order to stop was left has its own result on the Branch. The run does not give it, since the
  order ends the run before the next message (Amendment 2).

1.x keeps no trace of such a call in any of the three. A program that counts the messages after it cancels an operation finds
two more.

## Amendment 17 (2026-12-31): which tools of an MCP server are taken

**What was there.** Amendment 4 kept the rule of 1.x. It refuses a tool that runs any command a model writes, and a tool with
the name of a shell until its JSON schema is proved to be closed. The proof is 1,300 lines that sort every keyword of JSON
Schema, and 3,000 lines of tests. What it gains is that a tool named `exec` is taken when its schema admits nothing but a few
fixed words. A program had no way to take a tool that was refused.

**D11. A tool is refused when its name, its description or what it takes says that it runs any command a model writes, and a
program may take it by naming it.**

- Its name is that of a shell: `bash`, `exec`, `run_command` and the others of `_SHELL_NAMES`. The schema does not clear it.
- Its description says that it runs commands or scripts, or spawns processes. Only the plain wordings of this are caught, and the wall is
  the tool's name and its schema: a description is prose, and there is always one more way to say it.
- At any depth of its schema it takes a text of the model's own as one of these:
  - a command: `cmd` or `command`, in the plural too, alone or with `bash`, `full`, `os`, `raw`, `shell`, `system` or `terminal` before it
    and `line`, `string` or `text` after it, so `cmdLine`, `command_string` and `shell_command` are commands;
  - the `args`, `argv` or `arguments` of a `binary`, `command`, `executable`, `interpreter`, `program` or `shell` that it also takes;
  - the `script` or `stdin` of a program or a shell, or the `code`, `input` or `text` of a shell.
- Case and signs such as `_`, `-` and `.` make no difference in a name. A choice from a list is no text of the model's own. A
  program counts in a pair whether the model writes it or picks it from a list, and whatever is on the list: `bash` may be, and a
  list of the programs that run others would never be complete. So a tool that gives a linter any arguments is refused as well, until it is named.
- A pattern (`patternProperties`) counts as every one of these names that begins as it does. What it begins with is the letters, digits
  and signs that it writes out right after `^`. `^x-` and `^https?://` let none of the names in. A pattern that does not say how a name
  begins, such as `.*` or `^[a-z]+$`, counts as all of them. The rest of a pattern is not read: a sign can be written as a code, a
  range or a negated class, and a list of these ways would never be complete.
- A schema of more than 20,000 values, at all its depths together, is not read to the end, and its tool is refused until it is named. A
  list or an object is counted before it is walked. So no server holds up a load by the size of a schema.
- `MCPSecurityConfig(command_tools=...)` takes the names of the tools that are wanted all the same, as they are registered,
  `mcp__<server>__<tool>`. The error of a refusal has the name to write. Naming a tool starts no server and reaches no address.
- A name is that of one tool of one server: the first `__` after `mcp__` ends the server's name. A server whose own name has `__` in
  it or ends with `_` could share a registered name with a tool of another, so no name takes a tool of it that runs commands, and the
  error says to give the server another name. Its other tools are taken as before.
- A refusal still refuses every server of the call. `max_connections_per_server`, which nothing read, is gone.

**What was compared.** The 156 descriptors that the tests of the old rule and of the servers use were given to both. 111 are refused by
both and 20 taken by both. 25 are refused by the new rule alone: 24 are named `exec` or `spawn_process` with a closed schema, and one has
more than 20,000 values. Their 139 schemas were tried again under three names that say nothing, 417 in all: 66 refused by both, 321 taken
by both, and 30 refused by the new rule alone. 21 of these have a `command` in a part that JSON Schema does not apply or under a pattern
that is none, and 9 are of three large schemas. None is refused by the old rule and taken by the new.

**What it does not see.** A tool that runs commands and says so nowhere, or takes them under a name that is not one of these, as before. One that takes an object of any keys is such a
tool: an object of JSON Schema takes more keys than it names unless it says otherwise, so this tells of no tool in particular. Whether a server is to be trusted is said by
`allow_commands`, `allow_urls` and their lists.

- **Violated when**: a tool that one of the three tells of is registered and `command_tools` does not have its name, or a name
  there lets another tool in.
- **Tests**: `tests/protocols/action/test_mcp_descriptors.py`, `tests/conversation/test_mcp.py`.

**Rejected**: to take a tool with a shell's name when its schema is closed, since naming it says the same in one word; to refuse
only by name, since a server calls its tool what it likes.

## Amendment 18 (2027-01-01): an operation sends the conversation as 2.0 does

D3 held an operation to the requests of 1.x. Two records have ended that, and this one still said it:

- [ADR-0163](ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) D5 and D6, measured and built, decide how
  `operate`, `communicate`, `parse` and `ReAct` ask. `interpret` and `middle=` have left.
- [ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) Amendment 4 decides how the conversation before the question is sent. It
  comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. The system text is the system message, and each message
  of the Branch is one of the request. This holds for the operations as well.

D3, the sentence of D4 on a tool's description, D10 items 1 and 2, the Consequences and Amendment 15 are changed in place. What
ADR-0163 asked of D10 item 1 for `chat` has no subject left. Three more places are brought up to what other records decided:

- D4 named the gate of the Session and `tool.pre`. [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md) D1 put `before` and `after` in
  their place.
- D4 did not say when the two messages of a call are added. They are added together as the call ends, so those of several calls made at once stand
  in pairs. `Branch.run` is the exception: its reader is given the request before the call is made.
- D9 and Amendment 1 had the removal wait for the warnings of 1.x. It waits for none (ADR-0158 Amendment 3).

## Amendment 19 (2027-01-01): `Branch.run` can give an answer as it is written

An HTTP backend refuses `stream`, so `run` gives an answer only when it is whole, and a program with a person in front of it shows
nothing until then. 1.x could stream. No failure led to the refusal and no record gives a reason for it. Its end comes from the
maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. The form below is the project's own
choice.

**P1. A run is asked for the parts.** `Branch.run(..., parts=True)` gives `AnswerPart` items between the messages. Each has the
`text` that came and the `attempt` it is of, counted from 1. Without it a run gives the messages and nothing else, as it does now, so a
program that reads `message.response` of every item goes on working. `chat`, `operate`, `communicate` and `ReAct` return a whole
result and take no `parts`.

**P2. A part is not the answer.** The message that ends the turn is given after its parts and holds the whole text. Only that is
checked, acted on, recorded and told to `on_turn`. The record of a run is the same with parts and without, apart from the times in it.
Checked means here that a tool is called for what the text asks and that a form is read from it. A part is text nobody has checked, for the
caller to show.

**P3. An attempt that fails is begun again, and says so.** A backend asks again after a failure it takes for a passing one, also when
a part of the answer had come. The next part then has a higher `attempt`, and what came under a lower one is to be thrown away. When no attempt
is left, the run raises as it does now.

**P4. The parts of a turn are what its message says.** In a run with `tools` the calls a model writes in its text are left out of the
parts, as they are of the message. The text before a call is given as it comes. What could be the beginning of a call is held until it is
plain whether it is one. Joined, the parts of the last attempt are the message's text, apart from white space at its ends.

**P5. A reader that leaves ends the request.** Closing the run while an answer is coming cuts the call to the provider, and so does an
order left with `Branch.control`, which is read at each part. The turn is not recorded and its cost is unknown, which the row of the
call says. Parts wait for the reader in memory: a slow reader does not hold the provider back.

**P6. A backend says that it gives parts.** One with the attribute `parts = True` is called as `backend(messages, on_part=...)`, and calls that
with each `AnswerPart`. It still returns the whole answer. Any other is called as before, and a run over it gives no parts: a function, and a
command-line agent, whose program is read when its turn is over. The HTTP backends give parts. They ask their provider for a stream only then, and `extra` still refuses a `stream` of the caller's, since the backend writes that field.
Reasoning is not given as parts. The key a request was sent with is taken out of a part as it is of an answer, also where it is cut across two.

**Rejected**: a callback on `Branch`, since `run` already is the operation that gives items as they come; a part as a message of a new
role, since a message is recorded and a part is not; the whole text so far in each part, which a reader of a long answer would copy
every time.

**Violated when**: a run without `parts` gives an item that is no message; a part is recorded, or a tool is called for one; the text of a
call is given in a part; two attempts have the same number; the provider goes on writing after the reader has left.

## Context

ADR-0158 puts `Branch.chat` and `Session` on the runtime. It leaves nine names of `Branch` (`act`,
`communicate`, `get_operation`, `interpret`, `operate`, `parse`, `ReAct`, `ReActStream`, `run`) and five
of `Session` (`flow`, `flow_stream`, `operation`, `register_operation`, `run_operation`) to this step.
The facts below were read or measured at commit `412eb14b35a831dbc9ad8f7e175abef4a7a6467c` on Python
3.11, with stand-in models.

**P1. The 1.x operations reach a model in two places.** `lionagi.operations` is 9,436 lines. A model is
called in `operations/chat` and in `operations/run`, 2,049 lines together. `communicate`, `operate`,
`parse`, `interpret`, `ReAct` and the graph executor reach one only through those two. The other 7,387
lines hold what an operation is: which prompt, which schema, which repair, which order.

**P2. They run on the new `Branch.chat` as they are.** With the function of `operations/chat` replaced
by the new Branch's chat and nothing else changed, ten recorded cases of `communicate` (text, a model, a
repaired reply), `interpret`, `operate` (a model, a reason, three tools, one tool that runs) and `ReAct`
were run on both. Eight sent the same requests, byte for byte. The two others are `ReAct` from its
second request on, where 1.x shows the caller's context once and the new compile does not know that rule
yet.

**P3. An operation tells a model of its tools at some length.** The first request of an `operate` with
three tools is 3,905 characters. A run of the runtime that offers the same three as commands sends
2,262, or 3,045 with the commands every actor has.

**P4. The graph executor asks little of a Branch.** `operations/flow.py`, 2,272 lines, uses the
Session's branches, their lock, its observer and `emit`, and a Branch's id, name, metadata, `clone`,
`get_operation` and messages. It calls no model and imports no provider.

## Decision

### D1: the operations stay, and only what calls a model leaves

`lionagi.operations` is part of the core that 2.0 keeps, under the module paths it has.
`operations/chat` and `operations/run` leave with the 1.x model layer: `lionagi.service`, the 1.x
`Branch` and `Session`, and `lionagi._runs`.

An operation reaches a Branch through three calls that both classes have until the 1.x one is removed:
one model turn, one tool call, and the scope of an operation (D2). On the 1.x Branch they are what runs
today. The change that adds them changes no behavior of 1.x, and its tests run on both classes.

ADR-0158 D1 says the new layer imports nothing of `lionagi.operations`, `lionagi.service` or
`lionagi.session`. That becomes: nothing of the 1.x model layer. `lionagi.conversation` may import the
operations, and the parts of `lionagi.session` that do not call a model: the signals, the observer,
control, capabilities and the exchange. They keep their paths. (**Amendment 12**: the capabilities leave.) A small helper that a retained module
takes from `lionagi.service`, such as the reader of a reply's output limit, moves to a module of its
own. A test imports every retained module in a fresh process and fails if one loads the 1.x model layer.

### D2: one operation is one run, which the program drives

The runtime has one kind of run, driven by a model's turns. An operation is driven by the program: it
asks a model, reads the reply, runs a tool, asks again. The runtime gains the second kind, and this
amends ADR-0149 D1:

```python
async with actor.work(profile, request) as run:  # the row is written, the run is live
    result = await actor.call(run, "search", {"query": "..."})  # one RESULT on its record
    run.output = answer
```

- The row is opened before the body and closed after it, with the outcomes of ADR-0158 D4: `success`
  with the output, or `failed`, `timed_out` or `cancelled` with the error. Its profile reads
  `operation.<name>`.
- The run's record holds the operation's input, one RESULT for each tool call and the closing entry. It
  takes no turn, so the bounds on turns, cost and context do not apply. An operation's own limits, such
  as the rounds of `ReAct`, stay the operation's.
- Each model turn is a run of its own and a step of this one, the relation a flow's steps have to the
  flow (ADR-0156 D5). What was sent, the reply, the usage and the cost are on the step. An operation's
  cost is the sum of its steps.
- An operation called inside another on the same Branch, as `ReAct` calls `operate` and `operate` calls
  `parse`, is part of the outer one's run and opens none. This is ADR-0158 D4's rule for a nested chat.
  On another Branch it is a run of its own.
- Calls on one Branch still take turns. An operation holds the Branch from its admission until its
  messages are recorded. **Amended by Amendment 1:** one that gives items one at a time holds it until the
  last, and a call made on the Branch while the program handles an item is part of the operation.

### D3: an operation sends the conversation, and asks as ADR-0163 says

(**Changed by Amendment 18.**) The conversation an operation shows its model is the one a `chat` shows (ADR-0158 D2 and D3). How `operate`,
`communicate`, `parse` and `ReAct` offer tools, ask for a form and ask again is
[ADR-0163](ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) D5 and D6. Context that is the same in several rounds of a
`ReAct` is shown once, in the first instruction that has it.

One thing is not carried. 1.x tells Anthropic's prompt cache that the last request of an operation has
no successor, and so skips writing a cache entry for it. In 2.0.0 every request is marked alike. The
cost is one cache write per operation, a quarter more than the plain price of the input it covers. The
release notes say so.

### D4: a tool call goes through the actor

A function, a pydantic model, a `Handler` or an MCP server's configuration given to `tools=` or
`register_tools` becomes a handler of the Branch's actor (ADR-0158 D8; **Amended by Amendment 1:** the
Branch keeps it and gives it to the actor with each call; **by Amendment 4:** a configuration is refused). `act`, and an operation that
runs what a model asked for, calls it through `Actor.call`, so the arguments are validated, the
privileges checked and the actor's hooks heard, and the result is on the operation's run.

Around the call stand the hooks `before` and `after` ([ADR-0161](ADR-0161-hooks-and-events-of-a-session.md) D1), and once it has ended
its two messages, request and response, are on the Branch, one right after the other (**Amendment 18**). A refusal and a failure are
results the model reads, and `suppress_errors` keeps its meaning. A tool is described to a model as a command of the run (ADR-0163 D5).
A name the Branch does not hold is looked up among the enabled plugins.

What a model may call is what it was offered. An operation and a run fix that set, by name, before the
model is asked: the tools selected with `tools=`, or all the Branch has when the caller selects none by
name. A call for any other name is not run. It is refused before it is looked up on the Branch or among
the plugins, before the gate and before any hook, and the refusal is a result the model reads. The rule is
the same for a function, a plugin's tool and an MCP server's tool, and for a call that arrives as text, as
a native tool call or over the MCP connection of a command-line agent, which is served the selected tools
and no other. 1.x runs any tool the Branch has when a model names it, so this is a row of D8. A call the
program makes itself, with `Branch.act`, is the program's own choice and is not bound by a set.

`load_mcp_tools` keeps its name and returns what `register_tools` takes, over the MCP client of
`lionagi.backends`.

### D5: `Branch.run` streams a conversation, and with tools it acts

`run` yields messages as they come and records each on the Branch before it yields it. In 1.x it works
only with a command-line agent, and shows that agent using its own tools. In 2.0 those tools are off
(ADR-0157 D6). So:

- Without `tools`, `run` is one plain chat on any backend: it yields the instruction, then the answer.
- With `tools=`, a list of names or `True` for all the Branch has, it is an acting run of the runtime
  with those handlers, on any backend. It yields the instruction, then for each turn the assistant's
  text, an `ActionRequest` and an `ActionResponse` for each command, as they land on the record. The
  commands are native tool calls where the model was made with `native_tools=True`, and reach a
  command-line agent over MCP. The text a caller reads is the turn's prose, without the command
  language.
- It ends when a turn asks for nothing. The runtime has this today only as a conversation that then
  waits. A run request gains `answer`: the first turn with text and no command ends the run as
  `Success`, with the text as its output.
- **Amendment 15:** with `tools=`, it begins with the results the Branch has as entries of its record.

Closing the iterator early ends the run as `stopped`. The messages that were yielded stay recorded. **Amended by
Amendment 2:** a call is made once the program asks for the message after its request, and a command-line
agent's calls come before the text of their turn. **Amended by Amendment 19:** with `parts=True` an answer is also
given as it is written, and a part is never recorded.

The tools a model is offered are the ones named in this call and nothing else. A program that keeps its
history in another process over MCP calls that process itself. It does not pass that connection in
`tools`, and a tool of the same machine offered to the model is a separate connection with its own
rights. The program that first shows 2.0.0 working on a host is of the plain kind: the program writes
the history, and its model is offered no tool.

### D6: a program can hear each finished turn

`Branch(on_turn=...)` takes one callback, called once for each finished turn of the conversation the
Branch records, with everything the turn holds: `role`, `text`, `calls` (each tool call with its
arguments and result), `model`, `usage`, `cost`, `ended` and the id of the run. The user's turn is told
before the model is asked, then the model's, or for a run with tools each of the model's turns once its
results are in. Calls are awaited, one at a time and in order. A callback that raises ends the operation
with that error: no request is sent when it raises on the user's turn, and the operation returns nothing
when it raises on the model's, so a program that must not go on unrecorded does not. `chat` records nothing
and tells it nothing. **Amended by Amendment 1:** a turn also has the `message` the Branch keeps.

### D7: a flow is a run, and each operation in it is a step

> **[ADR-0164](ADR-0164-a-flow-without-a-graph-class.md) D5 proposes** that one implementation in the Session takes the place
> of the executor. What this section says of the record, the Branches and the admission of a flow stays.

The executor of `operations/flow.py` is kept, with its conditions, gates, deferral, reactive nodes,
events and result (**Amendment 13:** the deferral leaves). What changes is where its work is recorded and which Branch an operation runs on.

- `Session.flow` and `flow_stream` open a flow's row in the Session's store and close it with the flow's
  outcome. `Session(store=...)` names the store. One that is not given is private and in memory, and the
  Branches the Session makes share it. **Amended by Amendment 3:** so does each that joins without one. The row ends `success` when `flow` returns, and `failed`,
  `timed_out` or `cancelled` when it raises. A failed operation in a flow that returned is `failed` on
  its own row.
- Each operation is a run (D2) and a step of the flow, in the order the operations began, with the
  operation's name and the operations whose results it was given. An operation that never ran has no step
  and is in the flow's result, as today.
- A Branch the flow clones keeps its runs in the flow's store. ADR-0158 D8 gives a clone a store of its
  own, and that stays for a clone the caller makes. **Amended by Amendment 3:** until it joins a Session.
  A Branch the caller gave another store keeps it, and
  its runs there name the flow. **Amendment 3** says who hears what a clone says.
- Placement: two or more root operations that can run at the same time each get
  a clone, and operations on one Branch run one at a time. ADR-0164 D5 has the whole rule.
- A flow is one admission on its Branch. An independent call on that Branch waits until the flow ends.
  The operations the flow runs there do not wait for the flow, and take turns among themselves.

`Session.operation`, `register_operation` and `run_operation` keep their meaning (**Amendment 13:** a name `Branch` has is
refused). A registered function
runs in an operation's scope, so what it asks a model is on its run.

### D8: what a 1.x program loses

These rows stand beside those of ADR-0158 D9. **Amendment 1** adds four rows,
**Amendment 4** four, **Amendment 5** three, **Amendment 7** one and **Amendment 8** two.

| Removed in 2.0.0 | Use instead |
|---|---|
| watching a command-line agent use its own tools through `Branch.run`, and `operate` over such a run | `run(tools=...)`: the agent uses the Branch's tools |
| `stream_persist`, `persist_dir` and `snapshot_dir` on `run` and `operate` | `Branch(store=...)`, which keeps every run |
| `liveness_timeout` and `idle_timeout` on `run`, with `LIONAGI_WORKER_LIVENESS_TIMEOUT` and `LIONAGI_WORKER_IDLE_TIMEOUT` | the backend's `timeout` |
| `HookPoint.API_STREAM_CHUNK`, which no longer fires | the messages `run` yields |
| a tool whose function takes `*args`, `**kwargs` or a positional-only parameter | a function that names its parameters, or a pydantic model |
| calling a tool with arguments its annotations refuse | the call is refused and the model is told why; `Any` accepts all |
| an operation or a run that calls a tool of the Branch or of a plugin which its model was not offered | name it in `tools=`, or leave `tools=` out to offer all the Branch has |
| `Tool(preprocessor=..., postprocessor=...)` | the actor's hooks before and after a call, or a function that wraps the tool |
| providers declared by a plugin | a backend given as `chat_model`; a plugin's tools stay |
| `HookRegistry`, `HookedEvent` and `Broadcaster`, exported from `lionagi` | `before`, `after` and `on` ([ADR-0161](ADR-0161-hooks-and-events-of-a-session.md)) |
| `ScriptedEndpoint`, `MockClaudeCode`, `IModelKwargCaptor`, `LionAGIMockFactory` and `oai_chat_endpoint_config` in `lionagi.testing` | `TestBranch`, `ScriptModel` and `scripted_env`, which stay; `scripted_imodel` returns a backend (**amended by Amendment 7:** an `iModel`) |
| `lionagi.operations.run` and `lionagi.operations.chat` as modules, with `RunParam` | `Branch.run` and `Branch.chat` |

### D9: the change that ends 1.x on the main line

One change removes the 1.x implementation from the main line, once the 1.x release branch holds everything the main line
still has. It waits for no warning of 1.x (ADR-0158 Amendment 3). It takes away:

- the 1.x model layer of D1, and the compatibility names beside it;
- the hub (`lionhub`), Studio and the editor extension, with their tests, workflows and documentation
  pages. ADR-0147 D5 leaves them in 1.x, where they are maintained;
- the `li` command.

It points `lionagi.Branch`, `lionagi.Session`, `lionagi.iModel` and the module paths they are documented
under at the new classes.

2.0 was first planned as two distributions. ADR-0147 D5 ended that, and this is what follows from it:

- **One distribution.** 2.0.0 is one distribution, `lionagi`, with no command. There is no hub distribution for it, so
  the requirements on a published pair, the `cli` extra and the matrix rows that name a hub or an extra
  are void. Four rows stay: a fresh 1.x install, a new 2.0 install, a plain upgrade from 1.x, which
  leaves no hub, Studio or `li` file behind, and a roll back. Of the seven conditions of ADR-0122, the
  import boundary, the wheel tests and the migration instructions stay. The others are about a second
  distribution.
- **Extras.** `sqlite`, `postgres`, `mcp`, `studio`, `ollama`, `ruvector` and `ag2` installed what the
  hub or the 1.x providers need, and nothing in 2.0 uses them. They are removed, not left empty: pip and
  uv then say that the extra does not exist and install the package, where an empty extra would say
  nothing. `rich`, `pandas`, `graph` and `xml` stay, and `all` is those four.
- **Dependencies.** The package requires what its modules import. A test compares the two, so a dependency
  that only the hub or the 1.x model layer needed leaves with it.
- **Messages.** A 1.x message that tells a user to install `lionhub` for 2.0 says instead that the hub,
  Studio and `li` ship with 1.x, and that a program that needs them stays on `lionagi<2`. **Amendment 5** says
  where.

### D10: what shows that a program still works

1. **The requests are those of 2.0** (**Amendment 18**). A test reads what reaches the backend: the system message, the messages
   before the question in their order, and the question.
2. **One suite, two classes**, until the change of D9. The 1.x tests of the operations and of flows run against both classes. A
   test that must differ names its row in D8 or in ADR-0158 D9.
3. **What is recorded**: one row for one operation, a step for each model turn, a RESULT for each tool
   call, and the right ending when a turn fails, a tool raises, a caller cancels or an iterator is closed
   early.
4. **A tool that was not offered is not run.** A model names a tool the Branch has and the call left out, a
   plugin's tool, an MCP server's tool and a name nobody has, as text, as a native call and over MCP. In
   each case the function is not entered, no gate or hook hears of it, and the model reads the refusal.
5. **Turns on one Branch**: overlapping operations, an operation inside a tool, a flow beside an
   independent call, a flow inside an operation, and none of them waits for itself.
6. **`run` with tools** passes the conformance suite of ADR-0157 D4 on every backend.
7. **The installed package**: a wheel built from the tree, installed alone in a new environment, imports
   every module it ships, runs a chat, an `operate` with a tool and a flow against a scripted server, and
   has no file of the hub, Studio or `li`. Before 2.0.0 is published, that wheel also runs the plain
   program of D5 on a host.

2.0.0 is not published without `flow`. While the flow tests do not pass on the new Session, what is
published is a beta.

## Consequences

- A program that uses the operations writes the same calls in 2.0 as in 1.x. Its model is sent another request, and the program has a
  record of each operation, which 1.x does not keep.
- About 7,400 lines and their tests carry over with one changed seam instead of being written again.
- A flow can be read as a tree: the flow, its operations, their model turns.
- 2.0.0 has no command-line program. A user of `li` or Studio stays on 1.x, and the release notes say so
  first.
- Until the change of D9 the main line holds both implementations, and a fix to an operation serves both.

## Alternatives considered

- **Make every operation an acting run of the runtime.** It is one mechanism and shorter prompts (P3). It
  changes what every existing program sends and how a model must answer, with no measurement that models
  do as well, and D8 lists no such loss. ADR-0163 measured it since, and decided it.
- **Write the operations again in the new package.** The copy would have to be tested against the old one
  line by line to promise the same behavior, and P2 shows the old one already works.
- **Replace the graph executor with the runtime's flow driver.** ADR-0156 D5's driver runs a file of
  steps. The executor's conditions, gates, reactive nodes and streaming have no counterpart there, and
  programs depend on them.
- **Record only the model turns.** It needs no second kind of run. An operation's tool calls and its
  result would then be on no record, and which turns belong together could only be guessed.
- **Publish 2.0.0 without `flow` and add it in 2.1.** ADR-0147 D4 names it as public API that 2.0 keeps.
  Programs that use it would have to change twice.
- **Keep the hub's extras as empty names.** An install line would keep working and install nothing of what
  it asks for, without a word.
