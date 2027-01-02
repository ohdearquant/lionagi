# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""An Element: what it has, and how it is written and read back, with the messages, which are Elements."""

import json
from datetime import UTC, datetime
from types import MappingProxyType
from uuid import UUID

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from lionagi.protocols.generic import element
from lionagi.protocols.generic.element import Element
from lionagi.protocols.messages import (
    ActionRequest,
    ActionResponse,
    AssistantResponse,
    Instruction,
    System,
)

ONE = UUID("550e8400-e29b-41d4-a716-446655440000")
NOON = datetime(2024, 6, 1, 12, tzinfo=UTC)


class Item(Element):
    value: int = 0


# --- what it has ---------------------------------------------------------------------------------------


def test_each_has_an_id_the_time_it_was_made_and_metadata(monkeypatch):
    times = [NOON, NOON.replace(hour=13)]
    monkeypatch.setattr(element, "now_utc", lambda: times.pop(0))
    first, second = Element(), Element(created_at=None)
    assert first.created_datetime == NOON and second.created_datetime == NOON.replace(hour=13)
    assert isinstance(first.id, UUID) and first.id != second.id
    assert first.metadata == {} and first.metadata is not second.metadata
    for name in ("id", "created_at"):
        with pytest.raises(ValidationError, match="frozen"):
            setattr(first, name, getattr(second, name))


def test_two_with_one_id_are_equal_whatever_else_they_hold():
    one, same, other = Item(id=ONE, value=1), Element(id=str(ONE)), Item(value=1)
    assert one == same and hash(one) == hash(same) == hash(ONE)
    assert one != other and one != ONE
    assert bool(one) is True


@pytest.mark.parametrize(
    "given",
    [
        NOON,
        NOON.timestamp(),
        int(NOON.timestamp()),
        str(NOON.timestamp()),
        "2024-06-01T12:00:00+00:00",
        "2024-06-01 12:00:00",  # no zone: UTC
        "2024-06-01T14:00:00+02:00",
    ],
    ids=str,
)
def test_a_time_is_read_in_each_way_it_is_written(given):
    made = Element(created_at=given)
    assert type(made.created_at) is float and made.created_datetime == NOON


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ({"created_at": "no time"}, "Invalid datetime string: no time"),
        ({"created_at": [1]}, "Invalid created_at"),
        ({"id": "no id"}, "badly formed"),
        ({"metadata": {"lion_class": "other.Class"}}, "Metadata class mismatch"),
        ({"other": 1}, "Extra inputs are not permitted"),
    ],
)
def test_what_it_cannot_hold_is_refused(given, why):
    for make in (lambda: Element(**given), lambda: Element.model_validate(given)):
        with pytest.raises(ValidationError, match=why):
            make()


def test_metadata_is_a_dict_of_what_it_is_given():
    assert Element(metadata={"a": 1}).metadata == {"a": 1}
    assert Element(metadata=None).metadata == {}
    assert Element(metadata=Item(id=ONE)).metadata["id"] == str(ONE)
    assert Element(metadata='{"a": 1}').metadata == {"a": 1}
    assert Element(metadata=MappingProxyType({"a": 1})).metadata == {"a": 1}


class Row:
    """An object with a field that can also be looped over."""

    def __init__(self):
        self.a = 1

    def __iter__(self):
        return iter((self.a,))


class Written(Row):
    def to_dict(self):
        return {"b": 2}


def test_an_object_with_fields_is_metadata_though_it_can_be_looped_over():
    assert Element(metadata=Row()).metadata == {"a": 1}
    assert Element(metadata=Written()).metadata == {"b": 2}


@pytest.mark.parametrize(
    "given", [5, 0, "", "text", "5", "[1]", b"{}", [], [1], ("a",), {"a"}, Item]
)
def test_metadata_that_is_no_mapping_is_refused_and_not_dropped(given):
    with pytest.raises(
        ValidationError, match=f"metadata must be a mapping, got {type(given).__name__}"
    ):
        Element(metadata=given)


def test_a_class_is_named_alone_or_with_its_module():
    assert Element.class_name() == "Element"
    assert Element.class_name(full=True) == "lionagi.protocols.generic.element.Element"


# --- written and read ----------------------------------------------------------------------------------

SAVED = [
    (Item(value=3, metadata={"tag": [1]}), None),
    (
        System(content={"system_message": "Be brief.", "system_datetime": "2024-01-01T12:00"}),
        "system",
    ),
    (
        Instruction(
            content={"instruction": "Do.", "guidance": "Well.", "context": ["a", {"b": 1}]}
        ),
        "user",
    ),
    (AssistantResponse(content={"assistant_response": "Done."}, sender="assistant"), "assistant"),
    (
        ActionRequest(content={"function": "f", "arguments": {"x": 1}, "action_response_id": "r"}),
        "action",
    ),
    (
        ActionResponse(content={"function": "f", "output": {"n": 3}, "action_request_id": "q"}),
        "action",
    ),
    (ActionResponse(content={"function": "f", "error": "it broke"}), "action"),
]


@pytest.mark.parametrize("mode", ["python", "json", "db"])
@pytest.mark.parametrize(("one", "role"), SAVED, ids=[type(one).__name__ for one, _ in SAVED])
def test_each_is_read_back_as_it_was_written(one, role, mode):
    saved = one.to_dict(mode=mode)
    assert ("node_metadata" in saved, "metadata" in saved) == (mode == "db", mode != "db")
    assert saved.get("role") == role
    assert mode == "python" or json.loads(json.dumps(saved)) == saved
    for read in (type(one).from_dict(saved), Element.from_dict(saved)):
        assert type(read) is type(one) and read.to_dict() == one.to_dict()
        assert read.metadata == one.metadata


@given(
    st.integers(-10_000, 10_000),
    st.dictionaries(st.text(min_size=1, max_size=8), st.integers(-(2**63), 2**63 - 1), max_size=5),
)
@settings(max_examples=30)
def test_any_value_and_metadata_are_read_back(value, metadata):
    one = Item(value=value, metadata=metadata)
    for read in (Item.from_dict(one.to_dict(mode="db")), Item.from_json(one.to_json())):
        assert (read.id, read.created_at, read.value) == (one.id, one.created_at, value)
        assert read.metadata == metadata


def test_what_json_cannot_hold_is_written_in_python_alone():
    """An object without a form, and a number that JSON would write as null."""
    for value, error in ((b"a", TypeError), (float("inf"), ValueError)):
        one = Element(metadata={"a": value})
        assert one.to_dict()["metadata"]["a"] == value
        for mode in ("json", "db"):
            with pytest.raises(error):
                one.to_dict(mode=mode)


def test_a_part_of_it_is_written():
    one = Element(id=ONE)
    for mode in ("python", "json"):
        assert one.to_dict(mode=mode, include={"id"}) == {"id": str(ONE)}
    assert set(one.to_dict(exclude={"metadata"})) == {"id", "created_at"}
    assert one.to_dict(mode="db", include={"id"}) == {"id": str(ONE), "node_metadata": {}}
    assert "meta" in one.to_dict(mode="db", db_meta_key="meta")
    assert json.loads(one.to_json(mode="db")) == one.to_dict()
    assert isinstance(one.to_json(decode=False), bytes)
    with pytest.raises(ValueError, match="Unsupported mode: xml"):
        one.to_dict(mode="xml")


@pytest.mark.parametrize("key", ["metadata", "node_metadata"])
def test_what_it_is_read_from_stays_as_it_is(key):
    metadata = {"lion_class": Element.class_name(full=True), "a": 1}
    saved = {"id": str(ONE), key: MappingProxyType(metadata)}
    read = Element.from_dict(saved)
    assert (read.id, read.metadata) == (ONE, {"a": 1})
    assert "lion_class" in metadata and set(saved) == {"id", key}


@pytest.mark.parametrize("key", ["metadata", "node_metadata"])
@pytest.mark.parametrize("metadata", [5, 0, "", "not a mapping", [1]])
def test_saved_metadata_that_is_no_mapping_is_refused(key, metadata):
    with pytest.raises(ValueError, match="^saved metadata must be a mapping, got (int|str|list)$"):
        Element.from_dict({key: metadata})
    assert Element.from_dict({key: None}).metadata == Element.from_dict({key: {}}).metadata == {}


def test_of_two_keys_the_one_that_holds_something_is_read():
    both = {"metadata": {"a": 1}, "node_metadata": None}
    assert Element.from_dict(both).metadata == {"a": 1}
    assert Element.from_dict({**both, "node_metadata": {"b": 2}}).metadata == {"b": 2}
