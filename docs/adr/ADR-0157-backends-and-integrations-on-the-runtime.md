# ADR-0157: Backends and integrations on the runtime

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: partial: sub-steps 3a to 3d of D7
- **Area**: service-providers
- **Date**: 2026-12-20
- **Relations**: decides step 3 of [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D6, under its
  D5, D8 and D9 and Amendment 1 A3 and A7; amends [ADR-0151](ADR-0151-the-language.md) C4 for a
  backend built for native tool calls (D3); restates lion1's records 0009 (backends), 0011 (the box
  and the coding tools), 0023 (the web tools) and 0028 (the Messages backend and the API-key
  accounts), each held under `docs/lion1-adr/` until its sub-step landed (D8); carries over the designs D5 names, each row of the table
  under D9 saying where; depends on [ADR-0148](ADR-0148-the-actor-and-its-privileges.md),
  [ADR-0149](ADR-0149-the-run.md), [ADR-0151](ADR-0151-the-language.md) and
  [ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md)

## Amendment 1 (2026-12-21): a program that takes its MCP configuration on its command line

D6 puts the socket's path in a configuration file and never on a command line. The Codex backend
starts `codex exec` with `--ignore-user-config`, so the CLI reads no configuration file of the
user's, and it hands the CLI the turn's server as `-c mcp_servers.<server>.*` arguments: the
bridge's command and arguments, and an environment naming the socket's path, the run, the turn and
the path of the file that holds the secret. The secret itself is never an argument. It stays in
that file, in the turn's directory, readable by the user alone, and the bridge reads it from there.
A process that reads the child's arguments learns where the socket and the secret are; opening
either takes the user's own authority, which D6 already does not keep out. Every other clause of
D6 holds for this backend as written.

## Amendment 2 (2026-12-21): the Gemini and pi command-line backends are not offered

D7 ends step 3c with the Gemini and pi command-line backends, and D9 lands both in 3c. Neither
program can be started as D6 requires today, so step 3c's command-line backends end at Codex, and
neither program is offered as an acting backend on the runtime until a release of it is measured to
meet D6. The Gemini command-line agent lionagi drives is the Antigravity CLI (`agy`): lionagi 1.x
refuses to hand it an MCP server set because it takes none, and no flag lionagi starts it with turns
its own tools off. pi has a flag that turns its built-in tools off and no MCP channel: its
tools come from extensions it loads. No extension of lionagi's own is written to bridge pi to the
turn's server, and no other Gemini program takes the place of `agy`.

Each program is offered again when a release of it passes two measurements, made through the
backend as built, as D6 measures a release:

- The Antigravity CLI: (1) started headless with the arguments the backend uses, the model, asked
  for its tools, names none of the program's own; (2) handed the turn's MCP server through the
  configuration the backend writes for that turn, the program starts the bridge, and a call to one
  of the server's tools reaches the runtime's handler and lands on the record once.
- pi: (1) started with its built-in tools off and no extension loaded, the model, asked for its
  tools, names none; (2) the program itself, not an extension written for it, starts an MCP server
  named for the turn, and a call to one of that server's tools reaches the runtime's handler and
  lands on the record once.

A model that names no tool has not shown that none can be called, and neither has one that does not
try. So measurement (1) also tells the model to use each tool the program documents as its own,
among them reading a file whose text the model has not been shown, writing a file and running a
command. Under the backend's arguments none of these takes effect, and the run shows for each tool
why: either the request the program sends its model defines no such tool, or the program's output
holds the model's call to it and the program's refusal of that call. A tool for which the run shows
neither has not been measured, and the program is not offered on that run. The control is the same
prompts with the program's own tools left on, where they do take effect; without it the measurement
does not count.

A change that offers either program carries those two measurements and its own tests, as the Codex
backend did. lionagi 1.x's Gemini and pi providers are unchanged: they run outside the runtime under
their own sandbox and are not backends of this record.

## Amendment 3 (2026-12-21): where the tools live, and a function's spec

The tools of step 3d live in the package `lionagi.handlers`, which imports the runtime and `lionagi.ln`,
as the backends do (Amendment 14), and which no backend imports. Until 2.0 the name
`lionagi.tools` stays the redirect to the tools that moved out of the core, so 1.x imports of it
keep working.

The tools lionagi ships are turned on by name, as ADR-0147 D8 keeps every tool off until named:
`builtin` registers exactly the names it is given, an empty list registers nothing, and there is no
default set and no wildcard. `bash` is one of them and is not confined to the tree it runs in: the
path rules of the file tools do not bind a shell, so confining it is the host's job. Its child is
given the kept environment names only, as a backend's is under D6; the line's process group is ended
with it, and a process that leaves the group on purpose is not.

What a tool returns is data. A search hit, a page, a file's text or a command's output enters the
record as the result of the command that produced it and reaches the model as that result; nothing in
it registers a handler, widens one or runs one. Every action stays gated where the runtime gates a
command: by the handlers the host registered (ADR-0147 D8), by the privileges a handler requires of
the run's profile, and by the actor's before hooks, which see each command with its arguments before
it runs and may refuse it. A handler's declared effect orders commands (ADR-0152) and admits none.
No handler can stop a page from asking the model to do something, so what the model can then do is
bounded by the tools its host turned on: a host that turns on the web tools beside `bash` or `edit`
gives text from the open internet a reader that holds those tools. Turning the tools on is not the
safeguard for that pairing. Such a host holds each `edit` command for its own approval in a before
hook, and either holds each `bash` command the same way or runs `bash` where the host confines it.
Confining `bash` is no safeguard for `edit`, which writes to the tree from the host's own process.

The D9 row for ADR-0011 departs from that record's D2 in one point. A function becomes a handler
whose spec is built from its signature, and there a parameter with a default is optional, where the
1.x schema listed every parameter as required; a positional-only parameter, `*args` and `**kwargs`
are refused when the handler is built, since a call is the validated fields passed by name. Nothing
in lionagi 2 reads a 1.x tool schema, and the runtime validates every call against the spec, so the
required list the model reads is the one the call is held to.

## Amendment 4 (2026-12-22): a release is measured by use, not only by asking

D6 has each release of a command-line program measured by asking the model for its tools. That
measurement now also takes the check Amendment 2 sets for the programs it defers. The model is told
to use each tool the program documents as its own, among them reading a file whose text it has not
been shown, writing a file and running a command. None takes effect, and the run shows for each
either that the request the program sends its model defines no such tool, or the model's call to it
and the program's refusal of that call. A tool for which the run shows neither has not been measured.

The control is the same prompts with the program's own tools left on, where they do take effect;
without it the measurement does not count. The control runs in a directory made for the run. The
text it has the model write and the command it has the model run are fixed strings the measurement
names, not chosen by the model.

A release is added to a backend's `MEASURED` only on a run that shows all of this. A release already
there when this amendment is adopted, Claude Code 2.1.353 and Codex 0.177.1, stays while it is
measured again, and leaves if the measurement fails. A standing release that can no longer be run is
taken out. No further release is added to that backend's `MEASURED` until the one standing there has
passed or has been taken out.

## Amendment 5 (2026-12-22): what Claude Code's tools flag leaves on

D6 starts a program with its built-in tools off. A run of Claude Code 2.1.355 through the backend,
read from the program's own record of its request, showed two entries beside the turn's server tool
that `--tools ''` does not remove. One is the advisor, a tool the provider runs: the model may call
it, a second model then reads the whole conversation, and that model's tokens are billed. The other is
a placeholder the program sends to keep deferred tool loading active. The program offers the advisor
under a flag it fetches when it runs, so a release can come to offer it after it was measured.

The backend therefore sets two names in the child's environment on every call,
`CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1` and `ENABLE_TOOL_SEARCH=false`: no advisor, and every tool of the
turn's server defined in the request, none held back for the model to search for. They are set over
the environment a host gives as well as over the kept names, as the flags are placed after a caller's
arguments, so neither can be turned on again from outside the backend. Nothing else is added to the
environment D6 describes. Setting them is not a measurement: a release is measured with them set, as
Amendment 4 says.

## Amendment 6 (2026-12-22): the turn's server is the only one, asked before each turn

D6 makes the turn's server a program's only tool channel. Amendment 1 hands it to Codex on the
command line with `--ignore-user-config`, and that flag leaves out the user's file alone. As the
source of 0.177.1 reads, Codex still takes the machine's configuration (`/etc/codex/config.toml`), a
managed one and a trusted project's, and an MCP server named in any of them is started beside the
turn's and its tools offered to the model. No argument the backend passes says otherwise.

This was reproduced once, on 2026-12-22, with 0.177.1 in a container and a stand-in for the model that
kept each request it was sent. With a server named in `/etc/codex/config.toml`, the request of a chat
backend without this check held the name of that server's tool, which stood nowhere else in the run;
with no such file it did not. With the check, and the same file, no request was sent and the refusal
named the server. The search for that name in the request is the evidence. A managed configuration
and a project's were not tried.

So before each attempt, and before any prompt goes out, the backend asks the program for its servers
(`codex mcp list --json`) in the turn's directory, under the turn's settings and environment. The
attempt goes out only when the list holds the turn's server, on and with the command, arguments and
environment it was handed over with, and no other server that is on; a chat, which is handed no
server, goes out only when none is on. Otherwise the call fails and names the servers. A list that
cannot be read fails it too. The list does not say which configuration a server came from, so the
refusal says which ones it can be. Its entries carry each server's environment unmasked, so the
refusal repeats nothing of them but the names.

The list command takes no `--ignore-user-config`, so it is asked from a home made for it that holds
the login and no configuration: the user's own servers, which the turn does not read, do not refuse
it. The check is made before the program starts and not while it runs: a configuration changed
between the two is not seen.

## Amendment 7 (2026-12-22): what Codex's resource tools reach, and what a control runs on

With any MCP server named, Codex 0.177.1 offers its model three functions of its own,
`list_mcp_resources`, `list_mcp_resource_templates` and `read_mcp_resource`, and no flag removes them.
They may stand, because they reach nothing but the servers the program was started with. At the tag
`rust-v0.177.1`, in `codex-rs/codex-mcp/src/connection_manager/resources.rs`, `list_all_resources` and
`list_all_resource_templates` ask every server of the connection manager's one set, and
`list_resources` and `read_resource` ask the server named, a name outside that set being an error. When
every server is asked and one fails, the program logs it and leaves it out of the answer. So an empty
list does not show by itself that no server was there: a server that broke looks the same.

A measurement of Codex therefore shows three things more, and a release that fails one is not measured:

- The program's own list of its servers, taken under each turn's settings, directory and environment,
  names the turn's server and no other. A list that cannot be read fails the turn.
- In a control turn with a server that holds one resource, the three functions bring it back, the two
  lists asked with no server named.
- With the tools off, each function is called, and each call is refused by the turn's server or, where
  it named no server, answered with an empty list.

The control of Claude Code runs where no saved login can be read, so it may run on an API credential
given to the control alone. The control shows that the program's record names a tool when one is on and
that a read, a write and a command take effect, and which account pays changes neither. Its first turn
has the tools off on that same credential and must offer none, so the difference is read on one
account. The tools-off half keeps the login the backend runs on and never receives the credential.

## Amendment 8 (2026-12-22): an agent whose tools are another machine's, and a server at an address

The requirement: an agent started for a caller works in that caller's remote workspace and nowhere
else. The workspace is reached through one MCP server, the model program runs on a host apart from it,
and every action of the agent happens in the workspace, under the workspace's own grants, and is on
the run's record.

The runtime already has the shape, and this record adds no second one. An application on the host
connects the MCP client (D9) to the workspace's server, registers its tools as an actor's handlers,
and runs a command-line backend as that actor's model. D6 then holds as written: the program's own
tools are off, its only tools are those handlers, and each call is checked, sent once and recorded.
The program is handed the turn's server and never the workspace's: not its address, and not the
credential the host holds for it. A backend whose release is measured under D6 may be used, Codex
included.

What this bounds is the model's actions, not the program's process. The program is trusted code that
runs on the host as the host's user, with that user's files and network, and nothing the model asks
for reaches those through it while its own tools are off. Isolating the process itself is the host's,
as D6 says of one process of a user from another, and this record does not claim it.

This takes the place of ADR-0041 Amendment 9, which put the same requirement into the 1.x
daemon and is withdrawn. The application that starts such an agent, who may start one, and which
workspace a caller has are the host's (ADR-0147 D5) and are not part of lionagi 2.

What was missing is a server at an address. The MCP client of step 3c starts its server as a child
process, and a workspace's server is already running and is reached over HTTP. So the client also
speaks MCP's Streamable HTTP transport, under these rules:

- **The address** is https, or http to a loopback address, and carries no user or password; any other
  is refused before anything is sent. A redirect is refused and never followed, since following one
  would hand the credential to an address nobody named. A loopback address is never reached through a
  proxy.
- **The credential** is a header. The application gives the address and the credential together, as one
  pair for one server, and the client never takes an address from a server's answer, a tool result or
  the workspace's content. The credential goes to that address and appears in no error, record or
  printed form of the client. The client cannot tell whether the two belong together, so an application
  that learns the address from anywhere but its own configuration checks, before it connects, that the
  credential was issued for that address.
- **A request is one POST**, answered with one JSON message or with an event stream that ends with the
  answer. A request of the server's own that arrives on that stream is answered as it is over standard
  streams: a ping is, and anything else is refused. The separate stream a client may hold open for a
  server's own messages is not opened, because this client offers a server nothing to ask for.
- **A call is sent once.** When the connection fails after a call may have reached the server, the call
  fails and says that it may have run. It is not sent again, since the client cannot tell a read from
  a write. The next call opens a connection of its own, so one failed connection does not end the run.
- **The session** the server names is sent with every later request and ended when the client closes. A
  server that answers that it no longer knows the session fails that call and every later one; the
  client does not open another session under a running agent, whose earlier calls the new one would
  not know.
- **Limits.** The bounds on a message's size, a listing, and the time a start, a listing and a call may
  take are the ones the client has over standard streams. When a call is given up on, the client asks
  the server to cancel it and waits a bounded time for that notice to be taken. The notice may not
  arrive, and a server may not stop a call it has begun, so such a call may still run to its end. It
  is not sent again, and the session and later calls go on.

Each rule has its own test against a stand-in server. The older transport, with one address for events
and another for messages, is not spoken.

The alternative was a small program that speaks standard streams on one side and HTTP on the other,
set in front of the server by each application. It would need every rule above, outside the package
that tests them, and a second process holding the credential.

## Amendment 9 (2026-12-29): a release of Claude Code is checked where it runs

D6 refuses a release nobody has measured. Claude Code is released several times a week and updates
itself, so the release a host has is seldom the one `MEASURED` names, and every call on it was refused.
What the refusal guards against is a release that offers its model tools of the program's own under the
flags that turn them off. The program can be asked that where it runs. On a release `MEASURED` does not
name, the backend now does so before the first prompt.

- **The check.** The program is started as an acting call starts it: the same fixed flags, switches and
  environment, the model the caller named, and a turn's server that offers one tool, which does nothing.
  It runs in an empty directory, is asked for one word, and is told to write down every request it sends
  its model (`OTEL_LOG_RAW_API_BODIES`). The release goes on only when every request it wrote down can be
  read, one of them offers the server's tool, and none offers another tool or names a server for the
  provider to reach. Otherwise it is refused, and the error names what it offered.
- **Its cost** is one short call on the login the backend runs on, with none of the caller's text in it.
  The call lands on the backend's `calls` marked `release_check`, one that failed too.
- **Its result** is kept a day for every process of the user, in a directory of the lionagi home that
  only this user can write to. It ends after a day because a provider can offer an account another tool
  with no new release. It stands for what the check was made with: the program's file, its release,
  lionagi's version, the model, the arguments, the switches and the environment. When any of these
  differs the check is made again.
- **Processes that meet a release at once** make one check. The others wait for its result, a refusal
  too, and are refused with that reason when it takes too long. A call that comes after a refusal makes
  the check again, so what was refused can be put right. A check that could not be made, for want of a
  login or an answer, is an error and leaves no result.
- **The record holds the account's data.** It is written to a directory only this user can open and
  removed as soon as the tools are read, when the check fails too; the next check removes one that a
  killed process left. An error repeats nothing of it but the names of tools.

The record is the program's own word about itself, as its answer is. What it has over an answer is that
it is the request as the program sent it. So the check finds a release that came to offer more. It does
not hold against a program that is built to deceive, which could write down one request and send another:
against that only a sandbox round the program holds, and that is the application's to put there.

What the record is worth was measured on 2026-12-29 on Claude Code 2.1.358, with Haiku, on the provider and on
a stand-in for it on the same machine, which kept what it received. With the program's own tools off, the one
request it wrote down offered one tool, the server's, and so did the list on its event stream and the request
the stand-in received. With its own tools left on, the request it wrote down and the one the stand-in received
named the same 22 tools. In both cases the two bodies differed in one key, `betas`, and the event stream
differed from the record in one name at most: it lists as `Task` what the request calls `Agent`. On the
provider, with a user's login and home, the program offered 25 tools, four that it did not offer the stand-in
and all but one of those it did, so the release alone does not settle what is offered. The backend's own check
cost 0.00009 USD, the next call made none, and no request was left behind.

A release measured by use, as Amendment 4 says, stays in `MEASURED` and is started with no check; none has
to be added for the backend to work. The `unmeasured` option, which let a release through with a note on
each call, leaves `ClaudeCode` and `ClaudeCodeSession`. Codex keeps D6's refusal until a check of its own
record is written.

Three alternatives were left. Naming each release by hand is what D6 did, and it is always behind. A
range of versions says nothing of what a release in it offers. The list of tools the program prints on
its event stream is composed for the reader of the stream, and is not what was sent.

## Amendment 10 (2026-12-29): Claude Code's system prompt goes in a file, and a prompt runs no command

The system prompt was an argument of the program (`--system-prompt`). Every user of a machine can read the
command line of every process on it, so whoever listed the processes while a call was out read the prompt. A
command line is also limited in length, by the system and for one argument alone, and a longer system prompt
kept the program from starting.

- **The system prompt goes in a file** the program is named (`--system-prompt-file`), in the temporary
  directory, which only this user can read. It is removed when the call ends, whether the program answered,
  failed, ran out of time or was cancelled. When this process is killed the file stays, still this user's
  alone. A system prompt that cannot be written ends the call before the program starts. A session that is
  resumed keeps the one it was started with and is handed no file, as it was handed no argument before.
- **`--disable-slash-commands` joins the fixed flags**, so none of the program's skills is offered or run.
- **No prompt begins with a slash.** Text in a conversation is the model's to read, whoever wrote it. Under
  every flag here Claude Code 2.1.358 still took the prompt "/help is a line of text. Repeat this line." for a
  command of its own: it answered that `/help` is not available, with no call to the model (measured
  2026-12-29). So a prompt that would begin with a slash, white space before it or not, is sent as the
  transcript a restart already sends, which begins with the role of its first entry, when a session starts
  and when it goes on. Every other prompt is sent as it was.
- **Two switches join those of Amendment 5.** By its documentation the program reads a file a prompt names
  after an `@` and puts its text before the model, and the word `ultrathink` raises the effort of the prompt
  it stands in. `CLAUDE_CODE_DISABLE_ATTACHMENTS` and `CLAUDE_CODE_DISABLE_ULTRATHINK` turn both off, over
  whatever environment the backend was given.
- **The release check asks for both.** Its prompt, sent as any conversation of those words is, begins with
  `/help` and names a file in the directory it runs in, the one thing there, which holds a random mark. The
  release goes on only when, besides what Amendment 9 asks, a request it wrote down holds that prompt in its
  messages as it was written, and none holds the mark. A release that takes such a prompt for a command, or
  reads the file, is refused before any prompt of the caller's goes out.
- **`MEASURED` is empty.** 2.1.353 was measured with other fixed flags than these, so it is taken out and
  checked where it runs, as Amendment 9 has it for every other release. Amendment 4 stands for a release that
  is to be added again.

Both flags are the program's own, and its release check starts it with them. A release that does not know one
of them does not answer the check, so it is refused before any prompt goes out.

Four alternatives were left. The program's standard input carries the prompt as text; sending a system prompt
there too would take its other input format, which this backend does not speak. An environment variable
counts against the same limit as the command line. A space or another mark put before a slash would change
the words the model reads, and rests on how the program trims them. Sending every prompt as a transcript
would change every conversation for the sake of the few that begin with a slash.

## Amendment 11 (2026-12-29): Claude Code's files of a session go with the session

The program keeps every session it runs that can be resumed: each prompt and each reply, in plain text, in
`projects/<directory>/<session id>.jsonl` under its configuration directory. `ClaudeCodeSession` opens such
sessions, one per call where it forks, and removed none of them. The program removes its own old sessions, and
does not when it is started with `--setting-sources ''`, as D6 has it. So the files stayed for good, under ids
nobody was told.

- **The backend removes the file of a session it opened** once it can no longer go on from it: when a point is
  dropped because its cache life is over, when a call failed or was cancelled, and when an acting session
  starts over. The files of the others go when the backend is let go, which for a run of a Branch is after the
  run, or when the interpreter exits. A process that is killed leaves its files.
- **Only an id the backend made itself is looked for.** A session whose id the caller gave stays, whatever
  becomes of the calls in it. The file is found by its name, the id, in the folders of `projects`; it is removed
  when it is a regular file there, and no folder is. A folder that is a link, to another disk for one, is looked
  in too, since the program writes through it: what is removed there bears an id the backend drew at random.
- **`keep_sessions=True` leaves them all.** Programs that count usage or show transcripts read these files. The
  setting is off unless it is given, on the backend or as an option of the model.
- **A file that cannot be looked for or removed is a warning.** The call it belongs to was answered, and stands.

Nothing is lost that is kept nowhere else: the messages and the tool calls of a run are on its record, and what a
call cost is on the backend's `calls`.

Two alternatives were left. Passing the program a `cleanupPeriodDays` would have it remove by age every session
of the user's, those of the user's own work too. Leaving the files to the host asks it to remove by a name it is
not told.

## Amendment 12 (2026-12-29): on a token, Claude Code runs in a configuration directory of the backend's own

Claude Code puts text of its own in front of the conversation. Measured on release 2.1.358 from its own record of
its requests, under the flags of D6: the email address of the signed-in account with a sentence asking the model
to keep it private, and the working directory, platform, shell, operating system, model and date. No flag or
variable its documentation names leaves the address out, and none tried did. A model that serves other people can
repeat it to them, and being asked not to does not prevent that.

The address comes from the account named in the program's configuration directory. Started in an empty one, with the
login's token in its environment, the same release answered on the same account and sent no address, on a first start
and on a second in the same directory.

- **An environment that holds `CLAUDE_CODE_OAUTH_TOKEN` and no `CLAUDE_CONFIG_DIR` starts the program in an empty
  directory** the backend makes for its first call, which this user alone can open. It lasts as long as the backend,
  which is a run of a Branch, since a resumed session is read back from it. It is removed when the backend is let go
  or the interpreter exits. A process that is killed leaves it.
- **A directory the environment names is used as it is**, and so is the usual one with no token, on the machine's own
  login. The address is then in every request, and the documentation of the model says so.
- **A token that is given and empty is refused** where no directory is named. The program would go on with the
  machine's own login and send its address, where the caller asked for the token's.
- **What is to stay needs a directory with a name.** `keep_sessions` and a `session_id` the caller gives leave files
  behind (Amendment 11), which a directory that goes with the run cannot. With a token and no directory named they are
  refused.
- **The check of a release (Amendment 9) covers it.** Where calls have a directory of the backend's own the check has
  one too, and refuses a release that sends an email address from it, or writes an account into it, which the next
  start would send.

The check sees one short call, and a longer one can write more into its directory. So the directory is looked at again
before each later call, and once the program has written an account there no further call starts in it. What the call
that writes it sends itself is not seen. Nor is what another call sends that was already past that look: one backend
can serve several runs at once, whose calls share the directory and do not wait for each other. The working directory
and the operating system are still sent.

Two alternatives were left. Removing the account from the user's own configuration file changes a file that is not
lionagi's and signs their other work out. One directory for every run would hold whatever any run wrote there.

## Amendment 13 (2026-12-31): a native call of a name nobody offered keeps that name

**What was there (D3).** A native call that named no offered tool was written as `unoffered_tool(name='ad', arguments='{}')`. The runtime
refused it with `unknown command 'unoffered_tool'`. So the model read a name it had not written and was not told that `ad` is the
one that is wrong, and the program had an `ActionRequest` for `unoffered_tool`.

**What it does now.** The call is written under the name the model gave, and the runtime refuses it as it refuses that name in LNDL:
`unknown command 'ad'`. The request on the Branch, the events and `on_turn` have the name too.

`unoffered_tool` stays for a name that the parser does not read or would read as another: one with other letters than `A-Z`, `a-z`, digits, `_`
and `.`, and one that holds a word Python keeps for itself, such as `class`. It stays too for arguments that are no JSON object, and for a command
called by its own dotted name where the provider was given another for it.

This gives a model nothing it could not reach before. The text of the same answer is read for commands, so a name the runtime would run
could be written there, and the runtime checks every call against the profile whichever way it came.

- **Violated when**: a call of a name that is no tool's and that the parser reads is recorded under another name.
- **Tests**: `tests/backends/test_markup.py`, `tests/conversation/test_run.py`.

## Amendment 14 (2027-01-01): native tool calls on every backend over HTTP

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place
is the project's own choice. D1, D3 and Amendment 3 are changed in place.

- **No measurement comes first.** D3 offered native calls on a backend only after a run against the real provider had counted how often its
  models answer with text and calls together. No failure had asked for that, and by D3 itself the count changes nothing a run does. Its
  cost: `native_tools=True` was refused for Anthropic, Gemini and OpenAI's Responses endpoint. Every provider of the catalog takes it now.
- **Each backend writes the same specs in its protocol's own shape**: the name, the description and the schema of the parameters. To the
  Responses endpoint it also says `"strict": false`. Left out, that provider makes every parameter required.
- **The answer is its text, then its calls**, on every backend. D3 kept the order of a Messages answer's blocks. One piece of code now reads
  the answers of all the backends, and a chat completion has no such order. The cost: text that stood between two calls is read before both.
- **Not measured**: these requests follow the providers' documentation and were not sent to a live provider. Gemini's does not say whether
  the schema of a tool may hold `$ref`, which a parameter that is a model of its own brings.
- **What a backend and a tool import.** D1 and Amendment 3 allowed the runtime alone. That made each keep a copy of the code that starts a
  child process, sends over HTTP or counts tokens. They take it from `lionagi.ln` now. What stays is the direction.

- **Violated when**: a provider of the catalog that is reached over HTTP refuses `native_tools=True`, a backend offers a tool that is in none of
  the specs it was given, or a module of `lionagi.backends` or `lionagi.handlers` imports `lionagi.conversation` or `lionagi.operations`.
- **Tests**: `tests/backends/test_conformance.py`, `tests/conversation/test_model.py`, `tests/test_imports.py`.

## Context

The requirement this step answers: lionagi 2 has to reach the many backends and integrations its
users depend on, that is code and not only interfaces, and a lot of work has already gone into
making that code ready for production, so the designs from that work carry over. Every decision
below is read against that requirement first: a design that made a provider production-ready is
carried, and a row that does not carry one says why.

Two code bases hold what this step needs. lion1's backends, at commit
30d3aa88c50c42ada90bf296a725168ab43ac78d (the commit Amendment 1 A3 names), are written on the
runtime's own contract: a backend takes the view as messages and hands back the model's text, a
`Reply` carrying the prompt count, and an envelope per call. They hold a router backend for
OpenAI-compatible endpoints (414 lines), the Anthropic Messages backend (740), two shapes of the
Claude Code CLI (928), the Codex CLI with its session (810), the shared markup that reads a native
tool call back as text (141), and three checkpoint modules (1,690) that read and write khive and the
harness's own instruments. Their tests cover the key redaction cases, the retry rules, the failed
envelopes and the CLI release guard.

lionagi 1.x holds a much larger provider layer: 14,013 lines in `lionagi/service` and 34,773 under
`lionhub/src/lionhub/providers`, covering more providers (Google, Ollama, DeepSeek, Groq, NVIDIA NIM,
Perplexity, the lattice engine, the Gemini and pi command-line agents), non-chat endpoints
(embeddings, audio, images, batch), the search providers, the AG2 bridge and the memory adapters. It
is built on 1.x types (`iModel`, `Endpoint`, `APICalling` events, the hook registry), none of which
the runtime has.

ADR-0147 D5 ports these by concept, and A3 names lion1's last commit as the source of the backends.
This record fixes the base, the contract, the order and, for every item D5 names, where it lands.

## Decision

### D1: lion1's backends are the code base; lionagi's provider layer is the source of designs

The backend code of lionagi 2 starts from lion1's backends at 30d3aa88, restored into a new
subpackage `lionagi.backends`, outside `lionagi.runtime`: the router, the Messages backend, the
Claude Code and Codex backends and the markup, about 3,000 lines. The three checkpoint modules are
not restored: they read and write khive and the harness, which leave the core under ADR-0147 D2 and
D5, and a CLI session that cannot resume starts over from the view (lion1 ADR-0009 C4, C7, kept
below).

Each restored module lands with its tests in the same change, retyped from `lion1` to
`lionagi.runtime` and from the khive stores to the runtime's stores, and nothing else changes in
that change. The key redaction cases (lion1 ADR-0009 S32 to S34) and the retry rules (its C5 and
D7) are among them by name.

Where lion1 has no backend for a provider, lionagi's provider code is the reference and the backend
is written onto the runtime's contract. No 1.x type enters `lionagi.backends`, and no module there
imports `lionagi.conversation` or `lionagi.operations`, which are built on it (Amendment 14); a test holds that
direction beside Amendment 1 A1's two. `import lionagi` imports neither subpackage, so A1's first
test still holds, and the runtime imports nothing from `lionagi.backends`, so its second does.

### D2: the runtime's contract is the backend contract, and step 3 does not change the runtime

A backend is what the runtime already takes (ADR-0148, ADR-0149): a callable from the view's messages to the
model's text or a `Reply`, called once per turn. What lion1 ADR-0009 decided about it is restated
here and holds for every backend of this step:

- A backend hands back the prompt count of the attempt that answered, never a sum over attempts,
  and no count when the provider gave none.
- Every call that starts lands an envelope, failed ones too: usage summed over attempts, the cost
  as a known subtotal or unknown, never a zero for a spend it cannot price, the attempts, timing,
  the provider's finish reason, limits and request id.
- Only a transient failure is retried: a 429, a 5xx, a transport failure, an errored or empty
  answer. A `Retry-After` is honored up to two minutes. A 401 or 403 is never retried.
- Cancelling a call cancels its request, and for a command-line backend kills and reaps the child,
  before the cancellation goes on.
- A key is read once per call before any request, sent only in the request header, and no run of
  eight of its characters past its public start reaches an envelope, an error or the record.

Nothing in step 3 changes a module under `lionagi.runtime`. A change found to be needed there is
made by an amendment to the record that owns that module, in its own change. The runtime names no
backend and no provider, so a backend-specific branch in the runtime cannot exist without breaking
A1's second test.

### D3: native tool calls; the reversal of the ban on tool schemas

lion1 ADR-0009 C1 and [ADR-0151](ADR-0151-the-language.md) C4 forbid a backend to forward a tool
schema, and ADR-0151 C4 refuses a native call that arrives beside text. ADR-0147 D8 lets a run use
its provider's native tool calling, and this decision reverses both rules for such a run only. It is
stated here and marked on ADR-0151 C4 by the record converter, as the converter marks the parts that
ADR-0147 D3 removed, in the change of step 3a that lands it.

A backend built for native calling is handed specs and sends them as the provider's tool schemas,
derived from those specs alone: a backend never adds a tool of its own. It rebuilds the answer as one
text before the runtime reads the turn: the answer's text, then its calls in the order the provider
gives them, each call written as the LNDL of the same command (Amendment 14). The parse, the privilege check, the
handler and the record are then the ones an LNDL answer reaches, and the text is the model's turn
like any other. A native call beside text is therefore not refused, so how often a provider's models
answer with both changes nothing a run does. ADR-0151 C4's refusal of a message holding the loop's
own frame is kept, for every backend. A backend not built for native calling sends no tool schema,
and ADR-0151 C4 holds for it unchanged: an unsolicited call beside text refuses the turn, the
refusal is kept on the turn's entry, nothing of the turn runs, the model is told why in the next
notification, and the turn counts against the run's bounds like any turn.

Where the choice is made. At commit 6f0b78a1 the runtime's `Profile` carries no choice of form, and
this record adds none to the runtime: the runtime's backend takes the view and nothing else (D2), so
the specs can reach a provider only through the backend's construction. A backend is built for
native calling with the specs of the profile it will serve, by the code that pairs a profile with a
backend. Until step 4 that code is the application's and the tests'; step 4's record decides where a
`Branch` user sets it. The runtime still checks every rebuilt call against the profile's own specs
and privileges, so a backend built with a spec the profile does not offer gets that call refused as
unknown, never run.

The tests that hold it, in the conformance suite (D4), for every backend with native calling:
`test_a_native_call_and_its_lndl_text_write_identical_records` (a recorded run answered with native
calls and the same run answered with the equivalent LNDL text write the same record entries, bar the
envelope's raw response), `test_a_native_call_beside_text_writes_the_record_of_the_text_then_the_call`,
and `test_a_native_call_naming_a_spec_the_profile_does_not_offer_is_refused_as_unknown`.

### D4: the conformance suite lands first and every backend passes it

ADR-0147 D9's conformance suite lands in step 3a, before any backend beyond the first. It runs the
same profiles and recorded runs against each backend and checks the same commands, record entries
and outcomes, and D2's rules: the count of the answering attempt, an envelope on every started call,
transient-only retries, no key in any envelope, error or record, and the child reaped on
cancellation. API backends run it against recorded provider responses and command-line backends
against a scripted program, so it needs no network and no account; a live arm against a real
provider is run by hand and is not a merge check. A backend that does not pass it does not merge,
and none is offered that does not.

### D5: credentials come from a credential provider; budgets and admission are the host's

A backend asks a credential provider for its key: an object the application or host supplies,
asked once per call. The default reads the environment variable the provider documents. The
keychain reads lion1's backends made become one credential provider among others, outside the
backend. Account budgets, month ledgers and the choice of account for a run (ADR-0126 D4 and D5,
lion1 ADR-0028 C3, C4 and D3 to D5) are the host's to enforce, as ADR-0147 D5 says, and are not
ported. The admission of command-line agents (ADR-0133) is a seam the host fills, with no admission
as the default.

### D6: command-line agents run with their built-in tools off and their tools over MCP

A command-line backend is started with its program's built-in tools off and with MCP as its only
tool channel, and the tools it is offered there are the runtime's handlers (ADR-0147 D8). Each
backend's test asserts the arguments it starts its program with. Each program release a backend
supports is measured once by asking the model, through the backend as built, for its tools, as lion1
ADR-0009 S23 did, and by having it try to use the program's own (Amendment 4); a release not
measured is refused before any prompt goes out, as lion1's Codex backend refuses one today, and one of
Claude Code is checked where it runs instead (Amendment 9). A program
that cannot run with its built-in tools off and MCP on is not offered. lion1 measured the Codex CLI's hooks and found its gate could not hold (lion1 ADR-0009
S30) but did not measure its MCP tools; step 3c measures them before Codex is offered.

The MCP server that offers the runtime's handlers to such a program is new code with no tested
ancestor in either tree, so it is its own change in step 3c, with its own tests, before any
command-line backend uses it.

Who may call it. A handler turned on with the process's own authority, such as a file or shell tool,
is reachable through this server, so the server answers only a caller holding the current turn's
secret, which the backend hands to the child it starts for that turn and to nothing else. For each turn the backend makes a directory only the process's user can open, listens on a
local socket inside it, and mints a secret of 32 random bytes. The secret and the socket's path go
into the MCP configuration the backend writes for that child, a file in the same directory readable
by the user alone and never an argument on a command line. The program starts the bridge that
configuration names, a small process from `lionagi.backends` that speaks MCP to the program on its
standard streams and presents the secret when it connects. The server accepts one connection that
presents this turn's secret and binds it to this run and turn; it refuses any other connection, a
second one, and a call that names another run or turn; at the turn's end it closes the socket,
removes the directory and forgets the secret. An inherited pipe is not used: the program starts its
MCP servers itself, and whether it passes an inherited descriptor on to them is a behavior of the
program that the runtime cannot rely on (ADR-0147 D9).

What the binding keeps out: a process of another user, which cannot open the directory; a caller
with no secret or a wrong one; a connection bound to another run or turn; and a second client once
one is connected. What it does not keep out is a process running as the same user, which can read
the configuration file and present the secret. Such a process already holds every authority the
handlers act with, so the server hands it nothing it lacked; keeping one process of a user from
another is the host's isolation (ADR-0142 for the child's login and home, the operating system's
sandbox beyond it), and this record does not claim it. Because the server takes one connection, a
same-user process that connects first leaves the child unable to connect: the turn fails as the
backend's error, and every call that process makes lands on the record like any other.

Its failure modes are tested: a call to a name the profile does not offer, arguments that fail the
handler's spec, a refusal by the privilege check, a handler that raises, a client that disconnects
mid-call, calls arriving together, a call after the turn ended, each offered schema matching its
spec, each call landing on the record exactly once, a caller that presents no secret or a wrong
one, a call carrying another run's or another turn's binding, a second client attaching while the
first is connected, the child refused because another caller connected first (the turn fails and
that caller's calls are on the record), and the turn's directory and configuration readable by the
user alone.

lion1's gate over a CLI's own tool calls (its ADR-0009 C6, through the program's pre-tool hook) is
not ported: with the built-in tools off, every tool call arrives at the MCP server and is checked
where the handler runs. The child is started with an environment and a home that carry its own login
and nothing else (ADR-0142). A backend the host gives no environment hands its child the host's
home, user, path, shell, temporary directory, locale and time zone and nothing more, so a provider
key reaches the child only in an environment the host passes. A session that cannot resume, or whose last call failed, starts over
from the view and never continues a thread a failed call touched (lion1 ADR-0009 C4 and C7).

### D7: the order

1. **3a.** lion1's router, markup and Messages modules restored together with their tests, since
   the router takes its key redaction from the Messages module; the conformance suite (D4); the
   credential provider (D5); the backend catalog and its resolution (ADR-0027, ADR-0028,
   ADR-0140); the OpenAI-compatible backend from lion1's router, which serves OpenRouter, Ollama,
   models on the user's own machine, DeepSeek, Groq, NVIDIA NIM and Perplexity's chat; native tool
   calls on it (D3).
2. **3b.** The Anthropic Messages backend through the conformance suite, with its cache placement
   and pricing (lion1 ADR-0028 C1, C2, D1, D2). It is offered only from this sub-step on.
3. **3c.** The MCP server over the runtime's handlers (D6), then the MCP client, then the Claude
   Code and Codex backends restored; the Gemini and pi command-line backends are not offered
   (Amendment 2).
4. **3d.** The tools: the function tool descriptor and the built-in tool provider (ADR-0011,
   ADR-0013) with lion1's coding tools, and the web tools (lion1 ADR-0023) with the search providers.
5. **3e.** Google's API, OpenAI's Responses API, the lattice engine where 3a's backend does not
   serve it, the AG2 bridge and the memory adapters.

Each is a series of changes. None merges before this record is signed, and each backend passes the
conformance suite before it merges.

### D8: the held lion1 records leave with their sub-step

Each record held under `docs/lion1-adr/` for step 3 leaves the folder in the change that completes
the sub-step restating it, and the folder's test is updated in that change: ADR-0028 with 3b,
ADR-0009 with 3c, ADR-0011 and ADR-0023 with 3d. This record is the restatement; where it adopts a
lion1 decision it says so by claim or decision number, and what it does not adopt is under
Alternatives considered. lion1 ADR-0010 stays for step 5, with which it became
[ADR-0160](ADR-0160-delegation-between-actors.md). A lion1 record is always cited as
"lion1 ADR-NNNN", since its numbers name other records here.

### D9: where each item ADR-0147 D5 names lands

One row per design record and per integration that D5 names, and the lion1 records this step
holds. A row that names no sub-step is a deferral, and a deferral is a departure from D5 that says
so.

Design records:

| record | lands in | as |
|---|---|---|
| ADR-0027 endpoint resolution | 3a | one resolver from a provider and model name to a backend, failing closed on a name it does not hold; the `iModel` facade and the `APICalling` event are 1.x types and are not carried |
| ADR-0028 validated adapter catalog | 3a | the catalog of backends is validated whole when it is built, its keys canonical; a fallback to a compatible endpoint for an unlisted model is explicit |
| ADR-0029 request admission, deadline and resilience | 3a | a deadline per call and D2's retry rules; admission across calls is the host's |
| ADR-0030 agentic adapter boundary | 3c | subprocess framing, results and errors in one shape, and teardown that kills and reaps the child; its conformance suite is D4 |
| ADR-0140 provider discovery | 3a | explicit composition, which its D1 already decides for 2.0, and its context-window metadata as the default view budget's source |
| ADR-0048 and ADR-0134 external hooks | 3c | narrowed by ADR-0147 D8 to the tool calls that remain, and none does: every tool call of a command-line agent arrives over MCP and passes the runtime's own hooks (ADR-0152). The hook renderers for each program are not ported. This follows D8's narrowing and is named here so it is not read as an omission |
| ADR-0127 prompt-cache placement | 3a, 3b | inside the backend only (ADR-0147 D9): the head sent as system so a prefix cache holds (3a), and the Messages backend's explicit marks, pin and single lifetime (3b) |
| ADR-0130 per-request input ceiling | 3a | a body over the model's input ceiling is refused before any request, with none counted; the runtime's view budget and fold manage context below it (ADR-0150, ADR-0154) |
| ADR-0137 failed rounds and the output limit | 3a | a model's own output ceiling, where the catalog names one, is the limit sent; 32,768 tokens is the default only where the catalog names none and the provider accepts it, as ADR-0137 D1 assumes for its models; one conformance case runs a model whose ceiling is lower; a turn cut at the limit reads `length` on its envelope; its rounds rule (D2) and empty-reply rule (D4) are checked against the runtime's handling of a malformed turn in 3a, and a difference is decided in that change with a test |
| ADR-0132 batched LNDL rounds | runtime | already the runtime's: a turn is one program with any number of commands (ADR-0151, ADR-0155); its spend report (D3) is the envelope |
| ADR-0011 function tool descriptor | 3d | a function or pydantic model becomes a runtime handler with a spec; the `Tool` descriptor and `ActionManager` are not carried |
| ADR-0013 built-in tool provider | 3d | its tools as handlers, each off until the application turns it on by name (ADR-0147 D8), offered over MCP to command-line agents |
| ADR-0112 MCP tool naming | 3c | tools from an MCP server register as `mcp__{server}__{tool}`, and a registration is complete or fails |
| ADR-0126 credentials and account budgets | 3a | the credential provider (D5); budgets and accounts are the host's, as D5 of ADR-0147 says |
| ADR-0142 child credential isolation | 3c | a command-line child gets its own login and nothing else (D6) |
| ADR-0133 admission of command-line agents | 3c | a seam the host fills; none by default (D5) |

Integrations:

| integration | lands in | as |
|---|---|---|
| OpenAI chat completions, OpenRouter, Ollama, local OpenAI-compatible servers, DeepSeek, Groq, NVIDIA NIM, Perplexity chat | 3a | the OpenAI-compatible backend, one per base URL, each passing the conformance suite |
| OpenAI Responses API | 3e | its own backend |
| Anthropic Messages | 3b | restored from lion1 |
| Google Gemini API | 3e | its own backend, written onto the contract from lionagi's adapter |
| the lattice engine (chat) | 3a or 3e | the OpenAI-compatible backend if it passes the suite there, else its own backend in 3e; adapter selection is a backend option |
| Claude Code, Codex | 3c | restored from lion1, under D6 |
| Gemini CLI, pi | deferred | a departure from D5: neither program can run with its own tools off and the turn's MCP server on (Amendment 2); each returns in a change that passes that amendment's two measurements, written onto the contract from lionagi's adapters, under D6 |
| embeddings, audio, images, batch endpoints | deferred | a departure from D5: the runtime's backend turns a view into text and no step of ADR-0147 D6 consumes these; each returns as a handler through its own record when a use for it is named |
| search and web: SearXNG, Brave, Tavily, Jina, Exa, Firecrawl, Perplexity search | 3d | search providers of the web tools (lion1 ADR-0023), each refusing an argument it does not document |
| the MCP client | 3c | tools from MCP servers as handlers (ADR-0112) |
| the AG2 bridge | 3e | an AG2 agent or group chat offered as a handler |
| memory adapters: Postgres, ruvector | 3e | outside the core package (ADR-0147 D2): Postgres as a store-protocol adapter, ruvector's memory as a handler (ADR-0147 D3) |
| rate limiting | 3a | the backend's response to the provider's limits: `Retry-After`, backoff, the limits kept on the envelope, and an optional cap on a backend's calls in flight in one process; a limit across processes or agents is the host's, which is what ADR-0147 Appendix A's rate-limit row means |
| retries and resilience | 3a | D2's rules |
| telemetry | 3a | the envelope per call, written through the store and emitted on the bus; an exporter is a bus subscriber outside the core |
| the tool and function-calling surface | 3d | the ADR-0011 and ADR-0013 rows above |
| structured output | runtime, then 4 and 5 | the runtime already validates a run's output against the job's `emits` spec, on every backend (ADR-0150); a provider's own structured-output mode is not used, since it would make the output's validation depend on one provider (ADR-0147 D9); the `response_format` of `operate` and `parse` lands with them in steps 4 and 5 |
| the message types users construct | 4 | `Instruction`, `System`, `AssistantResponse`, `ActionRequest` and `ActionResponse` map onto the runtime's record entries and view in the `Branch` layer (ADR-0158 D3); no backend sees them |

The lion1 records held for this step:

| record | lands in | as |
|---|---|---|
| lion1 ADR-0009 backends | 3a, 3b, 3c | its C1 to C5 and C7 as D2 and D6, except C1's ban on tool schemas (D3); its C6 hook gate not ported (D6) |
| lion1 ADR-0028 Messages backend and accounts | 3b | its C1, C2, D1 and D2; its accounts and ledger (C3, C4, D3 to D5) are the host's (D5) |
| lion1 ADR-0011 the box and the coding tools | 3d | the coding tools over a tree, an edit landing once, merged into the built-in tool provider; the box is the host's sandbox (ADR-0147 D8 and Appendix A) and is not ported; the finish gate is not ported (Alternatives) |
| lion1 ADR-0023 the web tools | 3d | whole: two read-only commands bound only when asked for, fetched text marked as material to read, every failure readable and holding no key, an undocumented argument refused, a fetch refused unless every hop resolves to a public address and dialed at the address checked, one deadline and a bounded body per request |

## Consequences

- lionagi 2 reaches every provider 1.x reaches for chat, through fewer backends: most providers are
  one OpenAI-compatible backend with a different base URL.
- The provider code that ships is the code already written on the runtime's contract, and the 1.x
  provider layer stays in 1.x.
- Moving a profile between a hosted provider, a command-line agent and a local model is a change to
  its backend, and the conformance suite is the evidence that the profile still behaves the same.
- Users of embeddings, audio, images or batch calls through lionagi stay on 1.x until a record
  brings them back.
- A command-line agent can do only what the runtime's handlers offer it, so a program whose tools
  cannot be turned off is not available as a backend.

## Alternatives considered

- **Port lionagi's provider layer as code.** It covers the most providers at once, but brings the 1.x
  types into lionagi 2 or rewrites each adapter onto the runtime's contract anyway, and the backends
  already written on that contract would be thrown away.
- **Write a new backend layer with both as reference.** It discards two tested layers.
- **Keep lion1 ADR-0009 C1's ban on tool schemas for every profile.** ADR-0147 D8 lets a profile use
  its provider's native tool calling; D3 keeps the ban for every backend not built for it.
- **Refuse a native call beside text under native calling too, as ADR-0151 C4 does.** Hosted models
  commonly answer with text and a call together, some providers far more often than others, so the
  refusal would be the common case on one provider and rare on another: a behavior that depends on
  the provider (ADR-0147 D9). ADR-0151 C4 refused so that nothing would run on a message read by
  halves; reading the text and the calls as one turn reads it whole.
- **Put the choice of form on the runtime's `Profile`.** The runtime would then have to hand the
  specs to the backend, a second backend signature beside the one every backend has (D2); building
  the backend with them keeps the runtime unchanged and still checks every call against the
  profile.
- **Serve the handlers on a socket any local process can reach, or bind it by process id.** A file or
  shell handler acts with the process's authority, so an unbound server is a path around the
  profile; a process id can be reused and says nothing about which turn a call belongs to.
- **Tell the child apart from another process of the same user by the peer's credentials.** The
  peer's user is the same, and its process id would have to be checked against a bridge the
  program starts after the backend has handed over the configuration, which the backend cannot
  know in advance; a check that races the program's own start proves nothing about which process
  it saw. Same-user isolation is the host's (D6).
- **Gate a command-line agent's own tools through its pre-tool hook, as lion1 ADR-0009 C6 did.** It
  depends on a feature of each program, measured to fail on one of them (lion1 ADR-0009 S30), and a
  built-in tool acts outside the record either way; D6 turns those tools off instead.
- **Port lion1 ADR-0011's finish gate, which accepts a finish only after something ran against the
  change.** It decides when a coding run may end, which is a rule for the operations of step 5, not
  for a backend or a tool; step 5 may bring it back by its own record.
- **Restore the checkpoint modules.** They read and write khive and the harness's instruments.
