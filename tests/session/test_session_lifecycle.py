# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for Session lifecycle: basic flow execution and branch management."""

from unittest.mock import AsyncMock

import pytest

from lionagi import Branch, Session, iModel
from lionagi.operations.node import Operation
from lionagi.protocols.generic.event import EventStatus


def make_mock_branch(name: str = "TestBranch") -> Branch:
    return Branch(user="test_user", name=name, chat_model=lambda view: "mocked_response")


def chat(instruction: str, *after: Operation, **given) -> Operation:
    return Operation(
        operation="chat",
        parameters={"instruction": instruction, **given},
        depends_on=tuple(before.id for before in after),
    )


def make_simple_graph(num_nodes: int = 3) -> tuple[list[Operation], list[Operation]]:
    ops: list[Operation] = []
    for i in range(num_nodes):
        ops.append(chat(f"Task {i}", *ops[-1:]))

    return list(ops), ops


def make_parallel_graph() -> tuple[list[Operation], dict[str, Operation]]:
    start = chat("Start")
    branch_a, branch_b = chat("Branch A", start), chat("Branch B", start)
    merge = chat("Merge", branch_a, branch_b)
    ops = {"start": start, "branch_a": branch_a, "branch_b": branch_b, "merge": merge}

    return list(ops.values()), ops


# 1. Basic Flow Execution Tests


class TestBasicFlowExecution:
    @pytest.mark.asyncio
    async def test_flow_single_branch_linear_graph(self):
        session = Session()
        branch = make_mock_branch("MainBranch")
        session.include_branches(branch)
        session.change_default_branch(branch)

        graph, ops = make_simple_graph(3)

        result = await session.flow(graph, parallel=False)

        assert result["failed_operations"] == []
        assert len(result["completed_operations"]) == 3
        assert all(op.id in result["completed_operations"] for op in ops)
        assert len(result["operation_results"]) == 3

    @pytest.mark.asyncio
    async def test_flow_multiple_branches_parallel(self):
        session = Session()

        branch1 = make_mock_branch("Branch1")
        branch2 = make_mock_branch("Branch2")
        branch3 = make_mock_branch("Branch3")
        session.include_branches([branch1, branch2, branch3])
        session.change_default_branch(branch1)

        graph, ops = make_parallel_graph()

        result = await session.flow(graph, parallel=True, max_concurrent=3)

        assert result["failed_operations"] == []
        assert len(result["completed_operations"]) == 4
        assert all(op.id in result["completed_operations"] for op in ops.values())

    @pytest.mark.asyncio
    async def test_flow_context_passing_between_operations(self):
        session = Session()
        sent = []
        branch = Branch(chat_model=lambda view: sent.append(view[-1].content) or "done")
        session.include_branches(branch)
        session.change_default_branch(branch)

        op1 = Operation(
            operation="chat",
            parameters={
                "instruction": "Task 1",
                "context": {"key1": "value1"},
            },
        )
        op2 = chat("Task 2", op1)

        graph = [op1, op2]

        initial_context = {"global_key": "global_value"}
        result = await session.flow(graph, context=initial_context, parallel=False)

        assert result["failed_operations"] == []
        assert "global_key" in result["final_context"]
        assert "key1" in sent[0] and "global_key" in sent[0]
        assert f"{op1.id}_result" in sent[1] and "global_key" in sent[1]

    @pytest.mark.asyncio
    async def test_flow_with_empty_graph(self):
        session = Session()
        branch = make_mock_branch()
        session.include_branches(branch)

        graph = []

        result = await session.flow(graph, parallel=False)

        assert result["completed_operations"] == []
        assert result["operation_results"] == {}
        assert result["final_context"] == {}

    @pytest.mark.asyncio
    async def test_flow_with_single_operation(self):
        session = Session()
        branch = make_mock_branch()
        session.include_branches(branch)

        op = Operation(operation="chat", parameters={"instruction": "Solo task"})
        graph = [op]

        result = await session.flow(graph, parallel=False)

        assert result["completed_operations"] == [op.id]
        assert op.id in result["operation_results"]


# 2. Branch Management Tests
