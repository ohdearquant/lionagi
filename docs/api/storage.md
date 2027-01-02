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

    run = branch.messages[-1].metadata["run"]
    assert (await store.result(run))["outcome"] == "success"
    assert "Paris." in [entry.content for entry in await store.history(run)]
```

An answer names its run in `metadata["run"]`. `result` gives the run's row: how it ended, its error, its turns and
its cost, `None` when none is known. `history` gives what the model was shown in
it and what was said, in order, so earlier turns are in it too. A run the store does not have raises a `StoreError`.

The file holds the conversations as they were. `SqliteStore` makes it for its owner alone, and leaves the permissions of a
file that is already there as they are: `chmod 600 runs.db*` changes those of one that was made before.

The cost is the sum of what the answered calls are known to have cost. A call that failed, or one the provider named no
cost for, adds nothing, so the real cost can be higher.

`calls`, on the two stores of the package, gives the calls of a model in a run: what each took and how it ended.

<!-- the model answers: ["Paris."] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini")
await branch.communicate("What is the capital of France?")

(call,) = await branch.actor.store.calls(branch.messages[-1].metadata["run"])
assert (call["status"], call["error"]) == ("ok", None)
print(call["model"], call["tokens_in"], call["cost"], call["duration_ms"])
```

`tokens_in` counts what was sent, and is `None` when nobody said. What the provider said of the reply, its output tokens among it, is in the answer's
`metadata["model_response"]`.

The two stores of the package also list what they hold, what reached them last first:

<!-- the model answers: ["Paris.", "Rome."] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini")
await branch.communicate("What is the capital of France?")
await branch.communicate("What is the capital of Italy?")

store = branch.actor.store
page = await store.runs(limit=3)
assert [row["profile"] for row in page] == ["chat", "operation.communicate", "chat"]
next_page = await store.runs(limit=3, before=page[-1]["id"])
assert len(page) == 3 and len(next_page) == 1
```

Each is the row that `result` gives. There are four here, as `communicate` is a run and its request to the model another.
`before` takes the id of the last run of a page and gives the next one, which a run opened meanwhile does not change.
`since` is a `datetime` and keeps the runs that started then or later; one without a time zone is read in the machine's
own. A start is kept to the millisecond, so a run of the same millisecond as `since` is among them.
`actor` keeps those of one actor: `branch-` and the id of a Branch, with `-run` after it for the steps of a run with
tools, or `session-` and the id of a Session for its flows.

A Session's store keeps each flow and its steps. It also keeps the runs of the Branches the Session makes, those a flow
makes among them, and of a Branch you give it that has no store of its own and has not run yet. `Branch.clone` gives
a Branch with a store of its own, in memory, until it joins a Session.

When a run cannot be recorded, the operation fails rather than go on without a record, and a flow stops. The error is
a `StoreError`. Where another error had ended it already you get that one, and the store's is logged as a warning.

A store of your own has the methods of `lionagi.runtime.RunStore`, which `runs` is not one of, and raises `StoreError` for what it cannot keep. It
also limits how long it waits, and raises that error when the time has passed: a run that is cancelled ends only once
its store has answered, so nothing else can end the wait.

## The conversation

To save a conversation and take it up later, use `Branch.to_dict` and `Branch.from_dict`, as the
[Branch page](branch.md#copy-save-and-restore) shows. To send each turn to a store elsewhere as it happens, give
`on_turn`: it is called with what was asked before the model is, and then with the answer. `chat` keeps no message on
the Branch, so `on_turn` is not told of it.

<!-- the model answers: ["Hello."] -->
```python
from lionagi import Branch

turns = []
branch = Branch(chat_model="openai/gpt-4.1-mini", on_turn=turns.append)
await branch.communicate("Say hello.")
assert len(turns) == 2
```

When `on_turn` raises, the operation goes no further and raises too. A `run` with tools tells it of a turn once the calls of
that turn are over, so the program may have been given the turn's messages before the error. They are on the Branch.

## Memory

`memory` is for what a program wants to remember beside the messages. A Session's is shared by its Branches. A Branch whose own
`memory` was used or read before it joined keeps that:

```python
from lionagi import MemoryItem, MemoryQuery, Session

session = Session()
branch = session.new_branch()
await branch.memory.store(MemoryItem(content="The user prefers metric units.", tags=["user"]))
found = await session.memory.search(MemoryQuery(text="metric", limit=5))
assert found[0].content == "The user prefers metric units."
```

`InMemoryStore` is the default. What it holds is gone when the process ends. A store of your own has the methods of
`MemoryStore`: `store`, `retrieve` and `search`.
