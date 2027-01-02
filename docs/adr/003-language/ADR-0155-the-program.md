# ADR-0155: The program

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: language
- **Date**: 2026-09-23
- **Relations**: taken over from lion1 by [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); extends [ADR-0151](ADR-0151-the-language.md),
  [ADR-0152](../006-command/ADR-0152-command-handling-the-bus-and-hooks.md) and [ADR-0154](../007-record/ADR-0154-the-record-the-view-and-the-notes.md); the full text of 2026 is on
  [`release/1.x`](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0155-the-program.md)

## Context

A model that needs the result of one command for the next one asks, reads, and asks again. To find the books like one book and keep those over a threshold
takes it two turns, and the whole list passes through its context twice. In a program it does the same in one turn and reads only what is left:

```text
book1 = {title: "…", description: "…", author: "…"}
similar = search_similar(input=*book1.title + " " + *book1.description, candidates=*catalog)
chosen = *similar if *similar != [] else DO search_similar(input=*book1.title, candidates=*catalog)
OUT{similar_books: (b for b in *chosen if b.similarity > 0.8)}
```

This is the second of the two languages a model can act in. The first, three tags in its text, is [ADR-0151](ADR-0151-the-language.md).

## Decision

### C1: a program is read and checked whole, and then it runs

Before anything runs, every line has been read, every command is one the model has, every name a line points at is bound on an earlier line or on the
record, and no name is bound twice. If not, the turn is refused and the model is told the line and the reason. So a slip in the last line never leaves half of
the work done, and no two lines can wait for each other. What fails later, while it runs, does not undo what has run.

- **Violated when**: a command of a program runs that is then refused.
- **Tests**: `test_a_syntax_error_refuses_the_whole_message_and_nothing_runs`,
  `test_a_check_that_fails_refuses_the_whole_message_naming_the_line`.

### C2: three slips are repaired, and the model is told

A program that cannot be read is read again with a missing closer added, a line break inside a string escaped, or a missing comma put in, and then with
these together. The first reading that works is taken, so as little as possible is changed. The next notification quotes the line as it was read. A name is
never repaired: the nearest known name may not be the one that was meant.

- **Violated when**: a repaired line runs and the model is not told.
- **Tests**: `test_each_catalogue_repair_is_named_and_counted`, `test_a_block_no_repair_reads_is_refused_with_the_first_error`.

### C3: the runtime computes the expressions

An expression has pointers (`*a`), fields, indexes, `+ - * /`, comparisons, `and`, `or`, `not`, literals, `a if c else b`, and one comprehension,
`(x for x in *r if ...)`. The runtime has its own evaluator for these and does not use Python's `eval`. Values are data, and reading one calls nothing. The
only call is a command, which inside an expression is written `DO name(...)`. What cannot be computed is the failure of that line.

A value a program builds may have 100,000 characters and items, counted together and through its parts. What would be larger is refused as it is built.

- **Violated when**: an expression calls something that is not a command.
- **Tests**: `test_the_evaluator_computes_over_data`, `test_the_evaluator_names_what_it_could_not_compute`,
  `test_a_build_past_the_size_limit_settles_the_node_invalid`.

### C5: a result that the program used up is not shown to the model

Once a later line has read a result and succeeded, the view has a line with its name in its place. A result that nothing read is shown whole, and so is what
`OUT{}` names. The record has everything ([ADR-0154](../007-record/ADR-0154-the-record-the-view-and-the-notes.md)), so the model can still point at it or bring it back.

- **Violated when**: a result that nothing read is hidden.
- **Tests**: `test_a_consumed_result_never_reaches_the_backend_yet_its_pointer_and_context_show_do`, `test_a_result_the_output_names_is_never_consumed`.

### C6: a profile chooses its language

`Profile(language=...)` is `core`, the tags, by default; `program`; or `plain`, for a model that does not act. A model is told of its own language only, and
a program from a model of another language is text.

A program stands in one fenced block. Text outside it runs nothing. There is one statement to a line, blocks are indented, and `#` begins a comment. A
command runs when its line is reached, so one inside an `if` runs only if that branch is taken. A name bound in a branch stays in it. A value is computed
when it is first read.

- **Violated when**: a model is told of a language that is not its own.
- **Tests**: `test_a_profile_sees_only_its_languages_guidance`, `test_a_core_profile_runs_nothing_from_a_fenced_program`.

### C7: `return` ends the program from any branch

`return {...}` gives the output as `OUT{}` does and nothing after it runs, in its own block or in those around it. A condition that cannot be computed ends
the program too. If the output is refused, the model is asked again and the lines after the `return` still do not run.

- **Violated when**: a line runs after a `return` that was reached, or in a branch that was not taken.
- **Test**: `test_if_elif_else_runs_only_the_taken_branch_and_a_return_ends_the_program`.

### D1: a program runs through the same dispatcher as the tags

Python's own parser reads the block. Its lines become commands, values, branches and the output, and the commands are dispatched like those of the tags: a
command waits for what it points at, and those that wait for nothing run side by side.

### D2: repairs and wrong names are counted

A run has `repairs`, by the name of the repair, and `misnamed`, each unknown name with the nearest known one. They show which slips a model makes.

### D3: what was used up is hidden by a directive

The directive is dated when the result was read and is kept on the next notification, or on the closing one if no turn follows. So a later
`context.show` stands over it, and a conversation that is taken up again hides the same results. A line that failed, or was not reached, uses nothing up.

### D4: a value lasts for the run

A value nobody has read yet is kept with the record as it was written, and one that was computed as its value. A run that replays the record has both, and
runs nothing to get them. A value that could not be computed stays failed.

- **Tests**: `test_a_value_nothing_read_is_bound_again_after_the_log_replays_it_and_reads_as_it_would_have`,
  `test_a_replay_binds_and_hides_what_a_last_turn_left_on_the_closure`.

### D5: the time budget of the run holds for a program

- A command still running at the deadline is cancelled. One that would start after it is refused, also when it was asked for by a value that another line reads.
- A comprehension gives way to other work after every 100,000 items it has looked at, and that is where the deadline stops it. An output that is computed
  after the deadline is not taken.
- When more time is granted in the middle (`run.more`), the program goes on to the new deadline. A grant that comes after the deadline does not bring back
  what was cancelled.
- Without a time budget nothing limits how long a comprehension works, only how large its result gets.

- **Violated when**: a command of a program runs past the deadline, or is still running when the run has ended.
- **Tests**: those of `tests/runtime/test_program.py` with `deadline` or `grant` in their name.

## Consequences

- To select, join and filter takes one turn, and what is thrown away is never in the model's context.
- A refused program costs a turn.
- Models write the tags better than they write programs, so the tags are the default.

## Alternatives considered

- **Run the lines that can be read.** The work would be half done, and the model would have to find out which half.
- **Python, or a part of it, as the language.** It would be a second runtime that can do more than the commands allow.
- **A model that filters the results.** It costs a call and reads everything that was to be left out.
- **Loops and named parts of a program.** No model has asked for one, and a loop may not end.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own
choice.

- **C4 has left.** It was about notes, which the runtime does not keep ([ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3).
- **The eighteen consequences S1 to S18 have left.** What they said of time is D5, and what they said of size is in C3. The rest told the history of single
  defects, each of which has its test.
