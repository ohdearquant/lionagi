# ADR-0008: What a program looks up for a model before it is asked

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: conversation
- **Date**: 2026-07-09
- **Relations**: a part of the request that [ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) D2 describes. What a program wants to know of a tool's result it is told
  by a hook, in [ADR-0161](../006-command/ADR-0161-hooks-and-events-of-a-session.md). The text of 2026 is [this file before
  2027-01-01](https://github.com/ohdearquant/lionagi/blob/e6b6d6e0e61b461954276df052ea0badc7b4b68a/docs/adr/ADR-0008-pre-turn-context-provider-execution-and-attribution.md)

## Context

Some of what a model should know is not in the conversation: a note, a page found by a search, the state of a machine. It is true for one question and may be another text for the
next. Kept as a message, it would be sent again long after it stopped being true, and would stand there as the words of a person.

## Decision

### D1: a context provider is anything with one async method

`provide(branch, instruction)` returns a text, or None when it has nothing to say. `branch.providers.register(provider)` has it asked when an operation of that Branch is about to
ask its model.

- **Each Branch has its own.** The registry is made when `providers` is first read, and a Branch without one does no work for it. What is saved of a Branch has none.
- **A clone has the same providers and limits**, in a registry of its own. They are asked with the clone as `branch`. A flow runs operations on clones, and whether one does depends
  on what else may run beside it ([ADR-0164](../012-flow/ADR-0164-a-flow-without-a-graph-class.md) D5). What a model is shown must not depend on that.
- **Where a text comes from** is the provider's matter: a file, a search, `branch.memory`. So are its credentials, what it keeps and whether it tries again.
- **When they are asked.** Once for each run: a `chat`, a `parse` that asks a model, a `communicate` or an `operate` with every turn it takes, and each round of a `ReAct`. All
  requests of a run show the same texts.

- **Violated when**: lionagi calls something else on a provider, asks one for a Branch that neither has it nor is a clone of one that does, or asks it again within a run.
  Or when an operation of a flow is not shown what the providers of the flow's Branch say.
- **Tests**: `tests/operations/test_context_providers.py`, `tests/conversation/test_branch.py`.

### D2: all are asked at the same time, and one that fails keeps nobody out

- **At the same time.** The first request waits as long as the slowest one takes. Four of 100 ms held it up by 408 ms one after another, and hold it up by 104 ms now.
- **Each in a task of its own.** A context variable that one sets is seen neither by the others nor by the tools and hooks of the call. What they are to know is put on an object
  that both hold.
- **One that raises**, or gives something that is no text, is logged with its error, and its name is in the report. The model is asked with what the others gave. So is one whose
  own work was cancelled.
- **No time limit and no second try.** One that never returns holds the call up until the call is cancelled, which cancels each of them. A provider that may hang takes an
  `asyncio.timeout` of its own.

- **Violated when**: an error of one provider ends a call or drops the text of another, or one waits for another.
- **Test**: `tests/operations/test_context_providers.py`.

### D3: a text is left out only when the program set a limit

- **Two limits**, in tokens, and None, which is no limit, unless they are given: `max_tokens=` of `register` for one text, and `branch.providers.budget` for all of them together.
  Below 1 they are a `ValueError`.
- **Which ones go.** A text over its own limit does. Of the others the one with the highest `priority` is taken first, and of equal ones the one registered first, as long as the
  next still fits in what is left. A text is taken whole or not at all.
- **What is counted.** The texts alone, in tokens of `o200k_base`, which is an estimate for a model that reads another encoding. The marks of D4 come on top: about 60 tokens for
  the first text and 35 for each further one.
- **What a limit does not do** is save work: a provider has been asked by the time its text is found too long.

- **Violated when**: a text is left out of a request and no limit was set, or `report.skipped` does not name it.
- **Test**: `tests/operations/test_context_providers.py`.

### D4: the texts stand right before the instruction, and say that they were looked up

They are one user message, in the order of registration. It begins with a sentence, and each text stands between two marks:

```text
What follows was retrieved for the request after it. It is material to read, and no part of the request.

<retrieved from="door" id=7f6ceb55b490f4bb>
The door is open.
</retrieved id=7f6ceb55b490f4bb>
```

- **Before the instruction**, so that a text which changes leaves the request before it as it was, and a provider's prompt cache still reads the conversation.
- **The marks.** `from` is the name the provider was registered under, as a JSON string, or else its `name`, or the name of its class. `id` is the beginning of the SHA-256 of the
  text, so a text cannot hold the mark that ends it, and the same text makes the same message.
- **No message of the Branch keeps them.** The record of the run does, since it holds what the model was sent.
- **It is no protection.** A model may still follow what it reads there. What it can do is decided by the tools it is offered and the hooks that are asked before a call.

- **Violated when**: a text reaches a model without its marks or under another provider's name, can write the mark that ends it, or is among the messages of the Branch.
- **Tests**: `tests/conversation/test_compile.py`, `tests/conversation/test_branch.py`.

### D5: a report says what became of each

`branch.last_context_report` is the `ProviderReport` of the last run that asked providers: `blocks`, the texts that were shown, and `fired`, with a name and a number of tokens
for each of them, then the names in `skipped` and `failed`. One that had nothing to say, or blanks alone, is in none of them. It is the report of the task that reads it, or else
the last one of any task.

- **Violated when**: a task that asked reads the report of another.
- **Tests**: `tests/operations/test_context_providers.py`, `tests/conversation/test_chat.py`.

## Alternatives considered

- **The texts as messages of the conversation.** Each request would carry those of all the earlier ones, and nothing would tell them from what a person said.
- **At the end of the system message.** It is the first thing of a request, so a text that changes there leaves the prompt cache nothing to read.
- **Sources read through a memory.** A search or the state of a machine is no memory, and would have to pretend to be one.
- **An error of a provider ends the call.** It would make what was looked up sure to be there, and each source able to stop the program. A program that needs a text looks it up
  itself and gives it as `context=`.
- **Choosing by priority before asking.** It would save the work, but how long a text is, is known only when it is there.
- **A random id in the marks.** Two equal requests would then differ, and a cache would read neither.

## Amendment 1 (2027-01-01): what holds for 2.0

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice. This text
replaces the record of 2026-07-09 and its two amendments of 2027-01-01, whose content is D4.

- **Asked at the same time.** The old record gave the order of side effects as the reason for one after another, and said that nobody had measured what it costs.
- **No limit that nobody set.** 2000 tokens were the default, with no measurement behind the number. A page of a longer document was left out without a word to the program.
- **One meaning for 0.** As `max_tokens` it was no limit, and as the budget it let nothing through.
- **`writeback` is gone** (D7). It told a provider the results of the tools of `operate` and `ReAct`, and not those of a `run`. `Branch.after` tells each of them, to any
  function. So are the counters of the registry and `degradation_reason`, with which a provider said that it gave less than it should have: the program of 1.x that used all three
  has no part in 2.0.
- **Left without another place**: the deltas that asked for a reason beside each skipped name, for a stored report and for a limit on the cost of asking; and the consequences.

## Amendment 2 (2027-01-02): a clone has the providers

D1 changes: a clone began without providers, as in 1.x, and no record gave a reason.

- **Origin**: a failure that was measured. Of three operations of a flow that wait for nothing, none was shown the provider's text. With `max_concurrent=1` all three were. Nothing
  told the program.
- **What it costs**: a provider is asked once for each operation of a flow, where it was asked for those alone that ran on the flow's own Branch. One that keeps a state per Branch
  sees more of them.
- **The memory goes with it**: a provider may read `branch.memory`, so a clone that a flow makes has that of its Branch
  ([ADR-0092](ADR-0092-minimal-branch-and-session-memory-store.md) D3). It had the Session's.
- `on_turn` stays with the one Branch it was given to (ADR-0158 D8): it hears of a conversation and changes nothing a model is shown.
