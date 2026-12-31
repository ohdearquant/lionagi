# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Independent operations of a flow all run, whether it is reactive or not."""

from __future__ import annotations

import pytest

from lionagi import Branch, Operation, Session


def _session_with_ops(**ops):
    """A Session whose default branch resolves the given named operations."""
    session = Session()
    branch = Branch(name="root")
    session.include_branches(branch)
    session.default_branch = branch
    for name, fn in ops.items():
        session.register_operation(name, fn)
    return session


@pytest.mark.asyncio
async def test_flow_without_pause_behaves_normally():
    executed: list[str] = []

    async def op_fn(**kw):
        executed.append(kw.get("op_id"))
        return "ok"

    session = _session_with_ops(op=op_fn)
    graph = [Operation(operation="op", parameters={"op_id": f"op_{i}"}) for i in range(3)]

    result = await session.flow(graph, max_concurrent=5)
    assert len(result["completed_operations"]) == 3
    assert sorted(executed) == ["op_0", "op_1", "op_2"]


@pytest.mark.asyncio
async def test_flow_reactive_without_pause_behaves_normally():
    executed: list[str] = []

    async def op_fn(**kw):
        executed.append(kw.get("op_id"))
        return "ok"

    session = _session_with_ops(op=op_fn)
    graph = [Operation(operation="op", parameters={"op_id": f"op_{i}"}) for i in range(3)]

    result = await session.flow(graph, max_concurrent=5, reactive=True)
    assert len(result["completed_operations"]) == 3
    assert sorted(executed) == ["op_0", "op_1", "op_2"]
