# ADR-0158: Branch and Session over the runtime

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: implemented; `lionagi.Branch`, `lionagi.Session` and `lionagi.iModel` are the
  classes of `lionagi.conversation`. P2's
  measurement repeated on the runtime: the 400 chats hold 3.49 MB in the in-memory store, where they held
  206 MB, and take 2.40 MB in a SQLite file, where they took 338 MB. The Branch of D5 compares with its last
  4 runs, `_RUNS_KEPT` in `lionagi/conversation/branch.py`
- **Area**: session-branch
- **Date**: 2026-12-25
- **Relations**: decides step 4 of [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D6, under its
  D4; takes the place of [ADR-0145](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0145-lionagi-2-0-0-compatibility.md)
  D4 and D5 for `chat`; amends [ADR-0149](ADR-0149-the-run.md) D1, [ADR-0151](ADR-0151-the-language.md) C1
  and C5, [ADR-0153](ADR-0153-the-notification.md) and the store protocol of ADR-0147 D2; narrows
  [ADR-0157](ADR-0157-backends-and-integrations-on-the-runtime.md) D9's row for `iModel` and answers
  its D3 on where native tool calling is chosen; depends on
  [ADR-0148](ADR-0148-the-actor-and-its-privileges.md) and
  [ADR-0154](ADR-0154-the-record-the-view-and-the-notes.md)

## Amendment 1 (2026-12-26): what comparing the two classes found

D9's rows came from reading the code. For the warnings a test, which left with
the 1.x classes, compared the classes themselves: every public name and argument, every provider and endpoint of the
1.x catalog, every option of a command-line agent, and the kinds of address a program may give. It failed when
2.0.0 refused something and 1.x did not say so, and when 1.x warned of something 2.0.0 takes. It found the losses
below, which are added to D9. 1.6.0 warns of each.

| Removed in 2.0.0 | Use instead | 1.6.0 warns |
|---|---|---|
| the providers `lattice` and `ag2`, and the `generate` endpoint of Ollama | a backend given as `chat_model`; `base_url=` with `openai_compatible=True` for a server that speaks the OpenAI chat protocol | when the model is made |
| a path other than `chat` at a server given by `base_url=` | `chat/completions` there; a backend given as `chat_model` for another path | when the model is made |
| a `base_url=` with a query, a fragment or a user in it, or of another machine over plain http | an https address, or a port of this machine forwarded to that one; a server on this machine is still taken over plain http | when the model is made |
| an `iModel` that names no model, for a provider other than the one the settings name | `model=` | when the model is made |
| `retry_config` and `circuit_breaker` | `max_retries=` | when either is given |
| the options of `claude_code` and `codex` beyond the model, the effort, `timeout`, `env` and the program itself, such as `permission_mode`, `allowed_tools`, `mcp_config` and `sandbox` | the tools of the Branch, which 2.0.0 offers the agent; the agent runs with none of its own, and `codex` in its read-only sandbox | when one is given, to the model or to a call |
| `api_key=`, `base_url=` and `max_input_tokens=` for a command-line agent, which has a login, a server and a window of its own | a key or an address in `env=` | when one is given |
| the `iModel` attributes `calls_sent`, `executor`, `exit_hook`, `hook_registry`, `input_cap_refusal`, `input_token_scale`, `provider_catalog`, `provider_session_id`, `request_options` and `streaming_process_func`, and `endpoint`, which is an `Endpoint` in 1.x and the endpoint's name in 2.0.0 | `model_name`, `is_cli` and `provider_metadata`, which stay | when a program reads or sets one |
| the arguments of `iModel.to_dict`, and `provider_catalog=` and `allow_local_network=` of `iModel.from_dict`, with `provider_catalog=` of `Branch.from_dict` | the call without them | when one is given |
| `lookup_context_window`, `get_context_window` and `get_token_budget`, and the option `context_window` | `max_input_tokens=` on the model, and `Branch.token_budget` | when called or given |

**Two warnings of 1.5.0 are withdrawn.** One said that 2.0.0 stops selecting an endpoint by the provider's name,
and the other that it stops reading a model's window from the catalog. 2.0.0 does both. The first is what D6 asks
for. A program that followed either and passes `provider_catalog=` is told to leave it out again.

**Whose use a warning is about.** It names the program's own line, also where the use is found deep in a call, and
it is said only of the program's own uses. lionagi's are not the program's to change. Neither are those of the hub,
Studio and `li`, which ship with 1.x and leave with it.

## Amendment 2 (2026-12-26): where a model's key is read

D6 keeps `iModel` as the way to name a model, and says nothing of where its key comes from. Comparing it with 1.x
settled four points.

- **A dotenv file is read.** 1.x takes a provider's key from the environment or from the dotenv files its settings are
  read from. The new `iModel` took it from the environment only, so a program with its key in `.env` could not ask its
  model. It now looks in the environment first and then in those files. A variable that is set to nothing still hides
  the file, as it does for every other setting.
- **The key is read when a call is made**, not when the model is, so one that is changed is used from the next call on.
- **The name of a variable is never sent as a key.** `api_key="GROQ_API_KEY"` names a variable in 1.x. When that
  variable was not set, the new `iModel` took the text for the key itself. A text that is a setting's name, or is held
  in the environment or a dotenv file, is read as a name. A name with no value fails before a request is made, and the
  error says which name and where it was looked for.
- **Accounts are refused.** 1.x can spread the calls to Anthropic over several accounts, each with a monthly budget,
  named in `ANTHROPIC_ACCOUNTS`. 2.0.0 has no such thing. Calling with one ordinary key while that variable is set
  would spend on an account the program did not choose, past the budgets it did, so an `iModel` for Anthropic that is
  given no `api_key=` refuses to be made then.

The last is a loss, and is added to D9:

| Removed in 2.0.0 | Use instead | 1.6.0 warns |
|---|---|---|
| `ANTHROPIC_ACCOUNTS`, which spreads calls over accounts with monthly budgets | `api_key=` with one account's key | when a model that would use them is made |

The test of Amendment 1 compared two classes on one branch, and leaves with the 1.x one. What 1.x asked and answered
in its cases was recorded first, and the tests of 2.0.0 compare with the recording.

## Amendment 3 (2027-01-01): one reference between runs, and no wait for a 1.x release

Both changes come from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself.

- **D5: a run names another run in one way.** `continues` has left the code (#6172). It said that the whole of an earlier run opens
  this one, and `replays` with `replayed` says how many of its entries do, which covers it. A resumed conversation gives the earlier
  run's entries as `history` and that run as `replays`, as the next chat of a Branch does. The store writes none of them again, and
  now checks the reference of a resumed run too.
- **D9: a name may leave 2.0 before a 1.x release warns of it.** The 2.0.0 candidate waits for no 1.x release. The cost was a second
  change, on another branch, for each clean-up of this one. What a 1.x program has to change is in the migration guide. The warnings
  that 1.6.0 and the releases after it give stay in 1.x.

## Amendment 4 (2027-01-01): the system text is the system message, and each message is a turn of its own

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. One of them was that a
chat sends the very messages 1.x sends (D2), which D10 compared with recordings of 1.x. Nobody had asked for it. What takes its place is
the project's own choice.

The old rule kept two things a new program has no use for. The system text stood in a user message, though the providers have a place for
it. And a context provider's block stood with that text, at the head of the request, so each change of the block changed the request
from its beginning on and a provider's prompt cache read none of it again. D2, D3, D5 and D10 below are changed in place:

- **The system text is the system message**, in a chat and in a run that acts.
- **Each message of the Branch is one message of the request**, in its order. A result is no part of the instruction after it, and
  two answers that follow each other are two.
- **A context provider's blocks are a message right before the instruction**, and a Branch without a system text has them too.
- **2.0 is tested for what it sends itself.** The recordings of 1.x requests have left. Those of what 1.x saves stay, since 2.0 loads it.

The cost: a 1.x program's model is sent another request for the same conversation, and may answer better or worse. That was not
measured. The migration guide says what differs.

## Context

ADR-0147 D4 keeps `Branch` and `Session` as the public API of lionagi 2, over the runtime: an
operation is a run. What an independent `chat` is in 2.0.0 was decided before: one Run per
admission, one chat at a time on a Branch, and the next chat replays the Branch's conversation into a
new Run. The runtime of step 2 and the backends of step 3 exist. This record decides what is still
open between them, starting from three things measured at commit
`992186dbdf94a56e838bca93660f787703e35e24` on Python 3.11, with stand-in models.

**P1. A run tells the model more than a chat does.** The same question, system text and answer, asked
through 1.x `Branch.chat` and through the runtime's chat loop with an actor that has no handler:

| | messages sent | characters sent |
|---|---:|---:|
| `Branch.chat`, first question | 1 | 87 |
| the runtime, first question | 3 | 2,886 |
| `Branch.chat`, second question | 3 | 119 |
| the runtime, second question | 6 | 3,053 |

The difference is the guidance for the command language, the commands every actor has, a name in
front of each input and one notification per turn. All of it is there so that a model can act. A
`chat` runs no command, so its model would be told about abilities it does not have, and may write
commands into an answer a person reads.

**P2. A run keeps its whole record, and a Branch replays its whole conversation into each run.** 400
chats on one conversation, 800 characters a message, through one actor with the in-memory store, hold
206 MB. The runtime holds 13 MB after 100 chats and 52 MB after 200, so what is held grows with the
square of the number of chats. A SQLite store writes the same rows to disk. The same 400 chats on a
1.x Branch hold 3 MB without its logs and 45 MB with them: by default it keeps the last 50 calls, each
with every message it sent.

**P3. An actor is never freed.** The runtime finds actors by name in a module's table, which keeps
them alive: of 50 actors whose last reference was dropped, 50 were still alive after a collection. A
program that makes a Branch per request would keep every one.

Two more facts were read in the source at that commit. A run that an error or a cancellation ends has
no outcome, and its row is written `stopped`, the word for a run its caller stopped, while 1.5.0
already ends a chat's Run as `completed`, `failed`, `cancelled` or `timed_out`
(`lionagi/_runs/chat.py::ChatRuns`). And a message of the runtime's view is text
(`lionagi/runtime/actor.py::Message`), while `chat` takes images.

## Decision

### D1: the new layer is its own package, and the public names move to it in one change

The layer is the package `lionagi.conversation`. It holds `Branch`, `Session` and `iModel` over the
runtime, and imports the runtime, the backends, the handlers, and the parts of the core that 2.0
keeps: the elements and collections, the message types and the utilities. It imports nothing of
`lionagi.operations`, `lionagi.service` or `lionagi.session`, and a test holds that.

Until the change that prepares the 2.0.0 candidate, `lionagi.Branch`, `lionagi.Session` and
`lionagi.iModel` stay the 1.x classes, `import lionagi` loads neither the new package nor the runtime,
and the hub runs on the 1.x classes unchanged. That change points the public names, and the module
paths they are documented under, at the new classes, and removes the 1.x implementations with
the compatibility names beside them. The hub imports the 1.x `Branch` and `Session`, so it leaves
the main line no later than that change (ADR-0147 D5).

Step 4 lands in five parts, each its own change or series:

| part | holds |
|---|---|
| 4a | the runtime amendments of D2, D4, D5 and D7, with their tests in `tests/runtime` |
| 4b | `iModel` (D6), `Branch` with `chat` and `chat_and_record` (D3, D4) and the compatibility suite (D10) |
| 4c | the rest of `Branch` (D8) |
| 4d | `Session` (D8) |
| 4e | the 1.x warnings of D9, on the 1.x release branch |

### D2: a plain chat sends the conversation and nothing else

A profile's language gains a third value beside `core` and `program`: `plain`, for a model that is
told of no command. This amends ADR-0151 C1 and C5, and ADR-0153, for such a profile only. Under it:

- The profile names no spec, and a request names no output. Either one is refused before the run
  opens, so a command is never offered and silently dropped.
- The head is the profile's own system text and then that of the conversation (D3), and there is none when both are empty.
- An `INPUT` is a user message and a `TEXT` an assistant message, each with its content as written: no
  name, no label. A `RESULT` is a user message with its call in front of what came of it: `[add(a=1, b=2)] 3`.
- The turn writes no notification, on the record or to the model, and asks no section for text. The
  bounds on turns, time and cost are checked where they are now. The context bound is not applied:
  there is no notification to tell the model of it, and a request over the model's input ceiling is
  refused by its backend (ADR-0157 D9, the row for ADR-0130).
- The model's text is never parsed. LNDL in it, or the runtime's own frame, is text.
- The first reply ends the run as `Success` with the text as its output, unless the request has `wait`,
  which keeps the conversation open as it does now. A reply the provider cut at its output limit is
  still the reply, and its entry says it was cut.
- A replayed history holds `INPUT`, `TEXT` and `RESULT` entries, and may open with the conversation's system text. A notice of a
  run that acted is refused.

`Branch.chat` runs under a plain profile, so the request it sends is the Branch's system message, each message of the
conversation in its order, what the context providers say of this call, and the instruction. The next request then begins with the
whole of this one but for the providers' message, which is what a provider's prompt cache reads again.

A run that acts is sent the same conversation. Its system message is the system text, then what the runtime says of the commands.

### D3: the Branch's messages are the conversation; a run's record is compiled from them

A Branch keeps its messages as 1.x does: a collection and an order that a caller may read, add to,
edit, remove from or pass a part of as `progression`. A record is append-only, so it cannot be that
collection. Each chat compiles the messages it is asked to show into the first entries of its run, the system message to a
`SYSTEM` entry marked as the head, a user message to an `INPUT`, an assistant message to a `TEXT` and the result of a tool to a
`RESULT`, and gives the instruction as the run's input. An entry's `meta` names the messages it was compiled from by id, so a reader can go from
a run's record to the Branch's messages.

The message types stay the public types of `lionagi.protocols.messages`. No backend sees them
(ADR-0157 D9). `chat` adds no message to the Branch. `chat_and_record` adds the instruction and then
the answer, once, after the run succeeded, through the path that tells the Branch's observers.

### D4: one admission, one run, and an ending that says what happened

The order of a `chat` is: wait for the Branch, check the requested store, admit, create
the Run, compile, execute, record, release the Branch. Three points of it need the runtime:

- **Where runs are kept** is the runtime's store protocol (ADR-0147 D2). A Branch
  given no store has a private in-memory one. A Branch given a store checks it before the chat is
  admitted, and a store that is missing or refuses is an error, never a fall back to memory.
- **Compilation after creation.** `Actor.run` replays its history before it opens the run's row, so a
  compile that failed would leave no Run. A request may instead carry `prepare`, called once after
  the row is written, which returns the history and the inputs. Context providers run in it. What it
  raises ends the run as any error does. This amends ADR-0149 D1.
- **The ending.** The row of a run that an error ended reads `failed`, or `timed_out` when the error
  is a `TimeoutError`, and that of a run whose task was cancelled reads `cancelled`. Each names the
  error. `stopped` is left to a run its caller stopped. The run object still has no outcome in these
  cases, so ADR-0149 C4's four values stand; what changes is the word in the store, for every run and
  not only a chat's.

A call made inside an admitted chat, on the same Branch and in the same context, is part of that chat's
run and does not wait for it. A model call it makes is kept as a step of the run, the relation a flow's
steps have to the flow (ADR-0156 D5), so what it sent and what it cost are on record and no independent
Run is created. The Branch is free for the next chat once every call made inside the admitted one has
ended. A chat cancelled while it waits its turn creates no Run.

The Branch's actor is named `branch-` and the Branch's id, holds the handlers of the Branch's tools,
and is made on the first chat, so a Branch that is only read or loaded loads no runtime.

### D5: a run may replay entries by reference, and nothing global keeps an actor

A run's row gains two fields, `replays` and `replayed`: the id of another run in the same store, and
how many of the entries of that run's history open this one. The store writes only the entries after
them, and `history` reads the others through the reference. It is the one
link between two runs: the next chat of a Branch has it, and so has a run that resumes an earlier one. The two fields are written with the run's first entries, in one write, and a
store refuses a reference to a run it does not hold or to more entries than it has. The writer also gives
the last entry it replays, and a store that holds another at that place, by its kind or its content,
refuses the write.

A Branch passes the reference when the conversation it compiled begins with entries an earlier run
holds, up to the first one that differs. That conversation is compiled from messages, so it holds
no notice of a run, as D2 asks. The entry that closes a run comes from no message and is in
no later run's history: what a later run shares is the earlier one's leading entries, its own history,
its input and its reply. In the ordinary case they are the whole conversation compiled, and a chat
writes its own input, its reply and its own closing entry. The Branch compares with its last few runs,
so one chat shown another choice of messages does not end the sharing for the next. An edited message, a
removed one or a shorter `progression` shortens the shared part and changes no result. What a store holds then grows with the
length of the conversation. Part 4a repeats P2's measurement, and its 400 chats must hold less than
10 MB.

Removing a run changes no other run's history. Each run that replays the removed one first takes over
the entries it needs that the removed run wrote, and its reference moves to the run the removed one
replayed, all in the write that removes it. A store that cannot do this in one write refuses to remove
a run that another replays, and names the runs that do. The runtime's two stores remove
nothing today, so this binds the first removal either gains, and a host's store from the start.

The table that finds an actor by name holds weak references. An actor stays alive while something
holds it, a run of it included, and an answer to an actor that is gone is dropped as an answer to an
unknown name is today.

The in-memory store finds a run's calls and steps by run. Today it reads every call it holds each time
a model call opens.

### D6: `iModel` stays as the way to name a model

The documentation's examples name a model with `iModel(...)`, and no 1.x release warns that the name
leaves. ADR-0157 D9 says the `iModel` facade is not carried. This record narrows that: the class that
calls a provider, queues, limits and hooks is not carried, and the name is.

In 2.0 an `iModel` is a description: provider, model, credentials and request options, resolved through
the catalog of ADR-0157 when it is made, so a wrong name fails there. It makes a backend for each run,
with a list of calls of its own, and keeps for the next what one learned: how the provider counts tokens
and what a command-line agent's program is. `Branch(chat_model=...)` and `parse_model`
take an `iModel`, a `"provider/model"` text, the dict an `iModel` serializes to, or any backend. Left
out, it is the provider and model of the settings, as today.

- The arguments `provider`, `model`, `api_key`, `base_url`, `endpoint` and `max_input_tokens` keep
  their meaning. `api_key` is the key or the name of the environment variable holding it, and becomes a
  credential provider (ADR-0157 D5). `base_url` for a server the catalog does not name needs
  `openai_compatible=True`. A key is never serialized or shown.
- Request options, given to `iModel` or to one `chat`, are the backend's own settings where it has one
  of that name. Any other is sent as a field of the request, as 1.x does. Each HTTP backend gains
  `extra` for this and refuses a name it writes itself, such as `messages`. A command-line backend has
  no request body, so it refuses an option it does not know.
- `concurrency_limit` is the most calls the model has in flight at once in the process. This is the cap
  ADR-0157 D9's row on rate limiting names, which step 3 has not built.
- `native_tools=True` chooses the provider's native tool calling, which is the choice ADR-0157 D3 left
  to this record. The model makes its backend with the specs of the profile it is about to serve. It
  is off unless asked for (ADR-0147 D8), and a plain chat has no specs, so it changes nothing there.

**The 1.5.0 warning about provider names is replaced.** `iModel(provider="openai")` warns in 1.5.0 that
2.0.0 stops selecting the endpoint, and advises `provider_catalog=` built from the hub's manifest, or
an `Endpoint`. Both were right for a 2.0 made of the 1.x service layer. In lionagi 2 the catalog is the
core's own, so the name resolves with no argument, and it holds neither the hub's manifest nor
`Endpoint`. The hub is never searched for a provider, and a
plugin adds none by itself. The next 1.x release says this in place of the present text, and warns a
caller who passes `provider_catalog=` or an `Endpoint`. **Amended by Amendment 1:** a caller who passes
neither is told nothing.

### D7: an input may hold images

An `INPUT`'s content is text, or a sequence of text and image parts. An image part has an address or
data and the detail asked for. `Message` carries the parts beside its text, and each backend writes
them in its provider's form. A backend that cannot send an image refuses the call before any request
and says so; it never drops one. The view's size counts a part by a fixed estimate per image. This is
the one part of the runtime's message that a plain chat needs and an acting run may also use.

### D8: where each public name lands

The names were read from the 1.x classes. A test reads them again and fails if one is missing here.

`Branch`, 47 names of its own:

| part | names |
|---|---|
| 4b | `chat`, `chat_and_record`, `chat_model`, `parse_model`, `messages`, `msgs`, `progression`, `system`, `providers`, `last_context_report` |
| 4c | `register_tools`, `tools`, `logs`, `dump_logs`, `adump_logs`, `emit_and_log`, `clone`, `aclone`, `to_dict`, `from_dict`, `to_df`, `memory`, `mdls`, `token_budget`, `attach_hook_bus`, `on_message_added`, `emit`, `authorize`, `capabilities`, `grant_capabilities`, `revoke_capabilities`, `drain_signals`, `control`, `poll_control` |
| step 5 | `act`, `communicate`, `get_operation`, `interpret`, `operate`, `parse`, `ReAct`, `ReActStream`, `run` |
| not carried (D9) | `acts`, `connect` |
| pydantic's | `model_config`, `model_post_init` |

`Session`, 32 names of its own:

| part | names |
|---|---|
| 4d | `ainclude_branches`, `asplit`, `authorize`, `change_default_branch`, `clear_gate`, `collect`, `concat_messages`, `emit`, `gate`, `get_branch`, `hooks`, `include_branches`, `memory`, `new_branch`, `observe`, `observer`, `pop_message`, `receive`, `register_participant`, `remove_branch`, `route`, `send`, `split`, `sync`, `to_df` |
| step 5 | `flow`, `flow_stream`, `operation`, `register_operation`, `run_operation` |
| pydantic's | `model_config`, `model_post_init` |

How the ones with a counterpart in the runtime are carried:

- **Tools.** A function or a pydantic model given to `tools=` or `register_tools` becomes a handler of
  the Branch's actor (ADR-0157 Amendment 3). `chat` offers none of them, as today.
- **Logs.** **Replaced by [ADR-0162](ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) Amendment 4:** the logs leave, and
  the store's record of a call takes their place. Until then, `logs` held one `Log` per model call. Its content was the call's envelope, which is what the
  backend reported of the reply: the model, the usage, the cost and how the call ended, with the ids of
  the run and the call, and none of the messages sent, which are in the run's record.
  A host that has to show later what was sent keeps the run.
- **Hooks and signals.** A hook bus attached to a Branch hears the points it hears today around a chat.
  `emit`, `authorize` and the capabilities keep their rules (**ADR-0159 Amendment 12**: the capabilities leave), and `Session.observe`, `route` and `gate`
  theirs. The runtime's bus stays the actor's own and is not the Session's. **Replaced by
  [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md):** these leave, and a Session has the hooks and one bus of events.
- **Cloning and loading.** A clone has its own actor, its own store and a copy of the messages, and
  shares no run. **Amended by [ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md)
  Amendment 3:** the store is its own until it joins a Session, and a clone a flow makes has the flow's.
  `to_dict` writes the messages, the model descriptions and the metadata, and no run:
  a store keeps those.

### D9: what a 1.x program loses

**Amended by Amendment 3:** no removal waits for a warning in 1.x. ADR-0157 D9 decided most of these rows. 1.6.0 warns of each.
**Amendment 1** adds ten rows and **Amendment 2** one.

| Removed in 2.0.0 | Use instead |
|---|---|
| calling an `iModel` itself: `invoke`, `stream`, `create_event`, `create_api_calling` and the `APICalling` they return | `Branch.chat`, or the backend, which is a function from messages to a reply |
| `iModel` arguments `hook_registry`, `exit_hook`, `streaming_process_func`, `queue_capacity`, `capacity_refresh_time`, `interval`, `limit_requests`, `limit_tokens` | `before`, `after` and `on` (ADR-0161); the backend waits as a provider's limits ask; `concurrency_limit` |
| `iModel(endpoint=<Endpoint>)` and `provider_catalog=` | nothing for a provider the core names; a backend given as `chat_model` for any other |
| `iModel` for search and page reading: SearXNG, Brave, Tavily, Jina, Exa, Firecrawl, Perplexity search | the web tools of `lionagi.handlers` |
| `iModel` for embeddings, audio, images and batches | none in 2.0.0; 1.x keeps them |
| `iModel` for the Gemini command-line agent and pi | none in 2.0.0, until ADR-0157 Amendment 2's measurements pass |
| `Branch.acts` and `ActionManager`; a `Tool` as a descriptor | `Branch.tools` and `register_tools`, with the function or model itself |
| `Branch.connect` | `register_tools` with a function that makes the request |
| `base_url` for Anthropic, Gemini or OpenAI's Responses endpoint | none in 2.0.0: their backends call the provider's own address. A server that speaks the OpenAI chat protocol is named with `openai_compatible=True` |
| `iModel` arguments that configure a 1.x connection, such as `default_headers`, `client_kwargs`, `auth_type` and `content_type` | none; a backend given as `chat_model` makes its own requests |
| `cache_control=True`, which keeps a reply and gives it again | none; a provider's own prompt cache is used as before |
| `iModel.copy(share_session=True)` | none: each call of a command-line agent is given the whole conversation, so there is no session to share |
| `include_token_usage_to_model=True` | none; the count changes the request at every call, so a provider's prompt cache never applies |
| the `APICalling` dict as a `Log`'s content, with every message the call sent | the call's envelope; the messages are in the run's record, which a store given to the Branch keeps on disk |

### D10: what shows that a program still works

1. **The request is the conversation.** `tests/conversation/test_compile.py` says what is sent for every message type, with and
   without a system message, context, images, a response format and a partial `progression`, and that a request begins with the
   whole of the one before.
2. **One suite, two classes.** The 1.x tests of `chat`, `chat_and_record`, messages, cloning and
   serialization run against both classes from one body. A case that must differ names its row in D9.
3. **The cases of D4**: independent calls that overlap, a nested call, a cancellation while
   waiting, a failed compile and a call after a finished one, counting runs created, terminal writes,
   messages and observer notices separately.
4. **The limits of D5 and D8**: the growth of the in-memory and the SQLite store over 400 chats; the
   same growth with the Branch's logs kept without a limit, where no log holds a message that was sent;
   and a Branch that is collected once it is dropped, its actor included. A store that can remove a run
   is tested with later runs that replay it.
5. **A plain run** passes the conformance suite of ADR-0157 D4 on every backend: the same record, no
   system message but the profile's and the conversation's own, and LNDL in a reply left as text.

## Consequences

- A program that only chats is sent nothing of the runtime's own, and pays for no token of it. The shape of its request is not that
  of 1.x (Amendment 4).
- The main line carries two `Branch` classes until the change of D1. The shared suite is what keeps a
  1.x fix from being missed in the new one.
- A Branch's runs are readable one by one, each with its calls, cost and ending, which 1.5.0 has only
  as an id and a status.
- Reading a long conversation's last run follows one reference per chat. A store may shorten the chain
  by writing a run whole; nothing requires it.
- A host's store adapter written before this record needs the two fields of D5 and the endings of D4.
  No release has shipped the protocol.

## Alternatives considered

- **Send a chat what every run sends.** One rendering for everything, and no third language. It costs
  about 2,800 characters on each request of every chat (P1), tells the model of commands a chat does
  not run, and changes the prompt of every 1.x program, which D9 does not list as a loss.
- **Leave the runtime alone and rewrite the view in a wrapper around the backend.** The record would
  then hold notifications the model never saw and miss how it was shown the rest, and the wrapper
  would have to undo labels by reading text.
- **Call the backend from the Branch, without a run.** It is the shortest path to equal requests, and a
  second implementation of calls, bounds, cancellation and records beside the runtime's, which
  ADR-0147 D4 rules out.
- **Change the 1.x `Branch` in place, one operation at a time.** The 1.x tests would check each step
  as it lands. The hub would run on every step, the model layer that 2.0 drops would need an adapter
  into the runtime, and both would be thrown away. ADR-0147 rejected this path for the runtime for the
  same reason.
- **Make a record the Branch's conversation.** One place for the truth, but callers edit, remove and
  reorder messages today, and a record that allows this is no account of what a run did.
- **A second field for a run its caller resumed.** It was decided first, as `continues`, and left with Amendment 3: a store had two
  references to write and to follow, and the second covers both uses.
- **Keep only the last few runs in memory.** It bounds what is held, but a SQLite store would still
  write the square of the conversation, and a caller would lose runs without being told.
- **Drop the name `iModel`, as ADR-0157 D9 reads.** It leaves one name fewer. Most 1.x programs would
  have to change the line that names their model, for a class whose description 2.0 needs under some
  name anyway.
- **Keep the system text in the first user message, as 1.x does.** It was decided first, so that a program moving from 1.x has the
  same answers, and left with Amendment 4.
