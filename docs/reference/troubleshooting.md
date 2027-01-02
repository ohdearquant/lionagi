# Troubleshooting

## The key is not found

```text
ExecutionError: API call failed: OPENAI_API_KEY: not in the environment, nor in a dotenv file lionagi reads
```

Set the variable, or write it in a file `.env` in the directory the program starts in, or pass `api_key=` to the
`iModel`. The key is looked for when the model is first asked, not when it is made. A line of the file that cannot be read, such as
one whose quote is not closed, is skipped with a warning that names the file and the line.

## `asyncio.run()` cannot be called from a running event loop

A notebook already runs an event loop. Use `await branch.communicate(...)` in the cell.

## An answer comes back as text instead of an object

`operate` returns the text of the last turn when none of five had an answer in the form of `response_format`.
`handle_validation="raise"` raises a `ValueError` instead, which says that the text holds no JSON or which field is wrong:

<!-- the model answers: [{"n": "many"}, {"n": "many"}, {"n": "many"}, {"n": "many"}, {"n": "many"}] -->
```python
from pydantic import BaseModel

from lionagi import Branch


class Count(BaseModel):
    n: int


branch = Branch(chat_model="openai/gpt-4.1-mini")
try:
    await branch.operate(
        instruction="How many?", response_format=Count, handle_validation="raise"
    )
except ValueError as error:
    print(error)
else:
    raise AssertionError("a text was taken for a Count")
```

## The model never calls the tool

`tools=` of a Branch only registers a tool. An operation offers it when it is asked to: `run(..., tools=True)`, or
`operate(..., actions=True)`. `chat` and `communicate` offer none.

## Operations wait for each other

Calls on one Branch run one at a time. Use a Branch each, or `branch.clone()`, for work that is to run at the same
time.

## A run ends with an error

`error.details["reason"]` names the limit it reached: see [runs](../api/run.md#limits). When a request to the model failed
there is no reason: `details` has the HTTP `status` if there was one, and `error.__cause__` is what happened.

## The conversation is too long for the model

`branch.token_budget` says how much of the model's context the messages take, as lionagi counts it. Set the model's
own limit with `max_input_tokens=` on the `iModel`, and pass `progression=`
to show the model [fewer messages](../api/run.md#long-runs). A request over
the limit is not sent and raises `InputTokenCapError`.

## Something of 1.x is missing

See [moving a program from 1.x](../migration/1.x-to-2.0.0-code.md).
