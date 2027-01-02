# ADR-0148: The actor and its privileges

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: actor
- **Date**: 2026-09-23
- **Relations**: taken over from lion1 by [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); the full text of 2026 is on
  [`release/1.x`](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0148-the-actor-and-its-privileges.md)

## Context

A program that lets a model act has to say who acts, what the model may ask for and what it is allowed to do. When several models work at once, each has to be told from the
others, or none of them can be held to anything. This record is about that unit. What it does with one task is the run ([ADR-0149](../005-run/ADR-0149-the-run.md)).

- **actor**: one party that runs, with a name, its handlers, its privileges, its hooks and its inbox.
- **command**: what a model asks for by name, with arguments.
- **Spec**: the Pydantic class of a command or of an output. Its instance is the request.
- **handler**: the function that does what a command asks for.
- **Operable**: the Specs an actor has handlers for, by name.
- **privilege**: a name that a handler asks for and an actor or a profile holds. It means nothing beyond that.
- **profile**: the hat an actor wears for one run: some of its Specs, some of its privileges, the prose of the role, the language, and defaults for the bounds.

## Decision

### C1: the Spec's class is what the model is told and what its arguments are held to

The name of a Spec is its `__spec_name__`, or else the name of the class in snake_case. The guidance is made from the class: its name, the first line of its docstring, and each
field with type, default, description and limits. A model that a field holds is told the same way, once, however deep it lies, since by its name alone its fields would be a
guess. A dataclass, a TypedDict, a named tuple and an alias of a type are told as their JSON schema, and by their name if they have none. An `Enum` and a `Literal`
are told by their values, a union by its members, and any other type by its name.

The arguments of a command are validated by the same class. What it finds wrong is the text the model reads next.

A Spec's validators run before the privilege is looked at (C4). So they look at the arguments and at nothing else: whether a path exists or a service answers is the handler's
question. Built again from its own fields a request stays the same, since it is built again when a hook replaces it ([ADR-0152](../006-command/ADR-0152-command-handling-the-bus-and-hooks.md)).

- **Violated when**: the model is told of a field that the class does not have, or arguments are held to anything but the class.
- **Tests**: `tests/runtime/test_spec.py`.

### C2: what an actor can be asked is what it has handlers for

`register` adds the Spec and its handler in one step, and a second class under a name that is taken is refused. Four commands come with every actor: `context.hide`,
`context.show`, `context.summarize` ([ADR-0154](../007-record/ADR-0154-the-record-the-view-and-the-notes.md)) and `run.more` ([ADR-0150](../005-run/ADR-0150-the-bounds.md)).

- **Violated when**: a name is in the Operable without a handler, or stands for two classes.
- **Tests**: `tests/runtime/test_spec.py`, `tests/runtime/test_actor.py`.

### C3: a profile asks for nothing its actor does not have

A Spec that is not in the Operable, or a privilege the actor does not hold, is a `ProfileError` before the run has a row. Without `specs` a profile has all of the actor's
commands, and under the language `plain` none ([ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md) D2). Its name is any text, and is on the row of each of its runs.

A profile has no address, no key and no model: the backend is an argument of `run`. Two of its runs at once are two runs of one actor, which share its handlers, hooks and bus,
and neither waits for the other.

- **Violated when**: a run begins under a profile that asks for more than its actor has.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_actor_edges.py`, `tests/runtime/test_plain.py`.

### C4: a handler runs only under a profile that holds what it requires

The privileges a handler requires are compared with those of the profile once the arguments are valid and before any hook. So the refusal is about a request that makes sense, and
a hook sees no command that the profile could not run. The result's reason is `privilege`, and it names what is missing.

- **Violated when**: a handler runs under a profile without one of its privileges, or a hook is asked before this is known.
- **Tests**: `tests/runtime/test_actor_execution.py`.

### C5: the system message tells the model of the profile's commands and of no others

The system message is the prose of the role with that of the conversation, how to write commands in the profile's language, the profile's commands, and the outputs when the
request names any. The prose is the program's own and can say anything. The rest is made from the profile's Specs and the request. Under `plain` the message is the prose alone. A
command the model was not told of is refused all the same when it is asked for. Under `plain` a reply is not read for commands, so there is none to refuse.

The notices of a later turn hold to this too. A model that keeps writing no command is shown a call of one of the profile's commands, in the profile's language, and the notices
about entries that are folded or out of view name `context.show` to a model that has it.

This holds for commands that the runtime runs. A backend with tools of its own could act beside it, and [ADR-0157](../008-backends/ADR-0157-backends-and-integrations-on-the-runtime.md) has
what is done about that.

- **Violated when**: the message or an example in a notice names a command outside the profile, or the message leaves one of the profile out.
- **Tests**: `tests/runtime/test_lndl_guidance.py`, `tests/runtime/test_actor.py`.

## Alternatives considered

- **A schema of its own beside the class**, with an adapter for each provider. The class has all of it, and two descriptions come apart.
- **Refuse at the call and tell the model of everything.** A call that is refused costs a turn. A name that was not told costs nothing.
- **Privileges on the profile alone.** It could then hold what its actor was never given.
- **Levels of privilege, or a language for policies.** Sets of names, and whether one holds another, answer all that the runtime asks. A policy is the program's, in a hook.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice.

- **A profile may have any name.** It had to be ASCII letters, digits, `_`, `.` and `-`, because lion1 kept profiles as files. 2.0 keeps none. The rule had a cost: an operation that a
  program registered as `分析` was in the store as `operation.__`, and so was every other name of two such characters.
- **D1 to D3, S1 to S4 and the assumptions have left as sections.** D1 is in C2 and C3, D2 in C5, D3 in C4, S3 in the definition of a privilege and S4 in C1. A1 was
  about what a benchmark of lion1 had shown.
- **Four of them have no other place.** S1: a new command is one class and one function, and Pydantic is the one dependency of the runtime. The first is what `register` does, and the
  second is no longer so, since the runtime uses `lionagi.ln`. S2: all that a model may say can be read from its prompt. A2: a model seldom asks for a command it was not told of.
  A3: privileges are few and named by a person. Nothing in the code rests on these three, and none was measured.
- **The lines about notes have left**, because the runtime keeps none (ADR-0147 D3).

## Amendment 2 (2027-01-02): a notice names only what the model has

C5 had two exceptions, which the record of 2027-01-01 wrote down as they were in the code. Run on that code, both failed the model. Under the language `program` a model that had
written nothing twice was told to write `<lact a1>list_dir(path=".")</lact>`, a tag that this language does not have and a command that its actor did not have. A model without
`context.show` was told to reopen an entry with it, and the call would have been refused. The exceptions have left.
