# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The calls of a ReAct round run, and what they gave is in the next request and in the record."""

from unittest.mock import AsyncMock, patch

import pytest

from lionagi.protocols.messages import ActionResponse
from lionagi.testing import TestBranch

from ._tool_trace import tool_branch

pytestmark = pytest.mark.asyncio


def multiply(a: float, b: float) -> float:
    """Multiply two numbers."""
    return a * b


def divide(a: float, b: float) -> float:
    """Divide two numbers."""
    return a / b


def get_weather(city: str) -> str:
    """Get local weather."""
    return f"{city}: sunny"


def asks(function, **arguments):
    return {"function": function, "arguments": arguments}


def results(branch):
    return [
        (m.function, m.arguments, m.output)
        for m in branch.messages
        if isinstance(m, ActionResponse)
    ]


def requests(branch):
    return [str(call.payload["messages"]) for call in TestBranch.calls(branch)]


@pytest.mark.parametrize("tools", [None, True, [multiply]])
async def test_the_result_of_a_call_is_in_the_round_and_in_the_next_request(tools):
    branch = tool_branch([{"action_requests": [asks("multiply", a=6, b=7)]}], [multiply], "42")
    analysis, final = await branch.ReAct(
        instruction="What is 6 times 7?", tools=tools, max_extensions=0, return_analysis=True
    )

    assert final.answer == "42"
    got = [(one.function, one.arguments, one.output) for one in analysis.action_responses]
    assert got == results(branch) == [("multiply", {"a": 6, "b": 7}, 42)]
    first, second = requests(branch)
    assert "output: 42" in second and "output: 42" not in first


async def test_every_call_of_a_round_is_answered_by_its_own_tool():
    asked = [asks("multiply", a=6, b=7), asks("divide", a=84, b=8), asks("get_weather", city="SF")]
    branch = tool_branch([{"action_requests": asked}], [multiply, divide, get_weather], "Done")

    assert await branch.ReAct(instruction="Use all tools", tools=True, max_extensions=0) == "Done"
    assert results(branch) == [
        ("multiply", {"a": 6, "b": 7}, 42),
        ("divide", {"a": 84, "b": 8}, 10.5),
        ("get_weather", {"city": "SF"}, "SF: sunny"),
    ]
    assert all(f"output: {out}" in requests(branch)[1] for out in ("42", "10.5", "'SF: sunny'"))


async def test_a_later_round_sees_what_the_round_before_it_got():
    branch = tool_branch(
        [
            {"extension_needed": True, "action_requests": [asks("multiply", a=20, b=3)]},
            {"action_requests": [asks("divide", a=60, b=4)]},
        ],
        [multiply, divide],
        "15",
    )
    assert await branch.ReAct(instruction="(20 * 3) / 4", tools=True, max_extensions=1) == "15"
    assert [(name, out) for name, _, out in results(branch)] == [("multiply", 60), ("divide", 15)]
    _, second, third = requests(branch)
    assert "output: 60" in second and "output: 15" not in second
    assert "output: 15" in third


async def test_a_round_that_asks_for_nothing_runs_nothing():
    branch = tool_branch([{"action_requests": []}], [multiply], "Direct answer")
    assert await branch.ReAct(instruction="Hi", tools=True, max_extensions=0) == "Direct answer"
    assert results(branch) == []
    assert len(requests(branch)) == 2


async def test_a_call_that_came_to_nothing_is_left_out_of_the_results():
    branch = tool_branch([{"action_requests": [asks("multiply", a=6, b=7)]}], [multiply], "Done")
    with patch("lionagi.operations._answering._act", new=AsyncMock(return_value=None)) as act:
        analysis, final = await branch.ReAct(
            instruction="Go", tools=True, max_extensions=0, return_analysis=True
        )
    act.assert_awaited_once()
    assert not getattr(analysis, "action_responses", None)
    assert final.answer == "Done"
