# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The executor's opt-in options: dependencies that must all succeed, a result's
``context`` kept out of the shared context, and hooks awaited as each operation starts
and ends."""

from __future__ import annotations

import asyncio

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


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_a_node_marked_to_run_on_any_outcome_runs_after_its_dependencies_fail(reactive):
    log: list[str] = []
    ops = {
        "bad": _op(log, "bad", fail=True),
        "after_bad": _op(log, "after_bad"),
        "report": _op(log, "report"),
    }

    def graph(marked: bool):
        builder = OperationGraphBuilder()
        bad = builder.add_operation("bad", node_id="bad", depends_on=[])
        after_bad = builder.add_operation("after_bad", node_id="after_bad", depends_on=[bad])
        report = builder.add_operation("report", node_id="report", depends_on=[bad, after_bad])
        built = builder.get_graph()
        if marked:
            built.internal_nodes[report].metadata["runs_on_any_outcome"] = True
        return built, report

    # Unmarked, the gate skips it: one dependency failed and the other was skipped.
    g, report = graph(marked=False)
    result = await flow(_session_with_ops(**ops), g, reactive=reactive, needs_all_success=True)
    assert log == ["run:bad"]
    assert report in result["skipped_operations"]

    # Marked, it waits for both to end and then runs.
    log.clear()
    g, report = graph(marked=True)
    result = await flow(_session_with_ops(**ops), g, reactive=reactive, needs_all_success=True)
    assert log == ["run:bad", "run:report"]
    assert report in result["completed_operations"]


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


@pytest.mark.parametrize("max_concurrent", [1, 4], ids=["one-at-a-time", "concurrent"])
@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_each_operation_is_announced_before_it_runs_and_ended_before_its_dependents(
    reactive, max_concurrent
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
    names = {str(node.id): node.operation for node in graph.internal_nodes.values()}

    def progress(op_id, name, status, elapsed):
        if status == "started":
            log.append(f"announced:{names[op_id]}")

    # Each hook gives up the loop, so a dependent released before its hook finished would
    # get there first.
    async def starting(operation):
        log.append(f"start:{operation.operation}")
        await asyncio.sleep(0)
        log.append(f"ready:{operation.operation}")

    async def ended(operation):
        await asyncio.sleep(0.01)
        log.append(f"end:{operation.operation}")
        statuses[operation.operation] = operation.execution.status

    await flow(
        session,
        graph,
        reactive=reactive,
        needs_all_success=True,
        max_concurrent=max_concurrent,
        on_progress=progress,
        on_operation_starting=starting,
        on_operation_ended=ended,
    )

    for name in ("a", "b", "d"):
        assert log.count(f"announced:{name}") == 1
        assert (
            log.index(f"start:{name}")
            < log.index(f"ready:{name}")
            < log.index(f"announced:{name}")
            < log.index(f"run:{name}")
            < log.index(f"end:{name}")
        )
    assert log.index("end:a") < min(log.index("start:b"), log.index("start:d"))
    if max_concurrent == 1:
        # No other operation runs between one's start and its end; a skipped one takes no
        # slot, so its end may land there.
        for name in ("a", "b", "d"):
            window = log[log.index(f"start:{name}") : log.index(f"end:{name}")]
            assert [event for event in window if event.startswith("run:")] == [f"run:{name}"]
    # c is skipped: never started, never run, ended once, after b ended.
    assert "start:c" not in log and "announced:c" not in log and "run:c" not in log
    assert log.count("end:c") == 1
    assert log.index("end:b") < log.index("end:c")
    assert statuses == {
        "a": EventStatus.COMPLETED,
        "b": EventStatus.FAILED,
        "c": EventStatus.SKIPPED,
        "d": EventStatus.COMPLETED,
    }


def _chain(log: list[str], *, fail_a: bool = False):
    """a, then b, which needs a: a session and its graph."""
    session = _session_with_ops(a=_op(log, "a", fail=fail_a), b=_op(log, "b"))
    builder = OperationGraphBuilder()
    a = builder.add_operation("a", node_id="a", depends_on=[])
    builder.add_operation("b", node_id="b", depends_on=[a])
    return session, builder.get_graph()


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_a_starting_hook_that_raises_stops_the_flow_before_the_operation_runs(reactive):
    log: list[str] = []
    session, graph = _chain(log)
    ended: list[str] = []
    executor_ref = {}

    async def starting(operation):
        log.append(f"start:{operation.operation}")
        raise OSError("no space left to record the start")

    async def on_ended(operation):
        ended.append(operation.operation)

    with pytest.raises(OSError, match="no space left to record the start") as raised:
        await flow(
            session,
            graph,
            reactive=reactive,
            needs_all_success=True,
            executor_ref=executor_ref,
            on_operation_starting=starting,
            on_operation_ended=on_ended,
        )

    # The hook's own exception, not the task groups' wrapping of it.
    assert type(raised.value) is OSError
    assert log == ["start:a"], "the operation ran, or its dependent was released"
    assert ended == []
    assert not executor_ref["executor"]._started_ops
    assert not executor_ref["executor"]._op_start_times


@pytest.mark.parametrize("fail_a", [False, True])
@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_an_ended_hook_that_raises_stops_the_flow_before_any_dependent_starts(
    reactive, fail_a
):
    log: list[str] = []
    session, graph = _chain(log, fail_a=fail_a)

    async def starting(operation):
        log.append(f"start:{operation.operation}")

    async def on_ended(operation):
        log.append(f"end:{operation.operation}")
        raise OSError("no space left to record the end")

    with pytest.raises(OSError, match="no space left to record the end") as raised:
        await flow(
            session,
            graph,
            reactive=reactive,
            on_operation_starting=starting,
            on_operation_ended=on_ended,
        )

    assert type(raised.value) is OSError
    # Ended once, whether a completed or failed, and b, which runs on any outcome of a
    # without needs_all_success, is never released.
    assert log == ["start:a", "run:a", "end:a"]


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_an_ended_hook_that_raises_for_a_skipped_operation_stops_the_flow(reactive):
    log: list[str] = []
    session, graph = _chain(log, fail_a=True)

    async def on_ended(operation):
        log.append(f"end:{operation.operation}")
        if operation.operation == "b":
            raise OSError("no space left to record the skip")

    with pytest.raises(OSError, match="no space left to record the skip"):
        await flow(
            session, graph, reactive=reactive, needs_all_success=True, on_operation_ended=on_ended
        )

    assert log == ["run:a", "end:a", "end:b"]


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_a_refused_store_write_is_still_raised_as_itself_beside_the_hooks(reactive):
    from lionagi._state_refusal import StateCompatibilityRefused

    log: list[str] = []

    async def refused(**_kw):
        raise StateCompatibilityRefused("write", "messages@1", "refused")

    session = _session_with_ops(a=refused)
    builder = OperationGraphBuilder()
    builder.add_operation("a", node_id="a", depends_on=[])

    async def on_ended(operation):
        log.append(f"end:{operation.operation}")

    with pytest.raises(StateCompatibilityRefused, match="refused"):
        await flow(session, builder.get_graph(), reactive=reactive, on_operation_ended=on_ended)

    assert log == []


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_an_ended_hook_that_raises_after_an_unexpected_error_stops_the_flow(
    reactive, monkeypatch
):
    from lionagi.operations.flow import DependencyAwareExecutor

    emit = DependencyAwareExecutor._emit_terminal_once

    def emit_failing_a(self, operation, branch_name, outcome, *args, **kwargs):
        # An error after a's own call returned: the executor's net for unexpected errors.
        if outcome == "completed" and operation.operation == "a":
            raise RuntimeError("a's result could not be handled")
        return emit(self, operation, branch_name, outcome, *args, **kwargs)

    monkeypatch.setattr(DependencyAwareExecutor, "_emit_terminal_once", emit_failing_a)
    log: list[str] = []
    session, graph = _chain(log)

    async def on_ended(operation):
        log.append(f"end:{operation.operation}")
        raise OSError("no space left to record the end")

    with pytest.raises(OSError, match="no space left to record the end"):
        await flow(session, graph, reactive=reactive, on_operation_ended=on_ended)

    assert log == ["run:a", "end:a"]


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
