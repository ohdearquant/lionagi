"""Built-in tools are turned on by name (lionagi ADR-0157 D9 and Amendment 3): exactly the names given
are registered, none for an empty list, and a name that is no tool registers nothing at all."""

import inspect

import pytest

from lionagi.handlers import BUILTIN, builtin
from lionagi.runtime import Actor
from lionagi.runtime.actor import DEFAULT_HANDLERS

DEFAULTS = {h.name for h in DEFAULT_HANDLERS}


def test_the_built_in_tools_are_these():
    assert BUILTIN == ("read", "list_dir", "read_lines", "search", "edit")


def test_enabling_every_tool_over_the_tree_turns_no_shell_on(tmp_path, store):
    actor = Actor("b", store=store)
    assert builtin(actor, tmp_path, enable=BUILTIN) == frozenset(BUILTIN)
    assert set(actor.handlers) == DEFAULTS | set(BUILTIN)
    assert "bash" not in actor.handlers
    assert builtin(actor, tmp_path, enable=[*BUILTIN, "bash"]) == {*BUILTIN, "bash"}


def test_enable_has_no_default():
    assert inspect.signature(builtin).parameters["enable"].default is inspect.Parameter.empty


def test_an_empty_list_registers_nothing(tmp_path, store):
    actor = Actor("b", store=store)
    assert builtin(actor, tmp_path, enable=[]) == frozenset()
    assert builtin(actor, tmp_path, enable=()) == frozenset()
    assert set(actor.handlers) == DEFAULTS


@pytest.mark.parametrize("enable", [["read"], ["search", "read_lines"], ["edit", "edit"]])
def test_exactly_the_named_tools_are_registered(tmp_path, store, enable):
    actor = Actor("b", store=store)
    assert builtin(actor, tmp_path, enable=enable) == frozenset(enable)
    assert set(actor.handlers) == DEFAULTS | set(enable)


@pytest.mark.parametrize("enable", [["*"], ["all"], ["read", "shell"], ["Read"]])
def test_a_name_that_is_no_tool_registers_nothing(tmp_path, store, enable):
    actor = Actor("b", store=store)
    with pytest.raises(ValueError, match="no built-in tool is named"):
        builtin(actor, tmp_path, enable=enable)
    assert set(actor.handlers) == DEFAULTS


def test_bash_over_a_tree_held_elsewhere_registers_nothing(store):
    class Elsewhere:
        async def read(self, path: str) -> str:
            return ""

        async def write(self, path: str, text: str) -> None:
            pass

        async def search(self, pattern: str, path: str, include: str | None) -> str:
            return ""

        async def list_dir(self, path: str) -> list[str]:
            return []

    actor = Actor("b", store=store)
    with pytest.raises(ValueError, match="bash runs in a directory on this machine"):
        builtin(actor, Elsewhere(), enable=["read", "bash"])
    assert set(actor.handlers) == DEFAULTS
    assert builtin(actor, Elsewhere(), enable=["read"]) == frozenset({"read"})


def test_a_string_in_place_of_the_list_is_refused(tmp_path, store):
    actor = Actor("b", store=store)
    with pytest.raises(TypeError, match="list of tool names"):
        builtin(actor, tmp_path, enable="read")
    assert set(actor.handlers) == DEFAULTS
