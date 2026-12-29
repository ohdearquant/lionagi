# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A flow with a deadline starts nothing after it. What it did not start stays pending, for the next flow."""

from __future__ import annotations

import asyncio

import pytest

from lionagi import Session
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.operations.flow import _FlowAdmission
from lionagi.protocols.generic.event import EventStatus


def _told(session: Session, kind: str) -> list[str]:
    return [event.payload["operation"] for event in session.bus.events(f"flow.operation.{kind}")]


@pytest.mark.parametrize("reactive", [False, True])
async def test_an_operation_that_comes_after_the_deadline_is_left_for_the_next_flow(reactive):
    ran = []
    now = asyncio.get_running_loop().time
    admission = _FlowAdmission(deadline=now() + 60, replacements={})

    async def step_one():
        ran.append("step_one")
        admission.deadline = now()  # it is over while this one runs, which goes on to its end
        await asyncio.sleep(0)
        return "one"

    async def step_two(**_kw):
        ran.append("step_two")
        return "two"

    session = Session()
    for step in (step_one, step_two):
        session.register_operation(step.__name__, step)
    builder = OperationGraphBuilder("deadline")
    first = builder.add_operation("step_one")
    second = builder.add_operation("step_two", depends_on=[first])
    graph = builder.get_graph()

    async with asyncio.timeout(10):
        await session.flow(graph, reactive=reactive, executor_ref=admission)

    assert ran == ["step_one"]
    assert admission.deferred == {second}
    assert graph.internal_nodes[first].execution.status == EventStatus.COMPLETED
    assert graph.internal_nodes[second].execution.status == EventStatus.PENDING
    assert (_told(session, "completed"), _told(session, "cancelled")) == (
        [str(first)],
        [str(second)],
    )
    assert _told(session, "started") == [str(first)]

    async with asyncio.timeout(10):
        await session.flow(graph, reactive=reactive)
    assert ran == ["step_one", "step_two"]


async def test_a_paused_flow_ends_at_its_deadline():
    ran = []
    now = asyncio.get_running_loop().time
    admission = _FlowAdmission(deadline=now() + 60, replacements={})

    async def step_one():
        ran.append("step_one")
        admission["executor"].pause()
        admission.deadline = now() + 0.05

    async def step_two(**_kw):
        ran.append("step_two")

    session = Session()
    for step in (step_one, step_two):
        session.register_operation(step.__name__, step)
    builder = OperationGraphBuilder("paused")
    first = builder.add_operation("step_one")
    second = builder.add_operation("step_two", depends_on=[first])

    async with asyncio.timeout(10):
        await session.flow(builder.get_graph(), executor_ref=admission)

    assert ran == ["step_one"] and admission.deferred == {second}
    assert _told(session, "cancelled") == [str(second)]
