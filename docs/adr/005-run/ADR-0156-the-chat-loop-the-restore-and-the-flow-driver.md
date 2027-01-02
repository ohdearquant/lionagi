# ADR-0156: The chat loop, the restore and the flow driver

- **Status**: Accepted (2026-12-19, #5809)
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: run
- **Date**: 2026-12-19
- **Relations**: taken over from lion1 by [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); depends on [ADR-0149](ADR-0149-the-run.md),
  [ADR-0150](ADR-0150-the-bounds.md) and [ADR-0154](../007-record/ADR-0154-the-record-the-view-and-the-notes.md)

## Context

Three parts of the runtime stand on top of a run: the loop that keeps one run open as a conversation, the restore that goes on from what a run wrote, and the
driver that runs a file of named steps. The command line and the MCP server
of [ADR-0167](../014-apps/ADR-0167-the-command-line-and-the-mcp-server-are-packages-of-their-own.md) are built on these, and so can a program of your own be.

## Decision

### D1: a conversation is one run that waits

`chat` in `lionagi/runtime/chat.py` runs the actor once. The first message is the input of the run, and each later one is put on the same record, under the name
of who sent it, `console` by default. A turn with no command is the reply, and the run waits for the next message. A turn with commands runs them, and the model
reads the results before it replies.

The other side ends the conversation, with no message or with `/quit`, `/exit` or `/q`. An `OUT{}` of the model is refused, and it is told so. If the
conversation ends before the first message, no run starts and `chat` returns `None`. A `notice` is something the caller knows and the model has to hear. It
reaches the model in the first turn. A conversation has the turns the caller names, else those of its profile, else 200.

`say` is handed each entry of the record once and in order, those of an earlier conversation included, as the run grows and once more when it ends, however it
ends. An actor may have several conversations and other runs at once, and each `say` is handed the entries of its own. What another actor asks of this one
belongs to none of them: it goes to the inbox of the actor, and the run that has the next turn takes it.

- **Violated when**: an entry is said twice or not at all, one of another run is said, or the model ends the conversation.
- **Tests**: `tests/runtime/test_chat.py`.

### D2: a log has one JSON object for each entry

`entry_row` writes an entry and `entry_of` reads it back: its number, name, turn, alias and content, and what a resumed run needs of its `meta`. `load_log` reads
a file of them. A row of another kind is no entry and is skipped, so a program can keep rows of its own in the same file or table.

A row ends at a line feed and at nothing else. A last line that is not JSON is a write that was cut: it is left out and described when the caller asks for that,
and otherwise it raises. A bad line with others after it always raises.

A row is always written. A pydantic model is written as its `model_dump(mode="json")`. What JSON cannot hold, a value that holds itself included, is written as
its text, and what lies deeper than 100 levels as a note that says so. That part reads back as the text.

- **Violated when**: an entry reads back as another one, or a value keeps its row from being written.
- **Tests**: `tests/runtime/test_load_log.py`, `tests/runtime/test_checkpoint.py`.

### D3: a run is restored by replaying what it wrote, and nothing runs again

A run that goes on from another names it in `replays`, with how many of its entries open this run in `replayed`
([ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md) D5), and writes only what is new. `history(run_id)` of a store reads these entries, those of the run
it replays in turn, and so on back, and then its own. A run the store does not have is refused as `not_found`, and one that comes back to itself as `invalid`.

Entries are replayed whole and in order, from number 0. A gap is refused before anything runs, because values, results and directives are found by these
numbers. The values a turn declared are declared again and the view is the one the run had. No command runs a second time. A command that had no result when the
session was cut may have had its effect, so the caller tells the model of it, in a `notice`, and does not run it.

There is no second copy of a run that could disagree with the first. Nothing limits how far back a run reaches.

- **Violated when**: a command of an earlier run is run by a restore, or the restored view differs from the last one.
- **Tests**: `tests/runtime/test_actor_resume.py`, `tests/runtime/test_runstore.py`.

### D4: a checkpoint is made of what it is handed

`take` makes a `Checkpoint` of a session that is not a run of this runtime, such as one of a coding assistant. It gets the source, named values and a view, and
asks no model, store or file. Its id is `<session_id>@<turns>`. The caller says which kinds of values and which reasons there are, and another one is refused. A
later value of a name replaces an earlier one. A value of more than 400 characters is carried by its name, its size and where it can be read, unless its kind is
one the caller wants whole. What is handed in is copied.

- **Violated when**: a take calls something, or a change made afterwards shows in the checkpoint.
- **Tests**: `tests/runtime/test_checkpoint.py`.

### D5: a flow is a file of steps, and each step is a run

The file is `flows.toml` in the directory the caller names, and it is read at every call. `[flow.<name>]` has an array of `step`, each with a `name`, a `profile`,
a template `say` and, for a fanout, `each`. It may have `output`, the step whose output is the flow's (the last by default), `parallel`, how many runs of a fanout
go at once (4 by default), and `items`, how many items a fanout may have (any number by default). A `Flow` made in code is held to the same.

A name in braces in a template is a variable of the call, the `.text` or `.output` of an earlier step or, in a fanout, `item`. `each` is a variable that holds a
list, the output of an earlier fanout, or one field of a step's output, as in `plan.output.items`. The flow is checked whole before anything is written. A key
the file does not have, a name that is nothing, or an `each` that can never be a list refuses it and says what is wrong.

`run_flow` opens a row for the flow and runs the steps in order, each under what the caller's `cast` makes of its profile. The row of a step names the flow, its
place, and the steps it read. A fanout is one run for each item, and its output is the list of theirs, in order. An empty list runs nothing and the flow goes on.
The first step that does not end in success stops the flow. Its row then says `stopped`, with the step, its outcome and the error.

A step whose output a later `each` reads is held to it: a field that is missing, is no list, or has more items than the flow names is refused in the run of that step, so the
model that wrote it is told and can write it again. A text is never read as a list, and a list is never cut, because the flow would then end in success over a
part of its work.

Once the row of a flow is open it is closed at every end. An interrupt that comes while it is opened or closed waits for that, and a second one does not.

How many runs go at once over several flows, and what a day may cost, is for the program to limit.

- **Violated when**: a step runs after one that failed, a row stays open although the store answered, or a list is cut.
- **Tests**: `tests/runtime/test_flow.py`.

## Alternatives considered

- **Resume from a summary of the conversation.** A summary is what a model thinks of the record. The record is there.
- **Run again what a cut session left without a result.** It may have had its effect.
- **Write a flow as a program of [ADR-0155](../003-language/ADR-0155-the-program.md).** A flow is a few named steps in a file, and has no expressions.
- **Give a step everything before it.** A step reads what its template names, so what it read is a fact of its row.

## Amendment 4 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own
choice.

- **A log is read as 2.0 writes it.** The reader also knew rows of before there were directives with numbers, a closed list of reasons, or the rule of one
  `OUT{}` a turn, and it left out what it did not know. No release of 2.0 wrote such a row. One that 2.0 could not have written is an error now. `load_log`
  has no `ran` and no `usage`, which handed on two kinds of rows that lionagi does not write.
- **The reason of a refused turn has left D2.** The entry says that the turn was not read, and nothing read why.
- **Amendments 1 to 3 are in D3 and D5.** Number 1 (2026-12-22) let `each` name a field and brought `items`. Number 2 (2026-12-22) told the step that wrote no
  list. Number 3 (2027-01-01) named the run that is replayed in one place. Their text, and that of the first record, is in the
  [history of this file](https://github.com/ohdearquant/lionagi/commits/main/docs/adr/ADR-0156-the-chat-loop-the-restore-and-the-flow-driver.md).

## Amendment 5 (2027-01-02): runs at once on one actor, and no limit on a fanout that its flow does not name

- **A conversation says and hears its own (D1).** `chat` listened to every run of its actor. With two conversations at once on one actor, each was handed entries of
  the other in place of its own, and a `notice` waited in the inbox of the actor, which the next turn of any run takes. This was a fault. Messages and the notice
  are now put on the record of the conversation. In the same way `run_flow` told each run of a fanout as a run of every item that shared its actor.
- **The turns are those of the profile (D1)** when the caller names none. The 200 of `chat` stood before them.
- **`items` has no number of its own (D5).** A fanout had 64 items at most, and a flow could only name fewer. No failure, request or provider asked for it, and a
  flow over 65 files could not be written. This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What
  it gives up: when a model writes the list and the flow names no `items`, nothing in lionagi bounds how many runs it starts. `parallel` holds how many go at
  once, and the author of the flow, or the program that starts it, names the limit.
