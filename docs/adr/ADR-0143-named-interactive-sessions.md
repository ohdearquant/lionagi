# ADR-0143: Named interactive sessions

- **Status**: Accepted (2026-12-04, #5331)
- **Kind**: Aspirational
- **Implementation-status**: implemented: D1-D8 (#5331), and D6's SIGKILL to group members that
  outlived the program (#5342); the provider programs themselves were not started by its tests
  (see Notes)
- **Area**: cli-orchestration
- **Date**: 2026-12-03
- **Origin**: #5292
- **Relations**: extends ADR-0133 (an interactive session holds an account slot for as long as it
  lives); uses ADR-0126's account routing to choose the session's credential; adds one table to
  the state store without a schema version change (D1)

## Context

lionagi starts Claude Code and Codex as non-interactive children (`li agent`), admitted under the
machine-wide cap and the per-account concurrency cap of ADR-0133, and recorded in the state store
where `li monitor` shows them. Someone who wants to work with either program directly, in a
terminal, starts it by hand. That session is invisible to `li monitor`, does not count against its
account's cap, so `li agent` can oversubscribe the account beside it, and its conversation is found
again only by whoever remembers the provider's id for it.

This record gives such a session a name. lionagi starts the provider's own interactive program in
the caller's terminal under that name, records it where the machine's other agent work is
recorded, holds an account slot for it, and can end it or resume its conversation by name, on the
same account or another one.

## Decision

### D1: One table in the state store, at schema version 11

The state store gains the table `interactive_sessions`, one row per named session. A resume reuses
the row and counts its launches. The row holds the name, the profile, provider, model and effort it
was started with, the account name, the Codex home for a Codex session, the provider's
conversation id, the working directory, the terminal, the launcher's and the program's process ids
with their start times, the start and end times, why it ended (`exited`, `ended`, `found_dead` or
`failed_to_start`), the program's exit code, and every account move a resume made. Two partial
unique indexes allow one live session per name and one per terminal; an ended row does not hold
either.

The schema version stays 11. The version number changes when a build at the earlier number would
misread, refuse or damage the store. A table or a nullable column that such a build neither reads
nor writes stays under the number: a writable open adds it, and a reader that finds none answers
that there is no record. So a reader that opens without creating tables (a read-only open, or the
compatibility open) and finds no table answers that there are no interactive sessions: a list is
empty and `show` answers not found, never an error.

The row also holds `login`, how the session signed in and never a credential: `account`, `home` (a
Codex home the profile chose), `stored` (the login kept in the machine's own Codex home) or
`env:NAME[,NAME]`, the variables Codex could sign in with. It is a nullable column added after
version 11 was released, under the rule above. A writable open adds it inside the transaction that
holds the store's migration lock, so of two processes opening at once the second finds it there; a
read-only or compatibility open never adds it. It is null on a row written before
it, on a row such a build writes, on a Claude Code session without an account, and where Codex's
configuration could not be read.

### D2: Start

`li session start NAME -a PROFILE [--account ACCOUNT] [--cwd DIR]` reads the provider, model,
effort and account from the agent profile. Only the `claude_code` and `codex` providers have an
interactive program, and any other refuses. The account is resolved as `li agent` resolves it, and
`--account` overrides the profile's. lionagi takes the account slot (D3), records the row, and runs
the program in the caller's terminal in the foreground until it exits, then records the exit code.
A program ended by signal N is recorded with the code -N and `li session start` exits with
128 + N, as a shell reports a job. No first prompt is passed; the person types it.

Claude Code is started with a conversation id lionagi chooses (`--session-id`), so the row has it
before the program runs. Codex chooses its own: lionagi takes it from the rollout file Codex writes
under its home, as the one rollout written since the start, in the session's working directory,
that no other session has claimed, and records nothing while more than one could be it.

A start refuses, and records nothing, when the name is not a short lowercase identifier, the name
or the terminal already has a live session, the terminal is not a terminal, or the program cannot
be found. While the program runs, the launcher ignores the terminal's interrupt and quit signals,
which reach the program directly, so that Ctrl+C in the session does not end the record of it.

### D3: The account slot is held for the session's life

A session takes an account slot through the same admission as a child agent (ADR-0133), as light
work, without waiting. A start that cannot take the slot refuses with the account's cap in the
message and records nothing. The slot names the launcher and the program, so it is held while
either is alive; it is released when the program exits and the launcher records the end, and
ADR-0133's cleanup frees it when both processes are gone without that.

### D4: Liveness is judged on every read

No process watches a session from outside. Every read (`list`, `show`, `li monitor`, and `end`)
judges each live row from the recorded process ids and their start times, so a reused pid is never
taken for the program. The row is live while the program is alive, or while it cannot be checked
(its pid exists but its start time cannot be read, as with another user's process); starting or
ending while only the launcher is alive; and dead when neither is. A row that cannot be checked
keeps its name and terminal until `end` closes it (D6). A read that can
write closes a dead row at that read: `ended_at` is the read's time and the reason is
`found_dead`. A read that cannot write, the machine channel's read-only open among them, reports
the row the same way and marks the end as not recorded.

Before the store write that records the program's pid, which can wait on a lock, the launcher
writes the pid, its start time and the launcher's process group to
`LIONAGI_HOME/sessions/<row id>/launch.json`, in a directory only its user can open, as one
write renamed into place. A read that finds the launcher gone and no pid recorded takes the pid
from that file when it is the program of the row's current launch: alive with the start time in
the file, started no earlier than the row, and in the launcher's process group. The row is then
live, with that pid recorded, and `end` re-checks its start time as for any row; otherwise the
row is closed as found dead. The file is removed when the launcher records the end, when a read
takes its pid, and when the row is found dead. A launcher killed between the program's start and
that rename still leaves a program no read can find.

### D5: Resume

`li session resume NAME [--account ACCOUNT]` relaunches an ended session's conversation in the
caller's terminal, in the session's working directory, on the account it last ran on unless
`--account` names another. A move to another account is appended to the row's account history
with its time. Every resume sends the conversation's earlier turns to the provider under the
credential of the account it runs on, so a move to another account hands those turns to that
account. A resume refuses while the session is live, when its first launch never recorded
the program as started (it failed to start, or its launcher was gone before the program's pid
was recorded; a Claude Code row holds the conversation id chosen before that launch, and nothing
shows a conversation behind it), when no conversation id was recorded, and when the working directory no longer
exists. Its exit status is reported as a start's is. A Codex resume also refuses when the account's
Codex home is not the one that wrote the conversation, because Codex finds a conversation only in
the home that wrote it.

Without an account, a Codex resume signs in as the row's `login` says. A session that signed in with
a variable is handed that variable again, and the resume refuses and names it when it is not set. A
login variable set since the start is not handed on. A resume also refuses when the Codex
configuration now selects another login. A row with no recorded login resumes on the login stored in
its Codex home, and a warning names the login variables left out.

### D6: End

`li session end NAME` sends SIGTERM to the program, and SIGKILL after five seconds if it is still
running. Each signal goes to the program's whole process group only when that group is provably
the session's own, led by the program itself or by the recorded launcher whose start time
matches the record, and is not the caller's group; otherwise, as when a script or a supervisor
started the launcher inside its own group, the program alone is signalled. The group is judged
once, before SIGTERM, and its members are read then, each with its start time. The five seconds
run while the program or any of those members is still in the group, and SIGKILL then goes to
the group while one of them is still in it, so a member that outlived SIGTERM is killed even when
SIGTERM ended the program or the launcher that led the group. It signals only a process whose
start time matches the record. The end is recorded with the reason `ended`. Ending a session that
has already ended reports how it ended and signals nothing. Ending a session whose program has
exited while its launcher is still recording that closes the record with the reason `exited`,
which the launcher would write, and signals nothing. Ending a session whose program cannot be
checked closes its record without any signal and answers `closed_unchecked`, so the name and
the terminal are free again; whoever can see that process stops it by hand if it still runs. A
program that was sent SIGTERM and then cannot be checked gets the same answer, without SIGKILL,
because nothing confirmed that it stopped.

### D7: Surfaces

The command line has all five commands. The machine channel and the MCP server offer `list`,
`show` and `end`. Start and resume are command-line only, because each runs an interactive
program in the caller's terminal for the life of the session, and neither the machine channel nor
the MCP server has a terminal to give it. `li monitor` adds a line naming the live sessions under
its table, and its machine result gains `interactive_sessions`. Studio is told of the table; it
gets no screen for it in this record. The table's later column, `login`, is read by no screen, and
`show` does not print it.

### D8: Credentials and hooks

The row records the account's name and never its credential. The credential reaches the program
only in its environment, as it reaches a child agent. As for a child agent, that environment holds
no other credential, no Studio credential and no state-store setting. The variables that carry an agent's own
admission are removed from that environment, so an agent started from inside the session is
admitted on its own account and not taken for the session. Hooks the provider is configured with
run as they do in a session started by hand; lionagi gives them no path of its own.

## Consequences

- A session started with `li session start` counts against its account's cap, so `li agent`
  stops oversubscribing an account that someone is using interactively.
- `li monitor` and its machine result show interactive sessions beside the rest of the machine's
  agent work.
- A session started by hand, outside `li session`, is still invisible; this record does not look
  for them.
- A crashed launcher leaves a row that stays live until the program has also gone and some read
  finds it; nothing ends it sooner.
- A Codex session whose rollout cannot be told apart from another one started at the same time
  in the same directory has no recorded conversation id, so it cannot be resumed by name.

## Tests

- The slot is held while the program runs, released when it exits, and released when the
  launcher is killed and the program then exits, with the row found dead at the next read.
- A read that can write closes a dead row with its own time; a read-only read reports it without
  writing.
- A launcher killed after it wrote the launch file and before it recorded the pid leaves a
  program that `end` stops. A launch file is not taken when its pid is dead, carries another
  start time, started before the row, is in another process group, or was written for another
  launch; the row is then found dead and the process is left alone. The file is gone once the
  launcher records the end.
- A store at version 11 without the table answers an empty list and not found, through a
  read-only open and through the compatibility open, and neither creates the table.
- The account's token appears in the program's environment and nowhere in the stored row or the
  program's arguments.
- An end does not signal a process whose start time differs from the record.
- An end of a session whose program cannot be checked closes the record, signals nothing and
  answers `closed_unchecked`; one whose program cannot be checked after SIGTERM answers the same.
- An end of a session whose program has exited records `exited` and signals nothing.
- A resume of a session whose first launch never recorded its program as started refuses.
- A program ended by a signal is recorded as -N and reported as 128 + N.
- A Codex session started with a login variable is handed it again on resume; with the variable
  unset, or with a configuration that now selects another login, the resume starts nothing. One
  started on an account, on a chosen home or on the stored login is handed no login variable. The
  variable's value is nowhere in the store.
- A store without the `login` column gains it once when several writers open it at the same time. A
  read-only open and a compatibility open read its sessions and do not add the column. A session
  with no recorded login resumes on the stored one, and the warning says which variables were left
  out.
- A Codex resume across homes refuses, and a conversation another session has claimed is not
  taken again.
- The machine channel refuses start and resume as unavailable, and the MCP catalog lists them as
  absent with the reason.

## Alternatives considered

- **A new schema version for the table, or for its later column.** Every reader would have to
  accept a version change for something only this feature reads, and a build at version 11 would
  refuse a store it can use.
- **Starting sessions from the MCP server.** The server has no terminal to give an interactive
  program, and a session started without one would not be interactive.
- **A watcher process per session.** Judging liveness at each read needs no process to keep alive
  and cannot report a session as live after its watcher dies.
- **Resuming a Codex conversation from another home by copying its files.** Codex owns that
  layout, and a copy would leave two homes holding one conversation.

## Notes

The tests start a stand-in program that records its arguments and environment. The arguments
lionagi passes to the real programs (`--session-id` and `--resume` for Claude Code, `-m` and
`resume` with the recorded id for Codex) have not been run against them, and in particular it is
unverified which of the two ids in a Codex rollout's first record `codex resume` accepts; lionagi
records the session id and falls back to the rollout id.

This record once said the table would move to version 12 if a release shipped version 11 without it.
That is answered: version 11 was released with the table.
