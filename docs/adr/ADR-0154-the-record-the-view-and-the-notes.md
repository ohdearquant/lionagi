# ADR-0154: The record, the view and the notes

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented; lion1 recorded it as operating
- **Area**: messages-context
- **Date**: 2026-09-23
- **Relations**: migrated whole from lion1's record 0007 by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) Amendment 1 A7; depends on [ADR-0149](ADR-0149-the-run.md), [ADR-0153](ADR-0153-the-notification.md)

> **Superseded in part by lionagi ADR-0147 D3.** The runtime keeps no notes. A `note.` alias is an
> ordinary name on the record, so C5 and D7 (a declaration writes the store) no longer hold and S4
> is moot. The note commands, their stores and the first-turn `notes kept:` line are a host's,
> installed by lion1's `hub/notes.py`; C7, C8, D3, D6 and S6 describe those. `Actor.notes_for`,
> `Profile.notes`, `MemoryNoteStore` and lion1's `src/lion1/notes.py` are gone. The record and the view
> stand.

## Context

A run needs one history that is never edited, a view of that history small enough for the model to
hold, and a place where the model keeps what it learns across runs. Each of the three has a cost
when it is missing: a value cut short is re-fetched, a view folded every turn breaks the provider's
cache, and a model with no notes starts every run from nothing. This record fixes the three.

The record belongs to the run ([ADR-0149](ADR-0149-the-run.md)); the notification that reads it each
turn is [ADR-0153](ADR-0153-the-notification.md); the context and note commands are dispatched like
any command ([ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md)). Source: `lionagi/runtime/record.py`, `fold`,
`Context.direct` and the default handlers in `lionagi/runtime/actor.py`, lion1's `src/lion1/notes.py`.

## Definitions

- **record**: the run's append-only history: a sequence of entries of four kinds (C1).
- **entry**: one item on the record, with a sequence number and a name derived from it.
- **view**: what the model sees of the record: every entry in order, some hidden or summarised.
- **directive**: an instruction to the view, stored on the entry that made it: hide, show, or
  summarise named entries.
- **fold**: the pass that applies the directives by date and renders the view.
- **fold event**: the runtime's own hide directive, made when the view crosses `view_budget`.

- **placeholder**: the line a hidden entry renders as: its name and size, with a RESULT's alias and
  Spec or another entry's kind.
- **`view_budget`**: the view size past which the runtime folds by itself (ADR-0150).
- **context commands**: `context.hide(refs)`, `context.show(refs)`, `context.summarize(refs, text)`;
  default handlers of every actor.
- **note**: a value written under a `note.` key that outlives the run, per profile.
- **note store**: the notes' carrier: the store a profile brings, else the actor's rows in the
  graph's store (lion1 ADR-0025 D6), else memory for the actor's lifetime.
- **note commands**: `note.list(prefix)`, `note.find(query)`, `note.get(key)`, `note.delete(key)`,
  `note.read(profile, key)`; default handlers of every actor.

## Assumptions

| #  | statement                                                                                                   | source                                                                                                                  | if false                                        |
| -- | ----------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------- |
| A1 | An append-only view keeps the provider's prefix cache warm; a fold moves the prefix, so traffic saved is not spend saved. | on the bench: cache hit 90.6% through the loop; uncached input 1 to 2k tokens per call; an outside study where a condensed run cost more | C2's event should fold earlier, or never |
| A2 | Hiding an old result behind a placeholder costs no success.                                                | SWE-agent on SWE-bench Verified: raw 53.4% at $1.29, masked 54.8% at $0.61, summarized 53.8% at $0.64 per trajectory (The Complexity Trap, arXiv 2508.21433v2, Table 1, Qwen3-Coder 480B) | the fold event owes a summary, and a model call to write it |
| A3 | One row per profile and key is enough for the note volumes an actor writes.                                | assumption; a 50-instance bench run wrote 6 notes in 952 turns; the carrier was one file per profile until lion1 ADR-0025 D6 | C5's carrier is replaced, the interface kept    |
| A4 | The model curates its own view once a task is long enough to need it. | assumption; 9 context commands in 952 turns of short bench tasks (S3) | the runtime owes a summarizer of its own |

## Claims

### C1: Four kinds, append-only, names are pointers _(enforced: mechanical)_ ^c1

- **Subject**: every record.
- **Violated when**: an entry is changed or removed, a record name or a RESULT alias resolves to a
  different entry over time, or an alias starting with `_` is admitted.

| kind   | who wrote it | what it holds                                   |
| ------ | ------------ | ----------------------------------------------- |
| INPUT | the caller | the job's inputs, and anything queued from elsewhere |
| SYSTEM | the runtime | one notification per turn, and the closure at the end (ADR-0153/C1) |
| TEXT | the model | the raw message, LNDL included |
| RESULT | the runtime | a settled command's value or its failure, under its alias |

Every entry has a monotonic sequence and a name derived from it: `_in3`, `_sys12`, `_m40`, `_r41`. A
RESULT also carries the model's alias, registered once for the run. `get` resolves either name;
names live as long as the record, in view or not. The leading underscore is the record's, so the
model's names and the record's never meet.

A value's alias names no entry: a later admitted declaration replaces the value and its binding
([ADR-0149/C2](ADR-0149-the-run.md)). An entry is frozen and its content captured: an immutable
value shared, a list or dict copied, a Spec its stored fields. What a handler is given of an entry,
as an argument or by `Context.get`, is a copy made the same way, so nothing a command does later
changes what the entry holds. **Amended 2026-12-29:** this said a list or dict was copied and
frozen, which was never built: a frozen one would refuse a handler the change to its own arguments.
A value of a kind a capture shares (ADR-0152/C5) stays one object for all who hold it. The run itself
gives no copy: `run.record` and `run.resolve`, which a host reads and a handler reaches as
`Context.run`, give what the record holds, and whoever changes that changes the record. The handler's
return and the request it received ride `meta` as provenance no pointer reaches (ADR-0152/C5).

### C2: The view is append-only; the fold is an event _(enforced: mechanical)_ ^c2

- **Subject**: every render of the view.
- **Violated when**: an entry leaves the view without a directive, a fold event fires below the
  budget or twice per crossing, a directive crashes the fold, or a value is truncated.

Every entry stays in view where it landed: one render adds to the last and the provider's prefix
holds. INPUT is never hidden (`fold_inputs` excepted, lion1 ADR-0009/C3).
Directives apply by date (C3). A hidden entry renders as a placeholder, one summarised as its
summary. A value is never truncated: it stays whole on the record, a pointer away.

Past `view_budget` (60,000 tokens, lion1 ADR-0009/C3) the runtime hides the oldest RESULTs the model has
seen until the view is near half the budget, by one directive on the notification per crossing. With
none left the fold stops short (ADR-0150/C2). **Amended 2026-12-26:** a RESULT that a `context.show` of the
turn just run brought back is not among them: hidden at that crossing, it would never be read. A RESULT a program consumed is hidden the same way, by
a directive dated at the consumption ([ADR-0155/C5](ADR-0155-the-program.md)): the one value
hidden unseen.

### C3: The context commands move the view and never the record _(enforced: mechanical)_ ^c3

- **Subject**: `context.hide(refs)`, `context.show(refs)`, `context.summarize(refs, text)`.
- **Violated when**: a command removes or changes an entry, a directive lands anywhere but the
  command's RESULT or the runtime's notification or closure, the fold applies directives out of date
  order, or a hidden entry fails to dereference.

The handler calls `Context.direct`; the directive rides the command's RESULT, dated at its sequence.
The runtime's ride the notification or the closure, dated at their event. The fold applies
directives by date, record order among equals, so a `context.show` after a consumption stands over
its hide, and a directive reaches only entries earlier than its date.

A directive pins its targets' sequences when made; the fold reads those, never the names. A summary
stands where the span began and keeps the names it replaced. Hiding changes the rendering only;
`*name` and `context.show` still reach the entry.

A hide applies when asked; the guidance batches hides at a phase boundary, since each moves the
provider's prefix.

### C4: A resumed chat folds the same directives over the same record _(enforced: mechanical)_ ^c4

- **Subject**: every `lion chat -c` / `-r` over a logged conversation.
- **Violated when**: the first view of the resumed session differs from the view at the end of the
  logged one.

A chat's record is logged entry by entry and read back as the next session's history, directives
included, so the fold lands where it did. Each logged turn's values are folded in order by the live
loop's admission rule; no note is written and no command runs.

The guarantee is over the same fold; a session whose renderer changed is not detected
(lion1 ADR-0018/C6). That is chat history, not a run checkpoint: a run
ended mid-turn does not resume, its unsettled commands are named and not rerun.

### C5: A `note.` value is in the store after the turn, per profile, and told _(enforced: mechanical)_ ^c5

> **Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.** The runtime keeps no notes; this section
> describes lion1's.

- **Subject**: every `<lvar>` whose alias starts with `note.`, and every profile's Operable.
- **Violated when**: a `note.` value is not in the store after its declaration, short of a later
  admitted write or delete, `notes written` omits it, two profiles share a store they did not ask
  for, or a blank `note.find` matches.

In the tag form a value is written at declaration, once the message is read and before the turn's
commands run; in a program a note assignment is a node, written when reached
([ADR-0155/C4](ADR-0155-the-program.md)). `*note.key` resolves to the value this run declared,
else to the store, read once per command with its version; `note.get` always reads the store. A note
carries the run and sequence that wrote it and its version. The carrier is the graph's store, or
memory for an actor without one.

`note.list` returns key, size, run and version for an exact prefix; `note.find` refuses a blank
query. `note.read` reads another profile's notes (S6).

### C6: A context command names only entries on the record _(enforced: mechanical)_ ^c6

- **Subject**: the refs of every `context.hide`, `context.show` and `context.summarize`.
- **Violated when**: a context command naming anything not on the record stores a directive or
  settles ok.

One ref that names no entry, a result of the same turn not yet landed included, fails the whole
command with the names it could not find, and no directive is stored, so none stands that hides
nothing. The fold skips a name that resolves to nothing, which a directive read back from a log row
without `seqs` can carry, so no directive crashes it;
`test_a_name_that_resolves_to_nothing_is_skipped` pins the skip.

### C7: A note is kept as given, and found without regard to case _(enforced: mechanical)_ ^c7

> **Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.** The runtime keeps no notes; this section
> describes lion1's.

- **Subject**: every put to a note store, and every `note.find`.
- **Violated when**: an overwrite removes a key, the store writes or coerces a value JSON cannot
  carry whole, or `note.find` misses a note whose key or value holds the query in another case.

A put replaces the value whole and raises the note's version, an empty value included, so a key
leaves the store only by a delete, `note.delete` for the model. The store refuses a value JSON
cannot carry whole, like NaN, a tuple or a non-string key, before it writes anything. `note.find`
folds case as Unicode does and returns each hit's first 120 characters as its preview, with its
size, run and version. A store the profile brings (`Profile.notes`) replaces the actor's for every
run of that profile.

`test_a_note_store_counts_every_write_and_an_empty_overwrite_keeps_the_key` pins the empty overwrite
and version increase on the current note store.
`test_a_profile_that_brings_its_own_note_store_writes_its_notes_there` pins the brought store; no
test pins the 120-character cut.

### C8: The first notification names the notes already kept _(enforced: mechanical)_ ^c8

> **Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.** The runtime keeps no notes; this section
> describes lion1's.

- **Subject**: the notification of every run's first turn.
- **Violated when**: a note the profile's store holds when the run starts is neither named nor
  counted there, a later notification repeats the list, or a store that cannot be read ends the run.

A note outlives its run (C5), but one an earlier run wrote went unseen until the model called
`note.list`. The first notification lists the store under `notes kept:` in key order: each note's
key, its size in characters and the run that wrote it, ten named and the rest counted as `and N
more`.

Nothing the store supplies can break the line, stretch it or read as another entry. An empty store
adds no line. A store that cannot be read makes the line `notes kept: unknown` with the error, and
the run goes on.

## Decisions

### D1: `record.py` and `fold` ^d1

Serves C1 to C4. The record is a list of frozen entries with a sequence counter. `fold` walks it
once, applying the directives in date order, record order among equal dates, and returns view
entries with a hidden flag and the summary text; `_notify` calls it once per turn for the size, the
out-of-view diff and the fold event (ADR-0153), and once more when it has decided a fold and a backend
that keeps a session has to say what it will hold after it.

- **Landing evidence**: `tests/runtime/test_actor.py` (the fold event, the placeholder, the summary, the
  context figure across a fold), `tests/runtime/test_chat.py` (resume by replaying the chat log),
  `test_a_show_later_in_the_same_program_stands_over_the_hide_of_what_it_consumed`,
  `test_directives_apply_by_date_not_by_where_they_ride_on_the_record` and
  `test_a_directive_dated_before_its_carrier_reaches_only_entries_earlier_than_its_date` (the fold
  by date). The captures on a RESULT, and what a handler is given of one:
  `test_the_request_entered_and_the_return_before_the_after_hooks_ride_the_entry_as_copies`,
  `test_what_a_handler_is_given_of_an_earlier_result_is_its_own_to_change`.

### D2: Directives ride the entry that made them ^d2

Serves C3, C4 and C6. The RESULT for a command; the notification for the fold event and the consumed
marks, the closure for the marks of a last turn; no separate directive log, because each carries its
date and a resumed chat replays them by folding. `_perform` pins the targets' sequences as it stores
a command's directive, and stores none when a ref names nothing on the record.

- **Landing evidence**: `test_a_hidden_result_is_a_placeholder_and_a_summarized_one_is_not`,
  `test_a_directive_naming_nothing_on_the_record_is_refused_not_stored_empty`; the consumed marks on
  the notification, `meta["consumed"]`: `test_the_consumed_hide_survives_the_log_as_a_directive` and
  `test_a_consumed_result_never_reaches_the_backend_yet_its_pointer_and_context_show_do`; those on the
  closure: `test_a_replay_binds_and_hides_what_a_last_turn_left_on_the_closure`.

### D3: `notes.py`: a memory store, or the graph's store ^d3

> **Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.** The runtime keeps no notes; this section
> describes lion1's.

Serves C5. `MemoryNoteStore` is the store of an actor without one; `KhiveNoteStore` is the one an
actor's `Store` gives each profile (lion1 ADR-0025 D6). Two runs writing one key:
the later put wins, and `version` says a write happened, never which was lost. The five note Specs
and the three context Specs are the default handlers every actor gets. Every write is a put, from
the `note.` declaration or a program's assignment, or `note.delete`'s delete; a gate on writing,
when decided, sits on those two.

- **Landing evidence**: `tests/test_notes.py`; the bench records carry the live writes. A command's
  pointers and its handler's `Context.get` share one read per note, and its RESULT names each
  version read under `notes`, kept through the log
  (`test_a_command_reads_a_note_once_whatever_is_put_meanwhile_and_its_result_names_the_version`);
  the cross-profile read: `test_note_read_reads_another_profiles_note_only_under_its_privilege`,
  `test_reading_profiles_that_have_no_notes_leaves_the_actors_stores_as_they_were`,
  `test_note_read_reads_another_profiles_rows_and_keeps_no_store_for_it`.

### D4: The store's `put` keeps the copy it checked ^d4

> **Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.** The runtime keeps no notes; this section
> describes lion1's.

Serves C7. `KhiveNoteStore.put` (lion1 ADR-0025 D6) renders the value with
`json.dumps(allow_nan=False)`, reads the text back with `json.loads` and sends that text: a step
that raises `TypeError`, `ValueError` or `RecursionError`, or a copy unequal to the value (a tuple,
an int key), raises `ValueError` before any call. A `seq` that is not an int, a bool included,
raises `TypeError`. The pack refuses a value that is not JSON on its side as well.

- **Landing evidence**: owed with lion1 ADR-0025 S1: the round trip's refusals and the pack's.

### D5: `_notify` lists the store on the first turn ^d5

> **Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.** The runtime keeps no notes; this section
> describes lion1's.

Serves C8. On turn 1, after `notes written:`, `_notify` reads `run.notes.list()`, sorts it by key,
and writes one line if it holds any, sizes as `note.list` gives them, `_NOTES_TOLD` (10) named.
`_said` takes the plain string, then writes a key or run id that is not a plain token by its `repr`,
cut at 60. An exception, from the store or a note's rendering, is escaped onto the line, cut at 200,
or said to be unprintable. A resumed chat is a new run and is told again.

- **Landing evidence**: `tests/test_notes.py`:
  `test_the_notes_kept_line_sorts_quotes_what_a_store_supplies_and_survives_what_it_raises` pins the
  sort, the quoting and a store that raises. No current test pins the turn-1 gate, the ten-note cap
  or that later notices omit the line.

### D6: `find` folds case, and `_note_find` cuts the preview ^d6

> **Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.** The runtime keeps no notes; this section
> describes lion1's.

Serves C7. `MemoryNoteStore.put` keeps the value it is handed. `MemoryNoteStore.find` casefolds the
query, each key and each value's text, so `STRASSE` finds `Straße`; the store's `find` folds ASCII
case only (lion1 ADR-0025 D6). `_note_find` calls `find` on the profile's store,
and `Actor.notes_for` returns `Profile.notes` before it looks for a store of its own, so a store a
profile brings answers for itself. `_note_find` slices each value's text at 120 characters.

- **Landing evidence**:
  `test_a_blank_find_is_refused_and_a_letter_query_is_case_insensitive_while_list_prefix_is_exact`,
  `test_find_reads_a_structured_value_as_its_json_text_and_a_date_is_refused`,
  `test_find_reads_every_note_when_one_value_cannot_be_rendered_as_json`,
  `test_note_find_and_note_list_render_a_value_that_refers_to_itself`. The last pins that a value
  JSON cannot render still renders through `_text`'s fallback; no test pins the fallback's text.

### D7: A note declared into a store the loader refuses ends the run ^d7

> **Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.** The runtime keeps no notes; this section
> describes lion1's.

Serves C5 and C8. The store loads its file at construction and under `put`'s lock, so a file `_load`
refuses (D4) raises the loader's error. A tag-form `note.` declaration (`_declare`, then `put`) ends
the run with no outcome. A program assignment is caught at settle and recorded not written
([ADR-0155/D3](ADR-0155-the-program.md)); the first notification says the store could not be read
and goes on (C8). The note commands reach the loader too and fail as Results
([ADR-0152/C1](ADR-0152-command-handling-the-bus-and-hooks.md)). The model cannot repair the file, and a write over
it would clobber it.

- **Landing evidence**: `tests/test_notes.py`:
  `test_the_notes_kept_line_sorts_quotes_what_a_store_supplies_and_survives_what_it_raises` pins the
  notice of an unreadable store and the run going on. No current test pins a refused tag declaration
  ending the run, or an assignment into a loader-refused store recorded not written.

## Alternatives

| approach                                          | rejected because                                                                                  |
| ------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| A fold event every turn | the prefix moves every turn and the cache is lost (A1) |
| Truncate big values                               | hidden caps forced turns and wrong fixes that were blamed on the model                          |
| A separate directive log                          | the record already orders directives; a second order would have to be reconciled on resume        |
| A summary written by a model call at each fold    | costs a call per fold; a placeholder with name and size loses no success (A2)                     |
| File-backed notes                                 | removed with lion1 ADR-0025 D6: a file per profile was a second store beside the graph's                 |

## Consequences

- **S1**: One render differs from the last by what was appended, so the provider's prefix holds
  until a directive moves it.
- **S2**: _Amended by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3: no run keeps a note store, so where this item says a run keeps only its note store, it keeps only its record._ A run checkpoint exists only for the long-running agent's continuous run, replayed as
  history (lion1 ADR-0013/C7); any other run keeps only its note store and does
  not resume; a chat does.
- **S3**: The context layer is barely exercised on short tasks (109 `<lvar>`, 6 notes, 9 context
  commands in 952 bench turns); long tasks are where it is measured.
- **S4**: _Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3._ A `note.` declaration is a write no hook and no privilege gates: the store is the
  profile's own, and a profile whose subset omits the note commands still writes when the model
  declares one. A run that must read the profile's notes and write none, an evaluation against a
  fixed baseline, has no answer today. Every write path is a put or a delete (D3), so a read-only
  view of the same store, same names and versions, refusing at both, is the shape; it needs no new
  privilege.
- **S5**: A single RESULT larger than the view budget has no rule: it renders whole, the fold never
  hides what the model has not seen, and the backend's own limit is what ends the run. A sized
  preview with the value kept whole is proposed in review and not decided.
- **S6**: _Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3._ Reading another profile's notes is decided as its own default command, naming the profile
  and gated by a privilege ([ADR-0148/C4](ADR-0148-the-actor-and-its-privileges.md)). `note.read(profile, key)`
  requires `note.read`, checked before the handler reads anything, and reads the store the actor
  keeps under that profile's name, never one a profile brought. A name with neither a store nor a
  file reads as no note, and the read keeps no store for it. A profile lacking the privilege is
  refused with nothing read: `test_note_read_reads_another_profiles_note_only_under_its_privilege`.
- **S7**: A fold event makes the provider re-read, once, what stays in view after the first entry it
  hides, and spares every later turn the hidden tokens. Folding to half the budget keeps that
  re-read no larger than about what was hidden, so the event pays for itself within about r turns, r
  being the provider's price for re-read input over its price for cached input.
- **S8**: Hidden entries in a row render as one placeholder line naming each of them
  (`test_hidden_results_in_a_row_are_one_placeholder_that_names_each`).
