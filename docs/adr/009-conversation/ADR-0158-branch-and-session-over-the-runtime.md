# ADR-0158: Branch and Session over the runtime

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: conversation
- **Date**: 2026-12-25
- **Relations**: under [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); builds on [ADR-0149](../005-run/ADR-0149-the-run.md),
  [ADR-0154](../007-record/ADR-0154-the-record-the-view-and-the-notes.md) and [ADR-0157](../008-backends/ADR-0157-backends-and-integrations-on-the-runtime.md). The operations
  but `chat` are [ADR-0159](../011-operations/ADR-0159-the-operations-and-a-flow-over-the-runtime.md), hooks and events
  [ADR-0161](../006-command/ADR-0161-hooks-and-events-of-a-session.md), and the collections of a Branch and a Session
  [ADR-0162](../002-data/ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md)

## Context

A program of lionagi has a `Branch`, one conversation with a model, and a `Session`, which holds several. The runtime has actors, and runs whose record is only
appended to. A program edits its conversation, and it pays for each token its model is sent. This record says how the first stand on the second.

Three things were measured before it was decided, with stand-in models on Python 3.11:

- A run that acts told its model 2,886 characters for a first question that holds 87: the guidance for the command language, the commands and a notification. A
  model that only chats has no use for them, and may write a command into an answer that a person reads.
- 400 chats on one conversation, of 800 characters a message, held 206 MB when each run kept the whole conversation, and grew with the square of their number.
- Of 50 actors whose last reference was dropped, 50 were still alive, because a table of the runtime held them by name.

## Decision

### D1: the layer is a package of its own

`lionagi.conversation` holds `Branch`, `Session` and `iModel`. It imports the runtime, the backends, the handlers, the message types and the utilities. The
operations are built on it, so it imports `lionagi.operations` only inside the methods that call one. `import lionagi` loads neither this package nor the
runtime: a name is loaded when it is first used, and a Branch that is only made or read loads no runtime.

- **Violated when**: two parts of lionagi need each other to load, or `import lionagi` loads the runtime.
- **Tests**: `tests/test_imports.py`, `tests/conversation/test_chat.py`.

### D2: a plain chat sends the conversation and nothing else

A profile's language is `core`, `program` or `plain`. `plain` is for a model that is told of no command, and `Branch.chat` runs under it:

- The profile names no spec and the request no output. Either is refused before the run opens, so nothing is offered and then dropped.
- **The system text is the system message**, and there is none when it is empty.
- **Each message of the Branch is one message of the request**, in its order. What was asked is a user message and what was answered an assistant message, each
  as written: no name and no label. The result of a tool is a user message with its call in front: `[add(a=1, b=2)] 3`. An earlier instruction is shown without
  the form it asked for and the tools it offered.
- **A context provider's blocks are one message right before the instruction** (ADR-0008). They are on the run's record and not among the
  Branch's messages.
- No notification is written, and no bound on the context is applied, since nothing could tell the model of it. A request over the model's `max_input_tokens` is
  refused by its backend (ADR-0157 D2).
- The model's text is never read for a command. It ends the run as its output, unless the request has `wait`, which keeps the conversation open. One the
  provider cut at its output limit is the answer all the same, and the message says it was cut.
- A notice is no part of a plain chat, be it of this run or of an earlier one, and the one of how a run ended included. It stays on the record and is left out of
  what the model is sent. What an earlier run had hidden or summarized is sent whole, since this model has no command that could bring it back.
- A message that says nothing is left out, since some providers refuse a request for an empty text. An instruction that held content and renders empty raises
  `EmptyOutgoingContentError` instead.

So a request begins with the whole of the one before it but for the providers' message, which is what a provider's prompt cache reads again. Editing a message
ends that from there on. A run that acts is sent the same conversation, and its system message is the system text and then what the runtime says of the commands.

It is not the request 1.x sends, where the system text and the providers' blocks stood at the head of the first user message. How the answers differ was not
measured.

- **Violated when**: a chat's model is sent a word that is not in the conversation, the providers' blocks or the instruction, or a request does not begin with
  the one before it though nothing was edited.
- **Tests**: `tests/conversation/test_compile.py`, `tests/conversation/test_branch.py`, `tests/backends/test_request_fields.py`, `tests/runtime/test_plain.py`.

### D3: the Branch's messages are the conversation, and a record is compiled from them

A caller reads, adds to, edits and removes the messages of a Branch, and shows a model a part of them with `progression`. A record allows none of that. So each
run compiles what it shows into its first entries: the system message into a `SYSTEM` entry marked as the head, a user message into an `INPUT`, an answer into a
`TEXT` and a tool's result into a `RESULT`. Each entry's `meta` has the ids of the messages it was compiled from. A reply has none,
since it is a message only later, and that message names the run. Nothing stored is changed by it. No backend sees a message type of `lionagi.conversation.message`.

`chat` adds nothing to the Branch. `chat_and_record` adds the instruction and then the answer, once the model has answered, and adds neither when it failed. The
answer's metadata has what the backend reported of the call (`model_response`) and the id of the run (`run`).

- **Violated when**: a chat that failed adds a message, an entry compiled from a message does not say which, or compiling changes one.
- **Tests**: `tests/conversation/test_compile.py`, `tests/conversation/test_branch.py`, `tests/conversation/test_chat.py`.

### D4: one admission, one run, and an ending that says what happened

The calls on a Branch run one at a time, in the order they were made. A chat waits for the Branch, opens its run, compiles, asks, records and lets the Branch go.

- **The store.** The runs of a Branch go to the store it was given, or else its Session's, or else one in memory. A store that does not open the run stops the
  chat before anything is compiled. There is no fall back to memory.
- **The conversation is compiled after the run's row is written**, in the request's `prepare`, and the context providers run in it. So one that does not compile
  ends a run that is on record. A request with `prepare` names no history and no input itself.
- **The ending.** The row of a run that an error ended reads `failed`, or `timed_out` for a `TimeoutError`, and that of a run whose task was cancelled reads
  `cancelled`. Each names the error. `stopped` is a run its caller stopped.
- **A call made inside a chat**, on the same Branch and in its context, is a step of that chat's run and does not wait for it. On another Branch it is a run of
  its own. The Branch is free once every call made inside the chat has ended. A task that outlives the chat makes calls of its own.
- A call that is cancelled while it waits for the Branch has opened no run.
- A model's call that failed raises `ExecutionError` with the backend's error as its cause, and `details["status"]` is the HTTP status of a refusal.

The actor of a Branch is named `branch-` and the Branch's id, and is made when it is first needed.

- **Violated when**: two calls that are not one inside the other run at once on a Branch, a chat has no row or two, or a run that was cancelled reads `stopped`.
- **Tests**: `tests/conversation/test_chat.py`, `tests/runtime/test_opening.py`.

### D5: a run names the run that holds its beginning, and nothing global keeps an actor

A run's row has `replays`, the id of another run of the same store, and `replayed`, how many entries of that run's history open this one. The store writes only
the entries after them, and `history` reads the others through the reference. It is the one link between two runs: the next chat of a Branch has it, and so has a
run that resumes an earlier one.

- Both fields are written once, with the run's first entries and in the same write. A store refuses a reference to a run it does not hold, to more entries than
  that run has, or to a run that holds another entry at the last place shared, by its kind or its content.
- A Branch compares what it compiled with its last 4 runs and names the one that shares most, up to the first entry that differs in kind, content or the message
  it is of. So a chat that is shown another choice of messages does not end the sharing for the next. A run its store no longer holds is not named.
- An edited message, a removed one or a shorter `progression` shortens the shared part and changes no result.
- Removing a run changes no other run's history. Each run that names the removed one takes over the entries it needs, in the write that removes it, or the store
  refuses and names the runs that do. The two stores of the runtime remove nothing, so no test of this repository shows it.

The 400 chats of the Context now hold 3.49 MB in memory and 2.40 MB in a SQLite file. Reading the last run of a long conversation follows one reference for each
chat before it.

The table that finds an actor by its name holds weak references. An actor lives while something holds it, a run of it included. An answer to one that is gone is
dropped, as one to an unknown name is.

- **Violated when**: a chat writes an entry that an earlier run of the Branch holds and that it could name, or a Branch that was dropped is still alive.
- **Tests**: `tests/runtime/test_opening.py`, `tests/conversation/test_chat.py`.

### D6: `iModel` is the way to name a model

An `iModel` is a description: a provider, a model, where the key comes from and the options of a request. It is resolved through the catalog (ADR-0157) when it is
made, so a wrong name fails there. It makes a backend for each run and keeps for the next what one learned: how the provider counts tokens, and what a
command-line agent's program is. `chat_model` and `parse_model` of a Branch take an `iModel`, a `"provider/model"` text, the dict an `iModel` writes, or any
backend. Left out, the model is the one the settings name.

- **The key** is the text given, the name of a variable, or a function. Left out, it is in the provider's own variable. A variable is looked for in the
  environment and then in the dotenv files the settings are read from. One that is set to nothing in the environment hides the file. It is read at each call, so
  a key that changes is used from the next call on. A text that is the name of a setting, or of a variable that is set, is never sent as a key: one without a
  value fails before a request is made and the error names it. A key is never shown or written.
- **`base_url`** is another server that speaks the provider's protocol: an https or a plain http address, with no query, fragment or user in it. It
  is sent the provider's requests, and the key given, or else the provider's own when its variable is set. Over plain http to another machine the provider's own is
  not sent: when its variable is set and no key is given, the model is refused. The same holds for the model's backend when its `url` is changed later. OpenRouter's key goes to no other address. A provider the
  catalog does not hold needs `openai_compatible=True`, and is asked in the OpenAI chat protocol. An address read from stored data is sent no key unless the caller
  gives one. A backend that is built directly or by the catalog has no such default for another `url`, one it is copied with or that is set later included: it
  is given `credentials`, or None for a server that takes no key.
  Its `url` is the whole address of a request and may have a query. Gemini's is where the models are, whose names follow it, so it has none.
- **`ANTHROPIC_ACCOUNTS`** spreads the calls of 1.x over accounts with budgets, and 2.0 has no such thing. While it is set, a model of Anthropic without an
  `api_key` is refused. It would spend on an account the program did not choose.
- **`headers`** go with every request, the model's and beside them those of one chat. A chat that gives None for them sends none of the model's. 1.x's two other
  names for them are taken. One the backend writes itself is refused, and so is the one the key goes in where a key is sent. A value may be a credential, and no
  table of names can tell which is. So none is written by `to_dict`, which holds the names, and a model read back without `headers=` is refused, one that 1.x
  saved with any of the three names included. One of eight characters or more is taken out of an error and of what is recorded of a call's response, where it
  stands whole: in any case, with characters escaped as a URL or JSON does, in base64 or in hex. A shorter one is left there, where it may be a number of the
  provider's own. An answer is not looked through, and neither are the names of a response's fields: a header may be a word of them.
- **Options**, of the model or of one chat, are the backend's settings where it has one of that name, and otherwise fields of the request. A name the backend
  writes itself, such as `messages`, is refused. A command-line agent has no request body, so it refuses an option it does not know.
- **`concurrency_limit`** is the most calls the model has in flight at once in the process, over every Branch and every event loop, the clones a flow makes
  included. A command-line agent has 3 when none is given. That is 1.x's number, and no measurement stands behind it. Two Branches of a saved Session that
  shared a model have one each when they are read back.
- **`native_tools=True`** offers the tools through the provider's own tool calling (ADR-0157 D3). A plain chat has none to offer.
- A call has one time limit, `timeout`: 600 seconds, and 3,600 for a command-line agent, as in 1.x.

- **Violated when**: a model with a wrong name is made without an error, a key or the value of a header is in a representation or a saved model, a key or a
  header's value of eight characters or more is in an error as it was sent, a provider's own key goes over plain http to another machine without being given, or
  more calls of a model are under way than its `concurrency_limit`.
- **Tests**: `tests/conversation/test_model.py`, `tests/conversation/test_slots.py`, `tests/backends/test_another_server.py`,
  `tests/backends/test_given_headers.py`.

### D7: an input may hold images

An `INPUT` is text, or a sequence of texts and images. An image is an http(s) address, which the provider fetches, or the picture itself as a PNG, JPEG, GIF or
WebP, with the detail asked for. Each backend writes it in its provider's form, at its place among the texts. One that sends no images refuses the call before any
request, and never drops one.

An image counts for 1,600 tokens wherever a size is measured. A provider charges by the picture's own size, which its address does not tell, and the newest models
of Anthropic charge up to 4,784. So the count is too low for a large picture there. No size is refused here: each provider refuses what is over its own limit, and a
program that takes pictures from other people sets one.

- **Violated when**: a model is asked without an image the input holds, or an error or a log holds a whole picture.
- **Tests**: `tests/runtime/test_images.py`, `tests/backends/test_images.py`.

### D8: what a Branch and a Session keep, and what a copy and a file have

- **Tools.** A Branch keeps its tools and hands the actor the one to run (ADR-0159 D4). `chat` offers none of them.
- **What is told of a call** outside its run holds a name, a count or an error's class, and never a text a provider sent. What was sent is in the run's record.
- **A clone** has a copy of the messages under ids of their own, and the same tools, models, privileges, hooks and context providers. It has an
  actor of its own and shares no run.
  Its store is its own until it joins a Session, and a clone a flow makes has the flow's. It has no `on_turn`.
- **`to_dict`** of a Branch has the messages, the metadata and a description of the models: no key, no tool, no hook and no run. A store keeps the runs. A Branch
  whose model was a backend is given one again when it is read.
- **`from_dict`** reads what this version and what 1.x wrote. What does not fit is refused by the names of the fields and without their values, which may hold a
  password. A stored model chooses no key, no header and no program.

- **Violated when**: a saved Branch holds a key, a clone writes into the record of the other, or an error shows a stored value.
- **Tests**: `tests/conversation/test_saved.py`, `tests/conversation/test_session.py`.

### D9: what a 1.x program loses is in the guide

[The migration guide](../../migration/1.x-to-2.0.0-code.md) says for each name that left what to use. An argument of a 1.x `iModel` that left is refused with
that too. No removal waits for a warning in 1.x. What 1.6.0 and the releases after it warn of is in [the record of the 1.x
branch](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0158-branch-and-session-over-the-runtime.md) D9.

## Consequences

- A program that only chats pays for no token of the runtime's own.
- Each call of a Branch can be read by itself: what was sent, what came back, the cost and how it ended.
- A host's store has the two fields of D5 and the endings of D4 to keep.

## Alternatives considered

- **Send a chat what every run sends.** One rendering for everything and no third language. It adds about 2,800 characters to each request and tells the model of
  commands that do not run.
- **Keep the system text in the first user message, as 1.x does.** A program that moves would have the same answers. The providers have a place for it, and a
  block that changed there changed the request from its beginning on.
- **Leave the runtime alone and rewrite the view in a wrapper around the backend.** The record would hold notifications the model never saw, and the wrapper would
  undo labels by reading text.
- **Call the backend from the Branch, without a run.** The shortest path, and a second implementation of calls, bounds, cancellation and records.
- **Make a record the Branch's conversation.** One place for the truth. Callers edit, remove and reorder messages, and a record that allows it is no account of
  what a run did.
- **A second field for a run its caller resumed.** A store would have two references to write and to follow, and the one covers both uses.
- **Keep only the last few runs in memory.** It bounds what is held. A SQLite store would still write the square of the conversation, and a caller would lose
  runs without being told.
- **Drop the name `iModel`.** One name fewer. Most 1.x programs would have to change the line that names their model, for a class that 2.0 needs under some name.

## Amendment 5 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own
choice.

- **D10 and the parts of step 4 have left.** D10 said how the change was shown to be right, and the parts in which order it was made. What D10 asked for is in the
  tests of each decision, but for two things. The suite that ran one body against the 1.x class and this one left with the 1.x class. And no test repeats
  the 400 chats of D5: one of 30 chats shows that each writes its own entries alone.
- **D8 listed every name of the two classes** with the part it came in. The reference of the API lists them.
- **D9 and Amendments 1 and 2 held the rows of what left.** They are in the guide, one copy, which gained the few it did not have.
- **Amendments 1 to 4 are in the decisions**: 1 in D9, 2 in D6, 3 in D5 and D9, and 4 in D2 and D3. Their text, and that of the first record, is in the [history of
  this file](https://github.com/ohdearquant/lionagi/commits/main/docs/adr/ADR-0158-branch-and-session-over-the-runtime.md).

## Amendment 6 (2027-01-02): the clones of a Branch share the limit of its model

This comes from a failure that was measured on `main` at b6f640f2, and is in D6 now. What takes its place is the project's own choice.

D6 said that the limit holds over every Branch, and D8 that a clone has the same models. A command-line agent was copied for each clone all the same, as 1.x did
because a copy there had a session of its own, which no model has here. In a flow of six operations that wait for nothing, an agent with `concurrency_limit=1` had
five programs under way at once. So had a model of a provider that was read back with its Branch and was not used before the flow, since each clone made its own.

The clones have the one model now. It costs time where no limit was given: such a flow had five agents at once, by the flow's own `max_concurrent`, and has three.

## Amendment 7 (2027-01-02): a plain chat goes on from a stored run

This comes from a failure that was measured on `main` at 3a039097, and is in D2 now. What takes its place is the project's own choice.

D2 refused a history that holds a notice. Every run ends with one, which says how it ended, so a plain chat could not go on from the history that either store gave
back, that of another plain chat included. A Branch did not meet it, since it compiles its own messages. The mark of the head was lost on the way back too, so
the system text of a conversation came back as a notice.

The notices are left out of what the model is sent, and the mark is kept. What is given up: a plain chat that is handed the history of a run that acted
is no longer refused. Its model is sent the questions, the replies as they were written, commands included, and the results, all of them whole.

## Amendment 8 (2027-01-02): every provider can be asked at another address

This comes from a use that 1.x had and 2.0 lost ([#5934](https://github.com/ohdearquant/lionagi/issues/5934)), and is in D6 now. What takes its place is the
project's own choice.

D6 said that Anthropic, Gemini and OpenAI's Responses endpoint are called at their own address alone, so that a key read for a provider cannot go to another host.
A gateway that speaks such a provider's protocol could not be used at all, while for every other provider but OpenRouter D6 sends the provider's key to the address
the program names. Now there is the one rule. The address is the program's own choice, and it is where the program wants its requests to go.

What is given up: a program that names a gateway and no key sends it the provider's key, where the three were refused before. The guide to the models says so
beside the example. What a call of Anthropic's protocol cost at another server is unknown, so a `cost_budget` does not count it, and a warning in the log says so,
as for every model whose cost is not told.

## Amendment 9 (2027-01-02): a model takes headers

This comes from a use that 1.x had and 2.0 lost, and is in D6 now. What takes its place is the project's own choice.

1.x sent the headers of a model's `default_headers`. It took `headers` and `extra_headers` too, and left those out of the request without a word. 2.0 refused all
three as settings of a connection, and no reason was written down. Now all three are sent. Amendment 8 lets a program name a gateway, and many gateways sign a
caller in by a header of their own, beside the provider's key or in its place. Some features of a provider are turned on by a header as well, such as those
Anthropic names in `anthropic-beta`.

1.x wrote every header into a saved model with its value, and left out those whose names read like a credential's when it read the model back. A name does not
tell it, so 2.0 keeps the names of all of them and no value.

A value is taken out of an error whole, and so are the word after a scheme, as in `Bearer <word>; scope=read`, its first part, as in `<word>; v=1`, its last word,
and each value it names, as in `token=<value>`. Any other part of one is not, as it is of a key: it is often an ordinary word. One that is encoded twice, or split, is not found.

What is given up: a saved model that had headers is not made again without the program's help, also where no value of them was a secret.

## Amendment 10 (2027-01-02): a model may be on the local network

D6 took plain http to this machine alone. No failure and no contract stood behind that: it was this project's own caution. It cost every program whose model is
served on another machine of its network or in another container, where a server mostly has no certificate. Such a program could not name its server at all.

What takes its place is in D6 now, and its origin is a proposal of this project. The address is taken. The one thing still refused is that the key of a provider,
which stands in a variable and was not given for that server, goes out where it can be read. What that refusal costs: a program with `OPENAI_API_KEY` set that asks
a server of its own network as `openai` has to give an `api_key`. Where the server looks at none, that is a word of eight characters or more, which every key has to
have, and not the name of a variable, whose value would be sent in its place. The refusal holds for a copy of a backend, and for one whose `url` is set later.

What is given up: a key that a program does give, and every question and answer, can be read on the way over plain http. An `http://` that is written by mistake for
a public address was an error, and is taken now without a word. The guide to the models says so beside the
example. An MCP server at an address is ADR-0157 D12.
