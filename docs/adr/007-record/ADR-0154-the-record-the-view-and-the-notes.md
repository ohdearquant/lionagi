# ADR-0154: The record and the view

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: record
- **Date**: 2026-09-23
- **Relations**: taken over from lion1 by [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); depends on [ADR-0149](../005-run/ADR-0149-the-run.md) and
  [ADR-0153](ADR-0153-the-notification.md); [ADR-0156](../005-run/ADR-0156-the-chat-loop-the-restore-and-the-flow-driver.md) D2 and D3 write a record down and
  read it back; the full text of 2026 is on
  [`release/1.x`](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0154-the-record-the-view-and-the-notes.md)

## Context

A run needs a history that is never edited, and a model can only read so much of it. So there are two things: the record, which has everything, and the
view, which is what the model is shown of it. A view that changes at every turn costs money, because a provider keeps what it has already read only as far
as the new request begins the same way. A value that is cut short is asked for again.

- **record**: the entries of a run in order. Nothing is taken out or rewritten.
- **view**: the record as the model reads it, with some entries hidden or summarized.
- **directive**: an instruction to hide, show or summarize named entries, kept on the entry that made it.
- **fold**: the building of the view from the record and its directives.

## Decision

### C1: four kinds of entry, and a name for each

| kind   | who wrote it | what it holds                                                 |
| ------ | ------------ | ------------------------------------------------------------- |
| INPUT  | the caller   | the inputs of the run, and what reaches it from elsewhere     |
| SYSTEM | the runtime  | one notification a turn, and the closing one (ADR-0153)       |
| TEXT   | the model    | its message as it wrote it                                    |
| RESULT | the runtime  | the value of a command or its failure, under the command's alias |

An entry has a number and a name made from it: `_in3`, `_sys12`, `_m40`, `_r41`. A RESULT also has the alias the model gave its command. Either name finds
the entry for as long as there is a record, in view or not. An alias is used once in a run and does not start with `_`, so the two kinds of name never meet.

What an entry holds is a copy: of a list, a dict, a tuple, a set, a pydantic model or a result. A handler that is given the value of an entry gets a copy of
its own. A value of any other kind is one object for all who have it. `run.record` and `run.resolve` give what the record holds and no copy, so they are to
read and not to change.

- **Violated when**: an entry is changed or removed, or a name comes to mean another entry.
- **Tests**: `tests/runtime/test_record.py`, and `test_what_a_handler_is_given_of_an_earlier_result_is_its_own_to_change`.

### C2: nothing leaves the view until it is over its budget

Every entry stays in the view where it landed, so each request begins with the one before it. Once the view measures more than `view_budget`, by default
60,000 tokens, the runtime hides the oldest results until about half of that is left. It does so with one directive on the notification of that turn, and
the view only grows again until the next time. `Branch.run` sets the budget to half of what its model may hold, when that is less.

The runtime does not hide:

- a result of the turn just run, or one that the turn brought back with `context.show`, because the model has not read it yet;
- an input, or the model's own text. With `fold_inputs`, an option of the request, the older ones go too, and the latest input stays.

A hidden entry is shown as its name, what it is and its size, and hidden entries in a row are one line. A value is never cut.

- **Violated when**: an entry leaves the view without a directive, or the runtime hides something while the view is under its budget.
- **Tests**: `test_the_view_is_append_only_until_the_budget_then_folds_once_to_placeholders`,
  `test_a_result_just_shown_again_is_not_folded_before_the_model_reads_it`.

### C3: the context commands change the view and never the record

`context.hide(refs)`, `context.show(refs)` and `context.summarize(refs, text)` are commands every actor has. A directive has a date, which is the number of
the entry that made it, and reaches only the entries before that. The fold applies them by date, so a later `show` stands over an earlier `hide`. A summary
stands where the first entry it replaces was. An entry that is shown again leaves the summary, which stays for the rest.

The entries a directive is about are looked up once, when it is made, and kept by their numbers.

- **Violated when**: a hidden entry cannot be read by its name, or a directive reaches an entry after its date.
- **Tests**: `tests/runtime/test_record.py`, which also checks the fold on generated records.

### C4: a conversation that is taken up again is shown as it was left

The directives are written down with the entries that carry them, so the same record gives the same view. The values the model had declared are in reach
again, and no command runs a second time.

- **Violated when**: the first view after a resume differs from the last one before it.
- **Tests**: `tests/runtime/test_actor_resume.py`, `tests/runtime/test_chat.py`.

### C6: a context command that names an entry that is not there fails

It fails as a whole and says which names it did not find. A result of the same turn is not there yet.

- **Violated when**: such a command ends as a success.
- **Test**: `test_a_directive_naming_nothing_on_the_record_is_refused_not_stored_empty`.

### D2: a directive is kept on the entry that made it

The result of a context command has its directive. A notification has the one the runtime made, and the ones for results that a program has used up
([ADR-0155](../003-language/ADR-0155-the-program.md)). There is no second list of directives that could disagree with the record.

## Consequences

- A fold makes the provider read again, once, everything after the first entry it hid. Every later turn is without what was hidden. By folding to half the
  budget, what is read again is no more than about what was hidden.
- A single result that is larger than the budget is shown whole. If it is more than the model can hold, the request fails.
- Hiding an old result behind a line with its name was measured against showing everything and against summaries, on SWE-bench Verified with one model: 54.8%
  solved for $0.61 a task, 53.4% for $1.29 and 53.8% for $0.64 ([The Complexity Trap](https://arxiv.org/abs/2508.21433), table 1).

## Alternatives considered

- **Fold at every turn.** The beginning of the request would change each time and the provider would read all of it again.
- **Cut long values.** A model that sees half a value asks for it again or works from the half.
- **A model's summary at each fold.** It costs a call and did no better in the measurement above.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own
choice.

- **C5, C7, C8, D3 to D7 have left.** They were about notes, which the runtime does not keep ([ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3). D1
  has left because it only repeated C1 to C4.
- **A directive is read by the numbers of its entries and in no other way.** The fold also took one without them, as logs had it that were written before
  there were numbers, and looked its names up again each time. No release of 2.0 wrote such a log.
