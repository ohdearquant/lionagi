# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Streaming reactive flow — yields each op as it completes, no LLM."""

from __future__ import annotations

import asyncio

import pytest

from lionagi import Branch, Builder, Operation, Session
from lionagi.operations import FlowEvent
from lionagi.protocols.flow_requests import SpawnRequest


def _session(**ops):
    s = Session()
    b = Branch(name="root")
    s.include_branches(b)
    s.default_branch = b
    for name, fn in ops.items():
        s.register_operation(name, fn)
    return s


@pytest.mark.asyncio
async def test_yields_each_op_on_completion():
    async def fast(**kw):
        return "fast-done"

    async def slow(**kw):
        await asyncio.sleep(0.05)
        return "slow-done"

    session = _session(fast=fast, slow=slow)
    g = [Operation(operation="fast"), Operation(operation="slow")]

    events = []
    async for ev in session.flow_stream(g):
        assert isinstance(ev, FlowEvent)
        events.append(ev)

    assert len(events) == 2
    # fast completes before slow -> arrives first
    assert events[0].result == "fast-done"
    assert events[1].result == "slow-done"
    assert all(ev.ok for ev in events)


@pytest.mark.asyncio
async def test_spawned_node_streams_its_own_event():
    async def spawner(**kw):
        return SpawnRequest(instruction="extra", independent=True)

    async def extra(**kw):
        return "extra-done"

    session = _session(spawner=spawner, extra=extra)
    g = Builder()
    g.add_operation("spawner")

    def node_builder(req, emitter):
        return Operation(operation="extra")

    names = []
    spawned_flags = []
    async for ev in session.flow_stream(g.get_graph(), node_builder=node_builder):
        names.append(ev.result)
        spawned_flags.append(ev.spawned)

    assert "extra-done" in names  # injected node streamed its completion
    assert any(spawned_flags)  # one event flagged as spawned


@pytest.mark.asyncio
async def test_early_break_does_not_hang():
    async def quick(**kw):
        return "x"

    async def slow(**kw):
        await asyncio.sleep(10)  # would hang if not cancelled on break
        return "never"

    session = _session(quick=quick, slow=slow)
    g = [Operation(operation="quick"), Operation(operation="slow")]

    seen = 0
    async with asyncio.timeout(2):  # whole thing must finish well under slow's 10s
        async for _ev in session.flow_stream(g):
            seen += 1
            break  # bail after first — generator close must cancel the driver

    assert seen == 1


def test_a_stream_left_open_at_loop_shutdown_lets_the_loop_close():
    """A stream abandoned mid-way is closed by the event loop's shutdown, after the loop has
    already cancelled the stream's driver task; closing it must not wait for that driver."""
    import threading

    async def quick(**kw):
        return "x"

    async def slow(**kw):
        await asyncio.sleep(10)
        return "never"

    async def main():
        session = _session(quick=quick, slow=slow)
        g = [Operation(operation="quick"), Operation(operation="slow")]
        stream = session.flow_stream(g)
        async for _ev in stream:
            break

    closed = threading.Event()

    def run():
        asyncio.run(main())
        closed.set()

    threading.Thread(target=run, daemon=True).start()
    assert closed.wait(10), "the event loop never finished closing"


@pytest.mark.asyncio
async def test_dependent_op_streams_after_predecessor():
    order = []

    async def a(**kw):
        order.append("a")
        return "a"

    async def b(**kw):
        order.append("b")
        return "b"

    session = _session(a=a, b=b)
    root = session.default_branch
    na = Operation(operation="a", branch_id=root.id)
    nb = Operation(operation="b", branch_id=root.id, depends_on=(na.id,))

    results = [ev.result async for ev in session.flow_stream([na, nb])]
    assert results == ["a", "b"]


@pytest.mark.asyncio
async def test_non_mapping_response_context_reports_failed_progress():
    async def bad_context(**kw):
        return {"context": ["not", "a", "mapping"]}

    session = _session(bad_context=bad_context)
    node = Operation(operation="bad_context")
    progress: list[str] = []

    @session.on("flow.operation.")
    def hear(event):
        progress.append(event.kind.removeprefix("flow.operation."))

    result = await session.flow([node], parallel=False)

    assert progress == ["queued", "started", "failed"]
    assert node.execution.status.value == "failed"
    assert "must be a Mapping" in result["operation_results"][node.id]["error"]


@pytest.mark.asyncio
async def test_non_mapping_response_context_streams_failed_event():
    async def bad_context(**kw):
        return {"context": "not-a-mapping"}

    session = _session(bad_context=bad_context)
    node = Operation(operation="bad_context")

    events = [event async for event in session.flow_stream([node])]

    assert len(events) == 1
    assert events[0].status == "failed"
    assert not events[0].ok
    assert "must be a Mapping" in events[0].result["error"]
