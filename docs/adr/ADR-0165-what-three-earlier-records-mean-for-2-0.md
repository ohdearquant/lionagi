# ADR-0165: What the declaration, dispatch and action records mean for 2.0

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: implemented: it asks for no code
- **Area**: governance
- **Date**: 2026-12-31
- **Relations**: ends the open parts of [ADR-0119](ADR-0119-deterministic-declaration-and-configuration-substrate.md) (D6, D7) and
  [ADR-0120](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0120-interception-observation-and-durable-delivery-planes.md) (D2 to D9); supersedes
  [ADR-0121](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0121-authoritative-action-execution-and-native-agent-harness.md), whose place on the 2.0 line
  [ADR-0148](ADR-0148-the-actor-and-its-privileges.md), [ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md),
  [ADR-0157](ADR-0157-backends-and-integrations-on-the-runtime.md) and [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md) have

## Context

The facts below were read at commit `a34e22fa5dafb23db00578ea7e766350c353f829` of `main` and at
`60372bc3be54e70431feae363e5d27f3ad9a4668` of `release/1.x`.

Three records of August 2026 describe a large rebuild of the code that is now 1.x: how a declaration is written and identified
(ADR-0119), how hooks, events and deliveries are told apart (ADR-0120), and one place through which every tool call goes (ADR-0121).
Each has an epic: #3252, #3258 and #3257. Since then 2.0 was built on another runtime, and 1.x takes fixes only.

- **P1: the records read as work that is owed.** ADR-0119 lists registry snapshots and durable serialization as open, ADR-0120 has one of
  its seven phases, and ADR-0121 is not started. Someone who looks for what 2.0 still needs finds three designs for code it does not have.
- **P2: their work was already set aside, piece by piece.** The kernels of ADR-0120 (#3265), its one schema for external hooks (#3280)
  and the first phase of ADR-0121 (#3259) are closed and not planned. The epics and four issues under ADR-0119 stayed open.
- **P3: one of them holds a requirement that 2.0 must meet.** "No tool call goes around the checks" is as true for 2.0 as it was for 1.x.
  Which record says so on `main` is not written anywhere.

| Concern | Decision |
| --- | --- |
| Registries as composed snapshots | D1: not in 2.0. What a program registers belongs to the object it registers it on |
| Durable snapshots, digests, references to functions | D2: not in 2.0. The first feature that needs one brings it |
| The planes of hooks, events and deliveries | D3: ADR-0161 decides them for 2.0, and what is durable stays in 1.x as it is |
| One authority for tool calls | D4: the actor of the runtime, by the records of the runtime. ADR-0121 is superseded |
| The issues | D5: which close and which stay |

Out of scope:

- Which classes a saved element may name when it is loaded. That is #6069 and gets a record of its own before 2.0.0.
- [ADR-0044](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0044-agent-prompt-directives-and-executable-permissions.md) and
  [ADR-0087](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0087-evidence-backed-governed-execution.md), both proposed and not started. A permission policy that is written as data, and
  evidence that a third party can check, are features 2.0 may still get. Where they name the executor of ADR-0121, read the actor (D4).
- [ADR-0122](ADR-0122-feature-boundaries-and-optional-runtime-profiles.md), whose Amendment 1 says what of it holds in 2.0.

## Decision

### D1: a registration belongs to an object

ADR-0119 D6 wanted each registry to be an immutable value, put together from fragments at a named place, with the owner of every item on
record. 2.0 has no such value. `release/1.x` has the two classes for it, `Registry` and `RegistryFragment` in
`lionagi/ln/types/registry.py`, and they did not come over.

What D6 was to prevent is that importing a module, or making something in one part of a program, changes another part. In 2.0:

| What is registered | Where it is kept | Who sees it |
| --- | --- | --- |
| tools | `Branch.tools`, or the actor for a program on the runtime | that Branch or actor, and its clones |
| operations | the `Session` | that Session |
| hooks | the `Session`, the `Branch` or the actor (ADR-0161 D1) | what is in or under it |
| context providers | the `Branch` | that Branch |
| providers and models | `lionagi/backends/catalog.py`, a constant | everyone, and nothing adds to it |
| plugins | `PluginRegistry`, one for the process ([ADR-0088](ADR-0088-plugin-system.md)) | everyone, once the machine's user has trusted the plugin |
| classes that may be loaded | allowed prefixes, one set for the process | everyone, after a call of `register_type_prefix()` |

- **The rule.** Importing a module of lionagi registers nothing. The one exception was the name of a subclass of `Node`, and it left with
  `Node` ([ADR-0164](ADR-0164-a-flow-without-a-graph-class.md) D4). A new kind of registration is kept on the object it is for. One that has to be
  kept for the process is filled when the program asks for it, never by an import, and its record says why.
- **What holds it.** `tests/test_import_registers_nothing.py` imports every module of lionagi and finds the allowed prefixes and the plugins
  as they were. A registry that someone adds for the process is not known to that test: that it gets a record, and a line there, is held by
  review.
- **Not kept from D6**: fragments, the owner of each item, versions of a registry, and overrides on record. A tool registered twice on a
  Branch is refused unless the program says `update=True`.
- **Plugins and the prefixes stay as they are.** Both are for the process on purpose: a plugin is installed for a machine's user, and a
  class is found by its name wherever it is loaded.

**Why this way.** Two Branches with different tools, two profiles in one process and a module that is imported twice were the cases D6 named.
They hold when the registry is a member of the object. A composed value would add who put an item there. Nobody has asked for that in 2.0,
and the closed parts of #3293 were set aside for the same reason.

### D2: no digest until something needs one

ADR-0119 D7 defines `SnapshotEnvelope`, canonical bytes, a digest named `sha256-v1` and `CallableRef`. Neither line has any of them. Those
who were to use them were a schema of the 1.x database, the policy snapshots of ADR-0087 and the Run contracts of 1.x.

2.0 does not need them for what it does. A run store holds the entries of a run, a saved Branch or Session holds what it had, and neither is
compared by a hash or signed. `ln.hash_dict()` is for sets and dicts inside one process and says so.

- **When it comes.** A feature that compares, signs or caches something across processes defines the bytes it hashes, in its own record. The
  rules of D7 are the place to start: a domain and a version inside the bytes, no hash of Python's own, nothing hashed that has an unresolved
  value, and no function hashed by its name alone.
- **ADR-0119 is otherwise as it was**, but for its Amendment 1, which makes equality plain. D1 to D5 and D8 hold for what 2.0 has kept of them, `Undefined`, `Unset`, `Params` and
  `DataClass`. [ADR-0163](ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) says what became of `Spec` and `Operable`.

### D3: hooks and events are those of ADR-0161

ADR-0120 names five planes. In 2.0 each has one place or none:

| Plane | In 2.0 | In 1.x |
| --- | --- | --- |
| work that runs | an operation and a command of the runtime (ADR-0152 C1) | `Event`, processors, executors |
| a check that may refuse or change | `before`, `before_model`, `on_turn` (ADR-0161 D1, D3 and Amendment 1) | `HookBus`, `HookRegistry`, the gate of a Session |
| hearing what happened | one bus, `Session.on` (ADR-0161 D2). It can not refuse, and what fails in it stops nobody | `SessionObserver`, signals |
| a message to an actor | the inbox of an actor ([ADR-0160](ADR-0160-delegation-between-actors.md)) | `Session.send`, `receive` |
| delivery that outlives the process | none. A run store keeps a run; it sends nothing | the outbox and the callbacks at the end of a run |

- **The separation it asked for holds.** A check and a listener are different calls on different lists. A listener can not refuse, and a
  refusal does not keep the event from the listeners: a refused command is told as `command.settled` with its reason.
- **D5 and D6 of ADR-0120**, durable delivery and hooks that are commands, are about the state database and the command line. Both are on
  `release/1.x` alone. They stay as they are there and are repaired where they are wrong.
- **Amendment 1 (D9)**, which wakes an observer once at a boundary and not for each row, is not built and is not going to be on 1.x: it is a
  feature. A program on 2.0 that wants it hears `run.completed` or `flow.operation.completed`.
- **Phases 1 to 6** are not carried out. Two shared kernels under the dispatchers of 1.x would have changed how 1.x works inside and nothing
  that its users see.

### D4: the actor is the one authority for a tool call

ADR-0121 D1 says that every call lionagi makes of a function, a built-in tool, a plugin's tool or an MCP server's goes through one executor.
In 2.0 that is `Actor.call` for one call and the actor's turn for what a model asks. Both go through the same function of the actor, so the
steps and their order are the same. The table says where each decision of ADR-0121 went.

| ADR-0121 | In 2.0 |
| --- | --- |
| D1 one executor | The actor. `Branch.act`, `operate`, `ReAct`, `run`, a tool the model calls natively and a tool of an MCP server all end in it. `FunctionCalling` is a record and can not run itself |
| D2 the manager only resolves | `Branch.tools` finds the tool. Its `invoke` hands the call to the actor |
| D3 typed requests and decisions | The validated request is an instance of the tool's own class. A result carries `ok`, `error` and a `reason` of six: `unknown`, `invalid`, `privilege`, `refused`, `failed`, `cancelled` |
| D4 one order | ADR-0152 C1: name, arguments, privilege, `before`, the function, `after`. Arguments a hook changes are validated again, and a hook that comes later judges the changed ones |
| D5 a declared policy | Privileges that a handler requires and a profile holds (ADR-0148 C4), and hooks. A policy written as data is ADR-0044's and is not built |
| D6 a harness for command-line agents | Not needed. The program runs with its own tools off and gets the Branch's tools from a server lionagi runs, so each of its calls passes the actor (ADR-0157 D6) |
| D7 what is contained | Nothing is claimed. A handler is Python that the program trusts (ADR-0152 C3), and a sandbox is the host's |
| D8 capabilities are negotiated and fail closed | A release of an agent's program is measured before it is offered, and one that was not measured is refused or checked where it runs (ADR-0157 D6 with Amendments 4, 7 and 9) |
| D9 names of the executors | The old classes are gone ([ADR-0162](ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md)) |
| D10 outcomes and evidence | The run's record has the request, what the function returned, the result after the hooks and whether it ran (ADR-0152 C5). Evidence for a third party is ADR-0087's and is not built |

- **ADR-0121 becomes superseded by this record.** It was never accepted as a whole and never started. Its three later parts go with it: the
  accepted amendment on what each worker reports of its MCP servers (#2956), and the two proposed ones on grants and on the handoff. All three
  describe workers that `li` starts, and none of it is built. What 1.x answers when a worker is submitted, `declared_mcp_servers`,
  `excluded_mcp_servers` and where the configuration was read, is older than the amendments, which name it as what was there already.
- **What a tool may still do.** The function a program gives as a tool is its own and it can call it. That is no call by lionagi and passes no
  check, as before.
- **A new way to call a tool** goes through the actor, or the record that adds it says why not. This is the rule P3 found missing.

**Why this way.** ADR-0121 has fourteen stages, four profiles and an evidence store because 1.x had three routes to a function and agents whose
tools lionagi only watched. 2.0 removed the routes and turned those tools off. What is left of the need is a policy as data and evidence. Each
has a record of its own that can be taken up without this one.

### D5: the issues

| Issue | What happens |
| --- | --- |
| #3252, #3293, #3296, #3331 | closed by D1 and D2. The slices of #3252 that were finished are in the code |
| #3332 | closed. The registry of classes leaves with `Node` ([ADR-0164](ADR-0164-a-flow-without-a-graph-class.md) D4), and what may be loaded is #6069 |
| #3258 | closed by D3. The requirement it took over from #1698, that runs which name the same resource wait for each other over the whole machine, is a feature of the command line. 1.x takes none, so it is not planned |
| #3257 | closed by D4 |
| #1196, #1381, #3026 | stay. They name ADR-0121 as a neighbour and ask for something of their own |

An issue is closed when this record is on `main`, with a line that names the decision.

## Consequences

- The list of what 2.0 owes gets shorter by three designs, and what remains of them has a name: #6069, ADR-0044 and ADR-0087.
- A reader of the three records finds at their top what holds. ADR-0119 stays on `main`, where its code is. **Amended 2027-01-01:** ADR-0120
  and ADR-0121 are on `release/1.x`, as every record is whose code is only there, and so are ADR-0044 and ADR-0087. A link to one leads there.
- Given up: the owner of a registered item, a version of a registry, a digest of a declaration, and one contract for programs that run
  their own tools. A program that needs the last keeps to 1.x, or runs that agent as a function it hands to a Branch as a tool.
- Given up too: a report by each command-line worker of the MCP servers it really reached, and the refusal of a worker before its first model
  call when that report is missing or wrong (the accepted amendment of ADR-0121). Someone who starts workers with `li` on 1.x has the servers
  the submission declared and left out, and the line `[mcp] N server(s) from <file>` with their names that a worker prints when it starts.
  Both say what the worker was given. Neither says what connected.
- And given up: that runs which name one resource wait for each other across processes. A caller who needs that takes a lock of its own around
  the run, such as `flock` on a file.
- To take D1 or D2 back costs a new record and no change of what is there: both would be additions. To take D4 back would mean a second way to
  call a tool, which is what ADR-0121 was against as well.
- One duty is new. Whoever adds a registration for the whole process, or a call of a tool that does not go through the actor, has to say why
  in a record.

## Alternatives considered

- **Build ADR-0119 D6 and D7 in 2.0 first, and the rest on them.** That was the order of August. It would give every declaration an identity
  that lasts, which a store of policies or a cache over several machines needs. It lost because nothing in 2.0 reads such an identity, and
  a format of bytes that no one reads is still one that has to be kept.
- **Keep ADR-0121 open as the plan for 2.1.** Its typed decisions tell a delay from a refusal, which the six reasons do not. It lost because
  its first three phases replace code that 2.0 no longer has. A delay can become a seventh reason when a program needs it.
- **Move the three records to `release/1.x`.** The index does that for records whose code is only there. It lost for ADR-0119, which has code
  and tests on `main`. **Amended 2027-01-01:** the other two are moved. Kept here, they were read as designs of 2.0, which is P1 again, and a
  record that cites one can link to it on that branch.
- **Close the issues and write no record.** That leaves P1 and P3: the records would go on asking for the work, and the rule on tool calls
  would have no place on `main`.
