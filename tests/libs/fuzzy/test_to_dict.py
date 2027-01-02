"""What `to_dict` makes a dict of. How it reads JSON text is in test_to_dict_json_loads.py."""

import dataclasses
from collections import OrderedDict, namedtuple
from enum import Enum

import pytest
from pydantic import BaseModel

from lionagi.ln.fuzzy._to_dict import to_dict


class Color(Enum):
    RED = 1
    GREEN = [2]


@dataclasses.dataclass
class Person:
    name: str
    of: object = None


@dataclasses.dataclass
class Failing:
    name: str

    def to_dict(self):
        raise ValueError("broken")


class Model(BaseModel):
    name: str = "model"

    def to_dict(self):
        return {"by": "to_dict"}


class Plain:
    def __init__(self, **held):
        self.__dict__.update(held)


class Each:
    __slots__ = ()

    def __iter__(self):
        return iter("ab")


class PydanticUndefined:
    pass


def _giving(name, value):
    """An object with one method of this name, which gives the value."""
    return type("Giving", (), {name: lambda self: value})()


@pytest.mark.parametrize(
    ("given", "made"),
    [
        (OrderedDict(z=26, a=1), {"z": 26, "a": 1}),
        (None, {}),
        (PydanticUndefined(), {}),
        ("", {}),
        ('{"a": 1}', {"a": 1}),
        ({1, 2}, {1: 1, 2: 2}),
        (frozenset([7]), {0: 7}),
        ([1, 2], {0: 1, 1: 2}),
        ((1, 2), {0: 1, 1: 2}),
        (Each(), {0: "a", 1: "b"}),
        (Color, {"RED": Color.RED, "GREEN": Color.GREEN}),
        (Person("a", Person("b")), {"name": "a", "of": {"name": "b", "of": None}}),
        (Failing("a"), {"name": "a"}),
        (Plain(a=1, b=[2]), {"a": 1, "b": [2]}),
        (Model(), {"name": "model"}),
        *(
            (_giving(name, {"k": 1}), {"k": 1})
            for name in ("model_dump", "to_dict", "dict", "json")
        ),
        *((_giving(name, '{"k": 1}'), {"k": 1}) for name in ("model_dump", "to_dict", "to_json")),
        (_giving("to_dict", [5]), {0: 5}),
    ],
    ids=lambda value: type(value).__name__,
)
def test_what_each_kind_of_value_becomes(given, made):
    assert to_dict(given) == made


@pytest.mark.parametrize("given", ["{invalid json}", b"text", 42, _giving("to_dict", 42)])
def test_what_is_no_dict_is_an_error_or_with_suppress_an_empty_one(given):
    with pytest.raises((TypeError, ValueError)):
        to_dict(given)
    assert to_dict(given, suppress=True) == {}


def test_the_text_is_read_as_it_is_asked():
    assert to_dict("{'a': 1,}", fuzzy_parse=True) == {"a": 1}
    assert to_dict('{"a": 1}', str_type=None) == {"a": 1}
    assert to_dict("text", parser=lambda text: {"read": text}) == {"read": "text"}
    assert to_dict('{"n": 1.5}', parse_float=str) == {"n": "1.5"}


def test_xml_is_read():
    pytest.importorskip("xmltodict")
    assert to_dict("<root><item>test</item></root>", str_type="xml") == {"root": {"item": "test"}}


def test_which_method_of_a_model_is_asked():
    assert to_dict(Model(), prioritize_model_dump=False) == {"by": "to_dict"}
    assert to_dict(Model()) == {"name": "model"}


def test_an_argument_that_nothing_takes_is_an_error():
    assert to_dict(Model(), exclude={"name"}) == {}
    for given in (Model(), _giving("to_dict", {"k": 1}), Failing("a")):
        with pytest.raises(TypeError, match="'wrong'"):
            to_dict(given, wrong=1)
    for given in (Model(), {"a": 1}, "{}"):
        with pytest.raises(TypeError, match="It is 'prioritize_model_dump'"):
            to_dict(given, use_model_dump=True, suppress=True)


def test_an_enum_class_gives_its_members_or_their_values():
    assert to_dict(Color, use_enum_values=True) == {"RED": 1, "GREEN": [2]}
    held = {"of": [Color]}
    assert to_dict(held) == held
    assert to_dict(held, recursive=True) == {"of": [{"RED": Color.RED, "GREEN": Color.GREEN}]}
    assert to_dict(held, recursive=True, use_enum_values=True) == {"of": [{"RED": 1, "GREEN": [2]}]}


@pytest.mark.parametrize("text", ['{"b": 1}', "42", "true", "null", "{invalid"])
def test_a_text_inside_is_a_value_and_is_not_read(text):
    held = {"a": text, "b": [text, (text,)], "c": {text}, "d": frozenset([text])}
    assert to_dict(held, recursive=True) == held


def test_an_object_inside_is_converted_only_when_asked():
    Pair = namedtuple("Pair", "a b")
    pair, unable = Pair(1, 2), object()
    held = {"one": [Person("a", (Model(),))], "pair": pair, "unable": unable}
    assert to_dict(held, recursive=True) == held
    asked = {"recursive": True, "recursive_python_only": False, "max_recursive_depth": 6}
    made = to_dict(held, **asked)
    assert made["one"] == [{"name": "a", "of": ({"name": "model"},)}]
    assert made["unable"] is unable
    made = to_dict(held, **asked, prioritize_model_dump=False)
    assert made["one"] == [{"name": "a", "of": ({"by": "to_dict"},)}]


@pytest.mark.parametrize(("asked", "levels"), [(None, 5), (0, 0), (2, 2), (10, 10)])
def test_it_is_walked_as_deep_as_it_is_let(asked, levels):
    held = Color
    for _ in range(11):
        held = {"in": held}
    for depth in range(1, 12):
        made = to_dict(held, recursive=True, max_recursive_depth=asked, use_enum_values=True)
        for _ in range(12 - depth):
            made = made["in"]
        assert (made == {"RED": 1, "GREEN": [2]}) is (12 - depth < levels)
        held = held["in"]


def test_how_deep_it_may_be_let():
    with pytest.raises(ValueError, match="must be a non-negative integer"):
        to_dict({}, recursive=True, max_recursive_depth=-1)
    with pytest.raises(ValueError, match="must be less than or equal to 10"):
        to_dict({}, recursive=True, max_recursive_depth=11)
