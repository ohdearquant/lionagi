# Branch

A `Branch` is one conversation. This page shows each operation; [concepts](../concepts.md) compares them.

## Ask without keeping it

`chat` asks after the conversation so far and adds nothing to it:

<!-- the model answers: ["Four."] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini")
assert await branch.chat("Two and two?") == "Four."
assert len(branch.messages) == 0
```

## Ask and keep it

`communicate` records both messages. `guidance` says how to answer and `context` is what to answer from:

<!-- the model answers: ["The parser fails on an empty file."] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini")
await branch.communicate(
    "What is wrong here?",
    guidance="One sentence.",
    context={"log": "IndexError: list index out of range", "file": "empty.txt"},
)
assert len(branch.messages) == 2
```

With `response_format` the answer is an object. When an answer does not have the form, the model is told what is wrong
with it and asked again, four times at most. With `num_parse_retries=n` it is n + 1 times, so still once with 0. A key of
the answer that is not a field's, case and separators aside, is left out, and when it is like one the answer does not
have, the model is asked again. The model is told each field's default as well, so keep a secret out of a default. The default of a `SecretStr` is shown to it masked.

An answer may stand under the name of its class, as in `{"Point": {"x": 1, "y": 2}}`, and is read without it. So a `RootModel` of a dict
loses a key that is the only one and has the name of the class, when what is under it has the form too: choose another name for the class.

When none of the answers has the form, `communicate` raises a `ValueError` that quotes the last one: the `ParseError` of
`lionagi.operations.types` that `operate` and `parse` raise too. The answers stay on the Branch.

`images` takes addresses or data URLs of pictures, for a model that reads them.

## Ask for an object, with tools

`operate` asks for an answer in a form. With `actions=True` the model may call tools before it answers. It sees what
they gave, and the results are returned with the answer:

<!-- the model answers: [{"call": "add", "arguments": {"a": 2, "b": 3}}, {"total": 5}] -->
```python
from pydantic import BaseModel

from lionagi import Branch


class Sum(BaseModel):
    total: int


def add(a: int, b: int) -> int:
    """Adds two numbers."""
    return a + b


branch = Branch(chat_model="openai/gpt-4.1-mini", tools=[add])
answer = await branch.operate(
    instruction="What is 2 + 3? Use the tool.", response_format=Sum, actions=True
)
assert answer.total == 5
assert answer.action_responses[0].output == 5
```

The model has five turns at most to call tools and to give an answer that has the form. Without a form to answer in,
the turn that calls a tool is the last, and the results are returned without the model having seen them: use `run` when
it should go on from there. When it calls none, you get its text. With `invoke_actions=False` no tool is run, and
`action_requests` holds the calls for your program to make.

`reason=True` also asks for the model's reasoning, and a model that leaves it out is asked again. `field_models=[Mood]`
asks for the fields of a pydantic class beside those of the answer. A class with a model validator, a serializer or a
computed field is refused there: give it as the `response_format`. That may also be a dict, such as
`{"verdict": "good or bad"}`, which names the keys and says what belongs there. The answer is then a dict. For a
list or a plain value give a class that holds it, such as `class Names(RootModel[list[str]])`.

`tools` names the tools to offer, all of them when left out and none for an empty list. A `parse_model` is asked in place
of the further turns when an answer does not have the form, four times at most.

## Work in rounds

`ReAct` lets the model reason and call tools in rounds, then answer. [`run`](run.md) does the same with fewer
requests and with limits, and is the one to begin with. `ReActStream` gives what each round said as it comes, and the
answer last:

<!-- the model answers: [{"analysis": "Double it.", "extension_needed": false}, {"answer": "Six."}] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini")
rounds = [said async for said in branch.ReActStream("What is twice 3?")]
assert rounds[0].analysis == "Double it."
assert rounds[-1].answer == "Six."
```

## Look something up before the model is asked

A context provider is asked once for each operation that asks the model, and for each round of a `ReAct`. The model reads
what it returns right before your instruction, as material that was looked up, and no message keeps it:

<!-- the model answers: ["At six."] -->
```python
from lionagi import Branch


class Notes:
    async def provide(self, branch, instruction):
        return "The office closes at six."


branch = Branch(chat_model="openai/gpt-4.1-mini")
branch.providers.register(Notes(), name="notes")
assert await branch.communicate("When does the office close?") == "At six."
assert branch.last_context_report.blocks == ["The office closes at six."]
assert len(branch.messages) == 2
```

`instruction.content.instruction` is what you asked. A provider that has nothing to say returns `None`. All are asked at
the same time. One that raises is logged, and the model is asked without it. `branch.providers.budget = 4000` limits
what they may say together, in tokens: those with the highest `priority=` of `register` are taken first, and the names of
the others are in `branch.last_context_report.skipped`. A clone has the same providers, so each operation of a flow is
shown what they say.

## Read an answer you already have

`parse` turns a text into an object. The model is asked only when the text does not have the form as it is, and
`max_retries` times again when its own text does not either. To ask no model, use `Point.model_validate_json(text)`:

```python
from pydantic import BaseModel

from lionagi import Branch


class Point(BaseModel):
    x: int
    y: int


branch = Branch(chat_model="openai/gpt-4.1-mini")
point = await branch.parse('{"x": 1, "y": 2}', response_format=Point)
assert point == Point(x=1, y=2)
```

A text that never gets the form is returned as it was, as an `UnparsedResponse` with the reason. `handle_validation=`
`"raise"` or `"return_none"` asks for an error or `None` instead.

## Copy, save and restore

A clone has a copy of the messages, the same tools and models, and the same
[`before` and `after` hooks](../reference/agent-hooks.md). It goes its own way:

<!-- the model answers: ["Noted.", "Blue."] -->
```python
from lionagi import Branch

branch = Branch(chat_model="openai/gpt-4.1-mini")
await branch.communicate("My favorite color is blue.")

other = branch.clone()
await other.communicate("What is my favorite color?")
assert (len(branch.messages), len(other.messages)) == (2, 4)

saved = branch.to_dict(mode="json")
again = Branch.from_dict(saved)
assert len(again.messages) == 2
```

What `to_dict` writes holds the messages and a description of the models, and no key. Tools are not in it: register
them again. `to_json` writes the same as text, which `Branch.from_json` reads. A Branch whose model is a
function is read back with that function: `Branch.from_json(text, chat_model=my_model)`, and the same with `from_dict`.
So is one with a script of answers, as those are not saved.
Read back only data you trust.

Hooks are not saved either. A Branch that is read back makes the calls that a `before` hook of the saved one refused,
until you give it the hook again. Its store is new and in memory. To keep its runs in a file, give it to a Session that
has one before you use it: `Session(default_branch=again, store=SqliteStore("runs.db"))`.

## Reference

::: lionagi.Branch
    options:
      members:
        - chat
        - communicate
        - operate
        - run
        - ReAct
        - ReActStream
        - parse
        - act
        - register_tools
        - before
        - after
        - control
        - providers
        - last_context_report
        - clone
        - to_dict
        - from_dict
        - token_budget
