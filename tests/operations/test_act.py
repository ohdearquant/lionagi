# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""`Branch.act`: one call, several, and what the history holds of a call that failed."""

import asyncio
import logging
from typing import ClassVar
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import BaseModel, model_serializer

from lionagi import Branch
from lionagi.conversation.message import ActionRequest
from lionagi.operations.act import act
from lionagi.operations.fields import ActionRequestModel, ActionResponseModel
from lionagi.runtime.runstore import StoreError

pytestmark = pytest.mark.asyncio


def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


def fail() -> None:
    """Always fails."""
    raise RuntimeError("tool exploded")


def asks(function, **arguments):
    return {"function": function, "arguments": arguments}


def kept(branch):
    """The one call the history holds and its result, which are linked to each other."""
    (request,), (response,) = branch.msgs.action_requests, branch.msgs.action_responses
    assert request.content.action_response_id == str(response.id)
    return request, response


@pytest.mark.parametrize("form", [dict, ActionRequestModel, ActionRequest])
@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_one_call_is_taken_in_each_form_it_may_have(form, strategy):
    branch = Branch(tools=[add])
    asked = asks("add", a=3, b=4)
    asked = ActionRequest(content=asked) if form is ActionRequest else form(**asked)

    (result,) = await branch.act(asked, strategy=strategy)
    assert isinstance(result, ActionResponseModel)
    assert (result.function, result.arguments, result.output) == ("add", {"a": 3, "b": 4}, 7)
    request, response = kept(branch)
    assert response.output == 7
    assert form is not ActionRequest or request is asked


@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_the_results_are_in_the_order_of_the_calls(strategy):
    branch = Branch(tools=[add])
    results = await branch.act([asks("add", a=n, b=n) for n in (1, 2, 3)], strategy=strategy)
    assert [one.output for one in results] == [2, 4, 6]
    assert [one.output for one in branch.msgs.action_responses] == [2, 4, 6]


async def test_what_is_no_call_and_what_is_no_strategy_are_refused():
    branch = Branch(tools=[add])
    with pytest.raises(ValueError, match="action_request must be"):
        await branch.act({"x": "bad"})
    with pytest.raises(ValueError, match="Invalid strategy"):
        await branch.act(asks("add", a=1, b=2), strategy="bogus")
    assert not branch.messages


@pytest.mark.parametrize("own", [False, True], ids=["dict", "message"])
async def test_a_call_that_fails_is_answered_with_its_error_and_kept(own):
    branch = Branch(tools=[fail])
    asked = ActionRequest(content=asks("fail")) if own else asks("fail")

    (result,) = await branch.act(asked)
    assert (result.function, result.arguments) == ("fail", {})
    assert "tool exploded" in result.output["error"]
    request, response = kept(branch)
    assert response.output == {"error": "tool exploded", "function": "fail", "arguments": {}}
    assert not own or request is asked


async def test_a_call_that_fails_is_kept_also_when_its_error_is_raised():
    branch = Branch(tools=[fail])
    with pytest.raises(RuntimeError, match="tool exploded"):
        await branch.act(asks("fail"), suppress_errors=False)
    assert kept(branch)[1].output["error"] == "tool exploded"


@pytest.mark.parametrize("suppress", [True, False])
async def test_an_error_before_the_call_began_is_answered_or_raised(suppress):
    branch = Branch()
    error = RuntimeError("no manager")
    with patch.object(branch._action_manager, "invoke", new=AsyncMock(side_effect=error)):
        if suppress:
            (result,) = await branch.act(asks("gone", key="val"))
            assert "no manager" in result.output["error"]
            told = {"error": "no manager", "function": "gone", "arguments": {"key": "val"}}
            assert kept(branch)[1].output == told
        else:
            with pytest.raises(RuntimeError, match="no manager"):
                await branch.act(asks("gone"), suppress_errors=False)
            assert not branch.messages


async def test_a_tool_the_branch_does_not_have_is_answered_with_the_reason():
    (answer,) = await Branch().act(asks("subtract", a=10, b=3))
    assert answer.function == "subtract" and "subtract" in answer.output["error"]


@pytest.mark.parametrize("depth", [0, 1, 2])
async def test_a_write_the_store_did_not_take_is_raised_however_it_is_wrapped(depth):
    def lose() -> None:
        error = StoreError("the disk is full", "invalid")
        for _ in range(depth):
            error = ExceptionGroup("several", [ValueError("other"), error])
        raise error

    branch = Branch(tools=[lose])
    with pytest.raises(ExceptionGroup if depth else StoreError):
        await branch.act(asks("lose"), suppress_errors=True)
    assert not branch.msgs.action_responses


async def test_failures_that_are_not_the_store_s_are_answered_when_they_come_in_a_group():
    def several() -> None:
        raise ExceptionGroup("several", [ValueError("one"), KeyError("two")])

    branch = Branch(tools=[several])
    await branch.act(asks("several"), suppress_errors=True)
    assert "several" in kept(branch)[1].output["error"]


@pytest.mark.parametrize("function", [None, "", "   "], ids=["null", "empty", "blank"])
async def test_a_call_that_names_no_function_is_answered_and_the_one_beside_it_runs(function):
    """The next round is told what was wrong, so it can name a tool."""
    branch = Branch(tools=[add])
    nameless = ActionRequestModel(function=function, arguments={"a": 1, "b": 2})

    refused, answered = await branch.act([nameless, asks("add", a=2, b=3)])
    assert (refused.function, refused.arguments) == ("", {"a": 1, "b": 2})
    assert "names no function" in refused.output["error"]
    assert answered.output == 5
    assert sorted(one.function for one in branch.msgs.action_requests) == ["", "add"]

    branch = Branch(tools=[add])
    with pytest.raises(ValueError, match="names no function"):
        await branch.act(asks(function), suppress_errors=False)
    assert "names no function" in kept(branch)[1].output["error"]


@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_a_call_for_a_tool_that_was_not_offered_is_answered_and_not_run(strategy):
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
    how = {"strategy": strategy, "offered": frozenset({"add"})}
    asked = [asks(name, a=1) for name in ("drop", "add")]

    refused, answered = await act(branch, asked, **how)
    said = "drop is not a tool this turn was offered; the tools are: add"
    assert ran == [("add", 1)] and answered.output == 1
    assert (refused.function, refused.arguments) == ("drop", {"a": 1})
    assert refused.output == {"error": said}
    told = [one.output for one in branch.msgs.action_responses if one.function == "drop"]
    assert [one["error"] for one in told] == [said]

    class Given(BaseModel):
        a: int
        b: int = 2

    class Unread(Given):
        @model_serializer
        def _never(self):
            raise RuntimeError("not to be read")

    for arguments, kept_of_them in ((Given(a=1), {"a": 1}), (Unread(a=1), {}), ("a=1", {})):
        (refused,) = await act(branch, {"function": "drop", "arguments": arguments}, **how)
        assert (refused.arguments, refused.output) == (kept_of_them, {"error": said})

    none = {**how, "offered": frozenset(), "suppress_errors": False}
    with pytest.raises(ValueError, match="the tools are: none$"):
        await act(branch, asked[1], **none)
    ran.clear()
    await act(branch, asked, strategy=strategy)  # nothing said of what was offered
    assert sorted(ran) == [("add", 1), ("drop", 1)]


async def test_a_verbose_call_is_told_in_the_debug_log_with_its_arguments_cut(caplog):
    with caplog.at_level(logging.DEBUG, logger="lionagi.operations.act"):
        await Branch(tools=[add]).act(asks("add", a=2, b=10**60), verbose_action=True)
    before, after = [one.message for one in caplog.records if one.name.endswith(".act")]
    assert before.startswith("Invoking action add with {'a': 2, 'b': 1000")
    assert before.endswith("0....") and len(before) < 90
    assert after.startswith("Action add invoked")


@pytest.mark.parametrize("given", [None, 0, "", False])
async def test_an_empty_result_is_kept_as_it_is(given):
    def give():
        """Give it."""
        return given

    branch = Branch(tools=[give])
    (result,) = await branch.act(asks("give"))
    request, response = kept(branch)
    assert result.output is response.output is given
    assert response.content.success is True
    assert request.is_responded()


async def _stops():
    raise asyncio.CancelledError


async def _goes_on():
    for _ in range(5):
        await asyncio.sleep(0)
    return "done"


@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_a_tool_that_is_cancelled_alone_has_failed_and_the_others_go_on(strategy):
    branch = Branch(tools=[_stops, _goes_on])
    both = [asks("_stops"), asks("_goes_on")]
    stopped, done = await branch.act(both, strategy=strategy)
    assert stopped.output["error"].startswith("cancelled before it ended")
    assert done.output == "done"
    assert sorted(type(m).__name__ for m in branch.messages) == [
        *["ActionRequest"] * 2,
        *["ActionResponse"] * 2,
    ]
    with pytest.raises(RuntimeError, match="may have done its work"):
        await branch.act(both[0], strategy=strategy, suppress_errors=False)
    assert "may have done its work" in branch.messages[-1].output["error"]


@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_a_call_whose_caller_is_cancelled_is_cancelled(strategy):
    started = asyncio.Event()

    async def waits():
        started.set()
        await asyncio.Event().wait()

    branch = Branch(tools=[waits])
    task = asyncio.create_task(branch.act(asks("waits"), strategy=strategy))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not branch.messages
