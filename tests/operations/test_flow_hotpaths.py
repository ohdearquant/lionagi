# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The condition of an operation that waits for several others."""

from __future__ import annotations

import pytest

from lionagi import Branch, Operation, Session


def _session(**ops) -> Session:
    session = Session()
    branch = Branch()
    session.include_branches(branch)
    session.default_branch = branch
    for name, fn in ops.items():
        session.register_operation(name, fn)
    return session


@pytest.mark.asyncio
async def test_the_condition_of_a_join_is_given_the_result_of_each_it_depends_on():
    async def left_op(**kw):
        return "left"

    async def right_op(**kw):
        return "yes"

    async def join_op(**kw):
        return "joined"

    session = _session(left=left_op, right=right_op, join=join_op)
    left = Operation(operation="left")
    right = Operation(operation="right")
    asked: list[dict] = []

    def one_way_is_enough(results, context):
        asked.append(dict(results))
        return results[left.id] == "no" or results[right.id] == "yes"

    join = Operation(operation="join", depends_on=(left.id, right.id), when=one_way_is_enough)
    other = Operation(operation="join", depends_on=(left.id, right.id))

    result = await session.flow([left, right, join, other])

    assert asked == [{left.id: "left", right.id: "yes"}]
    assert join.id not in result["skipped_operations"]
    assert result["operation_results"][join.id] == "joined"
