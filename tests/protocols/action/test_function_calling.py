import asyncio
from typing import Any

import pytest

from lionagi import Branch
from lionagi.conversation._calling import FunctionCalling
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.generic.event import EventStatus

pytestmark = pytest.mark.usefixtures("plugin_home")


async def _run(tool: Tool, arguments: dict) -> FunctionCalling:
    """The record of the call, run by the tools of a new Branch holding the tool."""
    tools = Branch()._action_manager
    tools.register_tool(tool)
    return await tools.invoke({"function": tool.function, "arguments": arguments})


def _took(call: FunctionCalling) -> bool:
    """Whether the record says how long the call took. Unset, which it is made with, is not None either."""
    return isinstance(call.execution.duration, float) and call.execution.duration >= 0


# Helper functions - not test cases
async def helper_async_func(x: int = 0, y: str = "default") -> str:
    await asyncio.sleep(0.1)
    return f"{x}-{y}"


def helper_sync_func(x: int = 0, y: str = "default") -> str:
    return f"{x}-{y}"


@pytest.fixture
def async_tool():
    return Tool(func_callable=helper_async_func)


@pytest.mark.asyncio
async def test_function_calling_init():
    tool = Tool(func_callable=helper_sync_func)
    arguments = {"x": 1, "y": "test"}

    func_call = FunctionCalling(func_tool=tool, arguments=arguments)
    assert func_call.func_tool == tool
    assert func_call.arguments == arguments
    assert func_call.function == "helper_sync_func"
    assert func_call.status == EventStatus.PENDING


@pytest.mark.asyncio
async def test_function_calling_with_sync_function():
    tool = Tool(func_callable=helper_sync_func)
    func_call = await _run(tool, {"x": 1, "y": "test"})
    assert func_call.status == EventStatus.COMPLETED
    assert _took(func_call)
    assert func_call.execution.response == "1-test"
    assert func_call.execution.error is None


@pytest.mark.asyncio
async def test_function_calling_with_async_function(async_tool):
    func_call = await _run(async_tool, {"x": 1, "y": "test"})
    assert func_call.status == EventStatus.COMPLETED
    assert _took(func_call)
    assert func_call.execution.response == "1-test"
    assert func_call.execution.error is None


@pytest.mark.asyncio
async def test_function_calling_error_handling():
    async def error_func(x: int = 0):
        raise ValueError("Test error")

    tool = Tool(func_callable=error_func)
    func_call = await _run(tool, {})
    assert func_call.status == EventStatus.FAILED
    assert "Test error" in str(func_call.execution.error)
    assert _took(func_call)


@pytest.mark.asyncio
async def test_the_record_of_a_cancelled_call_says_so():
    started = asyncio.Event()

    async def waits():
        started.set()
        await asyncio.Event().wait()

    tools = Branch()._action_manager
    tools.register_tool(Tool(func_callable=waits))
    call = tools.match_tool({"function": "waits", "arguments": {}})
    task = asyncio.create_task(tools.invoke(call))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert call.status == EventStatus.CANCELLED
    assert isinstance(call.execution.error, asyncio.CancelledError)
    assert _took(call)


def test_function_calling_str_representation():
    tool = Tool(func_callable=helper_sync_func)
    func_call = FunctionCalling(func_tool=tool, arguments={"x": 1, "y": "test"})

    # Test __str__
    str_rep = str(func_call)
    assert "helper_sync_func" in str_rep
    assert "{'x': 1, 'y': 'test'}" in str_rep

    # Test __repr__
    repr_rep = repr(func_call)
    assert "FunctionCalling" in repr_rep
    assert "helper_sync_func" in repr_rep
    assert "{'x': 1, 'y': 'test'}" in repr_rep


@pytest.mark.asyncio
async def test_function_calling_with_empty_arguments():
    tool = Tool(func_callable=helper_sync_func)
    func_call = await _run(tool, {})
    assert func_call.response == "0-default"  # Should use default values
    assert func_call.status == EventStatus.COMPLETED


##################################################
#                  Helper Functions              #
##################################################
def strict_func(a: int, b: str) -> str:
    """All parameters are required, no defaults."""
    return f"{a}-{b}"


def non_strict_func(a: int, b: str = "default", c: bool = True) -> str:
    """Only 'a' is strictly required; 'b' and 'c' have defaults."""
    return f"{a}-{b}-{c}"


##################################################
#                Strict Mode Tests               #
##################################################


@pytest.mark.asyncio
async def test_strict_mode_exact_arguments():
    tool = Tool(func_callable=strict_func, strict_func_call=True)
    func_call = await _run(tool, {"a": 10, "b": "required"})

    assert func_call.status == EventStatus.COMPLETED
    assert func_call.response == "10-required"


@pytest.mark.asyncio
async def test_strict_mode_missing_argument():
    tool = Tool(func_callable=strict_func, strict_func_call=True)
    # Missing 'b'
    with pytest.raises(ValueError) as exc_info:
        FunctionCalling(func_tool=tool, arguments={"a": 5})
    assert "must match the function schema; missing: b" in str(exc_info.value)


@pytest.mark.asyncio
async def test_strict_mode_extra_argument():
    tool = Tool(func_callable=strict_func, strict_func_call=True)
    # Extra 'c'
    with pytest.raises(ValueError) as exc_info:
        FunctionCalling(func_tool=tool, arguments={"a": 5, "b": "ok", "c": 99})
    assert "must match the function schema; unknown: c" in str(exc_info.value)


##################################################
#               Non-strict Mode Tests            #
##################################################


@pytest.mark.asyncio
async def test_non_strict_mode_minimum_required():
    tool = Tool(func_callable=non_strict_func, strict_func_call=False)
    # 'b' and 'c' are optional in the Python signature, so we only need 'a'.
    func_call = await _run(tool, {"a": 42})

    assert func_call.status == EventStatus.COMPLETED
    assert func_call.response == "42-default-True"


@pytest.mark.asyncio
async def test_non_strict_mode_extra_arguments():
    tool = Tool(func_callable=non_strict_func, strict_func_call=False)
    # 'd' is extra, not in the function signature.
    func_call = await _run(tool, {"a": 1, "b": "override"})

    assert func_call.status == EventStatus.COMPLETED
    # The function itself won't use 'd', but no error is raised.
    assert func_call.response == "1-override-True"


@pytest.mark.asyncio
async def test_non_strict_mode_missing_required_argument():
    tool = Tool(func_callable=non_strict_func, strict_func_call=False)
    # 'a' is required, so if we omit it, we fail.
    with pytest.raises(ValueError) as exc_info:
        FunctionCalling(func_tool=tool, arguments={})
    assert "must match the function schema; missing: a" in str(exc_info.value)
