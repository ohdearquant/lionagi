# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""An operation that ends in a cancellation of its own ends the flow, and nothing that waits for it starts."""

from __future__ import annotations

import asyncio

import pytest

from lionagi import Session
from lionagi.operations.node import create_operation
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.graph.edge import Edge
from lionagi.protocols.graph.graph import Graph


@pytest.mark.parametrize("places", [1, 10])
@pytest.mark.parametrize("way", ["flow", "reactive", "stream"])
async def test_nothing_that_waits_for_a_cancelled_operation_or_its_place_starts(way, places):
    ran = []

    async def gone():
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    async def after():
        ran.append("after")

    async def beside():
        ran.append("beside")
        await asyncio.sleep(30)
        ran.append("beside, to its end")

    session = Session()
    for operation in (gone, after, beside):
        session.register_operation(operation.__name__, operation)
    nodes = [create_operation(name, parameters={}) for name in ("gone", "after", "beside")]
    nodes[2].branch_id = session.new_branch().id  # so it waits for a place, not for the Branch
    graph = Graph()
    for node in nodes:
        graph.add_node(node)
    graph.add_edge(Edge(head=nodes[0], tail=nodes[1]))

    async with asyncio.timeout(10):
        if way == "stream":
            async for _ in session.flow_stream(graph, max_concurrent=places):
                pass
        else:
            await session.flow(graph, reactive=way == "reactive", max_concurrent=places)

    assert ran == ([] if places == 1 else ["beside"])
    started = [event.payload["operation"] for event in session.bus.events("flow.operation.started")]
    assert started == [
        str(node.id) for node in (nodes[:1] if places == 1 else [nodes[0], nodes[2]])
    ]
    assert {node.execution.status for node in nodes} == {EventStatus.CANCELLED}
    assert asyncio.current_task().cancelling() == 0
