# ADR-0153: The notification

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: record
- **Date**: 2026-09-23
- **Relations**: taken over from lion1 by [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); depends on [ADR-0149](../005-run/ADR-0149-the-run.md),
  [ADR-0150](../005-run/ADR-0150-the-bounds.md) and [ADR-0152](../006-command/ADR-0152-command-handling-the-bus-and-hooks.md); the full text of 2026 is on
  [`release/1.x`](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0153-the-notification.md)

## Context

A model that acts has to learn what came of its commands, what was refused and why, what has left its view, and how much of its budget is spent. Without one
place for this it reads results again, repeats a wrong message, and says it is done when nothing has changed. This record says what the runtime tells the model
each turn, and how a program can add to it.

A model that is told of no command gets no notification ([ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md) D2).

## Decision

### C1: one notification a turn, and one entry when the run ends

Before each request to the model the runtime puts one SYSTEM entry on the record. It begins with a line such as

```text
<system turn=3/20 time=1m05s/10m00s cost=0.12/1 seq=12>
```

and ends with `</system>`. It has a name like every entry (`_sys12`), so it can be read again after it has left the view. Only the runtime writes this frame, and
a turn of the model that has one is refused ([ADR-0151](../003-language/ADR-0151-the-language.md) C4).

A run that ends with an outcome gets one more entry after its last turn. It has the outcome, the commands that were cancelled since the last notification, and
what a program left for a conversation that is taken up again ([ADR-0155](../003-language/ADR-0155-the-program.md)). No model reads it in that run. A run that an exception ends
gets none.

- **Violated when**: a turn begins without its notification, or a run ends with an outcome and without its last entry.
- **Tests**: `test_a_run_that_ends_by_an_outcome_closes_its_record_with_the_outcome`, `test_a_run_that_aborts_appends_no_closure`,
  `test_a_replay_binds_and_hides_what_a_last_turn_left_on_the_closure`.

### C2: it says what the runtime knows and the model does not

In this order, and each line only when there is something to say:

1. the first line: turns, time and cost against their bounds, and the idle turns and refusals once one is counted ([ADR-0150](../005-run/ADR-0150-the-bounds.md));
2. `context:`, the size of what the model is shown (C4), which is always there;
3. `folded:`, what was just hidden to keep the view in its budget ([ADR-0154](ADR-0154-the-record-the-view-and-the-notes.md));
4. `session:`, when a command-line agent starts its session over, or still holds what the view has hidden;
5. that the last turn could not be read, was cut at the output limit, did nothing, or was the same as the one before it;
6. `settled:`, each command that succeeded, by name, with the type and the first characters of its value;
7. `failed after starting:` and `completion unknown:`, each with the reason ([ADR-0152](../006-command/ADR-0152-command-handling-the-bus-and-hooks.md) C1);
8. what has left the view since the last notification;
9. `not executed:`, with the reason;
10. `hooks failed`;
11. `inbound:`, what reached the run from elsewhere, with who sent it;
12. the text of each section (C3).

A value is not repeated here. Its entry has it whole. Each thing is told once.

- **Violated when**: a command ends and no notification names it, or one that failed is named without its reason.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_execution.py`.

### C3: a program adds a section

`actor.section(fn)` registers a function of the run. It is called each turn, may be a coroutine, and what it returns goes at the end of the notification. This is
where a program says how the thing that is worked on stands. Sections are called before `stop` is asked ([ADR-0149](../005-run/ADR-0149-the-run.md) C3), so what one saw can
end the run. One that raises is told as `section failed:`, and the turn goes on. There is no time limit: a section that hangs holds up its turn.

- **Violated when**: a section is left out in a turn.
- **Tests**: `test_an_awaited_section_lands_in_every_notification`, `test_a_section_that_raises_is_a_line_in_the_notice_not_the_end_of_the_run`,
  `test_a_stop_is_asked_after_the_notification_so_what_a_section_saw_can_end_the_run`.

### C4: the size of the context starts from what the provider counted

The runtime estimates a text at four characters a token. Once a backend has said how many tokens a request had, the figure is that count and the estimate of what
the view has gained since. When the view gets smaller, the figure goes down by what left, at the rate that this run's own counts have shown. That rate is how
much the provider's counts grew over how much the estimates grew, summed over the calls of the run before which the view had grown, and one while there is no such
call. After that it is not below the estimate of the view. A backend that keeps a session of its own says itself what the next request will stand in.

The figure is of the view as the model is about to get it, after anything that was just hidden. In 4,240 measured requests its median error was 0.7%. The
estimate alone was off by 24.6%.

- **Violated when**: a provider's count is there and the figure does not use it.
- **Tests**: `test_the_context_figure_is_the_last_reported_prompt_count_plus_the_view_added_since`,
  `test_a_fold_takes_off_what_left_at_the_runs_measured_rate_not_the_whole_counts_ratio`,
  `test_the_context_line_measures_the_view_it_will_stand_in_not_the_pre_fold_one`.

## Alternatives considered

- **Repeat each value in the notification.** The view would be twice as long, and the entry has the value.
- **Sections as messages of their own.** They would stand between the results. One frame a turn is easy to find.
- **A tokenizer for the figure.** Each provider has its own, and the provider's count is exact where it matters.
- **Scale the whole count when the view gets smaller.** It would also scale what the backend always sends, which does not get smaller.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own
choice.

- **The lines about notes have left**, because the runtime keeps none ([ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3).
- **The assumptions, D1 and S1 to S6 have left.** A3 and what D1 said of the figure are in C4, S4 is in C3 and S6 is in C1. The others repeated C1 to C4 or held
  the history of the change.
