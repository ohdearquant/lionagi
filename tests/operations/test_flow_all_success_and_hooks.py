# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The executor's opt-in options: dependencies that must all succeed, a result's
``context`` kept out of the shared context, and hooks awaited as each operation starts
and ends."""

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
    """A Session whose default branch resolves the given named operations, on a generic
    endpoint so that building it resolves no provider."""
    endpoint = Endpoint(
        EndpointConfig(
            name="generic",
            provider="generic",
            endpoint="chat",
            auth_type="none",
            kwargs={"model": "sample-model"},
        )
    )
    session = Session(default_branch=Branch(name="root", chat_model=iModel(endpoint=endpoint)))
    for name, fn in ops.items():
        session.register_operation(name, fn)
    return session


def _op(log: list[str], name: str, *, fail: bool = False, result=None):
    async def run(**_kw):
        log.append(f"run:{name}")
        if fail:
            raise RuntimeError(f"{name} raised")
        return f"{name} done" if result is None else result

    return run


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_all_success_skips_a_join_one_of_whose_dependencies_failed(reactive):
    log: list[str] = []
    ops = {
        "good": _op(log, "good"),
        "bad": _op(log, "bad", fail=True),
        "join": _op(log, "join"),
        "after": _op(log, "after"),
        "other": _op(log, "other"),
        "late": _op(log, "late"),
    }

    def graph():
        builder = OperationGraphBuilder()
        good = builder.add_operation("good", node_id="good", depends_on=[])
        bad = builder.add_operation("bad", node_id="bad", depends_on=[])
        join = builder.add_operation("join", node_id="join", depends_on=[good, bad])
        after = builder.add_operation("after", node_id="after", depends_on=[join])
        other = builder.add_operation("other", node_id="other", depends_on=[good])
        # One dependency skipped, the other completed.
        late = builder.add_operation("late", node_id="late", depends_on=[join, good])
        return builder.get_graph(), bad, join, after, other, late

    # Without the option the join runs on its one open path (ADR-0069 Amendment 5).
    g, *_ = graph()
    await flow(_session_with_ops(**ops), g, reactive=reactive)
    assert "run:join" in log and "run:late" in log

    log.clear()
    g, bad, join, after, other, late = graph()
    result = await flow(_session_with_ops(**ops), g, reactive=reactive, needs_all_success=True)

    assert sorted(log) == ["run:bad", "run:good", "run:other"]
    assert other in result["completed_operations"]
    origin = [{"id": str(bad), "name": "bad"}]
    for node_id in (join, after, late):
        assert node_id in result["skipped_operations"]
        assert result["operation_results"][node_id] == {
            "skipped": True,
            "reason_code": "upstream_failed",
            "failed_operations": origin,
        }


@pytest.mark.asyncio
async def test_all_success_skips_a_node_whose_dependency_was_cancelled():
    log: list[str] = []
    session = _session_with_ops(first=_op(log, "first"), second=_op(log, "second"))
    builder = OperationGraphBuilder()
    first = builder.add_operation("first", node_id="first", depends_on=[])
    second = builder.add_operation("second", node_id="second", depends_on=[first])
    graph = builder.get_graph()
    # Restored as cancelled by an earlier run: terminal on arrival, so it never runs again.
    graph.internal_nodes[first].execution.status = EventStatus.CANCELLED

    result = await flow(session, graph, needs_all_success=True)

    assert log == []
    assert result["operation_results"][second] == {
        "skipped": True,
        "reason_code": "upstream_failed",
        "failed_operations": [{"id": str(first), "name": "first"}],
    }


@pytest.mark.parametrize(("merge", "expected"), [(True, {"k": 1}), (False, {})])
@pytest.mark.asyncio
async def test_a_result_context_merges_into_the_shared_context_only_when_asked(merge, expected):
    log: list[str] = []
    session = _session_with_ops(
        produce=_op(log, "produce", result={"context": {"k": 1}, "answer": 2})
    )
    builder = OperationGraphBuilder()
    produce = builder.add_operation("produce", node_id="produce", depends_on=[])

    result = await flow(session, builder.get_graph(), merge_response_context=merge)

    assert {key: result["final_context"][key] for key in expected} == expected
    assert ("k" in result["final_context"]) is merge
    # Either way the result itself is kept whole for the nodes that name it.
    assert result["operation_results"][produce] == {"context": {"k": 1}, "answer": 2}


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_each_operation_is_announced_before_it_runs_and_ended_before_its_dependents(
    reactive,
):
    log: list[str] = []
    session = _session_with_ops(
        a=_op(log, "a"), b=_op(log, "b", fail=True), c=_op(log, "c"), d=_op(log, "d")
    )
    builder = OperationGraphBuilder()
    a = builder.add_operation("a", node_id="a", depends_on=[])
    b = builder.add_operation("b", node_id="b", depends_on=[a])
    builder.add_operation("c", node_id="c", depends_on=[b])
    builder.add_operation("d", node_id="d", depends_on=[a])
    graph = builder.get_graph()
    statuses: dict[str, EventStatus] = {}

    async def starting(operation):
        log.append(f"start:{operation.operation}")

    async def ended(operation):
        log.append(f"end:{operation.operation}")
        statuses[operation.operation] = operation.execution.status

    await flow(
        session,
        graph,
        reactive=reactive,
        needs_all_success=True,
        max_concurrent=1,
        on_operation_starting=starting,
        on_operation_ended=ended,
    )

    assert log[:3] == ["start:a", "run:a", "end:a"]
    for name in ("b", "d"):
        start = log.index(f"start:{name}")
        assert log[start + 1 : start + 3] == [f"run:{name}", f"end:{name}"]
    # c is skipped: never started, never run, ended once, after b ended.
    assert "start:c" not in log and "run:c" not in log
    assert log.count("end:c") == 1
    assert log.index("end:b") < log.index("end:c")
    assert statuses == {
        "a": EventStatus.COMPLETED,
        "b": EventStatus.FAILED,
        "c": EventStatus.SKIPPED,
        "d": EventStatus.COMPLETED,
    }


@pytest.mark.asyncio
async def test_a_starting_hook_that_raises_fails_the_operation_before_it_runs():
    log: list[str] = []
    session = _session_with_ops(a=_op(log, "a"), b=_op(log, "b"))
    builder = OperationGraphBuilder()
    a = builder.add_operation("a", node_id="a", depends_on=[])
    b = builder.add_operation("b", node_id="b", depends_on=[a])
    ended: list[str] = []

    async def starting(operation):
        raise OSError("no space left to record the start")

    async def on_ended(operation):
        ended.append(operation.operation)

    result = await flow(
        session,
        builder.get_graph(),
        needs_all_success=True,
        on_operation_starting=starting,
        on_operation_ended=on_ended,
    )

    assert log == []
    assert a in result["failed_operations"]
    assert "no space left" in result["operation_results"][a]["error"]
    assert result["operation_results"][b]["reason_code"] == "upstream_failed"
    assert ended == ["a", "b"]


@pytest.mark.asyncio
async def test_an_ended_hook_that_raises_fails_the_operation_and_is_awaited_once():
    log: list[str] = []
    session = _session_with_ops(a=_op(log, "a"), b=_op(log, "b"))
    builder = OperationGraphBuilder()
    a = builder.add_operation("a", node_id="a", depends_on=[])
    b = builder.add_operation("b", node_id="b", depends_on=[a])
    ended: list[str] = []

    async def on_ended(operation):
        ended.append(operation.operation)
        if operation.operation == "a":
            raise OSError("no space left to record the end")

    result = await flow(
        session, builder.get_graph(), needs_all_success=True, on_operation_ended=on_ended
    )

    assert log == ["run:a"]
    assert a in result["failed_operations"]
    assert result["operation_results"][b]["reason_code"] == "upstream_failed"
    assert ended == ["a", "b"]


@pytest.mark.asyncio
async def test_a_result_whose_context_is_not_a_mapping_still_ends_once():
    log: list[str] = []
    session = _session_with_ops(a=_op(log, "a", result={"context": 3}))
    builder = OperationGraphBuilder()
    a = builder.add_operation("a", node_id="a", depends_on=[])
    ended: list[EventStatus] = []

    async def on_ended(operation):
        ended.append(operation.execution.status)

    result = await flow(session, builder.get_graph(), on_operation_ended=on_ended)

    assert a in result["failed_operations"]
    assert ended == [EventStatus.FAILED]
