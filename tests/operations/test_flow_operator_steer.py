# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a flow shares reaches the model as context, and what an operation was given is left as it was."""

from __future__ import annotations

import json

import pytest

from lionagi import Operation, Session
from lionagi.testing import TestBranch


@pytest.mark.asyncio
async def test_an_instruction_and_a_context_reach_the_operation_as_given():
    given: list[dict] = []

    async def takes(**kw):
        given.append(kw)

    session = Session()
    session.register_operation("takes", takes)
    parameters = {"instruction": "do the task", "context": {"k": "v"}}
    op = Operation(operation="takes", parameters=dict(parameters))

    await session.flow([op])

    assert given == [parameters]
    assert op.parameters == parameters
    assert op.metadata == {}


@pytest.mark.asyncio
async def test_operator_steer_reaches_provider_bound_payload():
    """`operator_messages` is an entry of the context like any other: the model is sent it there, and the
    instruction is not changed."""
    branch = TestBranch.from_text("draft acknowledged", name="worker")
    session = Session()
    session.include_branches(branch)
    session.default_branch = branch

    node = Operation(
        operation="operate",
        parameters={"instruction": "implement feature X in Python"},
        branch_id=branch.id,
    )
    steer = {"ts": 1720000000.0, "text": "change the target language to Rust"}

    await session.flow([node], context={"operator_messages": [steer]}, parallel=False)

    calls = TestBranch.calls(branch)
    assert len(calls) == 1
    payload_text = json.dumps(calls[0].payload)
    assert "change the target language to Rust" in payload_text
    assert "operator_messages" in payload_text
    assert "[OPERATOR STEER]" not in payload_text
    assert node.parameters == {"instruction": "implement feature X in Python"}
