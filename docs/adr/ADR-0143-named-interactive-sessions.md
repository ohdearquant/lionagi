# ADR-0143: Named interactive sessions

- **Status**: Proposed
- **Kind**: Aspirational
- **Implementation-status**: implemented (D1-D10) in the change that proposes this record; the
  provider programs themselves were not started by its tests (see Notes)
- **Area**: cli-orchestration
- **Date**: 2026-12-03
- **Origin**: #5292, #5291
- **Relations**: extends ADR-0133 (an interactive session holds an account slot for as long as it
  lives); uses ADR-0126's account routing to choose the session's credential; adds three tables to
  the state store without a schema version change (D1, D9, D10)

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

A session that works beside others also learns of a message for it only when it looks, and a
session that runs for hours keeps its working state in notes it must find again after its
context is cut. This record lets lionagi wake a named session when its messages arrive (D9) and
keeps one versioned note per session (D10).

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

The schema version stays 11, because every writable open of the store creates missing tables. For
a short time version 11 names two shapes on the development branch, with and without this table;
that is allowed only because 11 has not been released, and an 11 build without the table model is
unaffected by the table being there, since nothing it runs reads or writes it. A reader that opens
without creating tables (a read-only open, or the compatibility open) and finds no table answers
that there are no interactive sessions: a list is empty and `show` answers not found, never an
error.

### D2: Start

`li session start NAME -a PROFILE [--account ACCOUNT] [--cwd DIR]` reads the provider, model,
effort and account from the agent profile. Only the `claude_code` and `codex` providers have an
interactive program, and any other refuses. The account is resolved as `li agent` resolves it, and
`--account` overrides the profile's. lionagi takes the account slot (D3), records the row, and runs
the program in the caller's terminal in the foreground until it exits, then records the exit code.
No first prompt is passed; the person types it.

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

### D5: Resume

`li session resume NAME [--account ACCOUNT]` relaunches an ended session's conversation in the
caller's terminal, in the session's working directory, on the account it last ran on unless
`--account` names another. A move to another account is appended to the row's account history
with its time. A resume refuses while the session is live, when no conversation id was recorded,
and when the working directory no longer exists. A Codex resume also refuses when the account's
Codex home is not the one that wrote the conversation, because Codex finds a conversation only in
the home that wrote it.

### D6: End

`li session end NAME` sends SIGTERM to the program, to its process group when that is not the
caller's, and SIGKILL after five seconds if it is still running. It signals only a process whose
start time matches the record. The end is recorded with the reason `ended`. Ending a session that
has already ended reports how it ended and signals nothing. Ending a session whose program cannot
be checked closes its record without any signal and answers `closed_unchecked`, so the name and
the terminal are free again; whoever can see that process stops it by hand if it still runs.

### D7: Surfaces

The command line has all seven commands. The machine channel and the MCP server offer `list`,
`show` and `end`. Start and resume are command-line only, because each runs an interactive
program in the caller's terminal for the life of the session, and neither the machine channel nor
the MCP server has a terminal to give it. Watch (D9) is command-line only because each pass runs
the read and delivery commands its caller gives it, and note (D10) because it prints and replaces
free text, which has no form in a machine result in this version. The machine channel refuses
these four as unavailable and the MCP catalog lists them as absent, each with its reason.
`li monitor` adds a line naming the live sessions under
its table, and its machine result gains `interactive_sessions`. Studio is told of the table; it
gets no screen for it in this record.

### D8: Credentials and hooks

The row records the account's name and never its credential. The credential reaches the program
only in its environment, as it reaches a child agent. The variables that carry an agent's own
admission are removed from that environment, so an agent started from inside the session is
admitted on its own account and not taken for the session. Hooks the provider is configured with
run as they do in a session started by hand; lionagi gives them no path of its own.

### D9: Watch

`li session watch NAME --source SOURCE [--deliver COMMAND]` wakes a live session when messages
arrive for it. The source is a team member's inbox, `team:TEAM/MEMBER`, whose messages addressed
to the member or to the whole team are read from the team file under its shared lock; or
`command` with `--read COMMAND`, a command that prints one JSON message per line, oldest first,
each with a string `id` and `at` and optionally `from` and `subject`. The watch never marks a
message read, so the session's own `li team receive` still sees every one, and a message the
session has already read is passed over without a wake.

A pass that finds new unread messages hands the session one wake for all of them, on the stdin of
the delivery command, which may name the session's `{session}`, `{tty}`, `{pid}` and
`{provider_session_id}`; without a delivery command the wake is printed. The wake reaches the
session as typed input, so it never carries a message's body. By default it gives the number of
new messages and each one's id and sender, and `--template` may add the subject or the time and
nothing else. Every field a message's author controls is cut to its first line, stripped of
Unicode Cc, Cf, Zl and Zp characters and capped at 80 characters before it is typed.

The read and delivery commands are split like a shell line and run without a shell, and each may
run for `--timeout` seconds, 30 by default, before its pass fails. A pass whose read fails, or
whose delivery exits nonzero, runs out of time or is not found, records why as the watch's last
error and moves nothing; `--once` then exits 1, and a running watch reports it and tries again at
its next pass.

The watch's cursor moves only after a delivery exits 0. Before delivering, a pass records what it
is about to deliver. When the next pass finds that record, because the delivery failed or the
pass died before committing it, it delivers the same messages again, marked `(repeat)`, with any
that arrived since. A message is never dropped and may be delivered twice: exactly-once delivery
through an outside command is not claimed.

Every pass, `--once` included, records a heartbeat: its time, its result (`delivered`, `idle`,
`deferred`, `not_live` or `failed`) and how many messages it delivered. `li monitor` shows it
beside the session, and its machine result carries it. `--min-interval` keeps wakes at least that
many seconds apart, a failed delivery counted as a wake, so a broken delivery command is not
retried at every pass; the last wake's time is stored, so the interval holds across `--once`
runs, and a pass inside it is `deferred`. A pass on a session that is not live delivers nothing
and records `not_live`; a running watch whose session has ended keeps polling and delivers
nothing until a session of that name is live again.

One process watches a session from one source at a time. The watch is held by the process's pid
and start time; a second watcher is refused with the holder's pid, and a watch whose holder has
gone is taken over. Without `--once` the watch passes every `--poll` seconds, 5 by default, and
holds the watch until it stops; with `--once` it holds it for one pass, the form `li schedule`
runs. A command source is stored under a digest of its argv, never the command's text. The
watches live in the table `interactive_session_watches`, created as D1's table is, and a store
without it has no watches.

### D10: Loop note

`li session note NAME` prints the newest version of a session's note, and `--set FILE`, or `-`
for stdin, writes the next version; earlier versions are kept. With `--expected-version N` a
write is refused unless the note is at version N, 0 before the first. Two writers that read the
same version cannot both write the next one: the second is refused whether or not it named a
version. The notes live in the table `interactive_session_notes`, created as D1's table is.

Watches and notes are kept by the session's name, so they outlive the session, and a later
session started under the same name takes them over.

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
- A session can be woken when a message arrives for it instead of polling its inbox, and the
  wake cannot carry a message's body or control characters into the session's input.
- After a failed delivery or a crash between delivery and commit, a session may be woken twice
  for the same messages; the second wake says so.
- A watcher that dies holds nothing once its process is gone, and the next watcher takes over at
  the cursor it left.

## Tests

- The slot is held while the program runs, released when it exits, and released when the
  launcher is killed and the program then exits, with the row found dead at the next read.
- A read that can write closes a dead row with its own time; a read-only read reports it without
  writing.
- A store at version 11 without the table answers an empty list and not found, through a
  read-only open and through the compatibility open, and neither creates the table.
- The account's token appears in the program's environment and nowhere in the stored row or the
  program's arguments.
- An end does not signal a process whose start time differs from the record.
- An end of a session whose program cannot be checked closes the record, signals nothing and
  answers `closed_unchecked`.
- A Codex resume across homes refuses, and a conversation another session has claimed is not
  taken again.
- The machine channel refuses start, resume, watch and note as unavailable, and the MCP catalog
  lists them as absent with the reason.
- A wake carries ids and senders and never a body; a newline, an escape and a right-to-left
  override in an author's field are removed, and accented and CJK text passes unchanged.
- A failed or timed-out delivery leaves the cursor, records the error and exits 1 under `--once`,
  and the next pass delivers the same messages marked as a repeat; a pass that dies after
  delivering repeats its messages once.
- `--min-interval` holds across `--once` runs and after a failed delivery: three failing passes
  inside one interval run the delivery command once. A second watcher is refused naming the
  holder, and a dead holder's watch is taken over.
- A message the session has read is passed over without a wake, and none is marked read.
- The store holds a digest of a read command and never its text.
- Of two note writers that read one version, the second is refused.

## Alternatives considered

- **A new schema version for the table.** Every reader would have to accept a version change for
  a table only this feature reads, while version 11 is still unreleased.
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

If a release ships schema version 11 before this record is implemented on the development branch,
the table moves to version 12.
