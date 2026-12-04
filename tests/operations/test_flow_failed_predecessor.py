# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A failed operation opens no path to its dependents. A dependent reachable
only through failed operations is skipped and names them; a dependent with
another valid path still runs, without the failure's error in its context."""

from __future__ import annotations

import pytest

from lionagi.operations import flow
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.protocols.types import EventStatus
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.connections.endpoint_config import EndpointConfig
from lionagi.service.imodel import iModel
from lionagi.session.branch import Branch
from lionagi.session.session import Session


def _session_with_ops(**ops):
    """A Session whose default branch resolves the given named operations.

    The branch is given a generic endpoint, so building it resolves no provider.
    """
    endpoint = Endpoint(
        EndpointConfig(
            name="generic",
            provider="generic",
            endpoint="chat",
            auth_type="none",
            kwargs={"model": "sample-model"},
        )
    )
    branch = Branch(name="root", chat_model=iModel(endpoint=endpoint))
    session = Session(default_branch=branch)
    for name, fn in ops.items():
        session.register_operation(name, fn)
    return session


def _op(executed: list[str], name: str, *, fail: bool = False):
    async def run(**_kw):
        executed.append(name)
        if fail:
            raise RuntimeError(f"{name} raised")
        return f"{name} done"

    return run


def _by_name(origins):
    return sorted(origins, key=lambda origin: origin["name"])


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_a_failed_operation_skips_its_chain_and_names_the_failure(reactive):
    executed: list[str] = []
    session = _session_with_ops(
        review=_op(executed, "review", fail=True),
        apply=_op(executed, "apply"),
        publish=_op(executed, "publish"),
        sibling=_op(executed, "sibling"),
    )
    builder = OperationGraphBuilder()
    review = builder.add_operation("review", node_id="review", depends_on=[])
    apply = builder.add_operation("apply", node_id="apply", depends_on=[review])
    publish = builder.add_operation("publish", node_id="publish", depends_on=[apply])
    sibling = builder.add_operation("sibling", node_id="sibling", depends_on=[])
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=reactive, verbose=False)

    assert sorted(executed) == ["review", "sibling"]
    assert review in result["failed_operations"]
    assert sibling in result["completed_operations"]
    origin = [{"id": str(review), "name": "review"}]
    for node_id in (apply, publish):
        assert node_id in result["skipped_operations"]
        assert node_id not in result["completed_operations"]
        assert result["operation_results"][node_id] == {
            "skipped": True,
            "reason_code": "upstream_failed",
            "failed_operations": origin,
        }
        node = graph.internal_nodes[node_id]
        assert node.metadata["skip_reason_code"] == "upstream_failed"
        assert node.metadata["skip_reason_failed_operations"] == [str(review)]
    assert result["gate_short_circuited_operations"] == []


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_a_skip_names_every_failed_operation_it_traces_back_to(reactive):
    executed: list[str] = []
    session = _session_with_ops(
        first=_op(executed, "first", fail=True),
        second=_op(executed, "second", fail=True),
        join=_op(executed, "join"),
        after=_op(executed, "after"),
    )
    builder = OperationGraphBuilder()
    first = builder.add_operation("first", node_id="first", depends_on=[])
    second = builder.add_operation("second", node_id="second", depends_on=[])
    join = builder.add_operation("join", node_id="join", depends_on=[first, second])
    after = builder.add_operation("after", node_id="after", depends_on=[join])
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=reactive, verbose=False)

    assert sorted(executed) == ["first", "second"]
    expected = [{"id": str(first), "name": "first"}, {"id": str(second), "name": "second"}]
    for node_id in (join, after):
        payload = result["operation_results"][node_id]
        assert payload["reason_code"] == "upstream_failed"
        assert _by_name(payload["failed_operations"]) == expected


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_a_dependent_with_a_healthy_path_runs_without_the_failure(reactive):
    seen: dict[str, object] = {}

    async def good(**_kw):
        return "good result"

    async def bad(**_kw):
        raise RuntimeError("boom from bad")

    async def join(**kw):
        seen["context"] = kw.get("context")
        return "joined"

    session = _session_with_ops(good=good, bad=bad, join=join)
    builder = OperationGraphBuilder()
    good_id = builder.add_operation("good", depends_on=[])
    bad_id = builder.add_operation("bad", depends_on=[])
    join_id = builder.add_operation("join", depends_on=[good_id, bad_id])
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=reactive, verbose=False)

    assert bad_id in result["failed_operations"]
    assert join_id in result["completed_operations"]
    assert join_id not in result["skipped_operations"]
    context = repr(seen["context"])
    assert "good result" in context
    assert "boom" not in context, f"failed predecessor error reached the dependent: {context}"


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_a_second_pass_keeps_a_restored_skip_closed_and_names_its_failure(reactive):
    """A second pass over the same graph restores ``review`` failed and ``apply`` skipped.
    A node added after ``apply`` alone, and one added after ``review`` alone, are skipped
    naming ``review``; neither runs."""
    executed: list[str] = []
    session = _session_with_ops(
        review=_op(executed, "review", fail=True),
        apply=_op(executed, "apply"),
        publish=_op(executed, "publish"),
        retry=_op(executed, "retry"),
    )
    builder = OperationGraphBuilder()
    review = builder.add_operation("review", node_id="review", depends_on=[])
    apply = builder.add_operation("apply", node_id="apply", depends_on=[review])
    await flow(session, builder.get_graph(), reactive=reactive, verbose=False)
    assert executed == ["review"]

    publish = builder.add_operation("publish", node_id="publish", depends_on=[apply])
    retry = builder.add_operation("retry", node_id="retry", depends_on=[review])
    graph = builder.get_graph()
    assert graph.internal_nodes[review].execution.status == EventStatus.FAILED
    assert graph.internal_nodes[apply].execution.status == EventStatus.SKIPPED

    result = await flow(session, graph, reactive=reactive, verbose=False)

    assert executed == ["review"], "a node after a restored skip or failure ran"
    assert apply in result["skipped_operations"]
    origin = [{"id": str(review), "name": "review"}]
    for node_id in (publish, retry):
        assert node_id in result["skipped_operations"]
        assert result["operation_results"][node_id] == {
            "skipped": True,
            "reason_code": "upstream_failed",
            "failed_operations": origin,
        }
