# ADR-0153: The notification

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented; lion1 recorded it as operating
- **Area**: messages-context
- **Date**: 2026-09-23
- **Relations**: migrated whole from lion1's record 0006 by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) Amendment 1 A7; depends on [ADR-0150](ADR-0150-the-bounds.md), [ADR-0149](ADR-0149-the-run.md), [ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md)

> **Superseded in part by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.** The runtime keeps no notes; a host offers them as a tool. The `notes written:` line and turn one's `notes kept:` line are lion1's notification; the runtime writes neither.

## Context

With nothing awaited inline, the model needs one place to learn what settled, what was refused and
why, what it can no longer see, how much context it is using, and the state of the thing it is
working on. Without that place a model re-reads results, repeats a wrong message, and declares done
on an unchanged tree. This record fixes that place: one notification per turn, its contents, and who
may write into it.

Once per turn, before the backend call, the runtime appends one SYSTEM entry to the record
([ADR-0154](ADR-0154-the-record-the-view-and-the-notes.md)). The turn is [ADR-0149](ADR-0149-the-run.md); the bounds the entry
reports are [ADR-0150](ADR-0150-the-bounds.md); the hook failures it lists come from
[ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md). Source: `Actor._notify` and `Actor.section` in
`lionagi/runtime/actor.py`.

## Definitions

- **notification**: the one SYSTEM entry the runtime appends each turn, before the backend call.
- **closure**: the one SYSTEM entry the runtime appends when the run ends by an outcome, after the
  cleanup; no backend in this run reads it.
- **frame**: the notification's envelope, from the header `<system turn=n/N time=elapsed[/budget]
  [cost=spent/budget] [idle=n/N] [refusals=n/N] seq=k>` to `</system>`.
- **section**: a function registered with `actor.section`; a contributor to the notification.
- **view estimate**: the view's size at four characters per token.
- **context figure**: the runtime's number for what the model's context holds: anchored on the last
  prompt count a backend reported, grown by the estimate since.

## Assumptions

| #  | statement                                                                             | source                                                                                            | if false                                   |
| -- | ------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- | ------------------------------------------ |
| A1 | A settled value is read once, in full, in its RESULT; the notification only names it. | the view keeps a new RESULT in full for the turn it arrives (ADR-0154)                          | C2 must carry values, and the view doubles |
| A2 | The state of the thing being worked on is what a long run needs most from the system. | on the bench, the watch's line turned settled-wrong misses into resolved runs (lion1 ADR-0011 and lion1 ADR-0012, the box and the bench) | C3's sections are decoration               |
| A3 | Four characters per token is a good enough estimate for what the view added since the last call. | measured on 4,240 bench calls: the provider's prompt count read 1.20 times the view estimate plus 1,695, so the anchored figure's median error is 0.7% against 24.6% unanchored | C4 needs a tokenizer |

## Claims

### C1: One SYSTEM entry per turn, numbered by its sequence _(enforced: mechanical)_ ^c1

- **Subject**: every turn.
- **Violated when**: a turn starts without a fresh notification, two are appended in one turn, or a
  run ends by an outcome without its closure.

The frame opens with the header, which ends in the entry's sequence, and is closed by `</system>`. The entry's
record name (`_sys12`) lets an old notification be pointed at after it has left the view. A model
that writes the frame itself is refused whole ([ADR-0151/C4](ADR-0151-the-language.md)).

A run that ends by an outcome appends the closure after its last turn and the reap: it carries the
outcome, the cancelled aliases and the directives no notification follows
([ADR-0155/D3](ADR-0155-the-program.md)). It is not a turn and calls no backend; an abort appends
none.

### C2: The contents are what the runtime knows and the model does not _(enforced: mechanical)_ ^c2

- **Subject**: every notification.
- **Violated when**: a settled command is missing, a value repeats in full, a refusal carries no
  reason, or a line outside this list appears.

In order:

- the header: turn against `max_turns`, time against `time_budget`, cost against `cost_budget`, idle
  turns and refusals against theirs when they count ([ADR-0150/C3](ADR-0150-the-bounds.md)), sequence;
- `context:`, C4's figure against `context_budget`;
- `folded:`, the fold event against `view_budget` (ADR-0154);
- `session:`, a restart or excess (lion1 ADR-0009/C4);
- "your last turn could not be read", the error and its repeat count;
- the idle note, the note of a reply stopped at the output limit and the identical-turn note;
- `settled:` with alias, record name, Spec, type and preview;
- `failed after starting:` and `completion unknown:`, by `execution` mark (ADR-0152/C1);
- `out of view now`, what left the view;
- `not executed:` with alias and reason, a repair's note among them
  ([ADR-0151/C3](ADR-0151-the-language.md));
- `notes written:`;
- turn one's `notes kept:` (ADR-0154/C8);
- `hooks failed` (ADR-0152/C5);
- `inbound:` with origin and handle;
- each section's text, or `section failed:` with the exception.

Per-turn lists clear once told.

### C3: Every section runs every turn, before stop is asked, and writes only here _(enforced: mechanical)_ ^c3

- **Subject**: every function registered with `actor.section`.
- **Violated when**: a section is skipped in a turn, or its text lands anywhere but the
  notification.

A section is called every turn and awaited when it must look somewhere. It is where the system says
the state of the thing being worked on, not only the state of the conversation. Sections run before
`stop` is asked ([ADR-0149/C3](ADR-0149-the-run.md)), so what they saw can end the run. A section
that raises is told as `section failed:` and the turn goes on.

### C4: The context figure anchors on the prompt count a backend reports _(enforced: mechanical)_ ^c4

- **Subject**: the `context:` line of every notification.
- **Violated when**: a reported prompt count is ignored, or the figure is the bare view estimate
  while a count for this run exists.

A backend may hand back a `Reply` carrying the provider's prompt count for the call (fresh input,
cache read and cache write together; lion1 ADR-0009/C2). The runtime pairs that
count with the view estimate it sent. While the view grows, the figure is the last count plus the
estimated growth since.

When the view shrinks (a fold or a `context.hide`), the figure takes off what left at the run's
measured rate, the reported growth over the estimated growth summed across the run's calls, and
never below the estimate. A backend that reports nothing leaves the figure at the view estimate; the
fold measures the estimate plus the reported context above the run's floor
(lion1 ADR-0009/C3). A session backend's plan gives the figure (lion1 ADR-0009/C4).

## Decisions

### D1: `_notify` builds the notification and clears the per-turn lists ^d1

Serves C1 to C4. The view is folded once for the size estimate and the out-of-view diff, then the
lines are joined; the context line is written after the fold has settled the view; `settled`,
`refused`, `failed`, `unknown`, `notes_written` and `hook_errors` are emptied in the same call. The
entry is on the record before the backend is called, so a backend that raises ends the run with the
diagnostics on the record (ADR-0149/C4).

- **Landing evidence**: `tests/runtime/test_actor.py`; `test_an_awaited_section_lands_in_every_notification`
  pins C3; the anchored-figure and fold-rate tests pin C4 against a stand-in backend whose count
  follows a law the estimate does not know.

## Alternatives

| approach                                     | rejected because                                                                              |
| -------------------------------------------- | --------------------------------------------------------------------------------------------- |
| Repeating settled values in the notification | doubles the view; the RESULT already carries the value and a pointer reaches it later         |
| Sections as extra user messages              | one frame per turn is what the model learns to read; scattered messages compete with results |
| A tokenizer for the context figure           | a dependency per provider for a figure that is a reference for the model; the anchor is exact where it matters and estimates only the delta |
| Scaling the count by the view's ratio on a shrink | it also scales a backend's fixed context, which never shrinks: up to 96% off at a fold in simulation, 5% by the measured rate |

## Consequences

- **S1**: A name is told once when it leaves the view, and the model can bring it back by name.
- **S2**: The notification is the one place a section can steer the model; the bench's settle and
  criteria lines live there (lion1 ADR-0012, the bench).
- **S3**: On a backend keeping its own conversation the figure is the count its plan expects, a
  change not yet started over for still counted (lion1 ADR-0009/C4). A new
  session with no count yet keeps the view's estimate. After a restart it is an estimate for one
  turn; the next reported count corrects it.
- **S4**: A section has no timeout: one that hangs holds the turn, where a hook is cut at its
  `timeout` (ADR-0152/A4).
- **S5**: A `still running:` line, for a command pending at the notification, was in this list and
  went with the code that wrote it. None is ever pending: each turn gathers every command it
  dispatched before the next notification ([ADR-0152/C2](ADR-0152-command-handling-the-bus-and-hooks.md)), and a
  command leaves `pending` on every exit ([ADR-0152/C1](ADR-0152-command-handling-the-bus-and-hooks.md)), the one
  cancelled before it entered included ([ADR-0149/C1](ADR-0149-the-run.md)).
  `test_a_reused_alias_is_refused_and_never_reads_as_still_running` pins the absence. Only a path
  carrying a command into the next turn, which no record decides, would need the line back.
- **S6**: The closure entry of C1 is appended by `Actor.run` after the reap
  ([ADR-0149](ADR-0149-the-run.md) S4): `<system closure seq=k>`, the outcome, and the aliases whose
  RESULT landed `cancelled` since the last notification, the deadline's and the reap's alike. Its
  `meta` carries what a program's last turn left for a replay: the hides of what it consumed, and the
  values it computed or bound (ADR-0155/D3, D4). Amended 2026-12-31: before, those were lost with the
  run, and a resumed chat saw a consumed RESULT whole and could not name a value of that turn.
  `test_a_run_that_ends_by_an_outcome_closes_its_record_with_the_outcome`, one per outcome, and
  `test_a_run_that_aborts_appends_no_closure` pin it;
  `test_the_closure_rides_the_log_and_a_resumed_chat_folds_it_into_its_first_view` pins the resume.
