# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for Session multi-branch flow execution, edge cases, and async behaviour."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from lionagi import Branch, Builder, Session, iModel
from lionagi.conversation._messages import _instruction_of
from lionagi.operations.node import Operation
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.messages import Instruction


def make_mock_branch(name: str = "TestBranch") -> Branch:
    return Branch(user="test_user", name=name, chat_model=lambda view: "mocked_response")


def make_simple_graph(num_nodes: int = 3) -> tuple[list[Operation], list[Operation]]:
    ops: list[Operation] = []
    for i in range(num_nodes):
        ops.append(
            Operation(
                operation="chat",
                parameters={"instruction": f"Task {i}"},
                depends_on=tuple(before.id for before in ops[-1:]),
            )
        )

    return list(ops), ops


# 1. Basic Flow Execution Tests


class TestEdgeCasesAndErrors:
    @pytest.mark.asyncio
    async def test_flow_with_operation_error(self):
        """Operations that fail are still marked completed; error recorded in execution."""
        session = Session()
        branch = make_mock_branch("ErrorBranch")

        def failing(view):
            raise ValueError("Simulated operation failure")

        branch.chat_model = failing

        session.include_branches(branch)
        session.default_branch = branch

        op = Operation(operation="chat", parameters={"instruction": "Will fail"})
        graph = [op]

        result = await session.flow(graph, parallel=False)

        assert op.id in result["completed_operations"]
        assert op.execution.error is not None
        assert "Simulated operation failure" in str(op.execution.error)

    @pytest.mark.asyncio
    async def test_flow_max_concurrent_limit(self):
        session = Session()
        branch = make_mock_branch()
        session.include_branches(branch)

        ops = [
            Operation(operation="chat", parameters={"instruction": f"Task {i}"}) for i in range(5)
        ]

        graph = list(ops)

        result = await session.flow(graph, parallel=True, max_concurrent=2)

        assert len(result["completed_operations"]) == 5

    @pytest.mark.asyncio
    async def test_flow_context_inheritance(self):
        session = Session()
        sent = []
        branch = Branch(chat_model=lambda view: sent.append(view[-1].content) or "done")
        session.include_branches(branch)
        session.change_default_branch(branch)

        op1 = Operation(operation="chat", parameters={"instruction": "First"})
        op2 = Operation(
            operation="chat",
            parameters={"instruction": "Second"},
            depends_on=(op1.id,),
            inherit_context=True,
        )

        graph = [op1, op2]

        result = await session.flow(graph, context={"initial": "context"}, parallel=False)

        assert result["failed_operations"] == []
        assert "initial" in sent[0]
        assert "initial" in sent[1] and f"{op1.id}_result" in sent[1]
        assert op2.parameters == {"instruction": "Second"}

    @pytest.mark.asyncio
    async def test_flow_context_isolation_between_branches(self):
        session = Session()

        branch1 = make_mock_branch("Branch1")
        branch2 = make_mock_branch("Branch2")
        session.include_branches([branch1, branch2])

        op1 = Operation(
            operation="chat",
            parameters={"instruction": "Task 1"},
        )
        op1.branch_id = branch1.id

        op2 = Operation(
            operation="chat",
            parameters={"instruction": "Task 2"},
        )
        op2.branch_id = branch2.id

        graph = [op1, op2]

        result = await session.flow(graph, parallel=True)

        assert op1.id in result["completed_operations"]
        assert op2.id in result["completed_operations"]

    def test_concat_messages_single_branch(self):
        session = Session()
        branch = make_mock_branch("TestBranch")

        msg1 = Instruction(
            content={"instruction": "Message 1"},
            sender="user",
            recipient=branch.id,
        )
        msg2 = Instruction(
            content={"instruction": "Message 2"},
            sender="user",
            recipient=branch.id,
        )
        branch.msgs.add(msg1)
        branch.msgs.add(msg2)
        session.include_branches(branch)

        messages = session.concat_messages([branch.id])

        assert len(messages) >= 2

    def test_concat_messages_multiple_branches(self):
        session = Session()
        branch1 = make_mock_branch("Branch1")
        branch2 = make_mock_branch("Branch2")

        msg1 = Instruction(
            content={"instruction": "Branch1 Message"},
            sender="user",
            recipient=branch1.id,
        )
        msg2 = Instruction(
            content={"instruction": "Branch2 Message"},
            sender="user",
            recipient=branch2.id,
        )
        branch1.msgs.add(msg1)
        branch2.msgs.add(msg2)

        session.include_branches([branch1, branch2])

        messages = session.concat_messages([branch1.id, branch2.id])

        assert len(messages) >= 2

    def test_concat_messages_deduplication(self):
        session = Session()
        branch1 = make_mock_branch("Branch1")
        branch2 = make_mock_branch("Branch2")

        msg = Instruction(
            content={"instruction": "Shared Message"},
            sender="user",
            recipient=branch1.id,
        )
        branch1.msgs.add(msg)
        branch2.msgs.add(msg)

        session.include_branches([branch1, branch2])

        messages = session.concat_messages([branch1.id, branch2.id])

        message_ids = [m.id for m in messages]
        assert len(message_ids) == len(set(message_ids))

    def test_every_branch_is_meant_when_none_is_named(self):
        session = Session()
        assert list(session.to_df().columns) and len(session.to_df()) == 0
        for branch in (session.default_branch, session.new_branch()):
            branch.msgs.add(_instruction_of(instruction="one", sender="user", recipient=branch.id))

        assert len(session.concat_messages()) == len(session.to_df()) == 2
        assert len(session.concat_messages([])) == len(session.to_df([])) == 0

    def test_to_df_conversion(self):
        session = Session()
        branch = make_mock_branch("TestBranch")

        msg = Instruction(
            content={"instruction": "Test"},
            sender="user",
            recipient=branch.id,
        )
        branch.msgs.add(msg)
        session.include_branches(branch)

        df = session.to_df([branch.id])

        assert df is not None
        assert len(df) >= 1

    @pytest.mark.asyncio
    async def test_a_registered_operation_runs_on_each_branch(self):
        session = Session()

        @session.operation("shared_op")
        async def shared_operation(**kwargs):
            return {"result": "success"}

        branch1 = make_mock_branch("Branch1")
        branch2 = make_mock_branch("Branch2")
        session.include_branches([branch1, branch2])

        graph = []
        for branch in (branch1, branch2):
            op = Operation(operation="shared_op", parameters={})
            op.branch_id = branch.id
            graph.append(op)
        done = (await session.flow(graph))["operation_results"]
        assert list(done.values()) == [{"result": "success"}] * 2


# 4. Integration Tests


class TestSessionFlowIntegration:
    @pytest.mark.asyncio
    async def test_full_multi_branch_workflow(self):
        session = Session()

        research_branch = make_mock_branch("Research")
        analysis_branch = make_mock_branch("Analysis")
        summary_branch = make_mock_branch("Summary")

        session.include_branches([research_branch, analysis_branch, summary_branch])

        # Create workflow graph
        op_research = Operation(
            operation="chat",
            parameters={"instruction": "Research topic"},
        )
        op_research.branch_id = research_branch.id

        op_analyze = Operation(
            operation="chat",
            parameters={"instruction": "Analyze findings"},
        )
        op_analyze.branch_id = analysis_branch.id

        op_summarize = Operation(
            operation="chat",
            parameters={"instruction": "Create summary"},
        )
        op_summarize.branch_id = summary_branch.id

        op_analyze.depends_on = (op_research.id,)
        op_summarize.depends_on = (op_analyze.id,)
        graph = [op_research, op_analyze, op_summarize]

        result = await session.flow(
            graph,
            context={"topic": "AI orchestration"},
            parallel=False,
        )

        assert len(result["completed_operations"]) == 3
        assert all(
            op.id in result["completed_operations"]
            for op in [op_research, op_analyze, op_summarize]
        )

    @pytest.mark.asyncio
    async def test_flow_with_builder_pattern(self):
        session = Session()

        branch1 = make_mock_branch("Branch1")
        branch2 = make_mock_branch("Branch2")
        session.include_branches([branch1, branch2])

        @session.operation()
        async def process_data(**kwargs):
            return {"processed": True}

        @session.operation()
        async def validate_data(**kwargs):
            return {"validated": True}

        builder = Builder("TestWorkflow")
        op1 = builder.add_operation("process_data", branch=branch1)
        op2 = builder.add_operation("validate_data", branch=branch2, depends_on=[op1])

        result = await session.flow(builder.get_graph(), parallel=False)

        assert len(result["completed_operations"]) == 2

    @pytest.mark.asyncio
    async def test_session_resilience_to_branch_errors(self):
        """Operations that fail are still marked completed; error recorded in execution."""
        session = Session()

        working_branch = make_mock_branch("WorkingBranch")
        failing_branch = make_mock_branch("FailingBranch")

        def failing(view):
            raise RuntimeError("Branch failure")

        failing_branch.chat_model = failing

        session.include_branches([working_branch, failing_branch])
        session.default_branch = working_branch

        op_working = Operation(
            operation="chat",
            parameters={"instruction": "Should work"},
        )
        op_working.branch_id = working_branch.id

        op_failing = Operation(
            operation="chat",
            parameters={"instruction": "Will fail"},
        )
        op_failing.branch_id = failing_branch.id

        graph = [op_working, op_failing]

        result = await session.flow(graph, parallel=True)

        assert op_working.id in result["completed_operations"]
        assert op_failing.id in result["completed_operations"]

        assert op_working.id in result["operation_results"]
        assert op_failing.id in result["operation_results"]

        failing_result = result["operation_results"][op_failing.id]
        has_error = (
            isinstance(failing_result, dict) and "error" in failing_result
        ) or op_failing.execution.error is not None
        assert has_error


# 6. Async Edge Cases: Cancellation, Timeout, Error Propagation


class TestSessionFlowAsyncEdgeCases:
    @pytest.mark.asyncio
    async def test_flow_cancellation_mid_execution(self):
        session = Session()

        started = asyncio.Event()

        async def slow(view):
            started.set()
            await asyncio.sleep(30)

        branch = Branch(user="test_user", chat_model=slow)
        session.include_branches(branch)
        session.default_branch = branch

        graph, ops = make_simple_graph(3)

        task = asyncio.create_task(session.flow(graph, parallel=True))

        # Wait until at least one operation has entered slow_chat before cancelling
        await asyncio.wait_for(started.wait(), timeout=5.0)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_flow_timeout_behavior(self):
        session = Session()

        async def very_slow(view):
            await asyncio.sleep(10)  # longer than the timeout, so the timeout fires

        branch = Branch(user="test_user", chat_model=very_slow)
        session.include_branches(branch)
        session.default_branch = branch

        graph, ops = make_simple_graph(2)

        # Apply timeout to flow execution - should raise TimeoutError
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(session.flow(graph, parallel=False), timeout=0.5)

    @pytest.mark.asyncio
    async def test_error_propagation_across_parallel_branches(self):
        session = Session()

        working_branch = make_mock_branch("WorkingBranch")
        failing_branch = make_mock_branch("FailingBranch")

        def failing(view):
            raise RuntimeError("Branch-specific error")

        failing_branch.chat_model = failing

        session.include_branches([working_branch, failing_branch])

        op_working = Operation(
            operation="chat",
            parameters={"instruction": "Should succeed"},
        )
        op_working.branch_id = working_branch.id

        op_failing = Operation(
            operation="chat",
            parameters={"instruction": "Will fail"},
        )
        op_failing.branch_id = failing_branch.id

        graph = [op_working, op_failing]

        result = await session.flow(graph, parallel=True)

        assert op_working.id in result["completed_operations"]
        assert op_failing.id in result["completed_operations"]

        assert op_working.execution.error is None

        # Failing operation should have recorded error
        assert op_failing.execution.error is not None
        assert "Branch-specific error" in str(op_failing.execution.error)

    @pytest.mark.asyncio
    async def test_a_failure_skips_the_rest_of_its_chain(self):
        session = Session()

        # Create two branches - one will fail, one will succeed
        working_branch = make_mock_branch("WorkingBranch")
        failing_branch = make_mock_branch("FailingBranch")

        # Override invoke to fail for failing_branch
        def failing(view):
            raise ValueError("Operation failure")

        failing_branch.chat_model = failing

        session.include_branches([working_branch, failing_branch])

        # Create sequential operations with mixed success/failure
        op1 = Operation(
            operation="chat",
            parameters={"instruction": "First (success)"},
        )
        op1.branch_id = working_branch.id

        op2 = Operation(
            operation="chat",
            parameters={"instruction": "Second (fail)"},
        )
        op2.branch_id = failing_branch.id

        op3 = Operation(
            operation="chat",
            parameters={"instruction": "Third (success)"},
        )
        op3.branch_id = working_branch.id

        op2.depends_on = (op1.id,)
        op3.depends_on = (op2.id,)
        graph = [op1, op2, op3]

        result = await session.flow(graph, parallel=False)

        assert op1.execution.error is None
        assert op2.execution.error is not None
        assert result["failed_operations"] == [op2.id]
        # op3 has no other way in, so op2's failure skips it.
        assert result["skipped_operations"] == [op3.id]
        assert result["operation_results"][op3.id]["reason_code"] == "upstream_failed"

    @pytest.mark.asyncio
    async def test_concurrent_flow_with_mixed_timings(self):
        session = Session()
        branch = make_mock_branch()
        session.include_branches(branch)

        # Create operations with varying IDs
        op_fast = Operation(
            operation="chat",
            parameters={"instruction": "fast task"},
        )
        op_medium = Operation(
            operation="chat",
            parameters={"instruction": "medium task"},
        )
        op_slow = Operation(
            operation="chat",
            parameters={"instruction": "slow task"},
        )

        graph = [op_fast, op_medium, op_slow]

        result = await session.flow(graph, parallel=True, max_concurrent=3)

        # All operations should complete despite potential timing differences
        assert len(result["completed_operations"]) == 3
        assert op_fast.id in result["completed_operations"]
        assert op_medium.id in result["completed_operations"]
        assert op_slow.id in result["completed_operations"]
