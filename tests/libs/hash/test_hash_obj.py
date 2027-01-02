# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""`hash_obj` gives equal contents one int, and tells one kind of container from another."""

from typing import Any

import pytest
from pydantic import BaseModel, model_serializer

from lionagi.ln import hash_obj


class _Model(BaseModel):
    name: str
    value: int


class _Said:
    def __init__(self, text: str) -> None:
        self.text = text

    def __str__(self) -> str:
        return self.text


@pytest.mark.parametrize(
    ("one", "same", "other"),
    [
        (1, 1, 2),
        ("a", "a", "b"),
        (None, None, "None"),
        ({"a": 1, "b": [2]}, {"b": [2], "a": 1}, {"a": 1, "b": [3]}),
        ({1: "a", "1": "b"}, {"1": "b", 1: "a"}, {1: "b", "1": "a"}),
        ({1: "a"}, {1.0: "a"}, {"1": "a"}),
        ([1, {"a": 1, "b": 2}], [1, {"b": 2, "a": 1}], [{"a": 1, "b": 2}, 1]),
        ([1, 2], [1, 2], (1, 2)),
        ({1, "a", (True, None)}, {"a", (True, None), 1}, {1, "a"}),
        ({1, 2}, {2, 1}, frozenset({1, 2})),
        (_Model(name="a", value=1), _Model(value=1, name="a"), _Model(name="a", value=2)),
        (_Model(name="a", value=1), _Model(name="a", value=1), {"name": "a", "value": 1}),
        (_Said("a"), _Said("a"), _Said("b")),
        (memoryview(bytearray(b"a")), b"a", memoryview(b"b")),
    ],
)
def test_equal_contents_have_one_hash(one, same, other):
    assert hash_obj(one) == hash_obj(same)
    assert hash_obj(one) != hash_obj(other)


class _Linked(BaseModel):
    to: Any = None


class _Typed(BaseModel):
    to: "list[_Typed]" = []


class _Unwritten(BaseModel):
    @model_serializer
    def _write(self) -> dict:
        raise ValueError("not now")


@pytest.mark.parametrize("model", [_Linked, _Typed])
@pytest.mark.usefixtures("no_collection")
def test_a_model_that_holds_itself_has_none(model):
    one = model()
    one.to = [one]
    for value in (one, [one], {"a": one}):
        with pytest.raises(TypeError, match="that holds itself has no hash"):
            hash_obj(value)


def test_another_error_of_a_model_is_its_own():
    with pytest.raises(ValueError, match="not now"):
        hash_obj(_Unwritten())


@pytest.mark.parametrize("kind", [dict, list])
@pytest.mark.usefixtures("no_collection")
def test_a_value_that_holds_itself_has_none(kind):
    value = kind()
    value.append(value) if kind is list else value.update(itself=value)
    with pytest.raises(TypeError, match=f"a {kind.__name__} that holds itself has no hash"):
        hash_obj(value)
