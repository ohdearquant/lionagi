# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``inherit_context`` on an operation that names its own branch.

Pre-allocation reuses an explicit branch as is, so inheritance can only be honoured
when that branch is the primary dependency's own. Any other explicit branch is
refused before an operation runs (ADR-0023 Amendment 2).
"""

import pytest

from lionagi._errors import OperationError
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.operations.flow import DependencyAwareExecutor, flow
from lionagi.protocols.types import EventStatus
from lionagi.session.branch import Branch
from lionagi.session.session import Session
from lionagi.testing import LionAGIMockFactory


def _mock_branch(name: str) -> Branch:
    return LionAGIMockFactory.create_mocked_branch(
        name=name, user="test_user", response="mocked_response", model="gpt-4.1-mini"
    )


def _session_with(*branches: Branch) -> Session:
    session = Session()
    for branch in branches:
        session.branches.include(branch)
    session.default_branch = branches[0]
    return session


def _seed(branch: Branch) -> None:
    branch.msgs.add_message(instruction="first question")
    branch.msgs.add_message(assistant_response="first answer")


def _mark_completed(graph, op_id) -> None:
    op = graph.internal_nodes[op_id]
    op.execution.status = EventStatus.COMPLETED
    op.execution.response = "first answer"


@pytest.mark.asyncio
async def test_operation_without_a_branch_inherits_the_primary_dependency_conversation():
    a = _mock_branch("a")
    _seed(a)
    session = _session_with(a)
    builder = OperationGraphBuilder()
    first = builder.add_operation("chat", branch=a, instruction="q1")
    second = builder.add_operation(
        "chat", depends_on=[first], inherit_context=True, instruction="q2"
    )
    graph = builder.get_graph()
    _mark_completed(graph, first)

    executor = DependencyAwareExecutor(session=session, graph=graph)
    await executor._preallocate_all_branches()
    resolved = executor._resolve_branch_for_operation(graph.internal_nodes[second])

    assert resolved is not a
    assert len(resolved.messages) == 2


@pytest.mark.asyncio
async def test_operation_on_another_explicit_branch_is_refused_before_anything_runs():
    a = _mock_branch("a")
    b = _mock_branch("b")
    session = _session_with(a, b)
    builder = OperationGraphBuilder()
    first = builder.add_operation("chat", node_id="draft", branch=a, instruction="q1")
    second = builder.add_operation(
        "chat",
        node_id="critique",
        depends_on=[first],
        inherit_context=True,
        branch=b,
        instruction="q2",
    )
    graph = builder.get_graph()

    with pytest.raises(OperationError) as excinfo:
        await flow(session, graph, parallel=False)

    message = str(excinfo.value)
    assert f"critique ({second})" in message
    assert f"draft ({first})" in message
    assert f"on branch {b.id}" in message
    assert f"on branch {a.id}" in message
    for op_id in (first, second):
        assert graph.internal_nodes[op_id].execution.status == EventStatus.PENDING
    assert len(a.messages) == 0
    assert len(b.messages) == 0


@pytest.mark.asyncio
async def test_primary_dependency_without_a_branch_counts_as_another_branch():
    a = _mock_branch("a")
    b = _mock_branch("b")
    session = _session_with(a, b)
    builder = OperationGraphBuilder()
    first = builder.add_operation("chat", instruction="q1")
    builder.add_operation(
        "chat", depends_on=[first], inherit_context=True, branch=b, instruction="q2"
    )
    graph = builder.get_graph()

    with pytest.raises(OperationError, match="on branch None"):
        await DependencyAwareExecutor(session=session, graph=graph).execute()

    assert graph.internal_nodes[first].execution.status == EventStatus.PENDING


@pytest.mark.asyncio
async def test_operation_without_a_primary_dependency_is_not_refused():
    b = _mock_branch("b")
    session = _session_with(b)
    builder = OperationGraphBuilder()
    solo = builder.add_operation("chat", node_id="solo", branch=b, instruction="q1")
    graph = builder.get_graph()
    graph.internal_nodes[solo].metadata["inherit_context"] = True

    result = await flow(session, graph, parallel=False)

    assert solo in result["completed_operations"]


@pytest.mark.asyncio
async def test_operation_on_the_primary_dependency_branch_runs_and_shares_it():
    a = _mock_branch("a")
    session = _session_with(a)
    builder = OperationGraphBuilder()
    first = builder.add_operation("chat", branch=a, instruction="q1")
    second = builder.add_operation(
        "chat", depends_on=[first], inherit_context=True, branch=a, instruction="q2"
    )
    graph = builder.get_graph()

    result = await flow(session, graph, parallel=False)

    assert first in result["completed_operations"]
    assert second in result["completed_operations"]


@pytest.mark.asyncio
async def test_aggregation_on_another_explicit_branch_is_refused():
    a = _mock_branch("a")
    b = _mock_branch("b")
    session = _session_with(a, b)
    builder = OperationGraphBuilder()
    first = builder.add_operation("chat", branch=a, instruction="q1")
    other = builder.add_operation("chat", depends_on=[], branch=a, instruction="q2")
    builder.add_aggregation(
        "chat",
        source_node_ids=[first, other],
        inherit_context=True,
        branch=b,
        instruction="combine",
    )
    graph = builder.get_graph()

    with pytest.raises(OperationError, match="inherit_context is not honoured"):
        await flow(session, graph, parallel=False)

    for op_id in (first, other):
        assert graph.internal_nodes[op_id].execution.status == EventStatus.PENDING
