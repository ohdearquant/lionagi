"""`to_list`: any value as a list, and what can be done to the list on the way."""

from enum import Enum
from types import MappingProxyType

import pytest
from pydantic import BaseModel
from pydantic_core import PydanticUndefined

from lionagi.ln import Undefined, Unset, to_list


class Color(Enum):
    RED = "red"
    BLUE = "blue"
    ALSO_RED = "red"


class Text(str, Enum):
    ONE = "one"


class Item(BaseModel):
    value: int


@pytest.mark.parametrize(
    ("value", "items"),
    [
        (None, []),
        (Undefined, []),
        (Unset, []),
        (PydanticUndefined, []),
        ([], []),
        ([1, None, [2, [3]]], [1, None, [2, [3]]]),
        ((1, (2, 3)), [1, (2, 3)]),
        ({1}, [1]),
        (frozenset({1}), [1]),
        (range(3), [0, 1, 2]),
        ((x for x in (1, 2)), [1, 2]),
        (42, [42]),
        ("text", ["text"]),
        (b"text", [b"text"]),
        (bytearray(b"text"), [bytearray(b"text")]),
        ({"a": 1}, [{"a": 1}]),
        (Item(value=1), [Item(value=1)]),
        (Color.RED, [Color.RED]),
        (Text.ONE, [Text.ONE]),
        (Color, [Color.RED, Color.BLUE, Color.RED]),
    ],
)
def test_a_value_becomes_a_list(value, items):
    assert to_list(value) == items


@pytest.mark.parametrize(
    ("value", "items"),
    [
        ("abc", ["a", "b", "c"]),
        (b"abc", [97, 98, 99]),
        ({"a": 1, "b": [2]}, [1, [2]]),
        (MappingProxyType({"a": 1}), [1]),
        (Color, ["red", "blue", "red"]),
        ([{"a": 1}, "abc"], [{"a": 1}, "abc"]),
    ],
)
def test_use_values_takes_the_values_of_the_outermost(value, items):
    assert to_list(value, use_values=True) == items


WHOLE = ["text", b"text", {"a": [1]}, Item(value=1), Color.RED, Text.ONE]


@pytest.mark.parametrize(
    ("options", "items"),
    [
        ({}, [1, [2, None, [3, (4, None)]], [], None, Unset, *WHOLE]),
        ({"dropna": True}, [1, [2, [3, (4, None)]], [], *WHOLE]),
        ({"flatten": True}, [1, 2, None, 3, (4, None), None, Unset, *WHOLE]),
        ({"flatten": True, "dropna": True}, [1, 2, 3, (4, None), *WHOLE]),
        (
            {"flatten": True, "dropna": True, "flatten_tuple_set": True},
            [1, 2, 3, 4, *WHOLE],
        ),
    ],
)
def test_the_options_reach_every_depth_and_keep_what_is_one_item(options, items):
    value = [1, [2, None, [3, (4, None)]], (x for x in ()), None, Unset, *WHOLE]
    assert to_list(value, **options) == items


@pytest.mark.parametrize("kind", [tuple, set, frozenset])
def test_a_tuple_or_a_set_inside_is_one_item_unless_asked(kind):
    value = [kind([1]), [kind([2])]]
    assert to_list(value, flatten=True) == [kind([1]), kind([2])]
    assert to_list(value, flatten=True, flatten_tuple_set=True) == [1, 2]


def test_unique_needs_flatten():
    with pytest.raises(ValueError, match="unique=True requires flatten=True"):
        to_list([1, 1], unique=True)


@pytest.mark.parametrize(
    ("value", "items"),
    [
        ([[3, 2], [1, 2], 3], [3, 2, 1]),
        ([{"a": 1}, 1, {"b": 1}, {"a": 1}, 1], [{"a": 1}, 1, {"b": 1}]),
        ([Item(value=1), Item(value=2), Item(value=1)], [Item(value=1), Item(value=2)]),
        # hash(-1) == hash(-2): one hash does not make two values equal
        ([-1, -2, {"x": -1}, {"x": -2}, {"x": -1}], [-1, -2, {"x": -1}, {"x": -2}]),
    ],
)
def test_unique_keeps_the_first_of_equal_values(value, items):
    assert to_list(value, flatten=True, unique=True) == items


def test_a_nan_is_equal_to_itself_alone():
    one, other = float("nan"), float("nan")
    kept = to_list([one, {"held": one}, other, one], flatten=True, unique=True)
    assert len(kept) == 3
    assert kept[0] is one
    assert kept[2] is other


def test_values_that_cannot_be_compared_are_kept():
    class Array:
        __hash__ = None

        def __eq__(self, other):
            raise ValueError("the truth value of an array is ambiguous")

    one, other = Array(), Array()
    view = memoryview(bytearray(b"a"))  # it says ValueError, not TypeError, for having no hash
    kept = to_list([one, other, {"a": 1}, other, {"a": 1}, view], flatten=True, unique=True)
    assert kept[0] is one
    assert kept[1] is other
    assert kept[2] == {"a": 1}
    assert len(kept) == 4
