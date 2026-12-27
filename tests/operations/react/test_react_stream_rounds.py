# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for ReAct multi-step reasoning rounds, extensions, and state."""

import pytest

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


# 3. Integration Scenarios


@pytest.mark.asyncio
async def test_react_with_real_tools_integration():
    """Each model round invokes its registered tool and stores the actual output."""
    trace = []

    def multiply(a: float, b: float) -> float:
        """Multiply two numbers."""
        trace.append(("multiply", a, b))
        return a * b

    def divide(a: float, b: float) -> float:
        """Divide two numbers."""
        trace.append(("divide", a, b))
        return a / b

    branch = tool_branch(
        [
            {
                "extension_needed": True,
                "action_requests": [{"function": "multiply", "arguments": {"a": 20, "b": 3}}],
            },
            {"action_requests": [{"function": "divide", "arguments": {"a": 60, "b": 4}}]},
        ],
        [multiply, divide],
        "15",
    )
    assert (
        await branch.ReAct(instruction="Calculate (20 * 3) / 4", tools=True, max_extensions=1)
        == "15"
    )
    assert trace == [("multiply", 20, 3), ("divide", 60, 4)]
    responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert [(m.function, m.output) for m in responses] == [("multiply", 60), ("divide", 15)]
    api_calls = ScriptedBranch.calls(branch)
    assert len(api_calls) == 3
    assert "60" in str(api_calls[1].payload["messages"])
    assert "15" in str(api_calls[2].payload["messages"])
