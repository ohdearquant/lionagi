# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for ReAct error handling, edge cases, and finalization behavior."""

from unittest.mock import AsyncMock, patch

import pytest

from lionagi.operations.ReAct.utils import ReActAnalysis
from lionagi.protocols.messages import ActionResponse
from lionagi.testing import TestBranch as ScriptedBranch

from ._tool_trace import tool_branch

# Helper Functions and Fixtures


# Test tools
def multiply(a: float, b: float) -> float:
    """Multiply two numbers."""
    return a * b


def divide(a: float, b: float) -> float:
    """Divide two numbers."""
    if b == 0:
        raise ValueError("Division by zero")
    return a / b


def get_weather(city: str) -> dict:
    """Get weather for a city."""
    return {"city": city, "temp": 72, "condition": "sunny"}


# 4. Edge Cases


@pytest.mark.asyncio
async def test_invalid_tool_response_handling():
    """A malformed action result reaches operate's filter before finalization."""
    request = {"function": "multiply", "arguments": {"a": 6, "b": 7}}
    branch = tool_branch([{"action_requests": [request]}], [multiply], "Handled error")
    with patch("lionagi.operations.act.act.act", new=AsyncMock(return_value=[None])) as mock_act:
        result = await branch.ReAct(
            instruction="Test invalid action response",
            tools=True,
            max_extensions=0,
            return_analysis=True,
        )
    assert len(result) == 2
    assert isinstance(result[0], ReActAnalysis)
    assert not getattr(result[0], "action_responses", None)
    assert result[-1].answer == "Handled error"
    mock_act.assert_awaited_once()
    requests = mock_act.await_args.args[1]
    assert len(requests) == 1
    assert requests[0].function == "multiply"
    assert requests[0].arguments == {"a": 6, "b": 7}
    assert len(ScriptedBranch.calls(branch)) == 2


@pytest.mark.asyncio
async def test_empty_planned_actions():
    """An explicit empty request list does not invoke a registered tool."""
    calls = []

    def unused() -> str:
        """A tool that should not run."""
        calls.append(True)
        return "unexpected"

    branch = tool_branch([{"action_requests": []}], [unused], "Direct answer")
    assert (
        await branch.ReAct(instruction="Simple question", tools=True, max_extensions=0)
        == "Direct answer"
    )
    assert calls == []
    assert not any(isinstance(m, ActionResponse) for m in branch.messages)
    assert len(ScriptedBranch.calls(branch)) == 2


# Performance and Stress Tests


@pytest.mark.asyncio
async def test_react_with_many_tools():
    """All registered tools receive their requested arguments and persist actual results."""
    calls = []

    def multiply(a: float, b: float) -> float:
        """Multiply two numbers."""
        calls.append(("multiply", a, b))
        return a * b

    def divide(a: float, b: float) -> float:
        """Divide two numbers."""
        calls.append(("divide", a, b))
        return a / b

    def get_weather(city: str) -> str:
        """Get local weather."""
        calls.append(("get_weather", city))
        return f"{city}: sunny"

    requests = [
        {"function": "multiply", "arguments": {"a": 6, "b": 7}},
        {"function": "divide", "arguments": {"a": 84, "b": 2}},
        {"function": "get_weather", "arguments": {"city": "SF"}},
    ]
    branch = tool_branch([{"action_requests": requests}], [multiply, divide, get_weather], "Done")
    assert await branch.ReAct(instruction="Use all tools", tools=True, max_extensions=0) == "Done"
    assert calls == [("multiply", 6, 7), ("divide", 84, 2), ("get_weather", "SF")]
    responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert [(m.function, m.arguments, m.output) for m in responses] == [
        ("multiply", {"a": 6, "b": 7}, 42),
        ("divide", {"a": 84, "b": 2}, 42.0),
        ("get_weather", {"city": "SF"}, "SF: sunny"),
    ]
    api_calls = ScriptedBranch.calls(branch)
    assert len(api_calls) == 2
    assert "42" in str(api_calls[-1].payload["messages"])
    assert "SF: sunny" in str(api_calls[-1].payload["messages"])


if __name__ == "__main__":
    pytest.main([__file__, "-xvs"])
