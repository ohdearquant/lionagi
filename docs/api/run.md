# Runs

`branch.run` asks the model, calls the tools it asks for, tells it what they gave, and goes on until it answers. It
gives each message, whole, once the Branch has it, and [the text of an answer as it is written](#an-answer-as-it-is-written)
when you ask for that:

<!-- the model answers: [{"call": "temperature", "arguments": {"city": "Oslo"}}, "It is 4 degrees in Oslo."] -->
```python
from lionagi import Branch


def temperature(city: str) -> int:
    """Degrees Celsius in a city now."""
    return 4


branch = Branch(chat_model="openai/gpt-4.1-mini", tools=[temperature])
kinds = [type(m).__name__ async for m in branch.run("How cold is it in Oslo?", tools=True)]
assert kinds[0] == "Instruction"
assert kinds[-3:] == ["ActionRequest", "ActionResponse", "AssistantResponse"]
```

An `ActionResponse` has the tool's name as `message.function` and what it gave as `message.output`. A model's turn that
only calls a tool is an `AssistantResponse` with no text.

`tools` are the tools to offer, by name or as you gave them to the Branch, or `True` for all it has. With none to offer a
run is one question and one answer, and the limits below are not read.

## An answer as it is written

With `parts=True` a run gives the pieces of each answer as they arrive, and then its message as without it:

<!-- the model answers: ["It is 4 degrees in Oslo."] -->
```python
from lionagi import Branch
from lionagi.conversation import AnswerPart

branch = Branch(chat_model="openai/gpt-4.1-mini")
shown = ""
async for item in branch.run("How cold is it in Oslo?", parts=True):
    if isinstance(item, AnswerPart):
        print(item.text, end="", flush=True)
        shown += item.text
    else:
        message = item
assert shown == message.response == "It is 4 degrees in Oslo."
```

A part is for showing. It is what the model has written so far, and nothing has checked it: the message that follows is
what the Branch, its store and `on_turn` have. A tool the model calls is in no part, and where a text may be the
beginning of a call, it is held until that is clear, at the latest at the end of the turn.

`item.attempt` is 1, and one higher each time a request that broke off is made again. The answer then begins anew, so
throw away what came under the number before. When the new one begins with a tool call, a part with no text says so.

Every provider that is reached over HTTP gives parts. A command-line agent and a function of your own as `chat_model`
give none, and the run is then the same as without `parts=`.

## Limits

| Argument | Ends the run |
|---|---|
| `max_turns` | after that many turns, 100 when left out |
| `time_budget` | after that many seconds |
| `cost_budget` | once its turns have cost that much, as far as the provider says what they cost |

They are read between turns, the time and the cost also before a tool is called, and the model's `timeout` bounds each
request. A tool still at work when the `time_budget` is
over is cancelled, so let one that must not stop halfway handle `asyncio.CancelledError`. A tool that is not async
ends first, and its result is kept, unless an async `after` hook is still at work on it. A model that does not say what a
call cost, Codex or one on your own machine, is not held by `cost_budget`: the run logs a warning the first time.

The model is told at each turn what is spent of them, so it can finish before one ends the run.

It also ends after three turns in a row with neither a call nor an answer, and when the conversation is over the
model's `max_input_tokens`, where the `iModel` was made with one. Without it, a conversation that is more than the model
takes is refused by the provider. A run that ends without an answer raises, and the error says which limit it was:

<!-- the model answers: [{"call": "look", "arguments": {}}, {"call": "look", "arguments": {}}] -->
```python
from lionagi import Branch
from lionagi._errors import ExecutionError


def look() -> str:
    """Looks again."""
    return "nothing yet"


branch = Branch(chat_model="openai/gpt-4.1-mini", tools=[look])
try:
    async for message in branch.run("Is it there?", tools=True, max_turns=2):
        pass
except ExecutionError as error:
    print(error.details["reason"])
else:
    raise AssertionError("the run was to end at its limit")
```

The messages given before that stay on the Branch.

A command-line agent, `claude_code` or `codex`, calls the tools inside one turn, as often as it asks for them.
`max_turns` cannot count that, so it is refused with one. `time_budget` and `cost_budget` are read once the agent's turn
is over; the model's `timeout`, an hour when left out, ends the turn itself.

## An answer in a form

`operate` gives an object, after five turns of its model at most. For work that takes more of them, give `run` the form, and read the
last text with `parse`. The model is asked again only when that text does not have the form:

<!-- the model answers: [{"call": "temperature", "arguments": {"city": "Oslo"}}, {"city": "Oslo", "celsius": 4}] -->
```python
from pydantic import BaseModel

from lionagi import Branch


class Report(BaseModel):
    city: str
    celsius: int


def temperature(city: str) -> int:
    """Degrees Celsius in a city now."""
    return 4


branch = Branch(chat_model="openai/gpt-4.1-mini", tools=[temperature])
async for message in branch.run("How cold is it in Oslo?", tools=True, response_format=Report):
    pass
report = await branch.parse(message.response, response_format=Report)
assert report == Report(city="Oslo", celsius=4)
```

## Stop a run

Closing the generator ends the run, and within an answer that comes in parts also the request. From elsewhere, such as a hook or another task, leave the Branch a directive:

<!-- the model answers: [{"call": "check", "arguments": {}}] -->
```python
from lionagi import Branch


def check() -> str:
    """Checks once."""
    branch.control("cancel", reason="enough")
    return "checked"


branch = Branch(chat_model="openai/gpt-4.1-mini", tools=[check])
async for message in branch.run("Check it.", tools=True):
    pass
assert branch.messages[-1].content.output == "checked"
```

`"cancel"` ends the run quietly, and `"break"` raises `LoopBreak` with the reason, which is in
`lionagi.conversation`. The model is not asked again, and what was recorded stays on the Branch. A tool at work when the
order is left is waited for. Its result is on the Branch, and the run does not give it.

Cancelling the task that reads a run cancels the tool as well. The call then has a result that says it was cancelled
before it ended and may have done a part of its work, so the next `run` with tools tells the model of it. The same holds
for a tool that the `time_budget` cuts off, and for a call whose tool has ended while an async `after` hook has not: the
result the hook had not passed is not kept.

## Long runs

In a long run the oldest results are taken out of what the model is shown, and it is told how to bring one back. This
begins at about 60,000 tokens, or at half of the model's `max_input_tokens` when that is less. The Branch and its
store keep all of them.

The next `run` with `tools=` on the Branch begins with the tool results the Branch has, each under the call it is of. When
they are too many, the oldest are taken out in the same way, and the model can bring one back. So you can go on with the
same Branch after a very long run.

`chat`, a `run` without tools and the other operations send the whole conversation. When that is over the model's
`max_input_tokens`, the call is refused before it is sent, and a model without one leaves it to the provider. Go on with a `run` that has tools, or with a new Branch, and give it what it
needs. `progression=` of `run`, `chat`, `communicate` and `operate` takes the ids of the earlier messages to show, `[]` for
none:

<!-- the model answers: ["Noted.", "I do not know."] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini")
await branch.communicate("The code is 7.")
async for message in branch.run("What is the code?", progression=[]):
    pass
assert message.response == "I do not know."
assert len(branch.messages) == 4
```

## Read what was recorded

Every run is in the Branch's store: see [stores](storage.md).
