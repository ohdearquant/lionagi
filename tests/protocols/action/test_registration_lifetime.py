"""Characterize existing ActionManager registrations and retained matches."""

import pytest

from lionagi.protocols.action.manager import ActionManager
from lionagi.protocols.action.tool import Tool

pytestmark = pytest.mark.usefixtures("plugin_home")


def _echo(label: str) -> Tool:
    def echo(value: str) -> str:
        return f"{label}/{value}"

    return Tool(func_callable=echo)


def _request(value: str) -> dict:
    return {"function": "echo", "arguments": {"value": value}}


def test_overlapping_batch_keeps_the_prefix_and_stops_at_the_existing_name():
    def first():
        return 1

    def last():
        return 2

    original = _echo("original")
    manager = ActionManager(original)

    with pytest.raises(ValueError, match="echo is already registered"):
        manager.register_tools([first, _echo("duplicate"), last])

    assert list(manager.registry) == ["echo", "first"]
    assert manager.registry["echo"] is original


async def test_a_retained_match_survives_removal_and_replacement():
    manager = ActionManager(_echo("old"))
    pending = manager.match_tool(_request("pending"))

    # This API exposes the registry and returns no removal handle.
    removed = manager.registry.pop("echo")
    manager.register_tool(_echo("new"))
    await pending.invoke()

    fresh = await manager.invoke(_request("fresh"))
    assert pending.response == "old/pending"
    assert removed is not manager.registry["echo"]
    assert fresh.response == "new/fresh"


async def test_membership_by_name_does_not_transfer_a_tool_to_another_manager():
    left = ActionManager(_echo("left"))
    right = ActionManager(_echo("right"))
    foreign = left.registry["echo"]

    assert foreign in right
    assert foreign is not right.registry["echo"]
    here = await right.invoke(_request("here"))
    there = await left.invoke(_request("there"))
    assert here.response == "right/here"
    assert there.response == "left/there"


async def test_reentrant_match_uses_the_update_while_the_outer_call_keeps_its_tool():
    manager = ActionManager(_echo("old"))
    seen = []

    async def replace_and_reenter(name, arguments):
        seen.append((name, arguments["value"]))
        if arguments["value"] == "outer":
            manager.register_tool(_echo("new"), update=True)
            inner = await manager.invoke(_request("inner"))
            seen.append(inner.response)

    manager.add_tool_pre_hook(replace_and_reenter)
    outer = await manager.invoke(_request("outer"))

    assert seen == [("echo", "outer"), ("echo", "inner"), "new/inner"]
    assert outer.response == "old/outer"
