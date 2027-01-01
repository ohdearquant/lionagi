# ADR-0156: The chat loop, the restore and the flow driver

- **Status**: Accepted (2026-12-19, #5809)
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: orchestration
- **Date**: 2026-12-19
- **Relations**: restates, by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) Amendment 1 A7,
  the decisions of lion1's records 0018 (D1, the chat loop), 0019 and 0025 (the restore, and the
  checkpoint's take) and 0026 (D3, the flow file and driver) whose code moved into
  `lionagi.runtime`; depends on [ADR-0149](ADR-0149-the-run.md),
  [ADR-0150](ADR-0150-the-bounds.md) and [ADR-0154](ADR-0154-the-record-the-view-and-the-notes.md)

## Amendment 3 (2027-01-01): a restored run names the run it replays

This changes D3, with the definition of a chain. A run named the run it went on from in `continues`, which has left the code (#6172).
It now names it in `replays`, with how many of its entries open this run in `replayed`
([ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) D5). A restore reads the same entries as before. The change comes from
the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself: two references for one use.

## Amendment 2 (2026-12-22): a step is told when the list a fanout reads is not one

Under Amendment 1 a flow stopped at the fanout step when the field its `each` names held no list. The
model that wrote the field was never told, though its run had ended in success. The likely case is a
plan of one item: `OUT{items: [a, b]}` hands on the list of the two aliases' values, and
`OUT{items: [a]}` the one alias's value, so a plan that works with two items failed with one.

The driver now knows from the flow, before a step runs, which fields of its output a later `each` names,
and sets the run's accept gate ([ADR-0150](ADR-0150-the-bounds.md)) to hold each of them to a list of at
most `items`. A field that is missing, that holds no list, or whose list is over the count is refused.
The model is told which and, for the first two, how to write the list, and its run goes on. Text is still
not a list, whatever it spells, one value is not read as a list of one, and a list over the count is
still never cut. `OUT{}` means what it meant everywhere else.

**Where the flow now stops.** A step that does not write the list within its run's `max_refusals`, by
default three in a row, ends `refused`, and the flow stops at that step. The flow's row closes `stopped`
as before, but names the step that wrote the output, with the outcome `refused` and what the output was
refused for. It used to name the fanout step, with no outcome and the text `each <name> is not a list` or
`each <name> has <n> items, over the flow's <items>`. A caller that matched on either text reads the
refused step instead. Any other step whose run ends refused now carries its reason in the same place.

**What sets the gate.** It is derived from the flow alone, by the `each` of its later steps. A list
handed on by another route gets no gate: a step whose text a later template reads, or a caller that runs
a planner itself and passes its list as a variable, is not told. A variable's list is checked as
Amendment 1 has it, before anything is written.

Two forms of `each` that can never hold a list now refuse the flow before anything is written, naming the
form to use: the whole output of a step without `each`, which is a table of fields, and a field of a
fanout's output, which is a list. Both used to stop the flow at the fanout step, after the earlier steps
had run.

## Amendment 1 (2026-12-22): a fanout over a list a step wrote, and the most items it may have

D5 lets `each` name an earlier step's `.output`. A run's output is a table of named fields, so an
ordinary step's `.output` is never a list, and only an earlier fanout's, the list of its runs' outputs,
could be fanned out over. A step that writes a list for a later one to fan out over had no way to hand
it on.

`each` may now also name one field of an earlier step's output, as `plan.output.items`. The path is
literal and one name deep, the name an identifier as a step's is: no index, no wildcard, no
expression. Any other path refuses the flow before anything is written, as a name that resolves to
nothing does. An output with no such field, or whose field holds no list, stops the flow at the fanout
step, as D5 has it for an output that is not a list (**Amendment 2** refuses it at the step that writes
it, and says so to the model). Text is not a list, whatever it spells: a step
that hands on one alias hands on its text, so a planner writes its list as a literal,
`OUT{items: ["a", "b"]}`.

This makes a list the model wrote reachable, so a flow also holds `items`: the most items any fanout of
it may have, a whole number from 1 to 64, by default 64. 64 is the ceiling
[ADR-0110](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0110-deterministic-manifest-fanout.md) gives a manifest's legs, for the same reason. A
flow may lower it; a higher count refuses the flow. A list over the count is never cut to fit, since
the flow would then close in success over part of its work:

- a variable's list over the count refuses the flow before anything is written, naming the step, the
  list's length and the count;
- an earlier step's list over the count stops the flow at the fanout step, before any of its runs
  opens. The flow's row closes `stopped`, naming the step, the list's length and the count.
  (**Amendment 2**: the list is refused at the step that writes it.)

An empty list runs nothing and the flow goes on, the step's output an empty list.

The count bounds one step. Runs across steps and flows, and a day's cost, stay the host's admission
control.

## Context

Three parts of the runtime moved into lionagi without a record of their own: the loop that keeps one
run open as a conversation, the restore that continues a run from what it wrote, and the driver that
runs a named flow of steps. Their decisions were spread over four lion1 records that otherwise do not
move, because most of what those records decide (a terminal console, a remote box, the submission
commands, the result mail, an MCP server, readers of a coding assistant's transcript) is the host's
or an application's, not the runtime's ([ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D5
and Appendix A).

This record states the decisions the moved code carries, in full, so that nothing in the runtime
depends on a record that is not in this repository. What it does not carry is named under
Consequences.

## Definitions

- **conversation**: one run whose request carries a `wait`, so that a turn with no command hands the
  exchange back to the other side instead of ending the run.
- **log row**: one record entry written as one JSON object, by `entry_row`, and read back by
  `entry_of`.
- **history**: entries handed to a new run in `RunRequest.history`, replayed onto its record before
  its inputs.
- **chain**: a run, the run its `replays` field names, and so on back.
- **checkpoint**: named values and a folded view of a session at a turn, computed from what it is
  handed, with no model call.
- **flow**: a named table of the flow file: ordered steps, the step whose output is the flow's, and a
  fanout width.
- **step**: one run under a named profile, its text a template.
- **fanout**: a step with `each`: one run per item of a list.

## Decision

### D1: A conversation is one run that waits, and every entry is said once, in order

`lionagi/runtime/chat.py::chat` runs the actor once. The first message is the run's input; each later
one reaches the same record as an inbound INPUT from `origin` (`console` by default) through the
actor's inbox. A turn with no command is the reply: the run's `wait` asks for the next message. A turn
with commands runs them, and the model reads their results before it replies.

The other side ends the conversation with no message or with one of `/quit`, `/exit` and `/q`; ended
before the first message, no run starts and `chat` returns `None`, leaving the caller to decide
whether the process exits. The conversation's `accept` refuses every `OUT{}`, telling
the model the other side ends it, and the run's bounds apply to the refusals
([ADR-0150](ADR-0150-the-bounds.md)). A `notice` reaches the model as an inbound INPUT in the first
turn: what the caller knows and the model must hear.

`say` is handed each entry exactly once, in seq order, the replayed history included, as the run
grows: at the run's start, at each turn's start, at each command's request and result, at each wait,
and once more when the run ends, however it ends. The turn budget is 200 unless given.

### D2: A log is one JSON object per entry, and reads back as the history it was

`entry_row` writes an entry as its seq, kind, name, turn, alias, meta and content: a result as its
five fields (spec, ok, value, error, reason), a directive and a program's consumed directives as data,
a value that failed to compute as its error. `entry_of` reads a row back as its entry, the seq as it
was; it keeps the inbound marks, each result's execution fact and its captures, a refused turn's
reason, the directives and a program's values, and returns nothing for a row of another kind (a
usage row, or another application's). A result reason this runtime does not name reads back as none
given, its error text kept. A directive whose operation this runtime does not have is left out, as
the fold would leave it.

`load_log` reads a file of rows. A row ends at a line feed only, so a row holding U+2028 or NEL
stays one row. A last line that is not JSON is a write that was cut: when the caller asks, it is
dropped and described; otherwise, and for a bad line with lines after it, the read raises. A `BOX`
row and the usage rows go to the caller when asked, and are never entries.

Every JSON write of a row or a checkpoint goes through `jsonable` and `row_json`: a pydantic model
as its `model_dump(mode="json")`, whatever that is; anything JSON cannot hold, a key JSON cannot
hold, and a value that holds itself, as its str. The row is always written, and a replay reads that
part back as the str.

### D3: A run restores by replay of its chain, and nothing runs again

The store's `history(run_id)` returns the whole record of a run: the entries it opened with, read from the
run it replays, as many as `replayed` says, and so on back, then its own, each read through `entry_of`. A run the store does not hold refuses the history as `not_found`; a chain that
comes back to a run refuses it as `invalid`. A run opened with `replays` writes only the entries after
the ones it replays, and the chain is the whole of what a later restore needs.

A history replays whole and in order: entries whose seqs are not 0, 1, 2 and on are refused before
anything runs, since a value, a result pointer and a directive each name their entry by seq and a
missing or reordered row would point them at another one.

The replay admits each turn's values in order and the fold lands where it did
([ADR-0154](ADR-0154-the-record-the-view-and-the-notes.md)). No command of a replayed turn runs
again: a command that had no result is the caller's to name to the model, as a `notice` (D1), never a
rerun. The record is the restore; there is no second, written copy of the run to disagree with it.

### D4: A checkpoint is taken from what it is handed, with no model call

`take` builds a checkpoint from a source, named values and a view, and calls nothing: no model, no
store, no file. The checkpoint's id is `<session_id>@<turns>`. Kinds and reasons are lists the
caller hands, a run's by default (`fact` and `posture`; `threshold`, `end` and `manual`); a value or a
reason off its list is refused by name, as is a checkpoint with no actor. Values keep their order, and
a later value of a name stands over an earlier one. A value longer than 400 characters, unless its
kind is one the caller names eager, is carried by name, size and where it loads from. The take keeps
its own copy of everything it is handed. `listed` refuses a checkpoint whose reason or any value's
kind is off the lists it is given, naming the value.

### D5: A flow is a file read at each call, and every step is a run of its own

**Amended by Amendment 1:** `each` may name one field of an earlier step's output, and the flow holds
`items`, the most items a fanout may have. **Amended by Amendment 2:** a step whose output holds no list
where a later `each` reads one is told so in its own run, and an `each` that can never hold a list
refuses the flow.

The flow file is `flows.toml` in the directory the caller names. `[flow.<name>]` holds `output` (the
step whose output is the flow's, by default the last), `parallel` (a fanout's width, a whole number
of 1 or more, by default 4) and its `step` array. Each step holds `name`, `profile` and `say`, and
optionally `each`. A key the file format does not name, a missing or empty field, a step name that is
not an identifier or repeats an earlier one, and an `output` naming no step each refuse the flow,
naming what is wrong. The file is read at every call and never cached.

Before anything is written, `read` resolves every template. A name in braces is a variable given
with the call, an earlier step's `.text` (its run's last text) or `.output` (its declared output, as
JSON), or, in a fanout step, `item`. `each` names a variable holding a JSON list or an earlier step's
`.output`. A name that resolves to nothing refuses the flow, naming the step and the name. `{{` and
`}}` are one brace; a lone brace refuses.

`run_flow` then opens the flow's own row, and runs the steps in order. Each step is one run under
what the caller's `cast` builds from the step's profile, its trigger the flow's id and its step row
naming the flow, its index, its name and the steps its template read. A fanout step runs one such run
per item, `parallel` at once, each named `<step>[k]`, their outputs collected in order. The first
step that ends other than in success, raises, or fans out over an output that is not a list, stops
the flow: no later step opens, and the flow's
row closes `stopped`, naming that step, its outcome and any error. Otherwise it closes with the
output step's output.

Once the store has said it opened the flow's row, the row is closed at every end. An interrupt that
lands in that open or close lets it finish and goes on after it; a second cuts it and says the row
may stay open. A close that fails as the flow ends on an error or an interrupt is noted on that, which
goes on in its place.

## Alternatives considered

- **A summary of the conversation as what resumes.** Rejected: the record is the memory; a summary
  is a model's opinion of it and folds nothing.
- **Rerunning the commands a cut session left without a result.** Rejected: one may have had its
  effect before the session ended. The model is told and asks again (D3).
- **A checkpoint written to a file as what a run restores from.** Rejected: a run replays its chain
  in full, so a folded copy is a second source that can disagree with the first (D3).
- **A model's summary as the checkpoint.** Rejected: unverifiable and unfoldable; a summary is at
  most one declared value (D4).
- **Copying tool calls and their results into the checkpoint.** Rejected: it grows with the session
  and the fold gains nothing; the record keeps them.
- **A flow as an LNDL program** ([ADR-0155](ADR-0155-the-program.md)). Rejected: a flow is a few
  named steps written as a file and read back as rows, with no expressions; a program inside a step
  is the profile's own matter.
- **A step reading every earlier step**, the whole flow as one history. Rejected: a step reads what
  its template names, so the steps it read are a fact of its row, and a fanout's items do not read
  each other.

## Consequences

- The terminal console of lion1's chat, its flags, its editor, its remote box, the chat log's file
  location and its resume commands are not part of the runtime. An application builds them over
  `chat` and `load_log`.
- The commands that submit a run or a flow by name, the result message, and the MCP server over them
  are not carried: they are run infrastructure, which lionagi 2 does not port
  ([ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D5 and Appendix A). An application, or a
  host, calls `run_flow` with its own `cast`.
- The readers that took a checkpoint from a coding assistant's transcript are not carried: `take`
  folds what it is handed, and the host or an adapter hands it.
- A fanout's width bounds one step. Nothing bounds runs across flows, or against a day's cost; that
  is the host's admission control.
- A fanout's length is bounded by the flow's `items`, 64 at most (Amendment 1). As first accepted,
  this record left the length to the host.
- Nothing bounds a chain: a run that restores another replays its whole record. A fold point, after
  which a restored run starts fresh, is not decided here.
- The moved modules' comments cite this repository's records: lion1's 0001 to 0008 by their numbers
  here (ADR-0148 to ADR-0155), 0009 and 0010 as lion1's, the decisions above by this record, and the
  run store by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D2.
