# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for Session.operation() decorator functionality."""

import pytest

from lionagi.operations.builder import OperationGraphBuilder
from lionagi.session.branch import Branch
from lionagi.session.session import Session


@pytest.mark.asyncio
async def test_operation_decorator_in_flow():
    session = Session()

    branch1 = Branch(name="branch1")
    branch2 = Branch(name="branch2")
    session.include_branches([branch1, branch2])

    @session.operation()
    async def first_op(**kwargs):
        return {"step": 1, "data": "from_first"}

    @session.operation()
    async def second_op(**kwargs):
        context = kwargs.get("context", {})
        return {"step": 2, "received": context}

    builder = OperationGraphBuilder("DecoratorFlow")
    a = builder.add_operation("first_op", branch=branch1)
    b = builder.add_operation("second_op", branch=branch2, depends_on=[a])

    result = await session.flow(builder.get_graph())

    assert len(result["completed_operations"]) == 2

    results = result["operation_results"]
    first_result = None
    second_result = None

    for op_result in results.values():
        if op_result and "step" in op_result:
            if op_result["step"] == 1:
                first_result = op_result
            elif op_result["step"] == 2:
                second_result = op_result

    assert first_result is not None
    assert first_result == {"step": 1, "data": "from_first"}
    assert second_result is not None
    assert "received" in second_result
