# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for lionagi.operations.act.act — _act, act, prepare_act_kw, strategies."""

from typing import ClassVar
from unittest.mock import AsyncMock, patch

import pytest

from lionagi.operations.act.act import (
    _act,
    _get_default_call_params,
    _sequential_act,
    act,
    prepare_act_kw,
)
from lionagi.operations.fields import ActionResponseModel
from lionagi.operations.types import ActionParam
from lionagi.protocols.messages import ActionRequest
from lionagi.session.branch import Branch

# Helpers


def _make_branch_with_tool(tool_fn=None):
    """Branch with one registered tool."""
    branch = Branch()
    if tool_fn is None:

        def add(a: int, b: int) -> int:
            """Add two numbers."""
            return a + b

        tool_fn = add
    branch.register_tools([tool_fn])
    return branch


# _act() — happy paths


@pytest.mark.asyncio
async def test_act_dict_request_success():
    """_act() with a plain dict {function, arguments} returns ActionResponseModel."""
    branch = _make_branch_with_tool()
    req = {"function": "add", "arguments": {"a": 3, "b": 4}}
    result = await _act(branch, req)
    assert isinstance(result, ActionResponseModel)
    assert result.function == "add"
    assert result.output == 7


@pytest.mark.asyncio
async def test_act_action_request_instance():
    """_act() with ActionRequest instance converts it to dict (line 31)."""
    branch = _make_branch_with_tool()
    ar = ActionRequest(
        content={"function": "add", "arguments": {"a": 1, "b": 1}},
        sender=branch.id,
        recipient=branch.id,
    )
    result = await _act(branch, ar)
    assert isinstance(result, ActionResponseModel)
    assert result.output == 2


@pytest.mark.asyncio
async def test_act_basemodel_with_function_and_arguments():
    """_act() accepts a BaseModel with 'function' and 'arguments' fields (lines 35-41)."""
    from pydantic import BaseModel

    class FuncCall(BaseModel):
        function: str
        arguments: dict

    branch = _make_branch_with_tool()
    req = FuncCall(function="add", arguments={"a": 5, "b": 5})
    result = await _act(branch, req)
    assert result.output == 10


# _act() — error paths


@pytest.mark.asyncio
async def test_act_invalid_request_missing_keys_raises():
    """_act() raises ValueError when dict lacks 'function' and 'arguments' (line 45)."""
    branch = Branch()
    with pytest.raises(ValueError, match="action_request must be"):
        await _act(branch, {"x": "bad"})


@pytest.mark.asyncio
async def test_act_suppress_errors_returns_error_response():
    """_act() with suppress_errors=True returns ActionResponseModel when action_manager raises."""
    branch = Branch()
    req = {"function": "bad_tool", "arguments": {"x": 1}}
    with patch.object(
        branch._action_manager,
        "invoke",
        new=AsyncMock(side_effect=RuntimeError("tool exploded")),
    ):
        result = await _act(branch, req, suppress_errors=True)
    assert isinstance(result, ActionResponseModel)
    assert "error" in result.output
    assert "tool exploded" in result.output["error"]


@pytest.mark.asyncio
async def test_act_suppress_errors_adds_messages_to_history():
    """_act() with suppress_errors=True records ActionRequest+ActionResponse in branch.messages."""
    branch = Branch()
    req = {"function": "bad_tool", "arguments": {"x": 1}}
    with patch.object(
        branch._action_manager,
        "invoke",
        new=AsyncMock(side_effect=RuntimeError("tool exploded")),
    ):
        result = await _act(branch, req, suppress_errors=True)

    assert isinstance(result, ActionResponseModel)

    # Both the request and the error response must be in chat history.
    from lionagi.protocols.messages import ActionRequest, ActionResponse

    action_requests = [m for m in branch.messages if isinstance(m, ActionRequest)]
    action_responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert len(action_requests) == 1, "Failed ActionRequest must be in branch.messages"
    assert len(action_responses) == 1, "Error ActionResponse must be in branch.messages"

    # The response output must include the error fields.
    response_output = action_responses[0].output
    assert "error" in response_output
    assert "tool exploded" in str(response_output["error"])


@pytest.mark.asyncio
async def test_act_suppress_errors_error_output_contains_function_and_args():
    """ActionResponse output includes function name and arguments for model context."""
    branch = Branch()
    req = {"function": "missing_fn", "arguments": {"key": "val"}}
    with patch.object(
        branch._action_manager,
        "invoke",
        new=AsyncMock(side_effect=ValueError("Function missing_fn is not registered.")),
    ):
        await _act(branch, req, suppress_errors=True)

    from lionagi.protocols.messages import ActionResponse

    responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert len(responses) == 1
    out = responses[0].output
    assert out.get("function") == "missing_fn"
    assert out.get("arguments") == {"key": "val"}


@pytest.mark.asyncio
async def test_act_suppress_errors_with_action_request_instance():
    """When action_request is already an ActionRequest, it is added to messages directly."""
    branch = Branch()
    ar = ActionRequest(
        content={"function": "nonexistent", "arguments": {}},
        sender=branch.id,
        recipient=branch.id,
    )
    with patch.object(
        branch._action_manager,
        "invoke",
        new=AsyncMock(side_effect=RuntimeError("no such tool")),
    ):
        await _act(branch, ar, suppress_errors=True)

    from lionagi.protocols.messages import ActionRequest as AR
    from lionagi.protocols.messages import ActionResponse

    requests = [m for m in branch.messages if isinstance(m, AR)]
    responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert len(requests) == 1
    assert len(responses) == 1


@pytest.mark.asyncio
async def test_act_suppress_errors_false_reraises():
    """_act() with suppress_errors=False re-raises when action_manager raises (line 82)."""
    branch = Branch()
    req = {"function": "exploding_tool", "arguments": {"x": 1}}
    with patch.object(
        branch._action_manager,
        "invoke",
        new=AsyncMock(side_effect=ValueError("boom")),
    ):
        with pytest.raises(ValueError, match="boom"):
            await _act(branch, req, suppress_errors=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [0, 1, 2])
async def test_a_write_the_store_did_not_take_is_raised_however_it_is_wrapped(depth):
    from lionagi.runtime.runstore import StoreError

    def lose(x: int) -> int:
        error = StoreError("the disk is full", "invalid")
        for _ in range(depth):
            error = ExceptionGroup("several", [ValueError("other"), error])
        raise error

    branch = _make_branch_with_tool(lose)

    with pytest.raises(ExceptionGroup if depth else StoreError):
        await branch.act({"function": "lose", "arguments": {"x": 1}}, suppress_errors=True)
    assert not branch.msgs.action_responses


async def test_failures_that_are_not_the_store_s_are_answered_when_they_come_in_a_group():
    import lionagi.runtime.runstore  # noqa: F401 -- there to be asked

    def fail(x: int) -> int:
        raise ExceptionGroup("several", [ValueError("one"), KeyError("two")])

    branch = _make_branch_with_tool(fail)
    await branch.act({"function": "fail", "arguments": {"x": 1}}, suppress_errors=True)

    (answer,) = branch.msgs.action_responses
    assert "several" in answer.content.output["error"]


async def test_act_pre_hook_denial_surfaces_as_observable_error_not_silent_none():
    """A denied tool-pre hook must not read as a silent successful `None`
    result -- ActionManager.invoke() captures the denial as FAILED status
    instead of raising it, and _act() must route that through the same
    error-response path used for any other action failure."""
    from lionagi.protocols.action.tool_hooks import ToolPreDecision

    branch = _make_branch_with_tool()

    async def denier(name: str, arguments: dict):
        return ToolPreDecision(decision="deny", reason="not today")

    branch._action_manager.add_tool_pre_hook(denier)

    req = {"function": "add", "arguments": {"a": 1, "b": 2}}
    result = await _act(branch, req, suppress_errors=True)

    assert isinstance(result, ActionResponseModel)
    assert result.output is not None, "a denial must never surface as a bare `None` result"
    assert "error" in result.output
    assert "not today" in str(result.output["error"])

    from lionagi.protocols.messages import ActionResponse

    responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert len(responses) == 1
    assert "error" in responses[0].output
    assert "not today" in str(responses[0].output["error"])


@pytest.mark.asyncio
async def test_act_pre_hook_denial_suppress_errors_false_reraises():
    """suppress_errors=False must re-raise the denial (matching the
    pre-existing re-raise contract for every other action failure), not
    swallow it into a successful response."""
    from lionagi.protocols.action.tool_hooks import ToolHookDeniedError, ToolPreDecision

    branch = _make_branch_with_tool()

    async def denier(name: str, arguments: dict):
        return ToolPreDecision(decision="deny", reason="not today")

    branch._action_manager.add_tool_pre_hook(denier)

    req = {"function": "add", "arguments": {"a": 1, "b": 2}}
    with pytest.raises(ToolHookDeniedError, match="not today"):
        await _act(branch, req, suppress_errors=False)


@pytest.mark.asyncio
async def test_act_pre_hook_denial_fires_tool_error_not_tool_post():
    """A denial must be routed through the TOOL_ERROR hook point, not
    TOOL_POST -- the model/consumer-facing hook layer must see it as a
    failure, never as a completed call."""
    from lionagi.hooks.bus import HookBus, HookPoint
    from lionagi.protocols.action.tool_hooks import ToolPreDecision

    branch = _make_branch_with_tool()

    async def denier(name: str, arguments: dict):
        return ToolPreDecision(decision="deny", reason="not today")

    branch._action_manager.add_tool_pre_hook(denier)

    bus = HookBus()
    tool_post_calls: list = []
    tool_error_calls: list = []
    bus.on(HookPoint.TOOL_POST, lambda **kw: tool_post_calls.append(kw))
    bus.on(HookPoint.TOOL_ERROR, lambda **kw: tool_error_calls.append(kw))
    branch._hooks = bus

    req = {"function": "add", "arguments": {"a": 1, "b": 2}}
    await _act(branch, req, suppress_errors=True)

    assert tool_post_calls == []
    assert len(tool_error_calls) == 1
    assert tool_error_calls[0]["tool_name"] == "add"
    assert "not today" in str(tool_error_calls[0]["error"])


@pytest.mark.asyncio
async def test_act_nonraising_failed_call_emits_error_and_persists_error_response():
    """A FunctionCalling captured as FAILED is an error even when invoke() is total."""
    from lionagi.hooks.bus import HookBus, HookPoint
    from lionagi.protocols.messages import ActionResponse

    def fail_tool() -> None:
        raise RuntimeError("tool failed without raising from invoke")

    branch = _make_branch_with_tool(fail_tool)
    bus = HookBus()
    tool_post_calls: list = []
    tool_error_calls: list = []
    bus.on(HookPoint.TOOL_POST, lambda **kw: tool_post_calls.append(kw))
    bus.on(HookPoint.TOOL_ERROR, lambda **kw: tool_error_calls.append(kw))
    branch._hooks = bus

    result = await _act(
        branch,
        {"function": "fail_tool", "arguments": {}},
        suppress_errors=True,
    )

    assert result.output is None  # preserve suppress_errors degrade-to-None
    assert tool_post_calls == []
    assert len(tool_error_calls) == 1
    assert "tool failed without raising" in str(tool_error_calls[0]["error"])

    responses = [message for message in branch.messages if isinstance(message, ActionResponse)]
    assert len(responses) == 1
    assert responses[0].output["function"] == "fail_tool"
    assert "tool failed without raising" in responses[0].output["error"]


@pytest.mark.asyncio
async def test_act_nonraising_failed_call_suppress_errors_false_persists_and_reraises():
    """A FunctionCalling captured as FAILED (invoke() stays total, no
    exception escapes it) must still surface through branch.messages even
    when suppress_errors=False -- and then propagate the captured failure
    to the caller instead of swallowing it."""
    from lionagi.protocols.messages import ActionRequest, ActionResponse

    def fail_tool() -> None:
        raise RuntimeError("tool failed without raising from invoke")

    branch = _make_branch_with_tool(fail_tool)

    with pytest.raises(RuntimeError, match="tool failed without raising"):
        await _act(
            branch,
            {"function": "fail_tool", "arguments": {}},
            suppress_errors=False,
        )

    action_requests = [m for m in branch.messages if isinstance(m, ActionRequest)]
    action_responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert len(action_requests) == 1, "Failed ActionRequest must be in branch.messages"
    assert len(action_responses) == 1, "Error ActionResponse must be in branch.messages"
    assert "tool failed without raising" in str(action_responses[0].output["error"])


@pytest.mark.asyncio
@pytest.mark.parametrize("function", [None, "", "   "], ids=["null", "empty", "blank"])
async def test_act_call_that_names_no_function_answers_the_model(function):
    """A model can send a call whose function is null or blank. Nothing is invoked, the call
    returns an error, and chat history holds the call with that error so the next round can
    name a tool."""
    from lionagi.operations.fields import ActionRequestModel
    from lionagi.protocols.messages import ActionResponse

    calls: list = []

    def add(a: int, b: int) -> int:
        """Add two numbers."""
        calls.append((a, b))
        return a + b

    branch = _make_branch_with_tool(add)
    request = ActionRequestModel(function=function, arguments={"a": 1, "b": 2})

    result = await _act(branch, request, suppress_errors=True)

    assert calls == []
    assert result.function == ""
    assert result.arguments == {"a": 1, "b": 2}
    assert "names no function" in result.output["error"]
    requests = [m for m in branch.messages if isinstance(m, ActionRequest)]
    responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert [r.function for r in requests] == [""]
    assert len(responses) == 1
    assert "names no function" in responses[0].output["error"]


@pytest.mark.asyncio
async def test_act_call_that_names_no_function_raises_when_errors_are_not_suppressed():
    from lionagi.protocols.messages import ActionResponse

    branch = _make_branch_with_tool()

    with pytest.raises(ValueError, match="names no function"):
        await _act(branch, {"function": None, "arguments": {}}, suppress_errors=False)

    responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert len(responses) == 1
    assert "names no function" in responses[0].output["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_a_call_for_a_tool_that_was_not_offered_is_answered_and_not_run(strategy):
    from pydantic import BaseModel, model_serializer

    ran: list = []

    def add(a: int) -> int:
        """Adds."""
        ran.append(("add", a))
        return a

    def drop(a: int) -> int:
        """Drops."""
        ran.append(("drop", a))
        return a

    class OverTheRuntime(Branch):
        _over_runtime: ClassVar[bool] = True  # as the Branch of lionagi.conversation says it is

    branch = OverTheRuntime()
    branch.register_tools([add, drop])
    given = {"action_call_params": _get_default_call_params(), "tools": True, "strategy": strategy}
    asked = [{"function": name, "arguments": {"a": 1}} for name in ("drop", "add")]

    refused, answered = await act(branch, asked, ActionParam(**given, offered=frozenset({"add"})))
    said = "drop is not a tool this turn was offered; the tools are: add"
    assert ran == [("add", 1)] and answered.output == 1
    assert (refused.function, refused.arguments) == ("drop", {"a": 1})
    assert refused.output == {"error": said}
    assert said in [
        m.output.get("error")
        for m in branch.messages
        if m.__class__.__name__ == "ActionResponse" and isinstance(m.output, dict)
    ]

    class Given(BaseModel):
        a: int
        b: int = 2

    class Unread(Given):
        @model_serializer
        def _never(self):
            raise RuntimeError("not to be read")

    only = ActionParam(**given, offered=frozenset({"add"}))
    for arguments, kept in ((Given(a=1), {"a": 1}), (Unread(a=1), {}), ("a=1", {})):
        (refused,) = await act(branch, {"function": "drop", "arguments": arguments}, only)
        assert (refused.arguments, refused.output) == (kept, {"error": said})

    none = ActionParam(**given, offered=frozenset(), suppress_errors=False)
    with pytest.raises(ValueError, match="the tools are: none$"):
        await act(branch, asked[1], none)
    ran.clear()
    await act(branch, asked, ActionParam(**given))  # nothing said of what was offered
    assert sorted(ran) == [("add", 1), ("drop", 1)]


@pytest.mark.asyncio
async def test_act_batch_with_a_nameless_call_still_runs_the_named_call():
    """The batch a ReAct round sends: one call without a name beside one with a name."""
    from lionagi.operations.fields import ActionRequestModel

    branch = _make_branch_with_tool()
    requests = [
        ActionRequestModel(function=None, arguments={"path": "out/P09-messaging.md"}),
        ActionRequestModel(function="add", arguments={"a": 2, "b": 3}),
    ]
    action_param = ActionParam(
        action_call_params=_get_default_call_params(),
        tools=None,
        strategy="concurrent",
    )

    results = await act(branch, requests, action_param)

    by_name = {r.function: r.output for r in results}
    assert by_name["add"] == 5
    assert "names no function" in by_name[""]["error"]


@pytest.mark.asyncio
async def test_act_verbose_logging(caplog):
    """verbose_action=True emits debug log lines (lines 52-54, 57-60)."""
    import logging

    branch = _make_branch_with_tool()
    req = {"function": "add", "arguments": {"a": 2, "b": 3}}
    with caplog.at_level(logging.DEBUG, logger="lionagi.operations.act.act"):
        result = await _act(branch, req, verbose_action=True)
    assert isinstance(result, ActionResponseModel)
    assert result.output == 5


# act() — strategy dispatch


@pytest.mark.asyncio
async def test_act_concurrent_strategy():
    """act() with strategy='concurrent' returns list of ActionResponseModel."""
    branch = _make_branch_with_tool()
    requests = [
        {"function": "add", "arguments": {"a": 1, "b": 1}},
        {"function": "add", "arguments": {"a": 2, "b": 2}},
    ]
    action_param = ActionParam(
        action_call_params=_get_default_call_params(),
        tools=None,
        strategy="concurrent",
    )
    results = await act(branch, requests, action_param)
    assert len(results) == 2
    assert all(isinstance(r, ActionResponseModel) for r in results)
    outputs = {r.output for r in results}
    assert outputs == {2, 4}


@pytest.mark.asyncio
async def test_act_sequential_strategy():
    """act() with strategy='sequential' runs actions one-by-one (lines 147-155, 185-192)."""
    branch = _make_branch_with_tool()
    order: list[int] = []

    def tracked_add(a: int, b: int) -> int:
        """Add with side effect."""
        order.append(a)
        return a + b

    branch.register_tools([tracked_add], update=True)

    requests = [
        {"function": "tracked_add", "arguments": {"a": 10, "b": 0}},
        {"function": "tracked_add", "arguments": {"a": 20, "b": 0}},
    ]
    action_param = ActionParam(
        action_call_params=_get_default_call_params(),
        tools=None,
        strategy="sequential",
    )
    results = await act(branch, requests, action_param)
    assert len(results) == 2
    assert order == [10, 20], "Sequential: must run in order"


@pytest.mark.asyncio
async def test_act_invalid_strategy_raises():
    """act() with unsupported strategy raises ValueError (line 155)."""
    branch = Branch()
    action_param = ActionParam(
        action_call_params=_get_default_call_params(),
        tools=None,
        strategy="bogus",  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="Invalid strategy"):
        await act(branch, {"function": "x", "arguments": {}}, action_param)


# prepare_act_kw


def test_prepare_act_kw_returns_correct_structure():
    """prepare_act_kw returns dict with action_request and action_param (lines 118-125)."""
    branch = Branch()
    req = {"function": "add", "arguments": {"a": 1, "b": 2}}
    kw = prepare_act_kw(branch, req, strategy="sequential", suppress_errors=False)
    assert "action_request" in kw
    assert "action_param" in kw
    assert kw["action_param"].strategy == "sequential"
    assert kw["action_param"].suppress_errors is False


def test_prepare_act_kw_defaults():
    """prepare_act_kw with defaults has strategy=concurrent and suppress_errors=True."""
    branch = Branch()
    req = {"function": "fn", "arguments": {}}
    kw = prepare_act_kw(branch, req)
    assert kw["action_param"].strategy == "concurrent"
    assert kw["action_param"].suppress_errors is True


# _sequential_act() directly


@pytest.mark.asyncio
async def test_sequential_act_single_request():
    """_sequential_act() wraps a non-list request in a list."""
    branch = _make_branch_with_tool()
    result = await _sequential_act(branch, {"function": "add", "arguments": {"a": 7, "b": 3}})
    assert len(result) == 1
    assert result[0].output == 10


# A successful tool that returns None still leaves a persisted ActionResponse


@pytest.mark.asyncio
async def test_act_tool_returning_none_persists_a_linked_action_response():
    """A call whose tool returns None must persist one ActionResponse carrying
    that None output, and link the request to it: a consumer of the history can
    then tell a completed no-output call from a request still awaiting
    execution."""
    from lionagi.protocols.messages import ActionRequest, ActionResponse

    calls = []

    def record(value: str) -> None:
        """Record a value without returning output."""
        calls.append(value)

    branch = Branch(tools=[record])
    results = await branch.act({"function": "record", "arguments": {"value": "hello"}})

    requests = [m for m in branch.messages if isinstance(m, ActionRequest)]
    responses = [m for m in branch.messages if isinstance(m, ActionResponse)]

    assert calls == ["hello"]
    assert len(results) == 1
    assert results[0].output is None
    assert len(requests) == 1
    assert len(responses) == 1, "the completed None-returning call left no response record"
    assert responses[0].output is None
    assert responses[0].content.success is True
    assert requests[0].content.action_response_id == str(responses[0].id)
    assert requests[0].is_responded()


@pytest.mark.asyncio
async def test_act_preserves_falsy_but_non_none_outputs():
    """Outputs that are falsy but present (0, "", False) keep producing a
    response whose output is that value, not None."""

    def zero() -> int:
        """Return zero."""
        return 0

    def blank() -> str:
        """Return an empty string."""
        return ""

    def negative() -> bool:
        """Return False."""
        return False

    branch = Branch()
    branch.register_tools([zero, blank, negative])

    for name in ("zero", "blank", "negative"):
        await branch.act({"function": name, "arguments": {}})

    from lionagi.protocols.messages import ActionResponse

    assert [m.output for m in branch.messages if isinstance(m, ActionResponse)] == [0, "", False]
