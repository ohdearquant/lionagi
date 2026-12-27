# Hooks

A hook is a function of yours that is called at a named point. A Session has a `HookBus`, and what its Branches do is
told there:

<!-- the model answers: ["Hello."] -->
```python
from lionagi import Session
from lionagi.hooks import HookPoint

session = Session()
calls = []


def count(*, model, status, latency_ms, **_):
    calls.append((model, status))


session.hooks.on(HookPoint.API_POST_CALL, count)

branch = session.new_branch(chat_model="openai/gpt-4.1-mini")
await branch.communicate("Say hello.")
assert len(calls) == 1
```

A handler takes keyword arguments and may be async. Take `**_` for the ones you do not use. A Branch in no Session is
given a bus by `branch.attach_hook_bus(HookBus())`.

## The points

| `HookPoint` | When | Its arguments |
|---|---|---|
| `USER_PROMPT_SUBMIT` | before the first request of an operation | `session_id`, `branch_id`, `prompt`, `model`, `permission_mode` |
| `API_PRE_CALL` | before each request | `session_id`, `branch_id`, `model`, `provider` |
| `API_POST_CALL` | when the request is over, also when it failed | those, and `status`, `latency_ms`, `tokens`, `error` |
| `TOOL_PRE` | before a tool is called | `tool_name`, `call_id`, `args_summary` |
| `TOOL_POST` | after it returned | `tool_name`, `call_id`, `result_summary`, `duration` |
| `TOOL_ERROR` | when it failed | `tool_name`, `call_id`, and what went wrong |
| `MESSAGE_ADD` | for each message, once `route_message_persistence` was called for the Branch | `branch_id`, `message` |

`SESSION_START`, `SESSION_END`, `BRANCH_CREATE` and `BRANCH_END` are for a program that keeps sessions of its own:
lionagi does not emit them, and `session.hooks.emit` does. Nothing emits `API_STREAM_CHUNK` or `ARTIFACT_CREATED`, and
`on` warns when a handler is put there.

## Refuse a call

A Session's gate is asked before each tool call. When it answers `False` the tool is not called, and the model is told
so as the result:

<!-- the model answers: [{"call": "delete", "arguments": {"path": "notes.txt"}}, "I may not delete it."] -->
```python
from lionagi import Session

session = Session()
deleted = []


def delete(path: str) -> str:
    """Deletes a file."""
    deleted.append(path)
    return "deleted"


def allowed(call):
    return call.function != "delete"


session.gate(allowed)
branch = session.new_branch(chat_model="openai/gpt-4.1-mini", tools=[delete])
said = [m async for m in branch.run("Delete my notes.", tools=True)]
assert deleted == []
assert said[-1].response == "I may not delete it."
```

`call` has the tool's name as `function`, its `arguments` and the `branch_id`.

What a handler of `TOOL_PRE` or `USER_PROMPT_SUBMIT` raises goes further: it ends the operation, and your program
gets the error. An error in a handler of any other point is logged, and the work goes on. A handler that raises
`StopHook` keeps the ones after it at that point from being called.

## Events

[`session.observe`](../api/session.md#observe) hears events by their type rather than by a point. A hook that was
called is one of them, a `HookSignal`.
