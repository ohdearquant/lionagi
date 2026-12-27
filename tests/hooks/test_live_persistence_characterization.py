# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""How ``route_message_persistence`` delivers messages: in order, per branch, and once per routing call."""

from __future__ import annotations

import logging
from typing import Any

from lionagi import Branch, Session
from lionagi.hooks import (
    HookPoint,
    route_message_persistence,
    unroute_message_persistence,
)

# ── writes land in message order ──────────────────────────────────────────────


async def test_branch_message_add_emits_in_order_through_the_routed_writer():
    """A branch's own ``a_add_message`` drives the routed writer once per message,
    in order, and each emit carries that branch's id."""
    branch = Branch(name="b1")
    session = Session(default_branch=branch)
    bus = session.hooks
    seen: list[str] = []
    emitted_branch_ids: list[str | None] = []

    async def _on_message(message: Any = None, **_kwargs: Any) -> None:
        seen.append(str(message.id))

    async def _spy(*, branch_id: str | None = None, **_kwargs: Any) -> None:
        emitted_branch_ids.append(branch_id)

    handler = route_message_persistence(session, branch, _on_message)
    bus.on(HookPoint.MESSAGE_ADD, _spy)
    first = await branch.msgs.a_add_message(instruction="a")
    second = await branch.msgs.a_add_message(instruction="b")

    assert seen == [str(first.id), str(second.id)]
    assert emitted_branch_ids == [str(branch.id), str(branch.id)]

    unroute_message_persistence(branch, handler)
    await branch.msgs.a_add_message(instruction="c")
    assert seen == [str(first.id), str(second.id)]

    await branch.drain_signals()


async def test_a_second_routing_call_adds_a_second_delivery_path():
    """Routing twice de-duplicates the branch emit hook but registers the per-branch
    demux handler unconditionally, so the bus holds both demux handlers and one
    message reaches the callback once per routing call.

    Pinned as current behavior, not asserted as correct, as is what follows from
    it: tearing down the first routing removes its handler and the emit hook, so
    the second routing's handler stays registered with nothing emitting to it.
    """
    branch = Branch(name="b1")
    session = Session(default_branch=branch)
    bus = session.hooks
    deliveries: list[str] = []
    emits: list[str | None] = []

    async def _on_message(message: Any = None, **_kwargs: Any) -> None:
        deliveries.append(str(message.id))

    async def _spy(*, branch_id: str | None = None, **_kwargs: Any) -> None:
        emits.append(branch_id)

    first = route_message_persistence(session, branch, _on_message)
    second = route_message_persistence(session, branch, _on_message)
    bus.on(HookPoint.MESSAGE_ADD, _spy)
    assert len(bus.handlers_for(HookPoint.MESSAGE_ADD)) == 3, "two demux handlers + spy"

    message = await branch.msgs.a_add_message(instruction="a")

    assert emits == [str(branch.id)], "the emit hook itself is registered only once"
    assert deliveries == [str(message.id)] * 2, "one delivery per registered demux handler"
    await branch.drain_signals()

    unroute_message_persistence(branch, first)
    await branch.msgs.a_add_message(instruction="b")
    await branch.drain_signals()

    assert second in bus.handlers_for(HookPoint.MESSAGE_ADD)
    assert emits == [str(branch.id)], "nothing emits MESSAGE_ADD for the branch any more"
    assert deliveries == [str(message.id)] * 2


async def test_message_add_demuxes_by_branch_and_a_bare_emit_reaches_every_route():
    """An emission carrying a branch id reaches only that branch's writer; an
    emission without one is not filtered and reaches all of them."""
    first = Branch(name="b1")
    second = Branch(name="b2")
    session = Session(default_branch=first)
    session.include_branches(second)
    seen: list[tuple[str, str]] = []

    async def _on_first(message: Any = None, **_kwargs: Any) -> None:
        seen.append(("b1", str(message["id"])))

    async def _on_second(message: Any = None, **_kwargs: Any) -> None:
        seen.append(("b2", str(message["id"])))

    route_message_persistence(session, first, _on_first)
    route_message_persistence(session, second, _on_second)
    bus = session.hooks

    await bus.emit(HookPoint.MESSAGE_ADD, branch_id=str(first.id), message={"id": "x"})
    assert seen == [("b1", "x")]

    await bus.emit(HookPoint.MESSAGE_ADD, branch_id=str(second.id), message={"id": "y"})
    assert seen == [("b1", "x"), ("b2", "y")]

    await bus.emit(HookPoint.MESSAGE_ADD, message={"id": "z"})
    assert seen[-2:] == [("b1", "z"), ("b2", "z")]


async def test_a_failing_routed_writer_does_not_abort_the_branch(caplog):
    """``MESSAGE_ADD`` is observational: a writer that raises is logged, and the
    message still returns to its caller."""
    branch = Branch(name="b1")
    session = Session(default_branch=branch)

    async def _boom(message: Any = None, **_kwargs: Any) -> None:
        raise RuntimeError("writer blew up")

    route_message_persistence(session, branch, _boom)
    with caplog.at_level(logging.ERROR, logger="lionagi.hooks"):
        message = await branch.msgs.a_add_message(instruction="a")

    assert message is not None
    assert any(
        record.levelno >= logging.ERROR and "message.add" in record.message
        for record in caplog.records
    ), "the swallowed writer failure is logged, not dropped silently"
    await branch.drain_signals()
