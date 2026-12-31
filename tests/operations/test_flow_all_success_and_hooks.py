# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Dependencies that must all succeed, what of a result is shared as context, and what the
events of a flow tell of each operation."""

from __future__ import annotations

import asyncio

import pytest

from lionagi import Branch, Builder, Session
from lionagi.protocols.generic.event import EventStatus


def _session_with_ops(**ops):
    """A Session whose default branch resolves the given named operations."""
    session = Session(default_branch=Branch(name="root", chat_model=lambda view: "an answer"))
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
        "then": _op(log, "then"),
        "other": _op(log, "other"),
        "late": _op(log, "late"),
    }

    def graph():
        builder = Builder()
        good = builder.add_operation("good", node_id="good", depends_on=[])
        bad = builder.add_operation("bad", node_id="bad", depends_on=[])
        join = builder.add_operation("join", node_id="join", depends_on=[good, bad])
        after = builder.add_operation("then", node_id="then", depends_on=[join])
        other = builder.add_operation("other", node_id="other", depends_on=[good])
        # One dependency skipped, the other completed.
        late = builder.add_operation("late", node_id="late", depends_on=[join, good])
        return builder.get_graph(), bad, join, after, other, late

    # Without the option the join runs on its one open path (ADR-0069 Amendment 5).
    g, *_ = graph()
    await _session_with_ops(**ops).flow(g, reactive=reactive)
    assert "run:join" in log and "run:late" in log

    log.clear()
    g, bad, join, after, other, late = graph()
    result = await _session_with_ops(**ops).flow(g, reactive=reactive, needs_all_success=True)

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


@pytest.mark.parametrize("needs_all_success", [False, True])
@pytest.mark.parametrize("status", [EventStatus.CANCELLED, EventStatus.ABORTED])
@pytest.mark.asyncio
async def test_an_operation_that_was_cancelled_before_the_flow_opens_no_way(
    status, needs_all_success
):
    log: list[str] = []
    session = _session_with_ops(**{name: _op(log, name) for name in ("gone", "done", "on", "join")})
    builder = Builder()
    gone = builder.add_operation("gone", node_id="gone", depends_on=[])
    done = builder.add_operation("done", node_id="done", depends_on=[])
    on = builder.add_operation("on", node_id="on", depends_on=[gone])
    join = builder.add_operation("join", node_id="join", depends_on=[gone, done])
    operations = builder.get_graph()
    # It is over on arrival, so it never runs again.
    operations[0].execution.status = status

    result = await session.flow(operations, needs_all_success=needs_all_success)

    # The join has another way, which is enough unless all have to succeed.
    assert log == (["run:done"] if needs_all_success else ["run:done", "run:join"])
    for uid in (on, join) if needs_all_success else (on,):
        assert result["operation_results"][uid] == {
            "skipped": True,
            "reason_code": "upstream_failed",
            "failed_operations": [{"id": str(gone), "name": "gone"}],
        }


@pytest.mark.parametrize(("key", "expected"), [("context", {"k": 1}), ("found", {})])
@pytest.mark.asyncio
async def test_a_result_is_merged_into_the_shared_context_only_under_the_key_context(key, expected):
    log: list[str] = []
    session = _session_with_ops(produce=_op(log, "produce", result={key: {"k": 1}, "answer": 2}))
    builder = Builder()
    produce = builder.add_operation("produce", node_id="produce", depends_on=[])

    result = await session.flow(builder.get_graph())

    assert {name: result["final_context"][name] for name in expected} == expected
    assert ("k" in result["final_context"]) is (key == "context")
    # Either way the result itself is kept whole for the nodes that name it.
    assert result["operation_results"][produce] == {key: {"k": 1}, "answer": 2}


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
    builder = Builder()
    a = builder.add_operation("a", node_id="a", depends_on=[])
    b = builder.add_operation("b", node_id="b", depends_on=[a])
    builder.add_operation("c", node_id="c", depends_on=[b])
    builder.add_operation("d", node_id="d", depends_on=[a])
    graph = builder.get_graph()
    statuses: dict[str, EventStatus] = {}
    operations = {str(operation.id): operation for operation in graph}

    @session.on("flow.operation.")
    def told(event):
        state = event.kind.rpartition(".")[2]
        name = event.payload["name"]
        if state == "started":
            log.append(f"announced:{name}")
        elif state != "queued":
            log.append(f"end:{name}")
            statuses[name] = operations[event.payload["operation"]].execution.status

    await session.flow(
        graph, reactive=reactive, needs_all_success=True, max_concurrent=max_concurrent
    )

    for name in ("a", "b", "d"):
        assert log.count(f"announced:{name}") == 1
        assert log.index(f"announced:{name}") < log.index(f"run:{name}") < log.index(f"end:{name}")
    assert log.index("end:a") < min(log.index("announced:b"), log.index("announced:d"))
    if max_concurrent == 1:
        # No other operation runs between one's start and its end; a skipped one takes no
        # slot, so its end may land there.
        for name in ("a", "b", "d"):
            window = log[log.index(f"announced:{name}") : log.index(f"end:{name}")]
            assert [event for event in window if event.startswith("run:")] == [f"run:{name}"]
    # c is skipped: never started, never run, ended once, after b ended.
    assert "announced:c" not in log and "run:c" not in log
    assert log.count("end:c") == 1
    assert log.index("end:b") < log.index("end:c")
    assert statuses == {
        "a": EventStatus.COMPLETED,
        "b": EventStatus.FAILED,
        "c": EventStatus.SKIPPED,
        "d": EventStatus.COMPLETED,
    }


@pytest.mark.asyncio
async def test_a_result_whose_context_is_not_a_mapping_still_ends_once():
    log: list[str] = []
    session = _session_with_ops(a=_op(log, "a", result={"context": 3}))
    builder = Builder()
    a = builder.add_operation("a", node_id="a", depends_on=[])

    result = await session.flow(builder.get_graph())

    assert a in result["failed_operations"]
    over = [
        event.kind
        for event in session.bus.events("flow.operation.")
        if event.kind.rpartition(".")[2] not in ("queued", "started")
    ]
    assert over == ["flow.operation.failed"]
    assert builder.get_graph()[0].execution.status == EventStatus.FAILED
