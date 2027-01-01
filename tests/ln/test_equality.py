# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What makes two values equal, what stands for nothing, and which values `to_list(unique=True)` keeps."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, dataclass, field
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel

from lionagi.ln import BoundedLRUCache, to_list
from lionagi.ln.types import DataClass, Meta, ModelConfig, Params, Undefined, Unset
from lionagi.operations._forms import _listed
from lionagi.operations.fields import ActionRequestModel, ActionResponseModel, Instruct


@dataclass(slots=True, frozen=True, init=False, eq=False)
class Inherits(Params):
    value: Any = None


@dataclass(slots=True, frozen=True, init=False)
class Generates(Params):
    value: Any = None


@dataclass(slots=True, eq=False)
class Mutable(DataClass):
    value: Any = None


@dataclass(slots=True)
class MutableGenerates(DataClass):
    value: Any = None


def _meta(value: Any) -> Meta:
    return Meta(key="k", value=value)


FROZEN = [lambda v: Inherits(value=v), lambda v: Generates(value=v), _meta]
EVERY = [*FROZEN, Mutable, MutableGenerates]


@pytest.mark.parametrize("make", EVERY)
def test_values_of_one_class_are_equal_when_their_fields_are(make):
    assert make({"a": 1, "b": [2]}) == make({"b": [2], "a": 1})
    assert make([1, 2]) != make([2, 1])
    assert make(None) != make(Unset)
    assert make(1) == make(1.0), "as Python has it"


@pytest.mark.parametrize("one", EVERY)
@pytest.mark.parametrize("other", EVERY)
def test_values_of_two_classes_are_never_equal(one, other):
    assert (one(1) == other(1)) is (one is other)
    assert one(1) != 1


@pytest.mark.parametrize("make", FROZEN)
def test_a_frozen_value_hashes_by_its_fields(make):
    assert hash(make((1, "a"))) == hash(make((1, "a")))
    assert len({make(1), make(1), make(2)}) == 2
    with pytest.raises(TypeError, match="unhashable type: 'list'"):
        hash(make([1]))


@pytest.mark.parametrize("make", [Mutable, MutableGenerates])
def test_a_mutable_value_has_no_hash(make):
    with pytest.raises(TypeError, match="unhashable type"):
        hash(make(1))


def test_meta_cannot_be_changed():
    with pytest.raises(FrozenInstanceError):
        _meta(1).value = 2


class _EqualType(type):
    def __eq__(cls, other: object) -> bool:
        return isinstance(other, _EqualType)

    def __hash__(cls) -> int:
        return 1


def test_two_classes_that_say_they_are_equal_keep_their_own_fields():
    @dataclass(frozen=True, init=False, eq=False)
    class Alpha(Params, metaclass=_EqualType):
        alpha: int

    @dataclass(frozen=True, init=False, eq=False)
    class Beta(Params, metaclass=_EqualType):
        beta: int

    assert Alpha(alpha=1).to_dict() == {"alpha": 1}
    assert Beta(beta=2).to_dict() == {"beta": 2}


# what stands for nothing


@dataclass(slots=True, frozen=True, init=False)
class _SixParams(Params):
    none: Any = None
    text: str = ""
    items: list[int] = field(default_factory=list)
    false: bool = False
    zero: int = 0
    unset: Any = Unset


@dataclass(slots=True)
class _SixFields(DataClass):
    none: Any = None
    text: str = ""
    items: list[int] = field(default_factory=list)
    false: bool = False
    zero: int = 0
    unset: Any = Unset


@pytest.mark.parametrize("base", [_SixParams, _SixFields])
@pytest.mark.parametrize(
    ("flags", "left"),
    [
        ({}, {"none", "text", "items", "false", "zero"}),
        ({"none_as_sentinel": True}, {"text", "items", "false", "zero"}),
        ({"empty_as_sentinel": True}, {"none", "false", "zero"}),
        ({"none_as_sentinel": True, "empty_as_sentinel": True}, {"false", "zero"}),
    ],
)
def test_a_class_says_what_its_dict_leaves_out(base, flags, left):
    class Child(base):
        _config: ClassVar[ModelConfig] = ModelConfig(**flags)

    class Grandchild(Child):
        pass

    assert set(Child().to_dict()) == set(Grandchild().to_dict()) == left
    assert set(base().to_dict()) == {"none", "text", "items", "false", "zero"}


def test_a_strict_class_reads_the_same_flags():
    @dataclass(slots=True, frozen=True, init=False)
    class Strict(Params):
        _config: ClassVar[ModelConfig] = ModelConfig(strict=True, none_as_sentinel=True)
        name: str | None = None

    assert Strict(name="a").name == "a"
    with pytest.raises(ValueError, match="Missing required parameter: name"):
        Strict()


def test_an_instruct_is_changed_only_by_what_says_something():
    given = Instruct(instruction="work", guidance="slowly", context=[1], reason=True)
    assert Instruct.handle(given, instruction="", guidance=None, context=[]) == given
    assert Instruct.handle(given, guidance="fast", reason=False) == Instruct(
        instruction="work", guidance="fast", context=[1], reason=False
    )


# duplicates


class _Model(BaseModel):
    value: Any = None


class _Plain:
    __hash__ = None

    def __init__(self, value: Any) -> None:
        self.value = value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Plain) and self.value == other.value


@pytest.mark.parametrize(
    "make",
    [
        lambda v: v,
        lambda v: {"v": v},
        lambda v: {"v": [v]},
        lambda v: _Model(value=v),
        Mutable,
        MutableGenerates,
        _Plain,
        lambda v: Inherits(value=v),
        lambda v: Inherits(value=[v]),
        lambda v: (memoryview(bytearray([v])),),
    ],
)
def test_the_first_of_equal_values_is_kept_in_order(make):
    first, second, again, third = make(2), make(1), make(2), make(3)
    kept = to_list([first, [second, again], third, first], flatten=True, unique=True)
    assert [id(one) for one in kept] == [id(first), id(second), id(third)]


def test_values_that_cannot_be_compared_are_all_kept():
    numpy = pytest.importorskip("numpy")

    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    other: dict[str, Any] = {}
    other["self"] = other
    arrays = [{"a": numpy.array([1, 2])} for _ in range(2)]
    values = [cyclic, other, *arrays]
    kept = to_list([*values, *values], flatten=True, unique=True)
    assert [id(one) for one in kept] == [id(one) for one in values]


def test_an_error_of_a_hash_that_is_no_refusal_is_raised():
    class Broken:
        def __hash__(self) -> int:
            return self.missing

    with pytest.raises(AttributeError):
        to_list([Broken()], flatten=True, unique=True)


def test_the_requests_and_results_of_an_answer_are_listed_once():
    numpy = pytest.importorskip("numpy")

    def ask(n: Any) -> ActionRequestModel:
        return ActionRequestModel(function="f", arguments={"n": n})

    assert _listed([ask(1), None, [ask(2), ask(1)]]) == [ask(1), ask(2)]
    results = [ActionResponseModel(output=numpy.array([1, 2])) for _ in range(2)]
    assert [id(one) for one in _listed([*results, results[0]])] == [id(one) for one in results]


def test_an_empty_cache_is_truthy_and_a_full_one_drops_its_oldest():
    cache: BoundedLRUCache[str, int] = BoundedLRUCache("LIONAGI_TEST_UNSET_CACHE_SIZE", 2)
    assert cache
    for n, key in enumerate("abc"):
        cache.put(key, n)
    assert [key in cache for key in "abc"] == [False, True, True]
