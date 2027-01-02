"""What ``to_dict(mode="json")`` of a ``Params`` or a ``DataClass`` writes for each value a field may hold."""

import datetime as dt
from collections import OrderedDict, namedtuple
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from uuid import UUID

import pytest
from pydantic import BaseModel, field_serializer

from lionagi.ln import _json_dump
from lionagi.ln.types import DataClass, Params, Unset
from lionagi.protocols.generic.element import Element


class Color(Enum):
    BLUE = "blue"


class Model(BaseModel):
    value: int

    @field_serializer("value", when_used="json")
    def _as_json(self, value: int) -> str:
        return f"json:{value}"


@dataclass(slots=True, frozen=True, init=False)
class HeldParams(Params):
    value: object = Unset
    null: object = None


@dataclass(slots=True)
class HeldData(DataClass):
    value: object = Unset
    null: object = None


@dataclass(slots=True, frozen=True, init=False)
class OwnMissing(Params):
    """It has a value of its own that means a field is missing."""

    value: object = "missing"

    @classmethod
    def _is_sentinel(cls, value: object) -> bool:
        return value == "missing" or Params._is_sentinel(value)


@dataclass(frozen=True)
class PerMode(Params):
    """It writes one field in another way for each mode."""

    value: str = ""

    def to_dict(self, exclude=None, *, mode="python"):
        return super().to_dict(exclude, mode=mode) | {"value": mode}


@dataclass(slots=True)
class Plain:
    """A plain dataclass is written by its fields, whatever methods it has."""

    path: Path

    def to_dict(self):
        raise AssertionError("not asked")


class Unhashable:
    __hash__ = None

    def __call__(self, *, mode="python"):
        return {"mode": mode}


def _with(**methods):
    return type("Owner", (), methods)()


def _raises(self, *, mode):
    raise ValueError(f"broken in {mode}")


FALSE_LIKE = {"false": False, "zero": 0, "text": "", "list": [], "dict": {}}
PAIR = [Path("a/b"), Color.BLUE]


@pytest.mark.parametrize("owner", [HeldParams, HeldData])
@pytest.mark.parametrize(
    ("value", "written"),
    [
        (None, None),
        (FALSE_LIKE, FALSE_LIKE),
        (Path("a/b"), "a/b"),
        (dt.datetime(2026, 8, 16, 12, 30, 45), "2026-08-16T12:30:45"),
        (dt.date(2026, 8, 16), "2026-08-16"),
        (dt.time(12, 30, 45), "12:30:45"),
        (Color.BLUE, "blue"),
        (UUID(int=1), "00000000-0000-0000-0000-000000000001"),
        (Decimal("12.50"), "12.50"),
        (HeldParams(), {"null": None}),
        ([HeldData(value=HeldParams())], [{"value": {"null": None}, "null": None}]),
        (OwnMissing(), {}),
        (PerMode(), {"value": "json"}),
        (Model(value=7), {"value": "json:7"}),
        (Plain(Path("a/b")), {"path": "a/b"}),
        (namedtuple("Pair", "path color")(*PAIR), ["a/b", "blue"]),
        (type("Listed", (list,), {})(PAIR), ["a/b", "blue"]),
        (MappingProxyType({"in": OrderedDict(a=Path("b"))}), {"in": {"a": "b"}}),
        # a part is told the mode only where its to_dict takes it by name
        (_with(to_dict=lambda self, mode="own", /: {"mode": mode}), {"mode": "own"}),
        (_with(to_dict=lambda self, *mode: {"mode": mode}), {"mode": []}),
        (_with(to_dict=Unhashable()), {"mode": "json"}),
    ],
)
def test_it_is_written_as(owner, value, written):
    held = owner(value=value).to_dict(mode="json")
    assert list(held.items()) == [("value", written), ("null", None)]  # in the order of the fields


CYCLE: dict = {}
CYCLE["self"] = CYCLE
OWN_CYCLE = HeldData()
OWN_CYCLE.value = OWN_CYCLE


@pytest.mark.parametrize(
    ("value", "error", "match"),
    [
        *(
            ({"in": number}, ValueError, r"non-finite float at \$\.value\.in:")
            for number in [
                float("inf"),
                float("-inf"),
                float("nan"),
                type("Metric", (float,), {})("nan"),
            ]
        ),
        ({float("nan")}, ValueError, r"non-finite float at \$\.value\[0\]"),
        (frozenset({float("nan")}), ValueError, r"non-finite float at \$\.value\[0\]"),
        ([Unset], TypeError, "UnsetType"),
        ({"raw": b"opaque"}, TypeError, "bytes"),
        (_with(model_dump=_raises), ValueError, "^broken in json$"),
        (CYCLE, TypeError, "^Recursion limit reached$"),
        (OWN_CYCLE, TypeError, "^Recursion limit reached$"),
        (_with(model_dump=lambda self, *, mode: self), TypeError, "^Recursion limit reached$"),
    ],
    ids=range(12),
)
@pytest.mark.usefixtures("no_collection")
def test_it_is_refused(value, error, match):
    with pytest.raises(error, match=match):
        HeldData(value=value).to_dict(mode="json")


def test_an_element_inside_names_its_class_which_model_dump_leaves_out():
    element = Element()
    assert "lion_class" not in element.model_dump(mode="json")["metadata"]
    written = HeldParams(value=element).to_dict(mode="json")
    assert "lion_class" in written["value"]["metadata"]


@pytest.mark.parametrize("owner", [HeldParams, HeldData])
def test_a_missing_field_is_left_out_and_read_back_as_missing(owner):
    written = owner().to_dict(mode="json")
    assert written == {"null": None}
    assert owner(**written).value is Unset


@pytest.mark.parametrize("owner", [HeldParams, HeldData])
@pytest.mark.parametrize("value", [HeldParams(value=Path("a")), Color.BLUE], ids=["params", "enum"])
def test_without_a_mode_each_value_is_given_as_it_is(owner, value):
    assert owner(value=value).to_dict()["value"] is value
    assert owner(value=value).to_dict(mode="python")["value"] is value


@pytest.mark.parametrize("owner", [HeldParams, HeldData])
def test_what_to_leave_out_may_be_positional_and_the_mode_may_not(owner):
    held = owner(value=Path("a"))
    assert held.to_dict({"null"}, mode="json") == {"value": "a"}
    assert held.to_dict(exclude={"value"}) == {"null": None}
    with pytest.raises(TypeError, match="positional"):
        held.to_dict(None, "json")
    with pytest.raises(ValueError, match="Unsupported serialization mode"):
        held.to_dict(mode="yaml")


def test_the_whole_is_written_and_read_back_once(monkeypatch):
    calls = []
    write = _json_dump._to_json_value
    monkeypatch.setattr(
        _json_dump, "_to_json_value", lambda value: calls.append(value) or write(value)
    )
    HeldParams(value=[HeldData(value=HeldParams())]).to_dict(mode="json")
    assert len(calls) == 1
