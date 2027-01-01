# ADR-0152: Command handling, the bus and hooks

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented; lion1 recorded it as operating (the replacement rebuilt from its fields, the three captures and the effect wait are pinned by tests)
- **Area**: actions-tools
- **Date**: 2026-09-23
- **Relations**: migrated whole from lion1's record 0005 by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) Amendment 1 A7; depends on [ADR-0150](ADR-0150-the-bounds.md), [ADR-0148](ADR-0148-the-actor-and-its-privileges.md), [ADR-0149](ADR-0149-the-run.md), [ADR-0151](ADR-0151-the-language.md)

> **Superseded in part by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.** The runtime keeps no notes; a host offers them as a tool. Where this record names the note store a handler's `Context` carries, or a note that `Context.get` reads (S6), it describes lion1's.
>
> **Shell hooks are lion1's too.** Its `hub/` did not move (ADR-0147 A3), so `hooks.toml` and the commands it
> runs, C7 to C10, D3 and S3 to S5, describe lion1's. A hook here is a function: `Actor.before`, `Actor.after`, and
> those of [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md).

## Context

Each thing the model asks for goes through one order: checked, permitted, gated, run, reported. The
loop must not know what the things are, so adding one is one function and none of them blocks a
turn. The person running the model over a directory must be able to refuse a thing before it runs,
or watch it after, without writing Python. This record fixes that order and those two hooks.

A turn's commands ([ADR-0151](ADR-0151-the-language.md)) are dispatched by the actor inside a turn
([ADR-0149/C1](ADR-0149-the-run.md)). This record fixes the order a command goes through, the bus
that observes it, the privilege gate, what a handler is given, and the hooks around a handler.
Source: `Actor._dispatch`, `Actor._perform`, `Actor._execute`, `Context` and `Handler` in
`lionagi/runtime/actor.py`; `lionagi/runtime/bus.py`.

## Definitions

- **dispatch**: the order a command goes through (C1).
- **`Context`**: what a handler is given beside its request: the run, the alias being settled, the
  profile, `get(name)` to dereference any pointer, the note store, `emit` for further events, and
  `direct` for the context commands.
- **result**: what a handler returned, or its failure with a reason; a `Result` value in code.
- **`RESULT`**: the record entry the result lands on, under the command's alias.
- **execution**: the RESULT's mark of whether the handler was called: `not executed`, `started`, or
  `completion unknown` when cancelled after the call; set by the loop, never by a handler or a hook;
  it says what the loop did, never what the world did. The session gate writes `admitted`
  (lion1 ADR-0009/C6).
- **reason**: the closed set on a failed `RESULT`: `unknown`, `invalid`, `privilege`, `refused`,
  `failed`, `cancelled`.
- **bus**: the in-process observer of events; it records and notifies, and decides nothing.
- **before hook**: a function or a shell command asked before a handler runs; it lets the command
  run, refuses it with a reason, or replaces its arguments.
- **after hook**: a function or a shell command shown what ran and its result; it may replace the
  result, never undo the command.
- **turn hook**: a shell command run once per turn whose stdout is a notification line; the `turn`
  table in `hooks.toml`.

## Assumptions

| #  | statement                                                                  | source                                                                                                              | if false                                                  |
| -- | -------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------- |
| A1 | A failed command is worth one turn of the model's reading, never the run. | on the bench, 4 edit errors in one harness and 8 in another were all followed by a corrected turn (lion1 ADR-0012, the bench)        | C1's failed-RESULT rule should end the run on some errors |
| A2 | Commands in one turn are independent enough to run concurrently.          | measured once in lion1: two edits to one file in one turn, the second saw the first's change; the order was the scheduler's then, and C6 fixes it now | the dispatcher must order commands within a turn |
| A3 | A hook's verdict fits an exit code and a line of stdout.                   | the tools people already use (git hooks, editor hooks)                                                              | a JSON verdict on stdout, the exit code kept              |
| A4 | Thirty seconds bounds a hook; a slower one is a job, not a hook.           | the default timeout, per hook in the file                                                                           | the file sets `timeout`                                   |

## Claims

### C1: One order per command _(enforced: mechanical)_ ^c1

- **Subject**: every `<lact>` the loop dispatches.
- **Violated when**: a step is skipped, or a refusal carries no reason from the closed set.

The name is in the profile's subset, else `unknown`. After the effect wait (C6), pointers are
dereferenced, waiting on any still running; one to nothing, or back to its own command, is
`invalid`. The arguments validate against the Spec, else `invalid`. The handler's `requires` is
within the profile's privileges, else `privilege`. The before hooks run (C4), else `refused`. The
request is captured (C5), else `invalid`. The handler runs; the after hooks see its result.

The return lands as `RESULT` under the command's alias, with its `execution` mark; a handler that
raises, or returns what cannot be captured (C5), produces a failed `RESULT` (`failed`, with the
exception), never breaking the loop. One that stops without returning settles too: `cancelled` when
cancelled underneath, `invalid` when a validator's own exception refused the arguments. `pending`
drops the alias on exit.

### C2: Nothing is awaited inline; the bus observes _(enforced: mechanical)_ ^c2

- **Subject**: every `Bus.emit` and every dispatch.
- **Violated when**: `emit` awaits a subscriber's coroutine inline, a subscriber's exception reaches
  the emitter, or the loop awaits a handler anywhere but the turn's settle. `out` alone is run in the
  loop, hooks included: nothing is left to run beside it.

Each command runs as its own task; the turn settles by gathering them. The bus is an in-process
observer: `emit` records the event, calls each matching subscriber in turn, schedules any coroutine
a subscriber returns as a tracked task, and keeps a subscriber's exception in `errors`. A subscriber
that blocks holds the emitter, so a subscriber returns at once or hands back a coroutine; the log
and `errors` hold the last `keep` events and failures, and a tracked task leaves the set when it
finishes; `drain` awaits the rest.

Patterns match exactly, by prefix (`command.`), or everything (`*`). Events: `run.started`,
`turn.started`, `turn.retry`, `command.requested`, `command.settled`, `inbox.queued`,
`inbox.answered`, `run.completed`, and `run.failed` when an exception ends the run.

### C3: A handler reaches run state only through its `Context` _(enforced: mechanical)_ ^c3

- **Subject**: every registration on an actor and every handler call.
- **Violated when**: a handler is registered without a Spec, is called with anything but `(request,
  context)`, or is handed anything but its `Context` by the runtime.

`actor.handler(Spec)` registers a function; any object with a `spec` attribute and a callable
`(request, context)` registers directly.

Everything a handler can do to the run it does through `Context`: `get` reads a settled pointer and
raises `KeyError` for any other, `direct` moves the view (ADR-0154), `emit` is observed by the bus,
and the note store is the profile's. `Context` is the supported interface, not a sandbox: a handler
is trusted Python, and the claim is over what the runtime hands it, not over what Python lets it
reach. The privilege gate that precedes the hooks is [ADR-0148/C4](ADR-0148-the-actor-and-its-privileges.md), the
fourth step of C1.

### C4: A before hook decides for the command, and a gate that fails admits nothing _(enforced: mechanical)_ ^c4

- **Subject**: every command past validation and privilege.
- **Violated when**: a handler runs after a hook refused, raised or timed out, or after a hook gave an
  answer that is none of those below (S10), a refusal reaches the model without its reason, or a shell
  hook's exit 0 without a JSON object refuses the command.

Hooks run in registration order, each seeing the request as those before it left it: a guard after a
rewriting hook judges the rewrite; the order is the operator's.

None lets the command run; a string refuses it (`refused: <reason>`). A dict or an instance of the
Spec replaces the arguments, rebuilt from its fields as its Spec reads them, extras kept; a model of
another class refuses the command (S8), and so does any other value (S10). A hook that raises, exits
non-zero or times out refuses the command.

A hook runs in its own process group (C9). `out` goes through them too
([ADR-0150/D3](ADR-0150-the-bounds.md)).

### C5: An after hook sees what ran, ok or not, and cannot undo it _(enforced: mechanical)_ ^c5

- **Subject**: every command whose handler was called.
- **Violated when**: a refused command reaches an after hook, or an after hook's failure changes the
  result.

The hook gets the request and the result; None keeps the result, a Result replaces it. A hook that
raises is listed in the next notification under `hooks failed` (ADR-0153), and the result stands:
the command already ran, or never started (payload not encodable).

The runtime captures three values: the request as the handler entered, the handler's return before
the first after hook, and the result as the hooks left it. Each hook works on a copy; a replacement
is captured when returned, a failed hook's copy is dropped. The RESULT holds the third, what a
pointer dereferences; the first two ride the entry as provenance, out of the model's reach. A
capture shares an immutable value and copies a list, dict, set or Spec instance
([ADR-0154/C1](ADR-0154-the-record-the-view-and-the-notes.md)); a value reached twice is copied once.

### C6: A handler's effect class orders the turn _(enforced: mechanical)_ ^c6

- **Subject**: every command dispatched in one turn, hooks included.
- **Violated when**: a command runs before one its class waits for has settled, a `pure` command
  touches live state, or a cycle over pointer, control and effect edges is dispatched.

A handler declares `effect`: `write` (the default), `read` or `pure`, for the whole invocation. In
source order a `write` waits for every earlier command of the turn but the `pure` ones, a `read`
waits for the nearest earlier `write`, a `pure` command waits for its pointers only. Reads overlap
reads, and every command sees the state the writes before it left. `OUT{}` waits for its references
and no effect ([ADR-0149/C1](ADR-0149-the-run.md)).

The rule orders one run's commands, not transactions: a read-modify-write across two commands is not
isolated, and two runs on one directory share nothing. The handler declares its effect class; A2's
measurement is what checks it.

### C7: A bundled hook runs only code from outside the directory the model writes _(enforced: mechanical)_ ^c7

- **Subject**: every `install` of hooks carrying a `python -m hub.hooks.scripts.<name>` row.
- **Violated when**: such a row is installed while its interpreter, that interpreter's prefix, the
  `hub` or `lion1` it would import, or one of its import paths lies inside the directory.

`load` rewrites a bundled row to lion's own interpreter under `-I`, so neither the directory nor
`PYTHONPATH` supplies its code. `install` checks that interpreter and its prefix, then asks it,
without importing, where `hub` and `lion1` resolve and what its import paths are. When one of those
places lies inside the directory, it refuses every hook before registering any: the model writes
there, and the hook runs on this machine. A probe that cannot answer refuses too. Hooks with no
bundled row install without the check.

### C8: The reference guard refuses what it cannot read, and the tree hook names what moved _(enforced: mechanical)_ ^c8

- **Subject**: the `guard-bash` and `tree-changed` rows of the reference `hub/hooks/hooks.toml`.
- **Violated when**: `guard-bash` lets a push or a discard through behind a git option, or, where
  git has a HEAD, `tree-changed` leaves out a moved HEAD, or a file git lists whose content changed,
  between two turns of one run.

`guard-bash` reads only the git options S4 names; any other option ahead of a push or a discard
makes the line a refusal (`git --no-pager push`), since a pattern match is no shell parser.

`tree-changed` says nothing on a run's first turn, or where git has no HEAD. After that turn it
names, sorted, the files whose content changed since that run's previous turn, tracked or untracked
and not ignored, `.lion/` aside, then a moved HEAD. It reports a failed listing and keeps the last
snapshot. Its state is `.lion/tree_state/`, one file per run named by its id's digest, so no run
compares against or rewrites another's map.

### C9: A hook that does not finish is killed and reaped _(enforced: mechanical)_ ^c9

- **Subject**: every shell hook past its launch.
- **Violated when**: a hook's process outlives the refusal it caused, or a refusal waits on a pipe
  the hook filled.

A hook runs in its own process group; a timeout, a cancel or an exception kills the group, then
tries five seconds each to drain and reap it, filled pipe included; a descendant that left is
abandoned.

### C10: The tree hook keeps a file name whole from git to the notice _(enforced: mechanical)_ ^c10

- **Subject**: the file names `tree-changed` reads from git and prints.
- **Violated when**: a name git lists is altered or refused on the way in, a conflicted path is read
  twice, or the notice shows a name with a control character, a byte that is not UTF-8 or edge
  whitespace other than quoted and escaped.

`tree-changed` reads `git ls-files -z` as bytes, splits on NUL alone and decodes each name as the
file system does, keeping a carriage return or a byte that is not UTF-8. A conflicted path, which
git lists once per index stage, is read once.

The notice shows a name as it is. One that holds a control character (Unicode category Cc, Cf, Zl or
Zp) or a byte that is not UTF-8, or starts or ends in whitespace, is quoted and escaped: `'name\r'`,
`'bad\xff'`, `'name '`. The hook's output is decoded and stripped on its way to the notice; a quoted
name survives both.

## Decisions

### D1: Dispatch as one task per command; `Actor.before` and `Actor.after` beside `Actor.section` ^d1

Serves C1 to C6. `_dispatch` creates a task per `<lact>` under its alias in `pending`; `_perform`
walks C1's order and appends the `RESULT`; `gate` calls the before hooks, `_handle` the handler and the
after hooks. Every
alias holder is checked at dispatch, and `pending` and the effect-wait rows empty as each command
settles, so no RESULT finds its alias taken; that branch reports it under `execution`. The runtime
knows nothing of files.

`Handler.effect` defaults to `write`: the runtime cannot see what a handler touches; a needless wait
costs less than a missing one.

- **Landing evidence**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_hooks.py`,
  `tests/runtime/test_actor_effects.py`. The replacement rebuilt from its fields
  (S8):
  `test_a_before_hooks_replacement_is_a_dict_or_the_specs_instance_rebuilt_through_its_validator`,
  `test_a_replacement_of_another_class_or_one_its_spec_refuses_is_the_hooks_refusal`,
  `test_a_replacement_instance_is_rebuilt_from_its_declared_fields_not_its_computed_ones`,
  `test_a_replacement_instance_keeps_its_aliased_fields_and_its_extras`. The three captures:
  `test_the_request_entered_and_the_return_before_the_after_hooks_ride_the_entry_as_copies`,
  `test_a_capture_copies_a_list_that_holds_itself_once`, `test_a_capture_copies_what_a_tuple_holds`,
  `test_a_hooks_change_in_place_to_an_extra_or_a_set_changes_nothing`,
  `test_a_capture_copies_a_value_reached_twice_once`,
  `test_a_request_that_cannot_be_captured_settles_as_a_result_and_the_run_continues`,
  `test_a_result_too_deep_to_capture_settles_the_command_failed_and_the_run_goes_on`. The effect
  wait (C6), with the class on `Handler` (S9):
  `test_each_class_waits_for_what_c6_says_and_reads_overlap`,
  `test_a_settled_commands_wait_row_is_released`,
  `test_a_write_pointing_at_a_later_write_is_a_circle_and_a_pure_one_resolves`,
  `test_the_class_is_declared_on_the_handler_write_by_default_and_checked`.

### D2: The bus is `lionagi/runtime/bus.py` ^d2

Serves C2. One class, three operations: `subscribe`, `emit`, `drain`; a bounded log of events.

- **Landing evidence**: the event log of any recorded run.

### D3: `hub/hooks/`: `hooks.toml`, shell commands, JSON on stdin, the exit code as the verdict ^d3

> **Not moved here ([ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) A3).** This section describes lion1's.

Serves C4, C5, C7 to C10 for a person. Three array tables, `before`, `after` and `turn`, each row
with `run`, optional `name`, `match` (fnmatch over the command name) and `timeout`. Exit 0 lets a
command run, a JSON object on stdout replacing its arguments and other stdout a log line; exit 2
refuses with stdout as the reason; a turn hook's stdout is a notification line. `lion chat` reads
`.lion/hooks.toml` in its directory, `lion agent` the agent directory's `hooks.toml`. A bundled row
runs under `-I` with lion's own interpreter (C7).

- **Landing evidence**: `tests/test_hooks.py`, among them
  `test_a_before_hook_that_exits_zero_with_text_on_stdout_lets_the_command_run` and
  `test_a_before_hooks_json_keyed_by_a_fields_alias_replaces_that_field` (C4),
  `test_an_after_hook_whose_payload_refers_to_itself_starts_nothing_and_the_result_stands` (C5),
  `test_a_hook_that_fails_after_its_launch_is_killed_and_reaped_before_it_returns` and
  `test_a_timed_out_hook_that_filled_its_pipe_still_returns` (C9),
  `test_writable_editable_hook_origin_is_refused` (C7),
  `test_git_global_options_cannot_hide_push_or_destructive_subcommand`,
  `test_the_tree_hook_names_the_files_that_changed_and_the_head_that_moved`,
  `test_the_tree_hook_keeps_its_baseline_when_git_cannot_list_the_files` and
  `test_the_tree_hooks_state_is_one_file_per_run_under_lion_tree_state` (C8),
  `test_the_tree_hook_keeps_a_carriage_return_in_a_file_name`,
  `test_the_tree_hook_reads_a_tracked_name_that_is_not_utf8`,
  `test_the_tree_hook_names_a_changed_file_whose_name_is_not_utf8`,
  `test_the_tree_hook_reads_a_conflicted_file_once`,
  `test_the_tree_hook_shows_a_name_as_it_is_or_quoted_and_escaped`,
  `test_the_notice_the_actor_gets_keeps_a_carriage_return_ending_a_file_name`,
  `test_the_notice_the_actor_gets_keeps_a_file_name_whole_where_whitespace_edges_it`,
  `test_the_notice_the_actor_gets_shows_a_changed_file_name_that_is_not_utf8_escaped` and
  `test_the_notice_the_actor_gets_shows_a_removed_file_name_that_is_not_utf8_escaped` (C10); the
  console test that installs a directory's hooks.

## Alternatives

| approach                                             | rejected because                                                                    |
| ---------------------------------------------------- | ----------------------------------------------------------------------------------- |
| Native tool calling as the command channel           | a provider's wire format; several calls per response exist, but a pointer from one call into another has no native form (ADR-0151) |
| Governance in the loop                               | every new capability touches the loop; here it is a `requires` set on a handler     |
| Durable-effect plumbing (Executor, Action, Envelope) | none of it is needed for a handler that returns a value                             |
| Bus events for the gate                              | an event cannot refuse; a gate must, and must fail closed                           |
| Hooks in Python only                                 | the person at the console has a directory and a shell, not a Python package        |
| A shell after hook that rewrites the result          | a shell verdict on a value is a second parser; a Python after hook does it          |
| Effect domains named by resource (a path, a key) | on the bench three classes save 17% of the serial steps and no turn needed a name; names are a later record when a measured block asks for them (S7) |
| One class, ordered or pure | reads are one command in three on the bench and overlap only under a `read` class (S7) |

## Consequences

- **S1**: A tool is a handler and nothing more; the bus log is the run's trace.
- **S2**: A failed or refused command costs the model one turn to read, never the run; the reason is
  in the result. The exceptions are the job's: an output refused `max_refusals` times in a row, and
  a bound `extend` would not raise ([ADR-0150](ADR-0150-the-bounds.md)).
- **S3**: A slow hook slows every command it matches; `match` and `timeout` are the person's levers.
- **S4**: _Not moved here ([ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) A3); this describes lion1._ The reference file `hub/hooks/hooks.toml` carries `no-secrets` over `read*` and `search`,
  `guard-bash`, `audit`, `clock` and `tree-changed`. A path or glob that looks like a secret is
  refused unless git tracks it. The bash guard refuses the network into a shell, a recursive delete
  of the tree or above it, `sudo`, a push, and `git checkout .` with its kin, reading git's `-C`,
  `-c`, `--git-dir`, `--work-tree` and `--` before the subcommand (C8).
- **S5**: _Not moved here ([ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) A3); this describes lion1._ A directory's `hooks.toml` is executable configuration: `lion chat` runs what the
  directory holds, so opening a directory is trusting its hooks, as with any tool that reads a local
  config. A table that names no event is refused by name, so a misspelled one never loads as nothing.
- **S6**: `Context.get` reads only what is settled: an alias's value, a record name or a note. A
  pending alias raises `KeyError` at once, as an unknown name does, so no handler waits on another
  through `get`; a value a handler needs from a pending command reaches it as a pointer in its call,
  where the check at dispatch sees the edge. A command that never returns is cancelled at the
  settle's deadline, what `time_budget` leaves (C1, ADR-0150/S3); with no budget it holds the
  settle.
- **S7**: On the 50-instance bench, 1722 commands in 733 turns: `run` 982, ordered whichever way,
  and 609 reads; three classes save 253 of 1458 serial steps over two on the 469 turns with two or
  more commands, 17%. One turn wrote 81 commands.
- **S8**: Owed with D1, landed with it. A before hook's replacement is a dict or an instance of the
  Spec, either rebuilt from its fields, since a class is no receipt and a stable validator
  ([ADR-0148](ADR-0148-the-actor-and-its-privileges.md) S4) makes the build count immaterial; another class is refused. A
  validator's failure on the rebuild is the hook's failure and refuses the command. Each hook works
  on a copy (C5), so a change in place changes nothing and only a returned replacement counts.
  Private attributes and custom mutable objects stay shared.

- **S9**: Owed with D1, landed with it: the effect wait of C6, with the class on `Handler`. Before
  it landed, every command waited on its pointers only, as C6 says a `pure` one does. A write that
  points at a later write of its turn now closes a circle and is refused `invalid`. The commands that
  read files, search and read the web declare `read` (`lionagi/handlers/`); one that declares nothing
  waits for the one before it.
- **S10**: Amended 2026-12-28. A before hook's answer that is neither None, a string, a dict nor an
  instance of the Spec refuses the command, and the reason names the class of what it returned. lion1
  let such an answer change nothing, so a hook that answered `False` to mean no let the command run:
  a gate that fails open on an answer it does not know. A `before_model` hook already refused one.
