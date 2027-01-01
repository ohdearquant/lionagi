# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A flow of very many operations, whose model answers at once: what is left is the cost of scheduling them.

The ceiling is far above the tenth of a second this takes, so it catches a cost that grows with the square of the
operations and no drift. They run in the performance lane; the small sizes run with every suite.
"""

import time

import pytest

from lionagi import Branch, Operation, Session
from lionagi.protocols.generic.event import EventStatus

pytestmark = pytest.mark.xdist_group(name="flow_perf_smoke")


def _flow(shape: str, count: int) -> list[Operation]:
    """A line in which each waits for the one before it, or all of them waiting for the first."""
    made = [Operation(operation="chat", parameters={"instruction": "first"})]
    for n in range(1, count):
        before = made[-1 if shape == "line" else 0]
        made.append(
            Operation(operation="chat", parameters={"instruction": str(n)}, depends_on=(before.id,))
        )
    return made


@pytest.mark.parametrize(
    ("shape", "count", "ceiling"),
    [
        ("line", 25, None),
        ("fan", 25, None),
        pytest.param("line", 1000, 10, marks=pytest.mark.performance),
        pytest.param("fan", 1000, 10, marks=pytest.mark.performance),
    ],
)
@pytest.mark.timeout(60)  # above the ceiling, so a flow that hangs is told apart
async def test_many_operations_complete_under_the_ceiling(monkeypatch, shape, count, ceiling):
    async def chat(self, **_):
        return "said"

    monkeypatch.setattr(Branch, "chat", chat)
    made = _flow(shape, count)
    began = time.perf_counter()
    got = await Session().flow(made, max_concurrent=50)
    took = time.perf_counter() - began
    # one that failed is among the completed ones too
    assert {one.status for one in made} == {EventStatus.COMPLETED}
    assert len(got["completed_operations"]) == count
    assert ceiling is None or took < ceiling
