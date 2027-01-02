"""The tools of a Branch: registered, matched and described by name, and the record a call of one leaves. What a call
returns and puts on its run is in `tests/conversation/test_tools.py`."""

import asyncio

import pytest

from lionagi import Branch
from lionagi.conversation._tools import FunctionCalling
from lionagi.operations.fields import ActionRequestModel
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.messages.action_request import ActionRequest

pytestmark = pytest.mark.usefixtures("plugin_home")


def add(a: int = 1) -> int:
    return a + 1


async def say(text: str = "hi") -> str:
    await asyncio.sleep(0)
    return f"said {text}"


def fails() -> None:
    raise RuntimeError("it always does")


def other(a: int) -> str:
    return f"another {a}"


other.__name__ = "add"


@pytest.fixture
def tools():
    made = Branch()._action_manager
    made.register_tool(add)
    made.register_tool(Tool(func_callable=say))
    return made


def test_a_tool_is_kept_by_its_name(tools):
    assert Branch()._action_manager.registry == {}
    assert list(tools.registry) == ["add", "say"]
    assert all(isinstance(tool, Tool) for tool in tools.registry.values())
    assert "add" in tools and add in tools and tools.registry["say"] in tools
    assert "nobody" not in tools and fails not in tools and 5 not in tools


@pytest.mark.parametrize("again", [add, other, Tool(func_callable=add)])
def test_a_name_that_is_taken_is_given_away_only_by_an_update(tools, again):
    first = tools.registry["add"]
    with pytest.raises(ValueError, match="Tool add is already registered"):
        tools.register_tool(again)
    assert tools.registry["add"] is first
    tools.register_tool(again, update=True)
    assert tools.registry["add"] is not first
    assert tools.registry["add"].func_callable is (
        again.func_callable if isinstance(again, Tool) else again
    )


@pytest.mark.parametrize("given", ["add", 123, [add]])
def test_what_is_no_tool_is_not_registered(tools, given):
    with pytest.raises(TypeError, match="a tool is a function"):
        tools.register_tool(given)


@pytest.mark.parametrize(
    "kind", [dict, ActionRequestModel, lambda **asked: ActionRequest(content=asked)]
)
def test_a_request_of_any_kind_is_matched_with_its_tool(tools, kind):
    call = tools.match_tool(kind(function="add", arguments={"a": 5}))
    assert isinstance(call, FunctionCalling) and call.func_tool is tools.registry["add"]
    assert (call.function, call.arguments) == ("add", {"a": 5})
    with pytest.raises(ValueError, match="Function nobody is not registered"):
        tools.match_tool(kind(function="nobody", arguments={}))


def test_what_is_no_request_is_refused(tools):
    with pytest.raises(TypeError, match="Unsupported type"):
        tools.match_tool("add")


def test_the_tools_offered_are_all_none_or_those_asked_for(tools):
    of_add, of_say = tools.registry.values()
    assert tools.offered(True) == tools.offered(tools.registry) == [of_add, of_say]
    assert tools.offered(None) == tools.offered(False) == tools.offered([]) == []
    for one in ("add", add, of_add, ["add"], (add,), {"add"}, ["add", add, of_add]):
        assert tools.offered(one) == [of_add]
    for both in (["say", add], (say, "add"), iter([of_say, of_add])):
        assert tools.offered(both) == [of_say, of_add]
    with pytest.raises(ValueError, match="no tool 'nobody'; it has: add, say"):
        tools.offered(["add", "nobody"])
    for none in (123, [None]):
        with pytest.raises(TypeError, match="a tool is a function"):
            tools.offered(none)
    assert list(tools.registry) == ["add", "say"]


@pytest.mark.parametrize("new", [fails, Tool(func_callable=fails)])
def test_a_tool_that_is_asked_for_and_new_is_registered(tools, new):
    (_, first), (_, second) = tools.offered(["add", new]), tools.offered(["add", new])
    assert first is second is tools.registry["fails"]


@pytest.mark.parametrize("another", [other, Tool(func_callable=other), Tool(func_callable=add)])
def test_another_tool_under_a_name_that_is_taken_is_not_offered(tools, another):
    with pytest.raises(ValueError, match="Tool add is already registered"):
        tools.offered([another])


def test_a_method_is_the_same_tool_each_time():
    class Counts:
        def count(self) -> int:
            return 1

    counts, tools = Counts(), Branch()._action_manager
    assert tools.offered(counts.count) == tools.offered(counts.count)
    with pytest.raises(ValueError, match="already registered"):
        tools.offered(Counts().count)


def test_a_tool_is_written_without_what_is_no_data():
    tool = Tool(func_callable=add, request_options=ActionRequestModel)
    written = tool.to_dict(mode="json")
    assert set(written) == {"id", "created_at", "metadata", "tool_schema", "function"}
    assert "arguments" in written["tool_schema"]["function"]["parameters"]["properties"]
    with pytest.raises(NotImplementedError):
        Tool.from_dict(written)


@pytest.mark.parametrize(
    ("name", "arguments", "response"),
    [
        ("add", {"a": 3}, 4),
        ("add", {}, 2),
        ("say", {"text": "x"}, "said x"),
        ("say", {}, "said hi"),
    ],
)
async def test_the_record_of_a_call_has_what_it_gave(tools, name, arguments, response):
    call = await tools.invoke({"function": name, "arguments": arguments})
    assert call.status is EventStatus.COMPLETED and call.response == response
    assert call.execution.error is None
    assert isinstance(call.execution.duration, float) and call.execution.duration >= 0


async def test_the_record_of_a_call_that_failed_says_why(tools):
    tools.register_tool(fails)
    call = await tools.invoke({"function": "fails", "arguments": {}})
    assert call.status is EventStatus.FAILED and "it always does" in str(call.execution.error)
    assert isinstance(call.execution.duration, float)


async def test_the_record_of_a_cancelled_call_says_so(tools):
    started = asyncio.Event()

    async def waits():
        started.set()
        await asyncio.Event().wait()

    tools.register_tool(waits)
    call = tools.match_tool({"function": "waits", "arguments": {}})
    task = asyncio.create_task(tools.invoke(call))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert call.status is EventStatus.CANCELLED
    assert isinstance(call.execution.error, asyncio.CancelledError)
    assert isinstance(call.execution.duration, float)
