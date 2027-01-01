"""What the tools of a Branch keep: registrations and matches made before a change."""

import pytest

from lionagi import Branch
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.messages import ActionRequest


def _tools(*tools):
    """The tools of a new Branch, holding these."""
    made = Branch()._action_manager
    for tool in tools:
        made.register_tool(tool)
    return made


pytestmark = pytest.mark.usefixtures("plugin_home")


def _echo(label: str) -> Tool:
    def echo(value: str) -> str:
        return f"{label}/{value}"

    return Tool(func_callable=echo)


def _request(value: str) -> ActionRequest:
    return ActionRequest(content={"function": "echo", "arguments": {"value": value}})


def test_overlapping_batch_keeps_the_prefix_and_stops_at_the_existing_name():
    def first():
        return 1

    def last():
        return 2

    original = _echo("original")
    branch = Branch(tools=[original])

    with pytest.raises(ValueError, match="echo is already registered"):
        branch.register_tools([first, _echo("duplicate"), last])

    assert list(branch.tools) == ["echo", "first"]
    assert branch.tools["echo"] is original


async def test_a_retained_match_survives_removal_and_replacement():
    manager = _tools(_echo("old"))
    pending = manager.match_tool(_request("pending"))

    # This API exposes the registry and returns no removal handle.
    removed = manager.registry.pop("echo")
    manager.register_tool(_echo("new"))
    await manager.invoke(pending)

    fresh = await manager.invoke(_request("fresh"))
    assert pending.response == "old/pending"
    assert removed is not manager.registry["echo"]
    assert fresh.response == "new/fresh"


async def test_a_record_that_has_run_is_not_run_again():
    calls = []

    def echo(value: str) -> str:
        calls.append(value)
        return value

    manager = _tools(Tool(func_callable=echo))
    first = await manager.invoke(_request("once"))
    again = await manager.invoke(first)
    assert again is first
    assert calls == ["once"]
    assert first.response == "once"


async def test_membership_by_name_does_not_transfer_a_tool_to_another_manager():
    left = _tools(_echo("left"))
    right = _tools(_echo("right"))
    foreign = left.registry["echo"]

    assert foreign in right
    assert foreign is not right.registry["echo"]
    here = await right.invoke(_request("here"))
    there = await left.invoke(_request("there"))
    assert here.response == "right/here"
    assert there.response == "left/there"
