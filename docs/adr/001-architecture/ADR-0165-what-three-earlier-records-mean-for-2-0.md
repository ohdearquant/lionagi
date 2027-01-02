# ADR-0165: What the declaration, dispatch and action records mean for 2.0

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: architecture
- **Date**: 2026-12-31
- **Relations**: says what 2.0 has in the place of D6 and D7 of ADR-0119, of
  [ADR-0120](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0120-interception-observation-and-durable-delivery-planes.md) and of
  [ADR-0121](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0121-authoritative-action-execution-and-native-agent-harness.md), which are on
  `release/1.x`

## Context

Three records of August 2026 planned a rebuild of 1.x: registries as values with an owner for each item, hashes of declarations that last, five kinds of hooks
and events, and one place through which every tool call goes. 2.0 was then built on another runtime. This record says where each of these needs is met in 2.0,
and which are not met because nothing asks for them.

## Decision

### D1: what is registered is kept on the object it is for

| what is registered        | where it is kept                          | who sees it                                          |
| ------------------------- | ----------------------------------------- | ---------------------------------------------------- |
| tools                     | the `Branch`, or the actor                | that Branch or actor, and its clones                 |
| operations                | the `Session`                             | that Session                                         |
| hooks                     | the `Session`, the `Branch` or the actor  | what is in or under it                               |
| context providers         | the `Branch`                              | that Branch                                          |
| providers and models      | `lionagi/backends/configs`, read once     | everyone                                             |
| plugins                   | `PluginRegistry`, one for the process     | everyone, once the user has trusted the plugin       |
| classes that may be loaded | allowed prefixes, one set for the process | everyone, after a call of `register_type_prefix()`   |

The last two are for the process because a plugin is installed for a user of the machine, and a class is found by its name wherever it is loaded. Neither is
filled by an import: importing a module of lionagi registers nothing. Two Branches with different tools in one program do not reach each other.

- **Violated when**: importing a module of lionagi changes the allowed prefixes or the plugins.
- **Test**: `tests/test_import_registers_nothing.py`.

### D2: a declaration has no hash that lasts

`ln.hash_obj()` is for sets and dicts inside one process. A run store keeps the entries of a run, and a saved Branch or Session keeps what it had. Neither is
signed or compared by a hash, so there is no format of bytes that would have to be kept the same from release to release.

### D3: a check and a listener are different things

`before` may refuse a command or change its arguments, `before_model` may refuse a request to the model, and `on_turn` may refuse a prompt. `Session.on` hears
what happened, and what fails in it stops nobody ([ADR-0161](../006-command/ADR-0161-hooks-and-events-of-a-session.md)). A message to an actor goes to its inbox ([ADR-0160](../004-actor/ADR-0160-delegation-between-actors.md)). 2.0 delivers
nothing that outlives the process.

### D4: every tool call goes through the actor

`Branch.act`, `operate`, `ReAct`, `run`, a tool the model calls natively and a tool of an MCP server all end in the actor, which has one order of steps for a
call ([ADR-0152](../006-command/ADR-0152-command-handling-the-bus-and-hooks.md) C1). A command-line agent runs with its own tools off and calls the Branch's tools, so its calls
go there as well ([ADR-0157](../008-backends/ADR-0157-backends-and-integrations-on-the-runtime.md) D6). In 1.x there were three ways to a function, and a check on one of them did
not hold for the others.

What a tool does inside itself is its own. A function that a program gives as a tool can call another, and no check is asked about that.

- **Violated when**: lionagi calls a tool for a model and the hooks of the Branch or the Session are not asked.
- **Tests**: `tests/conversation/test_hooks_and_events.py`, `tests/runtime/test_actor_hooks.py`.

## Alternatives considered

- **Build the registries and the hashes of ADR-0119 first.** A store of policies, or a cache over several machines, would need them. 2.0 has neither.
- **Keep ADR-0121 open as a plan.** It has fourteen stages, and most of them replace code that 2.0 does not have.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own
choice.

- **D5 has left.** It listed which issues to close, and they are closed.
- **Two duties have left.** The record asked that a new registration for the whole process, and a new way to call a tool, each be explained in a record. Nobody
  had asked for that and nothing held it. What is registered where is said in D1, and that a call goes through the actor is D4.
- The account of each part of ADR-0120 and ADR-0121, and of what 1.x keeps of them, has left. It is in the
  [history of this file](https://github.com/ohdearquant/lionagi/commits/main/docs/adr/ADR-0165-what-three-earlier-records-mean-for-2-0.md).
