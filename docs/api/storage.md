# Stores

## The record of runs

A Branch records each chat and run in its store: what was asked, what the model said, and each call with its result.
The store is in memory unless you give one. `SqliteStore` keeps it in a file:

<!-- the model answers: ["Paris."] -->
```python
import tempfile
from pathlib import Path

from lionagi import Branch
from lionagi.runtime import SqliteStore

with tempfile.TemporaryDirectory() as folder, SqliteStore(Path(folder, "runs.db")) as store:
    branch = Branch(chat_model="openai/gpt-4.1-mini", store=store)
    await branch.communicate("What is the capital of France?")
```

A Session's store is used by its Branches, and also keeps each flow and its steps. A store of your own has the
methods of `lionagi.runtime.RunStore`. When a run cannot be recorded, the operation fails rather than go on without
a record.

## The conversation

To save a conversation and take it up later, use `Branch.to_dict` and `Branch.from_dict`, as the
[Branch page](branch.md#copy-save-and-restore) shows. To send each turn to a store elsewhere as it happens, give
`on_turn`: it is called with what was asked before the model is, and then with the answer.

<!-- the model answers: ["Hello."] -->
```python
from lionagi import Branch

turns = []
branch = Branch(chat_model="openai/gpt-4.1-mini", on_turn=turns.append)
await branch.communicate("Say hello.")
assert len(turns) == 2
```

When `on_turn` raises, the operation goes no further, so no answer is given that was not kept.

## Memory

`memory` is for what a program wants to remember beside the messages. A Session's is shared by its Branches:

```python
from lionagi import MemoryItem, MemoryQuery, Session

session = Session()
branch = session.new_branch()
await branch.memory.store(MemoryItem(content="The user prefers metric units.", tags=["user"]))
found = await session.memory.search(MemoryQuery(text="metric", limit=5))
assert found[0].content == "The user prefers metric units."
```

`InMemoryStore` is the default. A store of your own has the methods of `MemoryStore`: `store`, `retrieve` and
`search`.
