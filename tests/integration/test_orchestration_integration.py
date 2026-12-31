# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""An operation that joins others in a flow."""

from __future__ import annotations

import asyncio

from lionagi import Builder, Session


async def test_a_join_waits_for_every_worker():
    """The workers end one after the other, the last added first, and the join starts after all."""
    ended: list[str] = []
    turns = [asyncio.Event() for _ in range(3)]
    turns[2].set()
    session = Session()

    @session.operation()
    async def work(number: int, context=None):
        await turns[number].wait()
        ended.append(f"worker {number}")
        if number:
            turns[number - 1].set()

    @session.operation()
    async def synthesize(context=None):
        ended.append("join")

    builder = Builder()
    workers = [builder.add_operation("work", depends_on=[], number=i) for i in range(3)]
    builder.add_operation("synthesize", depends_on=workers)

    await asyncio.wait_for(session.flow(builder.get_graph()), timeout=10)

    assert ended == ["worker 2", "worker 1", "worker 0", "join"]
