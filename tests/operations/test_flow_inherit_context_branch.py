# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``inherit_context`` on an operation that names its own branch.

Pre-allocation reuses an explicit branch as is, so inheritance can only be honoured
when that branch is the primary dependency's own. Any other explicit branch is
refused before an operation runs (ADR-0023 Amendment 2).
"""

from uuid import UUID

import pytest

from lionagi import Branch, Session
from lionagi._errors import OperationError
from lionagi.conversation._messages import _instruction_of
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.operations.flow import DependencyAwareExecutor, flow
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.messages import AssistantResponse


def _branch(name: str) -> Branch:
    return Branch(name=name, user="test_user", chat_model=lambda view: "an answer")


async def _answer(**_kw) -> str:
    return "answer"


def _session_with(*branches: Branch) -> Session:
    session = Session(default_branch=branches[0])
    for branch in branches[1:]:
        session.include_branches(branch)
    session.register_operation("answer", _answer)
    return session


def _seed(branch: Branch) -> None:
    branch.msgs.add(_instruction_of(instruction="first question"))
    branch.msgs.add(AssistantResponse(content={"assistant_response": "first answer"}))


def _mark_completed(graph, op_id) -> None:
    op = graph.internal_nodes[op_id]
    op.execution.status = EventStatus.COMPLETED
    op.execution.response = "first answer"


@pytest.mark.asyncio
@pytest.mark.parametrize("given", [UUID, str], ids=["as a UUID", "as text"])
async def test_operation_without_a_branch_inherits_the_primary_dependency_conversation(given):
    # `a` is not the session's default Branch, whose clone would hold the conversation anyway.
    a = _branch("a")
    _seed(a)
    session = _session_with(_branch("default"), a)
    builder = OperationGraphBuilder()
    first = builder.add_operation("answer", branch=a, instruction="q1")
    second = builder.add_aggregation(
        "answer", source_node_ids=[given(str(first))], inherit_context=True, instruction="q2"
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
    a = _branch("a")
    b = _branch("b")
    session = _session_with(a, b)
    builder = OperationGraphBuilder()
    first = builder.add_operation("answer", node_id="draft", branch=a, instruction="q1")
    second = builder.add_operation(
        "answer",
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
    a = _branch("a")
    b = _branch("b")
    session = _session_with(a, b)
    builder = OperationGraphBuilder()
    first = builder.add_operation("answer", instruction="q1")
    builder.add_operation(
        "answer", depends_on=[first], inherit_context=True, branch=b, instruction="q2"
    )
    graph = builder.get_graph()

    with pytest.raises(OperationError, match="on branch None"):
        await DependencyAwareExecutor(session=session, graph=graph).execute()

    assert graph.internal_nodes[first].execution.status == EventStatus.PENDING


@pytest.mark.asyncio
async def test_operation_without_a_primary_dependency_is_not_refused():
    b = _branch("b")
    session = _session_with(b)
    builder = OperationGraphBuilder()
    solo = builder.add_operation("answer", node_id="solo", branch=b, instruction="q1")
    graph = builder.get_graph()
    graph.internal_nodes[solo].metadata["inherit_context"] = True

    result = await flow(session, graph, parallel=False)

    assert solo in result["completed_operations"]


@pytest.mark.asyncio
async def test_operation_on_the_primary_dependency_branch_runs_and_shares_it():
    a = _branch("a")
    session = _session_with(a)
    builder = OperationGraphBuilder()
    first = builder.add_operation("answer", branch=a, instruction="q1")
    second = builder.add_operation(
        "answer", depends_on=[first], inherit_context=True, branch=a, instruction="q2"
    )
    graph = builder.get_graph()

    result = await flow(session, graph, parallel=False)

    assert first in result["completed_operations"]
    assert second in result["completed_operations"]


@pytest.mark.asyncio
async def test_a_primary_dependency_given_as_text_is_found():
    a = _branch("a")
    session = _session_with(a)
    builder = OperationGraphBuilder()
    first = builder.add_operation("answer", branch=a, instruction="q1")
    second = builder.add_aggregation(
        "answer", source_node_ids=[str(first)], inherit_context=True, branch=a, instruction="q2"
    )

    result = await flow(session, builder.get_graph(), parallel=False)

    assert {first, second} <= set(result["completed_operations"])


@pytest.mark.asyncio
async def test_aggregation_on_another_explicit_branch_is_refused():
    a = _branch("a")
    b = _branch("b")
    session = _session_with(a, b)
    builder = OperationGraphBuilder()
    first = builder.add_operation("answer", branch=a, instruction="q1")
    other = builder.add_operation("answer", depends_on=[], branch=a, instruction="q2")
    builder.add_aggregation(
        "answer",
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
