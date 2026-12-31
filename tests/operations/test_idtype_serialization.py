# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests that UUIDs in what a flow gives an operation serialize to JSON strings."""

import json

import pytest

from lionagi import Operation, Session


@pytest.mark.asyncio
async def test_context_with_UUID_keys():
    """Predecessor context keys are str, not raw UUID objects."""
    given = []
    session = Session()

    @session.operation()
    async def see(**kwargs):
        given.append(kwargs)
        return "seen"

    op1 = Operation(operation="see", parameters={"instruction": "First"})
    op2 = Operation(operation="see", parameters={"instruction": "Second"}, depends_on=(op1.id,))

    await session.flow([op1, op2])

    assert op2.depends_on == (op1.id,)
    context = given[1]["context"]
    assert list(context) == [f"{op1.id}_result"]
    assert all(type(key) is str for key in context)

    # Verify what was given is JSON serializable (the main goal of this test)
    try:
        json.dumps(op1.parameters)
        json.dumps(op2.parameters)
        json.dumps(given)
    except TypeError as e:
        pytest.fail(f"Operation parameters should be JSON serializable: {e}")
