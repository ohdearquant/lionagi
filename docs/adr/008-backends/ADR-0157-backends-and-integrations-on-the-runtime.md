# ADR-0157: Backends and integrations on the runtime

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: backends
- **Date**: 2026-12-20
- **Relations**: depends on [ADR-0148](../004-actor/ADR-0148-the-actor-and-its-privileges.md), [ADR-0149](../005-run/ADR-0149-the-run.md),
  [ADR-0151](../003-language/ADR-0151-the-language.md) and [ADR-0152](../006-command/ADR-0152-command-handling-the-bus-and-hooks.md); under
  [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md)

## Context

A run asks a model for its turn and gives it tools. Models are reached over HTTP or through a program on the command line, and tools are functions, MCP servers and
a few that lionagi ships. This record says what a backend owes the runtime, how each kind of tool reaches a model, and what is done about programs that bring tools
of their own.

## Decision

### D1: backends and tools are built on the runtime, and the runtime knows none of them

`lionagi.backends` and `lionagi.handlers` import the runtime and `lionagi.ln`. Neither imports `lionagi.conversation` or `lionagi.operations`, and the runtime imports
neither. `import lionagi` loads no backend. That backends and handlers do not import each other either is the project's own choice, and no test looks at it.

- **Violated when**: the runtime imports a backend or a handler, one of these imports the conversation or the operations, or `import lionagi` loads a backend.
- **Tests**: `tests/test_imports.py`.

### D2: what a backend does

A backend is a callable that takes the messages of the view and gives the text of the model's turn, or a `Reply` with that text and what is known of the call. It is
called once for a turn.

- The prompt count is the one of the attempt that answered. It is never a sum, and is left out when the provider gave none, or counted in it what a tool it ran itself
  brought, which the view does not hold.
- Every call that starts leaves an envelope on `calls`, a failed one too: the usage and cost of all its attempts, the attempts, the time, the reason it ended, and
  the limits and request id the provider sent. A cost that is not known is said to be unknown, never zero.
- Only a failure that may pass is tried again: a 408, 409, 429 or 5xx, a 402 with a `Retry-After`, a transport failure, an answer that is empty, broken off or an error.
  Where the response says in `X-Should-Retry` whether to ask again, that is done instead. A `Retry-After` is waited for, up to two minutes. A 401 or a 403 is not tried again.
- An answer the provider says it broke off, and one the model declined, is an error and not the turn, whatever was written before it ended. One the model declined is
  asked for once, and the error says so in `declined`. An answer that ends at a limit, of tokens or of the provider's time, is the
  turn, marked as cut.
- A turn that Anthropic paused is carried on within the attempt, in up to five requests. The usage and cost are those of all of them, and a failure on the way begins the
  turn again.
- Blocks of text that stand side by side in an answer of Anthropic's are one text. Where another block stands between two, the second begins a line.
- When a call is cancelled its request is cancelled, or its program is ended, before the cancellation goes on.
- No part of a key that could be used stands in an envelope, an error or the record.
- A request over the input the model takes is refused before it is sent.

- **Violated when**: a started call leaves no envelope, a run of eight characters of a key, past the start that all keys of its kind share, is in what a backend keeps, or
  the part of an answer that was broken off or declined is given as the turn.
- **Tests**: `tests/backends/test_conformance.py`, `tests/backends/test_transport.py`, `tests/backends/test_openrouter.py`, `tests/backends/test_anthropic.py`,
  `tests/backends/test_gemini.py`, `tests/backends/test_openai_responses.py`, `tests/backends/test_streamed.py`, `tests/backends/test_claude_code.py`.

### D3: native tool calls are the same commands

`iModel(native_tools=True)` sends the specs of the run's tools in the shape the provider's protocol has for them, on every backend over HTTP. The answer is read as
one text: what the model wrote, then its calls in order, each as the LNDL of the same command. So the check, the handler and the record are those of an answer in
LNDL, and how often a model answers with text and calls together changes nothing. Text that stood between two calls is read before both.

A call of a name nobody offered keeps its name, and the runtime refuses it as it refuses that name in LNDL. `unoffered_tool` stands for a name the parser cannot
read, for arguments that are no JSON object, and for a command called by its dotted name where the provider was given another. To the Responses endpoint
`"strict": false` is said, because that provider otherwise makes every parameter required.

A backend that was given no tools sends no schema. What a model writes as a native call all the same is read under
[ADR-0151](../003-language/ADR-0151-the-language.md) C4.

The requests to Anthropic, Gemini and the Responses endpoint follow the providers' documentation and were not sent to a live provider. Gemini's does not say whether the
schema of a tool may hold `$ref`, which a parameter that is a model of its own brings.

- **Violated when**: a provider of the catalog refuses `native_tools=True`, a backend offers a tool that is in none of its specs, or a native call and its LNDL leave
  different entries.
- **Tests**: `tests/backends/test_conformance.py`, `tests/backends/test_markup.py`, `tests/conversation/test_model.py`.

### D4: one suite holds every backend

`tests/backends/test_conformance.py` runs the same profiles and recorded answers through each backend and looks at the commands, the entries, the outcomes and the
rules of D2. It needs no network and no account.

### D5: the key comes from a credential provider

A backend asks a credential provider for its key once for each call. The default reads the environment variable the provider of the model documents, and another reads
the macOS keychain. The key is sent in the header of the request and nowhere else. Which account a run uses, and what it may spend, is the program's.

- **Tests**: `tests/backends/test_credentials.py`.

### D6: a command-line agent runs with its own tools off, and has the run's tools over MCP

The program is started with its own tools turned off. Each turn has an MCP server over the handlers of the run, and it is the only one the program has. A call the
model makes there is checked by the actor and is on the record like any other command.

For each turn the backend makes a directory that only the user can open, a local socket in it, and a secret of 32 random bytes. The program starts a small bridge, which
shows the secret. The server takes the first connection that does and no other, binds it to this run and turn, and is gone when the turn ends. The secret is in a file in
that directory and never on a command line. So another user cannot reach the tools, and neither can a caller of another run or turn. Another process of the same user
can. It already has the authority the tools run with.

The program gets the environment it is handed. With none it gets this process's home, user, path, shell, temporary directory, locale and time zone, so no key of a
provider reaches it unasked.

A session whose last call failed starts over from the view. It never goes on in a thread that a failed call touched.

What this bounds is what the model can do. The program itself is trusted code that runs as the user, and a sandbox round it is for the application to make.

The Gemini command-line agent and pi are not offered. The first takes no MCP server, and no flag turns its own tools off. The second has no MCP channel.

- **Violated when**: a program is started with a tool of its own that acts, a call to the turn's server is not on the record, or the server answers a caller without
  the turn's secret.
- **Tests**: `tests/backends/test_mcp_server.py`, `tests/backends/test_claude_code.py`, `tests/backends/test_codex_acting.py`.

### D9: a model's name is looked up in a catalog

What lionagi knows of a provider is in one file, `lionagi/backends/configs/<provider>.toml`, which is part of the package: the address, the variable its key is in, the
models with the input they take and the longest answer, the prices, and the words its answers and errors use. The files of the command-line agents have the flags and
features that are turned off, too. How a protocol is spoken is in the code of its backend.

`CATALOG` is made of these files, and is checked whole when it is made. A provider it does not have is refused, with the names it has. A model it does not list is sent as
written, and nothing is assumed of it. An address cannot be given for a provider of the catalog, because its key would be sent there. A backend for another server is built
with its own address and credentials.

OpenRouter, OpenAI, DeepSeek, Groq, NVIDIA NIM, Perplexity and Ollama share one backend for chat completions. Anthropic's Messages, OpenAI's Responses and Google's
Gemini have their own. Embeddings, audio, images as an answer and batches are not in 2.0.

- **Violated when**: an address, a model, its window or a price of a provider is written in a module, or an installed package lacks the files.
- **Tests**: `tests/backends/test_catalog.py`.

### D10: Claude Code is checked where it runs

**Its flags.** It is started with `--tools ''`, `--setting-sources ''`, `--strict-mcp-config` and `--disable-slash-commands`. Four things stay on under these flags,
and variables in its environment turn them off: the advisor, a second model that reads the whole conversation; tool search, which holds tools back; the reading of a
file a prompt names after an `@`; and the word that raises the effort. They are set over any environment the backend is given.

**The check of a release.** The program is released several times a week and updates itself, so no list of known releases keeps up. Before its first prompt on a
release the backend starts it as it will be used, with one tool of a turn's server, asks for one word, and has it write down the requests it sends. The release is
refused unless every request can be read, one offers that tool, none offers another, and the prompt of the check, which begins with `/help` and names a file, is in a
request as it was written and the text of the file is in none. The cost is one short call. The result holds for a day, for every process of the user, and for the same
program, release, version of lionagi, model, arguments and environment. The requests hold data of the account, so they are in a directory only this user can open and are
removed once read. The check finds a release that came to offer more, and not a program built to deceive.

**The system prompt** goes in a file only this user can read, because a command line can be read by every user of the machine and is limited in length. The file is
removed when the call ends.

**A prompt that begins with a slash** is taken by the program for a command of its own. Such a prompt is sent as a transcript, which begins with a role.

**The files of a session** hold every prompt and reply in plain text, and the program never removes them under these flags. The backend removes those of the sessions it
opened, once it cannot go on from them or is let go. It looks only for ids it made. `keep_sessions=True` leaves them.

**The account's email address** is in every request, and no flag leaves it out. With `CLAUDE_CODE_OAUTH_TOKEN` and no `CLAUDE_CONFIG_DIR` the program runs in an empty
directory of the backend's own, where it knows no address. The check looks for one there, and before each later call the backend looks whether an account was written
into the directory. A token that is given and empty is refused there, and so are `keep_sessions` and a `session_id` of the caller's, whose files could not stay.
The look does not see what the call that writes an account sends itself, nor what a call sends that was already past it. The working directory and the operating system
are still in every request.

- **Violated when**: a prompt of the caller's goes to a release that offered a tool of its own in the check, or the system prompt is on a command line.
- **Tests**: `tests/backends/test_release_check.py`, `tests/backends/test_claude_code.py`, `tests/backends/test_claude_code_session_files.py`,
  `tests/backends/test_claude_code_own_config.py`.

### D11: Codex is checked where it runs

On release 0.156.1 every flag was set, and the model still had a tool that runs code and six for sub-agents. It started one, and no event showed it. So the backend hands
the program a catalogue of models made by itself, with the tools taken out, and looks at what a release offers before it uses it.

**The check of a release.** Before its first prompt on a release the backend starts the program as it starts a single call, with one tool of a turn's server, and with the address
of its provider set to a server of the backend's own on this machine. That server reads the request and answers with an error, so no model is asked and nothing is spent.
The release is refused unless every request can be read, one offers that tool, and none offers another but the three functions named below. A program that sends no request
there was not checked, and is not used. The result holds for a day, for every process of the user, and for the same program, release, version of lionagi, catalogue, model,
arguments and environment. The program sends its login with the request, as it does to its provider. The server reads past it and keeps nothing, and no proxy is between them.

A single call is `codex exec --ephemeral`. The calls of a session are `codex exec` and `codex exec resume` without that flag, and they go by the same result. They carry the
same settings, and a check in their form would leave a file of its own among the user's sessions. So the check does not find a release that offers more only to a call that
keeps its file, or to one that goes on from a file.

A call starts the file that was checked for it in every attempt. Where an upgrade puts another file in place meanwhile, the next call has that one checked.

Any program on this machine can post to that server while the check runs. So the prompt of the check holds a random word, which the program is given on its standard input. Only
a request that holds the word shows that the program asked and that it offers the turn's tool. A request without it counts only against the release.
This is no guard against a program of the same user that means harm: that one could write the result of the check, or the program itself, without asking anything.

The check sees what the program puts in its request. It does not see a tool the provider adds on its side, nor one that a release offers only at its provider's own address,
and it finds a release that came to offer more, not a program built to deceive.

`--ignore-user-config` leaves out the user's file and not the machine's, a managed or a project's, and each can name MCP servers. So before each attempt the program is
asked for its servers, and the attempt is made only when the turn's is there and no other is on. The program is started after it has answered, so a configuration that
changes between the two is not seen.

With any server named, the program also offers three functions that read a server's resources, and no flag removes them. They reach the servers of the turn alone, which
have none.

- **Violated when**: a prompt of the caller's goes to a release that offered a tool of its own in the check, or while a server beside the turn's is on.
- **Tests**: `tests/backends/test_codex_release_check.py`, `tests/backends/test_codex.py`, `tests/backends/test_codex_session.py`,
  `tests/backends/test_codex_acting.py`.

### D12: the tools of an MCP server are handlers

The client starts a server as a child process or reaches one at an address, and each of its tools becomes a handler. With the tools of a remote workspace on an actor, a
command-line agent works in that workspace and nowhere else. It is handed the turn's server and never the workspace's address or credential.

For a server at an address:

- The address is https or http. Over plain http to another machine a credential can be read on the way, and so can every call and result. A redirect is refused, because
  it would carry the credential to an address nobody named.
- The credential is a header. It is in no error, record or printed form of the client, and neither is one that a header names, as in `token=<value>; scope=read`. The
  application gives it together with the address, and the client does not know whom it was issued for. So an address that came from elsewhere than the application's own
  configuration is checked by the application before it is given.
- A call is sent once. When the connection fails after the server may have it, the call fails and says that it may have run.
- When the server no longer knows the session, that call and every later one fail. The client opens no other session under a run.
- A call that is given up on is cancelled at the server, which may not stop it.

The older transport, with one address for events and another for messages, is not spoken.

- **Violated when**: a call is sent twice, or a credential goes to an address the program did not name.
- **Tests**: `tests/backends/test_mcp_client.py`, `tests/backends/test_mcp_http.py`, `tests/backends/test_agent_on_a_server.py`.

### D13: a tool is on when the program names it

`builtin` and `web` of `lionagi.handlers` put on an actor or a Branch the tools they are asked for. There is no default set and no wildcard. `bash` is not confined to
the tree it starts in, and comes only by its name.

A function becomes a handler whose spec is read from its signature. A parameter with a default is optional. One that can only be given by position, `*args` and
`**kwargs` are refused, because a call gives its arguments by name. The result is what the function returns, awaited where it can be, and the list of what it yields where
it is a generator. A function and a generator that are not `async` run on the event loop, which waits for them.

What a tool returns is data and reaches the model as the result of its command. Nothing keeps a page from asking the model to do something, so a program that turns on
the web tools beside `bash`, `edit` or `write` gives text from the internet a reader that holds them. Such a program approves these commands in a `before` hook, or runs
`bash` where it is confined. `edit` and `write` write from the program's own process, so confining `bash` does not bound them.

- **Violated when**: a tool is registered that was not named, or a call is recorded as done and the function has not run.
- **Tests**: `tests/conversation/test_tools.py`, `tests/handlers/test_builtin.py`, `tests/handlers/test_function.py`, `tests/handlers/test_shell.py`.

## Alternatives considered

- **Carry over the provider layer of 1.x.** It brings the types of 1.x with it, or each adapter is written anew all the same.
- **Put the choice of native calls on the runtime's `Profile`.** The runtime would hand specs to the backend, which is a second signature beside the one all have.
- **Gate a program's own tools through its hooks.** It depends on a feature of each program, and it did not hold on one of them. A tool of the program acts outside the
  record either way.
- **Serve the tools on a socket any process can reach, or know the caller by its process id.** The first is a way round the profile. An id can be used again and says
  nothing of the turn.
- **Believe the list of tools Claude Code prints on its event stream.** It is made for the reader of the stream and is not what was sent.
- **Have Claude Code remove old sessions by age.** It would remove those of the user's own work too.
- **Put a program between standard streams and an MCP server at an address.** It needs each rule of D12, and is a second process with the credential.

## Amendment 15 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own
choice.

- **D7 and D8 have left.** They were the order of the work and where earlier records went, and the work is done. Of D9 the tables that said where each design and
  integration lands have left. Nothing in them is a rule.
- **D2 kept the runtime unchanged while the backends were written.** It does no more.
- **No backend is kept from being merged by a rule of this record.** D4 says what the suite looks at. The conditions for offering the Gemini agent or pi have left
  too. D6 says why they are not offered.
- **Amendments 1 to 14 are in the decisions**: 1 in D6, 2 in D6, 3 in D13, 4 and 7 in D11, 5 and 9 to 12 in D10, 6 in D11, 8 in D12, 13 and 14 in D3 and D1. Their
  text, with what was measured and when, and that of the first record are in the
  [history of this file](https://github.com/ohdearquant/lionagi/commits/main/docs/adr/ADR-0157-backends-and-integrations-on-the-runtime.md).

## Amendment 16 (2027-01-01): a release of Codex is checked and not listed

D11 held Codex to a list of releases that had been measured by hand, which was one release, and a chat could go round the list with `unmeasured=True`. The limit was this
project's own and nobody had asked for it, so it falls under the maintainer's request that Amendment 15 names. That a release may keep tools on without a word is not a
guess: 0.156.1 did. The check is the project's own choice for that failure. The list, the option and the script that measured a release have left, and the list of
Claude Code, which named none, has left D10.

The script also told a model to use each tool and looked whether one took effect. The check does not do that. It reads what is offered, which needs no account's allowance
and no list of the tools to try.

## Amendment 17 (2027-01-02): a model can write a whole file

The tools over a directory could change a file and not make one: `edit` replaces a text that is there. The editor tool of 1.x wrote whole files, and no record says why
2.0 should not. A model that was to add a file had `bash` for it, which is not confined to the directory, or nothing. `write` makes a file with the directories it needs
and, as in 1.x, replaces one that is there. It is on when a program names it, as D13 has it of every tool. Refusing a file that is there was weighed and left: a model that
means to rewrite a file would have to give all of its old text to `edit`.

## Amendment 18 (2027-01-02): part of an answer is not the answer

D2 said that an answer which is empty or an error is tried again, and nothing of one that was broken off. The backends over HTTP gave the part that had come as the whole
turn, and asked five times for an answer a model had declined. Claude Sonnet 5.5 has ended a turn so in the middle of a run, which is the case
`tests/operations/react/test_react_analysis_wording.py` tells of.

What counts as broken off is in the providers' own pages:

- Anthropic says to discard what was written before [a refusal](https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback), and that the same model
  usually declines the same request again. Of its [stop reasons](https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons)
  `model_context_window_exceeded` is a limit, as `max_tokens` is.
- Google's list of [finish reasons](https://ai.google.dev/api/generate-content) has two that end an answer in order, `STOP` and `MAX_TOKENS`. Every other is read as broken
  off, one that is added later too. A call the provider did not expect is still the turn.
- The chat completions of OpenAI, OpenRouter and DeepSeek name `content_filter`, `error` and `insufficient_system_resource`. Servers of this protocol add reasons of their
  own, so a reason not known there is taken as an ordinary end.

That a broken answer is asked for again, and a declined one is not, is the project's own choice on these facts. Text blocks that stand side by side were each put on a line
of their own, which cut sentences and JSON where a citation begins.

## Amendment 19 (2027-01-02): a paused turn is carried on

A model that uses a tool Anthropic runs itself, such as its web search, can work longer than one request takes. The answer then ends with `pause_turn`, and Amendment 18 made
that an error. Anthropic's page on [server tools](https://platform.claude.com/docs/en/agents-and-tools/tool-use/server-tools) says how to go on: send the same request with
what came as the assistant's message, unchanged, and the id of the `container` if there is one, and put a cap on how often. So a streamed answer keeps the signatures and
citations of its blocks too. The cap of five requests is the one in the example on the page on
[stop reasons](https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons).

That page has one more reason, `server_timeout`, and says of it: "Treat the response as truncated". So it is read as a limit, and the text is the turn, marked as cut. It comes
only to a request that enables Resumable Messages, a beta. Such a turn is resumed with a token, which nothing here does, so a program that enables them through `extra` can have
its second request refused.

With it goes a fault that such tools had before. Anthropic counts what they brought as input, and that count raised the estimate of every later request, so that one which fits
the model could be refused.

## Amendment 20 (2027-01-02): a tool that yields runs

This comes from a failure that was measured on `main` at 591d63c1, and is in D13 now. A call of a function with `yield` in it makes a generator and runs nothing. The command was
recorded as done, and the model read `<generator object gen at 0x...>`, or the same of an async one. It is asked now for all it yields, as `list()` does, and one that never
ends does not end here either. That it gives a list, and is not refused when it is registered, is the project's own choice.

## Amendment 21 (2027-01-02): what a response says of itself is heeded

Two things in D2 come from the providers' own pages, and the code did not do them:

- **Whether to ask again.** OpenRouter's page on [errors](https://openrouter.ai/docs/api/reference/errors-and-debugging) says not to repeat a request whose refusal has
  `X-Should-Retry: false`, such as one that is larger than a limit, and that a 402 with a `Retry-After` is to be waited for. The clients of
  [OpenAI](https://github.com/openai/openai-python/blob/main/src/openai/_base_client.py) and
  [Anthropic](https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/_base_client.py) read the same header first, and repeat a 408 and a 409. Here such
  a refusal was asked for five times, with the waits between, and a 408 ended the call.
- **The id of a request.** D2 says that the envelope has the limits and the request id the provider sent, and only Anthropic's had them. OpenAI
  [asks](https://developers.openai.com/api/docs/api-reference/) programs to keep `x-request-id` for its support. Each backend over HTTP keeps it now, with the `x-ratelimit-`
  headers, and an error has the headers of its response.

## Amendment 22 (2027-01-02): an MCP server may be on the local network

D12 took plain http on this machine alone. No failure and no contract stood behind that: it was this project's own caution, and it cost every program whose server runs on
another machine of its network or in another container. That an http address is taken anywhere is a proposal of this project.

A model's provider has a key that stands in a variable, and [ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md) D6 does not send that one over plain http
unasked. This client looks for no key. It sends the headers the program gives beside the address, and the cookies that server sets while the client is open. For another
machine httpx takes a proxy and the certificates to trust from the environment, and a proxy sees all that goes over plain http. What is given up: a credential given for
such a server can be read on the way, and an `http://` that is written by mistake for a public address was an error and is taken now without a word.

A server that repeated only the value in a header such as `token=<value>; scope=read` put it into an error, and so did one that wrote a header's value in another case.
Both are taken out now, as for a model's headers in ADR-0158 D6.

## Amendment 23 (2027-01-02): what is known of a provider is in a file

This comes from the maintainer's request of 2027-01-02 that the constants and the configuration of each provider, such as its models and their context sizes, be in one TOML
file for each provider, and not in the code, and that the files be part of a release. D9 says so now. The values are the ones the code had.

Three things are the project's own choice. OpenAI's Responses endpoint, which the catalog has under a name of its own, has a file of its own and takes its models from
OpenAI's. A provider that speaks the OpenAI chat protocol needs no more than its file. And the default of an argument, such as how long a call may take, stays in the
signature, where a reader of the code looks for it.
