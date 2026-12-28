"""Async callable instances keep coroutine dispatch and hook preflight semantics."""

import asyncio
import gc
import weakref
from functools import partial

import pytest

from lionagi.ln.concurrency import is_coro_func


class _AsyncRecorder:
    def __init__(self):
        self.seen = []

    async def __call__(self, message):
        await asyncio.sleep(0)
        self.seen.append(message)
        return message


class _UnhashableAsyncRecorder(_AsyncRecorder):
    __hash__ = None


def _wrapped(callback, wrapping):
    if wrapping == "partial":
        return partial(callback)
    return callback


@pytest.mark.parametrize("kind", [_AsyncRecorder, _UnhashableAsyncRecorder])
@pytest.mark.parametrize("wrapping", ["direct", "partial"])
def test_async_callable_instances_are_classified_without_retaining_them(kind, wrapping):
    def classify():
        callback = kind()
        reference = weakref.ref(callback)
        assert is_coro_func(_wrapped(callback, wrapping)) is True
        return reference

    reference = classify()
    gc.collect()
    assert reference() is None


def test_callable_instance_uses_its_type_call_slot():
    class Callback(_AsyncRecorder):
        def __getattribute__(self, name):
            if name == "__call__":
                raise AssertionError("instance attributes are not special-method dispatch")
            return super().__getattribute__(name)

    assert is_coro_func(Callback()) is True


def test_sync_function_with_an_async_call_attribute_stays_sync():
    def callback():
        return "sync"

    callback.__call__ = _AsyncRecorder().__call__
    assert is_coro_func(callback) is False


def test_non_callable_with_an_async_call_attribute_stays_non_coroutine():
    class Value:
        pass

    value = Value()
    value.__call__ = _AsyncRecorder().__call__
    assert not callable(value)
    assert is_coro_func(value) is False


@pytest.mark.parametrize("wrapping", ["direct", "partial"])
def test_async_callable_class_constructor_stays_sync(wrapping):
    assert is_coro_func(_wrapped(_AsyncRecorder, wrapping)) is False


@pytest.mark.usefixtures("plugin_home")
async def test_async_callable_tool_is_awaited():
    from lionagi import Branch
    from lionagi.protocols.action.tool import Tool
    from lionagi.protocols.generic.event import EventStatus

    calls = []

    class Target:
        __name__ = "increment"

        async def __call__(self, value):
            calls.append("target")
            return value + 1

    tool = Tool(
        func_callable=Target(),
        tool_schema={
            "type": "function",
            "function": {
                "name": "increment",
                "parameters": {
                    "type": "object",
                    "properties": {"value": {"type": "integer"}},
                    "required": ["value"],
                },
            },
        },
    )
    tools = Branch()._action_manager
    tools.register_tool(tool)
    call = await tools.invoke({"function": "increment", "arguments": {"value": 0}})

    assert call.status == EventStatus.COMPLETED
    assert call.response == 1
    assert calls == ["target"]
