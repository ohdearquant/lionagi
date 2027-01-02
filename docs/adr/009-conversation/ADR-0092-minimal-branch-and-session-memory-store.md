# ADR-0092: The memory of a Branch and of a Session

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: conversation
- **Date**: 2026-07-09
- **Relations**: texts that a model is shown before its turn come from a context provider, in [ADR-0008](ADR-0008-pre-turn-context-provider-execution-and-attribution.md). The
  store of the runs is another thing, in [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md) D2. The text of 2026 is [this file before
  2027-01-01](https://github.com/ohdearquant/lionagi/blob/e6b6d6e0e61b461954276df052ea0badc7b4b68a/docs/adr/ADR-0092-minimal-branch-and-session-memory-store.md)

## Context

A program may want to remember more than the messages of a conversation: what it learned of a user, a result that another Branch will need. Where that is kept, and how it is
searched, differs from one program to another. What a program can share is the place where it is found, which is `branch.memory`, and the few calls it answers.

## Decision

### D1: a memory is anything with three async methods

| method | what it does |
| --- | --- |
| `store(item)` | keeps a `MemoryItem` and returns its id |
| `retrieve(item_id)` | gives the item of that id, or None |
| `search(query)` | gives a list of the items that a `MemoryQuery` finds |

- **`MemoryItem`** has a `content`, which may be anything, `tags`, and the `id`, `created_at` and `metadata` of each `Element`.
- **`MemoryQuery`** has `text`, `tags`, `filters` and `limit`, which is 20 unless it is given. A field it does not have and a negative `limit` are errors.
- **`MemoryStore`** is a protocol, so a store need not be derived from a class of lionagi. `isinstance` sees only that the three names are there.
- **What each store promises** is that an item is found by its id, with its content and its tags. How a search matches, what it gives first, and whether an item is found at once,
  each store says for itself. Its errors come through as they are, and the program closes what it opened.

- **Violated when**: lionagi calls something else on a memory than these three, or a query leaves out a field it was given without an error.
- **Test**: `tests/conversation/test_memory.py`.

### D2: lionagi's own store is a dict in the process

`InMemoryStore` is there without any setup, and what it holds is gone when the process ends.

- **An item is kept as the object it is**, and under its id. One with the id of another takes its place. A change of an item that was found is a change of what is stored.
- **A search** goes through all items in the order they came. `text` is looked for in the content as a text, in small and capital letters alike. Of `tags` one is enough. Of
  `filters` all have to be equal to what `metadata` has under these keys, where a missing key counts as None. What is not given, or empty, leaves nothing out.

- **Violated when**: using a memory needs a file, a service or another package.
- **Test**: `tests/conversation/test_memory.py`.

### D3: the Branches of a Session share its memory, unless one came with its own

- **Given or made.** `memory=` of `Branch` and `Session` takes a store. Without it an `InMemoryStore` is made when `memory` is first read, or when a Branch joins the Session.
- **A Branch that joins a Session** takes the Session's memory if it has none yet. One that was given a memory, or whose `memory` was read, keeps its own, also in the Session and
  after it leaves. So nothing it remembered is lost, and nothing is shown to others that they were not meant to see.
- **It is set once.** `memory` cannot be assigned, so a store is not changed under a call that uses it.
- **A clone** begins without the memory of its Branch, and takes that of the Session it joins. What is saved of a Branch or a Session has no memory in it.
- **A clone that a flow makes** has the memory of the Branch it is made from: it does a part of that Branch's work, and whether an operation runs on a clone depends on what else may
  run beside it.

- **Violated when**: joining or leaving a Session changes the memory of a Branch that had one, or an operation of a flow finds another
  memory than that of the Branch it was given to.
- **Tests**: `tests/conversation/test_session.py`, `tests/conversation/test_state.py`, `tests/operations/test_context_providers.py`.

### D4: lionagi does not use it by itself

No operation stores a message there or looks for something in it. A program does, in its own code, in a tool or in a context provider. What is worth remembering, and what of it a
model should be shown, is known to the program alone.

- **Violated when**: an operation reads or writes the memory and the program did not ask for it.
- **Test**: none. The one line of `lionagi/operations` that names it hands it to the clone of a flow (D3).

## Alternatives considered

- **No store of its own, only the protocol.** `Branch().memory` would then be an error until a program has written or chosen a store.
- **A file as the default.** It would outlast the process, and bring a path, a lock and a schema to programs that never asked for one.
- **More methods**, to change, delete, rank or close. Nothing in lionagi would call them, and each store would have to have them.
- **The Branch or the Session as a part of a query.** One store could then be shared and still be parted. Which store a Branch has says that already.

## Amendment 1 (2027-01-01): what holds for 2.0

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice. This text
replaces the record of 2026-07-09.

- **A query is checked.** A misspelled field was left out without a word, so that `MemoryQuery(tag=["a"])` found items of any tag. A `limit` of -1 gave all items but the last.
- **A dict holds the items** in place of a `Pile`, which is gone (ADR-0162 D2).
- **Left with what they were about**: the settings for storage and embedding, the column of the message table for an embedding, and the state database (D5, and the first delta),
  which are in 1.x.
- **Left without another place**: the second delta, which asked for filters that mean the same in every store, and D1 says that each store says it for itself; the consequences;
  the notes; and of the alternatives a manager between a Branch and its store, and the settings as a way to choose one.

## Amendment 2 (2027-01-02): the clone of a flow has the memory of its Branch

D3 changes: such a clone had the Session's memory, also when the flow's Branch came with its own.

- **Origin**: a failure that was measured. A context provider that reads `branch.memory` found nothing in the operations a flow ran on clones, and with `max_concurrent=1` it found
  what the program had stored.
- **What it gives up**: an operation that stores something from a clone stores it in the Branch's own memory, where the Session's other Branches do not find it.
- A clone that the program makes is as before.
