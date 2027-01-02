# ADR-0167: The command line and the MCP server are packages of their own, over one module of the library

- **Status**: Proposed
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: apps
- **Date**: 2027-01-02
- **Relations**: changes D5 of [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); builds on
  [ADR-0156](../005-run/ADR-0156-the-chat-loop-the-restore-and-the-flow-driver.md)

## Context

2.0 had no way to run an agent but a Python program. The maintainer asked on 2027-01-02 for a command line and an MCP server, in `apps/cli` and
`apps/mcp`, that are installed as `lionagi[cli, mcp]`, and left open where the part that both need goes. That part is the project's own choice, and so are
the commands and the tools below.

## Decision

### D1: two packages, released with the library and with its version

`lionagi-cli` and `lionagi-mcp` are in `apps/cli` and `apps/mcp`. They need nothing but lionagi. Each names exactly the version of lionagi it was built with, and the
extras `cli` and `mcp` of lionagi name exactly that version of them, because they use modules that may change in any release. This was asked for, but for the
exact version.

What it costs: a fix to one of them is a release of all three. The library is uploaded last, so that its extras never name a package that is not there.

- **Violated when**: a version of lionagi has an extra that installs another version of a package of `apps/`, or one of them needs a package that lionagi does not.
- **Tests**: `tests/test_dependencies.py`.

### D2: what both need is `lionagi.project`

A `Project` is a directory. Its files are in `.lionagi` there, or in lionagi's home when there is no such folder: `profiles.toml`, `flows.toml`
(ADR-0156 D5) and `runs.db`, a `SqliteStore` that is made at the first run. The files are read at each call.

A `[profile.<name>]` has a `description`, a `model`, a `system`, `tools`, the `options` of `iModel` and the `bounds` of a run. An unknown key is refused, because a
misspelled one would otherwise be a setting that silently does nothing. A profile has the tools it names and no others. They work in the directory of the
project, and `bash` has the rights of the process. Without tools a run is one plain request.

`run`, `chat` and `flow` start work, and `runs` and `result` read what was done. `runs` leaves the steps of a flow out: they are in the result of the flow. Profiles
that describe the same model share one `iModel`, so its `concurrency_limit` holds over runs at the same time.

Only what both programs need is here. Arguments of a command line, what a terminal shows and the protocol are in their packages.

- **Violated when**: one of the two packages reads a file of a project itself, or a run started by one cannot be read by the other.
- **Tests**: `tests/apps/test_project.py`.

### D3: `lion` is a command that ends with its run

Its commands are `run`, `chat`, `flow`, `profiles`, `runs` and `show`. There is no server and no daemon behind it. The answer is on standard output and
everything else on standard error. It ends with 0 when the run succeeded, 1 when it did not, and 130 after an interrupt.

It is not named `li`, which is the command of 1.x with other commands and other files. On a machine that has both, a script
that calls one never starts the other.

`chat --resume` opens a new run that replays the earlier one (ADR-0156 D3). What the conversation already held is not written a second time.

- **Violated when**: something other than the answer is on standard output of `run`, or a run that failed ends with 0.
- **Tests**: `tests/apps/test_cli.py`.

### D4: `lionagi-mcp` runs what it is asked for in its own process

It speaks the Model Context Protocol over standard input and output, in the revisions 2025-06-18, 2025-03-26 and 2024-11-05. Its tools are `profiles`, `run`,
`flow`, `result`, `runs` and `cancel`. A call waits 30 seconds for a run unless it says otherwise, which is less than the 60 after which clients built on the
official SDKs give up by default. The run goes on after that, and `result` reads it.

A client that closes the input ends the server, and a run that is under way is cancelled and its row closed. A run that should outlive the client is
started with `lion`.

It has no list of who may call it: who can start the process has its rights already.

- **Violated when**: a line on standard output is no message of the protocol, or a run stays open in the store after the server ended by itself or by a
  `SIGTERM`.
- **Tests**: `tests/apps/test_mcp.py`.

## Alternatives considered

- **The MCP server calls the command line.** Every run would be a process of its own, and the server would read its outcome from text. lion1 did this, and
  its server had over a hundred lines that only watched the pipes of its children. It would also install the command line with the server.
- **The command line calls the MCP server.** A run of one question would start a server and speak a protocol to it.
- **A third package for the shared part.** It would hold one module of some 300 lines that needs nothing but lionagi, and a program of a user's own has
  the same use for it. The cost of putting it in the library is one more public module.
- **Both programs in the library itself.** Every install would have a command and a server that most programs do not use. The maintainer asked for
  packages.
- **The official MCP SDK for the server.** It brings a web server and its packages for what are four methods over two pipes. The cost is that a new
  revision of the protocol is ours to add.
