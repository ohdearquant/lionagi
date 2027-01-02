# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""How saved data finds its class: by the full name that `to_dict` writes, by the bare name that old data
holds, and by the module that a class of 1.x was in."""

import os
import subprocess
import sys
from typing import Any

import pytest

import lionagi
from lionagi._class_registry import _BUILTIN_MODULES, get_class
from lionagi.conversation.element import Element, _lion_class_type
from lionagi.conversation.message import (
    ActionRequest,
    ActionResponse,
    AssistantResponse,
    Instruction,
    Message,
    System,
)


class Held(Element):
    content: Any = None


CALL = {"function": "do_it", "arguments": {"x": 1}}
MESSAGES = [
    System(content={"system_message": "be helpful"}),
    Instruction(content={"instruction": "do it"}, sender="user", recipient="assistant"),
    AssistantResponse(content={"assistant_response": "hello"}),
    ActionRequest(content=CALL, sender="user", recipient="assistant"),
    ActionResponse(content={**CALL, "output": {"ok": True}}, sender="assistant", recipient="user"),
]


@pytest.mark.parametrize(
    "kind", [Element, Message, lionagi.Branch, lionagi.Session, *map(type, MESSAGES)]
)
def test_a_class_of_lionagi_is_found_by_its_full_name_and_its_bare_one(kind):
    assert get_class(kind.class_name(full=True)) is get_class(kind.__name__) is kind


def test_each_name_that_old_data_may_hold_is_found():
    assert {n: get_class(n).__name__ for n in _BUILTIN_MODULES} == {
        n: "Message" if n == "RoledMessage" else n for n in _BUILTIN_MODULES
    }


def test_each_class_saved_under_lionagi_protocols_is_found_where_it_is_now():
    for kind in (Element, lionagi.MemoryItem, *map(type, MESSAGES)):
        assert get_class(f"lionagi.protocols.any.{kind.__name__}") is kind
    item = lionagi.MemoryItem(content="a note")
    saved = item.to_dict(mode="json")
    saved["metadata"]["lion_class"] = "lionagi.protocols.memory.MemoryItem"
    for read in (Element, lionagi.MemoryItem):
        assert type(back := read.from_dict(saved)) is lionagi.MemoryItem and back == item


def test_a_class_of_a_program_is_found_by_its_full_name():
    assert get_class(Held.class_name(full=True)) is Held


@pytest.mark.parametrize(
    "name", ["NoSuchClass", "", "lionagi.protocols.generic.element.NoSuchClass"]
)
def test_a_name_of_no_class_is_refused_with_the_name(name):
    with pytest.raises(ValueError, match=f"Unable to find class.*{name}"):
        get_class(name)


@pytest.mark.parametrize("name", ["Branch", "lionagi.session.branch.Branch"])
def test_a_module_of_lionagi_that_cannot_be_imported_is_the_reason_given(monkeypatch, name):
    monkeypatch.setitem(sys.modules, "lionagi.conversation.branch", None)
    with pytest.raises(
        ValueError, match=f"Unable to find class '{name}'.*conversation.branch"
    ) as no:
        get_class(name)
    assert isinstance(no.value.__cause__, ImportError)


class Loud(str):
    def __repr__(self):
        raise AssertionError("not asked")


def test_a_name_is_quoted_without_a_repr_of_its_own():
    with pytest.raises(ValueError, match="Unable to find class 'NoSuchClass'") as no:
        get_class(Loud("NoSuchClass"))
    assert no.value.__cause__ is None  # a bare name is not loaded from anywhere
    for name, asked in (("pathlib.Path", Element), (Element.class_name(full=True), Message)):
        with pytest.raises(ValueError, match=f"lion_class '{name}' is not"):
            _lion_class_type(Loud(name), asked)


# --- what was saved --------------------------------------------------------------------------------


@pytest.mark.parametrize("mode, key", [("python", "metadata"), ("db", "node_metadata")])
@pytest.mark.parametrize("bare", [False, True])
@pytest.mark.parametrize("message", MESSAGES, ids=lambda message: type(message).__name__)
def test_a_message_loads_as_what_it_was(message, bare, mode, key):
    saved = message.to_dict(mode=mode)
    assert saved[key]["lion_class"] == type(message).class_name(full=True)
    if bare:
        saved[key]["lion_class"] = type(message).__name__
    loaded = Element.from_dict(saved)
    assert type(loaded) is type(message) and loaded.id == message.id
    assert (loaded.rendered, loaded.sender) == (message.rendered, message.sender)


@pytest.mark.parametrize("kind", [Element, Held])
def test_an_element_loads_as_what_it_was(kind):
    one = kind(metadata={"note": 1}, **({"content": {"n": 42}} if kind is Held else {}))
    assert "metadata" not in one.to_dict(mode="db")
    for loaded in (
        Element.from_dict(one.to_dict()),
        Element.from_dict(one.to_dict(mode="db")),
        Element.from_json(one.to_json()),
    ):
        assert type(loaded) is kind
        assert loaded.model_dump() == one.model_dump()


# --- what 1.x saved under a module that is gone ----------------------------------------------------


@pytest.mark.parametrize(
    "saved_as",
    ["lionagi.session.branch.Branch", "lionagi.session.session.Session", "Branch", "Session"],
)
def test_the_class_of_a_1x_branch_or_session_is_found(saved_as):
    assert get_class(saved_as) is getattr(lionagi, saved_as.rpartition(".")[2])


def test_a_branch_saved_under_its_1x_module_loads():
    branch = lionagi.Branch(system="be brief", name="kept")
    saved = branch.to_dict()
    saved["metadata"]["lion_class"] = "lionagi.session.branch.Branch"
    loaded = Element.from_dict(saved)
    assert type(loaded) is lionagi.Branch
    assert (loaded.id, loaded.name) == (branch.id, "kept")
    assert loaded.system.rendered == branch.system.rendered


def test_a_1x_branch_is_found_in_a_process_that_has_loaded_none():
    code = (
        "import sys\n"
        "from lionagi._class_registry import get_class\n"
        "assert 'lionagi.conversation.branch' not in sys.modules\n"
        "print(get_class('lionagi.session.branch.Branch').__module__)\n"
    )
    ran = subprocess.run(
        [sys.executable, "-c", code], env={**os.environ}, capture_output=True, text=True, timeout=60
    )
    assert ran.stdout.strip() == "lionagi.conversation.branch", ran.stderr
