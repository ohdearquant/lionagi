# ADR-0159: The operations and a flow over the runtime

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: operations
- **Date**: 2026-12-25
- **Relations**: under [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); builds on [ADR-0149](../005-run/ADR-0149-the-run.md),
  [ADR-0152](../006-command/ADR-0152-command-handling-the-bus-and-hooks.md), [ADR-0156](../005-run/ADR-0156-the-chat-loop-the-restore-and-the-flow-driver.md) and
  [ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md). How an operation asks its model is
  [ADR-0163](ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md), how a flow runs is [ADR-0164](../012-flow/ADR-0164-a-flow-without-a-graph-class.md)

## Context

A Branch has operations: `chat`, `communicate`, `operate`, `parse`, `ReAct`, `run` and `act`. A Session runs several as a flow. The program drives each of them:
it asks a model, reads the answer, runs a tool and asks again. The runtime has runs that a model drives. This record says how the first stand on the second,
what a program hears of them, and what a model may call in them.

## Decision

### D1: the operations are a layer over the Branch

`lionagi.operations` has the operations except `chat`, and a method of the Branch calls each. An operation asks the models of the Branch or the one it is given,
and calls the Branch's tools. The runtime, the backends and the handlers import neither the operations nor the conversation.

- **Violated when**: the runtime, a backend or a handler imports an operation or the conversation.
- **Tests**: `tests/test_imports.py`.

### D2: one operation is one run, which the program drives

```python
async with actor.work(profile, request) as run:  # the row is written, the run is live
    result = await actor.call(run, "search", {"query": "..."})  # one RESULT on its record
    run.output = answer
```

- The row is opened before the body and closed after it: `success` with the output, or `failed`, `timed_out` or `cancelled` with the error. Its profile reads
  `operation.<name>`.
- The record holds what was asked, one RESULT for each tool call and the closing entry. No model takes a turn in this run, so `work` takes
  the `inputs`, the `trigger` and the `step` of a request and refuses every other field. An operation's own limits are the operation's.
- What an operation asks a model is a step of it: a chat of one turn, or a run of several when the model calls tools or is asked again for an answer in a form.
  What was sent, the replies, the usage and the cost are on the step. What the operation cost is the sum of its steps, and its own row does not say it.
- An operation called inside another on the same Branch is part of its run and opens none, except `run`, which is a step of it as a chat is. On another Branch
  it is a run of its own. One called inside a `chat`, as a hook or a context provider may, is a step of the chat. It does not wait for the Branch, since the
  chat waits for it.
- Calls on one Branch take turns. An operation holds the Branch from when it is let in until its messages are recorded.
- One that gives items one at a time holds it until the last is given or the iterator is closed. A call the program makes on the Branch while it handles an item
  is part of the operation and runs at once, from whichever task. If it waited, neither would go on. Closing the iterator early cancels what is running, and the
  row ends `cancelled`. For `run`, D5 says how it ends.
- A row that was opened is closed, whatever cancels meanwhile, and a cancel that comes as the row is written is raised after the write. A store that never
  answers holds the caller for as long, so a store over a network has a time limit of its own.
- What a store does not take is a `StoreError`, and it ends the operation.

- **Violated when**: an operation has no row or two, its row stays open after it ended, or a call on a Branch waits for the operation it is part of.
- **Tests**: `tests/runtime/test_work.py`, `tests/conversation/test_operations.py`, `tests/conversation/test_rounds.py`.

### D3: an operation sends the conversation, and asks as ADR-0163 says

The conversation an operation shows its model is the one a `chat` shows (ADR-0158 D2 and D3). How `operate`, `communicate`, `parse` and `ReAct` offer tools, ask
for a form and ask again is ADR-0163 D5 and D6. Context that is the same in several rounds of a `ReAct` is shown once, in the first instruction that has it. An
answer in the wrong form is asked for again at once, since the backend already waits for its provider by itself. A result that `iModel(tool_result_max_chars=N)`
cuts says in its middle how many characters the whole has.

Anthropic's prompt cache is not told which request of an operation is the last. 1.x did tell it. The cost is one cache write for each operation, which
Anthropic charges above the plain price of the input it covers.

- **Tests**: `tests/conversation/test_answering.py`, `tests/conversation/test_rounds.py`.

### D4: a tool call goes through the actor, and a model may call what it was offered

**The tools are on the Branch.** A function, a pydantic model, a `Handler` and a `Tool` can be one. The Branch keeps them by name and hands the actor the one to
run with each call. So every call has the actor's order of steps (ADR-0152 C1): its arguments are validated, its privileges are checked, `before` and `after`
are asked ([ADR-0161](../006-command/ADR-0161-hooks-and-events-of-a-session.md) D1), and its result is on the run. A tool whose annotations do not resolve or are
nothing pydantic can check, and one that takes `*args`, `**kwargs` or a positional-only parameter, is refused when it is registered, unless
`Tool(request_options=...)` gives a pydantic model for its arguments.
A name the Branch does not hold is looked up among the plugins that are on.

**What a call leaves.** The caller of `act` receives the object the tool returned, and the run holds a copy. The tool has its own copy of the arguments. A value
that JSON does not take as it is, is written to the store 100 levels deep, with a marker for what lies below. Arguments too deep to copy are refused. A request
and a response are added to the Branch together as the call ends, so those of calls made at once stand in pairs. `run` is the exception: it gives the program
the request before it makes the call, so the responses of calls made at once follow their requests in the order they end. A refusal and a failure are results
the model reads, and `suppress_errors=False` raises them.

**What was offered.** An operation and a run fix the set of tools by name before the model is asked: those selected with `tools=`. When `tools=` is left out,
`operate(actions=True)` and `ReAct` offer all the Branch has, and `run` offers none. A call for any other name is refused before it is looked up, before any
hook hears of it, and the model reads why. This holds for a function, a tool of a plugin and one of an MCP server, and for a call that arrives as text, as a
native call or over the MCP connection of a command-line agent. `Branch.act` is a call of the program and is not bound by the set.

**What a Branch may do.** `Branch(privileges=...)` names it for the tools that require a privilege. The operations, the runs and the clones of the Branch have
the same, and it is not saved with the Branch. A Branch that names none has none. In `run`, the reads of one turn, which a `Handler` with
`effect="read"` declares, are made together, and a write waits for the calls before it. A function and a tool of an MCP server count as writes. In the other
operations it is the program that says whether calls are made together, with `action_strategy=` or `strategy=`, and `effect` changes nothing.

**A call that was cut off has a result.** When a call that had begun is cancelled, by whoever reads the run or by `time_budget`, its request and a result are
recorded, in `run`, `operate` and `ReAct`. The result is an error that says it may have done its work or a part of it, so a model does not ask for the same
again without knowing.

- A tool that had ended when the cancel came keeps what it came to, also through `act`. The exception is a cancel that is raised while an async `after` hook
  looks at the result: what the hook would have hidden is not known then, so the call is recorded as cut off.
- A call that waits in a `before` hook has begun. One that had not begun is not recorded.
- A run that `time_budget` ends gives the result to the program before it raises. One whose reader was cancelled, or that an order to stop ended, does not. The
  result is on the Branch.
- A tool that is cancelled while its caller is not has failed: it awaited a task that something else cancelled. Its result is the same error, the other calls
  go on, and `suppress_errors=False` raises a `RuntimeError`.
- A call of the program through `act` that is cancelled records nothing, and neither does one that `call_params` of `operate` gave up on.

**The tools lionagi ships** go on a Branch as they go on an actor, with the rules of [ADR-0157](../008-backends/ADR-0157-backends-and-integrations-on-the-runtime.md) D13:
`builtin(branch, "src", enable=["read", "search"])` and `web(branch, Brave(key))`. A name that another tool holds is refused, and then nothing is registered.

**The tools of MCP servers** come from `load_mcp_tools`, which starts the servers a file declares and returns a list for `tools=` or `register_tools`.

- A tool is named `mcp__<server>__<tool>` (ADR-0112) and has the server's own JSON schema. What it returns is its text, or its structured content when there is no text.
- Without `mcp_security` nothing is started or reached. Every server the call names is checked before any is started. When one fails, or one tool of it is
  refused (D11), none is left running.
- A server inherits the program's environment without the variables whose names look like a credential. What `pass_env` names and `env` sets is given to it
  whatever its name is. `filter_sensitive_env=False` lets it inherit those that `env_denylist_patterns` has in it, and never the tokens of well-known services.
- `${VAR}` and `${VAR:-default}` in `command`, `args`, `env`, `url` and `headers` are filled from the program's environment, since the file is
  [Claude Code's](https://code.claude.com/docs/en/mcp) and it fills them there. A variable that is not set and has no default is an error that names it: Claude
  Code leaves the text as it is and shows a warning in a list this library does not have.
- In `url` and `headers` a key of a model provider or of AWS, or a token of a well-known service, is an error that names the variable. To send one, copy it
  into a variable with a name of your own. Claude Code reads such a variable as empty there, and the server says that the credential is wrong.
- An address is https, or http (ADR-0157 D12) on this machine or as `url_allowlist` has it, and speaks streamable HTTP. A server that is refused is shown as it was written, and one whose kind `mcp_security` does not allow is
  refused before a variable is looked up.
- A server runs until the list is closed, or the event loop it was started in ends. One that ended by itself is started again by the next call. The call that
  was under way fails and is not sent again, because it may have run.
- A server's configuration given as a tool is refused, since there is no place beside it to say what is allowed.

- **Violated when**: a tool runs for a name its model was not offered, a call goes past the actor, a server is started that `mcp_security` does not allow, or
  something a server's configuration says is left out without a word.
- **Tests**: `tests/conversation/test_tools.py`, `tests/conversation/test_run.py`, `tests/conversation/test_rounds.py`,
  `tests/conversation/test_run_over_the_runtime.py`, `tests/conversation/test_shipped_tools.py`, `tests/conversation/test_mcp.py`.

### D5: `Branch.run` gives a conversation as it goes, and with tools the model acts

`run` records each message on the Branch and then gives it. Without `tools` it is one chat: the instruction, then the answer. With `tools=`, which
all operations take alike (ADR-0011 D3), the model takes one turn after the other.

- Each turn is one `AssistantResponse`, which holds what the model said without the calls it wrote. One that holds no text is left out of a later request. Each
  call is a request and then a response, and a step of the run. The calls are native tool calls where the model was made with `native_tools=True`, and reach a
  command-line agent over MCP.
- A call is made once the program asks for the message after its request. A program that closes the iterator at the request ends the run with that call not
  made. A command-line agent makes its calls inside its turn, so they come before the text of the turn.
- **The first turn that says something and makes no call is the answer** (`RunRequest.answer`). A turn without text is none. Text that may have been
  meant as a call, because it has a tag with the name of a command or a part that could not be read, is not taken at first. The model is
  asked what it meant, and when its next turn makes no call either, the text of that one is the answer, whatever it holds. It is not
  taken when it may have been meant as a call and the model's output limit cut it off, since it may be the beginning of one. An answer in plain text that was cut off is taken.
- **A run that ends without an answer raises**, and `details["reason"]` of the error names why: `max_turns` turns, 100 when left out; three turns in a row that
  make no call and are no answer; `time_budget` seconds; `cost_budget`, as
  far as the model says what it cost; or a conversation over the model's `max_input_tokens`, where it has one. That last count is an estimate, and a
  conversation that is over it from the start is refused before the model is asked. The bounds are read between turns. `time_budget` and `cost_budget` are also
  read before each call, and `time_budget` ends the calls that are under way. A reply under way is bounded by the model's `timeout`.
- `max_turns` with `tools=` and a command-line agent is a `ValueError`. Such an agent calls the tools as often as it likes inside one turn: with `max_turns=1`
  Codex was measured to call two tools and answer, and the run said one turn. Neither program tells the server of its tools which calls came in one response of
  its model, so the rounds cannot be counted there.
- Closing the iterator ends the run as `stopped`. What was given stays recorded.
- An order left with `Branch.control` is read before a message is given, a call is made or the model is asked. `CANCEL` ends the run as closing does, and
  `BREAK` raises `LoopBreak` with the reason. An order is read once. One found as a message is recorded leaves that message on the Branch and not with the
  program. The other operations read none.
- **A long run folds.** Its oldest results leave what the model is shown past 60,000 tokens, or past half of what the model may hold when that is less.
  `context.show` brings one back, and `context.hide` and `context.summarize` are offered beside it (ADR-0154). They are on the record of the run and not among
  the messages of the Branch.
- **A run with tools begins with the earlier results of the Branch as entries of its record**, each under its call, with the name `earlier` and its place. A
  call that takes that name is refused, and the store keeps the row once, however many runs begin with it. So an opening that is too long has its oldest results
  folded too, where an instruction that held them all could not be. This holds whatever the size of the conversation, since a change of form at some size is one
  that nobody chose. A chat and the other operations have no command to bring a result back. They send each result as a message, and are refused when the
  conversation is over what the model may hold.
- A command-line agent's turn holds its place in `concurrency_limit` until it ends. It lends that place to one call at a time that the program or one of its
  tools makes of the same model meanwhile. The call is known by its Branch, and on another Branch by the context it is made in. That context is lost on Python
  3.11 when the program reads the messages through `asyncio.wait_for`, and wherever it hands a message to a task it started before. Such a program needs a limit
  of two or more, or its call waits until the agent's `timeout` is over.

A Branch does not offer what the runtime's own `Actor.run` has beside this: a program as the form of a reply (ADR-0155), an output the program accepts or
refuses, and `run.more`.

- **Violated when**: a message is given that is not recorded, a call is made after the program left, or a run without an answer returns.
- **Tests**: `tests/conversation/test_run.py`, `tests/conversation/test_run_over_the_runtime.py`, `tests/conversation/test_control.py`,
  `tests/runtime/test_answer.py`.

### D6: a program can hear each finished turn

`Branch(on_turn=...)` takes one callback. It is called once for each finished turn of the conversation the Branch records, one at a time and in order, and is
awaited. A `Turn` has `role`, `text`, `message`, `calls` with their arguments and results, `model`, `usage`, `cost`, `ended` and the id of the run.

- The user's turn is told before the model is asked. The model's is told once the results of its calls are in.
- `text` is what was asked in the caller's own words, or the answer as the Branch keeps it. Where an answer was written again in the form asked for, it is the
  second.
- What the callback raises ends the operation. When it raises on the user's turn no request is sent, and when it raises on the model's the operation returns
  nothing. So a program that must not go on unrecorded does not. Only while a run is being cancelled is it logged instead, and the cancel goes on.
- The callback belongs to one Branch. A clone and a Branch read from a saved form have none. `chat` records nothing and tells it nothing.

- **Violated when**: a recorded turn is told twice or never, or a request is sent after the callback raised on the turn before it.
- **Tests**: `tests/conversation/test_operations.py`.

### D7: a flow is a run, and each operation in it is a step

How a flow runs its operations is ADR-0164. On the record:

- `Session.flow` and `flow_stream` open a row in the Session's store and close it `success` when the flow returns, and `failed`, `timed_out` or `cancelled` when
  it raises. Its output is the names of the operations that completed, failed and were skipped. An operation that failed in a flow that returned is `failed` on
  its own row.
- Each operation is a run (D2) and a step of the flow, in the order they began. One that never ran has no step and is in the result of the flow.
- `Session(store=...)` names the store. One that is not given is private and in memory. A Branch that has no store and has not run shares the Session's from
  when it joins. A clone that the program makes does not take the store of its Branch: the clone has a private one in memory until it joins a Session, which one
  made by `Session.split` has done already. One that was given a store or has run keeps the store its runs are in, also when it leaves, and its runs there name
  the flow.
- What a clone of the flow says is in the store before what depends on it begins. No `on_turn` hears it.
- **When the store does not take a write, the flow stops** with the `StoreError`: what is under way is cancelled and nothing else begins. Any other error of a
  store is the operation's. So a program that must not go on unrecorded gives the Session a store that lasts.
- A flow is let in once on its Branch. A call from outside waits until it is over, and so does one of a program that reads `flow_stream`. A call that a hook of
  the flow makes on the flow's Branch is a step of it.
- `register_operation` and `operation` refuse a name that `Branch` has, with `update=True` too. An operation is looked up on the Branch first, so a function
  registered as `clone` never ran, and the error was about something else.
- A flow has no deadline of its own. `asyncio.timeout` around it cancels it.

- **Violated when**: an operation of a flow is on no row, a flow goes on after a write its store refused, or a call on the flow's Branch from outside runs in
  the middle of it.
- **Tests**: `tests/conversation/test_flow.py`, `tests/conversation/test_session.py`.

### D8: what a 1.x program loses is in the guide

[The guide from 1.x to 2.0](../../migration/1.x-to-2.0.0-code.md) names each thing that left and what to use. Saved data of 1.x still loads: `Branch.from_dict` and
`Session.from_dict` know the old paths of their classes.

- **Tests**: `tests/conversation/test_saved.py`.

### D9: one distribution, and no command

2.0 is one distribution, `lionagi`. It has no command line program: the hub, Studio and `li` are in 1.x (ADR-0147 D5). It requires what its modules import and
nothing else, apart from `pytest` and `IPython`: a program that uses the pytest plugin or asks `ReAct` for its rounds in a notebook has them already. Its extras
are `rich`, `pandas` and `xml`, and `all` is those three. It runs on asyncio alone.

- **Violated when**: a module imports anything else that is not declared, or something is declared that no module imports.
- **Tests**: `tests/test_dependencies.py`.

### D11: a tool of an MCP server that runs any command a model writes is refused, until the program names it

A tool is refused when its name, its description or what it takes says that it runs any command a model writes.

- Its name is that of a shell: `bash`, `exec`, `run_command` and the others of `_SHELL_NAMES`. The schema does not clear it.
- Its description says that it runs commands or scripts, or spawns processes. Only plain wordings are caught. A description is prose, and there is always one
  more way to say it.
- At any depth of its schema it takes a text of the model's own as one of these:
  - a command: `cmd` or `command`, in the plural too, alone or with `bash`, `full`, `os`, `raw`, `shell`, `system` or `terminal` before it and `line`, `string`
    or `text` after it;
  - the `args`, `argv` or `arguments` of a `binary`, `command`, `executable`, `interpreter`, `program` or `shell` that it also takes;
  - the `script` or `stdin` of a program or a shell, or the `code`, `input` or `text` of a shell.
- Case and signs such as `_`, `-` and `.` make no difference in a name. A choice from a list is no text of the model's own. A program counts in a pair also when
  the model picks it from a list, whatever is on the list. So a tool that gives a linter any arguments is refused as well.
- A pattern (`patternProperties`) counts as each of these names that begins as it does, by the letters, digits and signs written out right after `^`. One that
  does not say how a name begins counts as all of them. The rest of a pattern is not read.
- A schema of more than 20,000 values is not read to the end, and its tool is refused. So no server holds up a load by the size of a schema.
- `MCPSecurityConfig(command_tools=...)` takes the registered names of tools that are wanted all the same. The error of a refusal has the name to write. Naming
  a tool starts no server and reaches no address.
- The first `__` after `mcp__` ends the server's name. A server whose own name has `__` in it or ends with `_` could share a registered name with a tool of
  another. So no name takes a tool of it that runs commands, and the error says to give the server another name.

**What it does not see.** A tool that runs commands and says so nowhere, or takes them under a name that is not one of these. One that takes an object of any
keys is such a tool. Whether a server is to be trusted is said by `allow_commands`, `allow_urls` and their lists.

The rule of 1.x took a tool named like a shell when its schema was proved to be closed. That proof was 1,300 lines. On the 156 descriptors of its tests and of
the servers used there, both refuse 111 and take 20, and 25 are refused by this rule alone. None is refused by the old rule and taken by this one.

- **Violated when**: a tool that one of the three tells of is registered and `command_tools` does not have its name, or a name there lets another tool in.
- **Tests**: `tests/conversation/test_mcp_descriptors.py`, `tests/conversation/test_mcp.py`.

### D12: `Branch.run` can give an answer as it is written

- **P1. A run is asked for the parts.** `Branch.run(..., parts=True)` gives `AnswerPart` items between the messages. Each has the `text` that came and the
  `attempt` it is of, counted from 1. Without it a run gives messages and nothing else. The operations that return a whole result take no `parts`.
- **P2. A part is not the answer.** The message that ends the turn is given after its parts and holds the whole text. Only that is checked, acted on, recorded
  and told to `on_turn`.
- **P3. An attempt that fails is begun again, and says so.** A backend asks again after a failure it takes for a passing one, also when a part had come. The
  next part then has a higher `attempt`, and what came under a lower one is to be thrown away. When no attempt is left, the run raises.
- **P4. The parts of a turn are what its message says.** The calls a model writes are left out. What could be the beginning of a call is held until it is plain
  whether it is one. Joined, the parts of the last attempt are the text of the message, apart from white space at its ends.
- **P5. A reader that leaves ends the request.** So does an order left with `Branch.control`, which is read at each part. The turn is not recorded, and the row
  of the call says that its cost is unknown. Parts wait for the reader in memory: a slow reader does not hold the provider back.
- **P6. A backend says that it gives parts.** One with the attribute `parts = True` is called as `backend(messages, on_part=...)`, and still returns the whole
  answer. The HTTP backends do. They ask their provider for a stream only then, and `extra` refuses a `stream` that is true. A function and a command-line
  agent give none. Reasoning is not given as parts. The key a request was sent with is taken out of a part as it is of an answer, also where it is cut across
  two.

- **Violated when**: a run without `parts` gives an item that is no message; a part is recorded, or a tool is called for one; the text of a call is given in a
  part; two attempts have the same number; the provider goes on writing after the reader has left.
- **Tests**: `tests/conversation/test_parts.py`, `tests/backends/test_streamed.py`.

## Consequences

- A program that uses the operations writes the calls it wrote in 1.x. Its model is sent another request, and each operation has a record, which 1.x does not
  keep.
- A flow can be read as a tree: the flow, its operations, their model turns.
- A user of `li` or Studio stays on 1.x.

## Alternatives considered

- **Record only the model turns.** It needs no second kind of run. An operation's tool calls and its result would be on no record, and which turns belong
  together could only be guessed.
- **Count the calls of a command-line agent at the turn's tool server, in place of refusing `max_turns`.** Neither program says there which calls came in one
  response of its model.
- **Take a tool with a shell's name when its schema is closed.** Naming the tool says the same in one word.
- **Fill every variable in `url` and `headers`.** A file by somebody else could then send the program's own keys to a server, also where no command is allowed.
  An allowed host is not enough to stop it when others have a place on that host too.
- **Refuse a tool of a server by its name only.** A server calls its tool what it likes.
- **A callback on `Branch` for the parts of an answer.** `run` already is the operation that gives items as they come.
- **A part as a message of a new role, or with the whole text so far in each.** A message is recorded and a part is not, and a reader of a long answer would
  copy it every time.
- **Keep the extras of the hub as empty names.** An install line would go on working and install nothing of what it asks for, without a word.

## Amendment 20 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own
choice.

- **D10 and the order of the work have left.** D10 said how the change was shown to be right. What it asked for is in the tests of each decision, and the hosted
  checks build the wheel and install it alone. A record does not say when 2.0.0 is published.
- **D8 held the rows of what left.** They are in the guide, one copy.
- **The facts of 1.x have left**, with what was compared while the operations moved.
- **D9 no longer has the extra `graph`.** It was for `Graph`, which had left before this amendment.
- **Amendments 1 to 19 are in the decisions**: 1 in D2, D4 and D6; 2 in D5; 3 in D7; 4 in D4; 6 in D4 and D5; 7 in D3, D5 and D9; 9 in D2, D5 and D7; 10 in D8;
  13 in D7; 14 in D5; 15 in D3 and D5; 16 in D4 and D6; 17 in D11; 18 in D3; 19 in D12. 5 and 8 were rows of D8. 11 and 12 said that `lionagi.models`, the
  capability grant and the adapters leave. They have left, and the guide names them. Their text, and that of the first record, is in the [history of this
  file](https://github.com/ohdearquant/lionagi/commits/main/docs/adr/ADR-0159-the-operations-and-a-flow-over-the-runtime.md).

## Amendment 21 (2027-01-02): a server gets what its configuration says

This too comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself, and from the published format of `.mcp.json`.

- **A name that looks like a credential was left out wherever it came from** (D4), `env` and `pass_env` included, and only a debug log said so. A server with
  `"env": {"BRAVE_API_KEY": ...}` started without its key, also under `MCPSecurityConfig.trusted()`, while `GITHUB_TOKEN` went through. The rule held nothing
  back: who wrote the file had named the variable, and a command that may be started can read more than its environment. What is inherited is filtered as before.
- **`${VAR}` was sent as it stood** (D4). A server answered that the credential was wrong, and nothing said why. Which variables are not sent to an address comes
  from the same format, which has Claude Code's own, those of cloud providers and others such as `NPM_TOKEN`.

## Amendment 22 (2027-01-02): a model that names no limit has none

This too comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself.

- **200,000 tokens stood for the limit of a model that names none** (D5), from the default of [ADR-0150](../005-run/ADR-0150-the-bounds.md) C1, which has left. It held
  `operate` with a form, `parse`, `ReAct` and a `run` with tools, and no chat: a text of 300,000 tokens went to the model by `communicate` and was refused by
  `parse`.

## Amendment 23 (2027-01-02): a tool that was cancelled alone has failed

This comes from a failure that was measured on `main` at 8958ae62. The choice is the project's own.

- **The cancellation of a tool was taken for one of its caller** (D4). `operate` returned a `CancelledError` object among its `action_responses`. `act` returned such
  objects, also for the calls beside it that it then cancelled, and one call after the other it ended the program's own task. Only `run` gave the result that D4 asks
  for. The task of the caller says which of the two was cancelled. A caller that caught a cancellation of its own before and did not call `uncancel()` still counts as
  cancelled, and there the tool's cancellation is raised.

## Amendment 24 (2027-01-02): a declared MCP server may be at an http address

D4 asked for an https address, and 1.x did as well. No reason was written down. So a server on the same machine could not be declared, as in
`"url": "http://localhost:3000/mcp"`, while the client below took it. The page of the [format](https://code.claude.com/docs/en/mcp) states no such rule for a server's
address.

That an http address is taken is a proposal of this project. Whether any address is reached is still said by `allow_urls` and `url_allowlist`. Plain http reaches this
machine alone, with a list and without one. For another machine the list has it as `http://<host>`, and the error says so, because the address can come from a file that
the program did not write and a header can hold a credential. What is given up: with that entry, a header or an address that was filled from the environment can be read
on the way. And a program that had no list needs one for it, which then has every host it reaches.

Which variables are not sent to an address is as before, but for `OLLAMA_API_KEY`. lionagi sends that key to a provider too, and it was missing among them.
