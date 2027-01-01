"""The fields of a `Params` and of a `DataClass`: how they are given, held, compared and written."""

import gc
import weakref
from dataclasses import dataclass, field
from typing import ClassVar

import pytest

from lionagi.ln.types import (
    DataClass,
    Enum,
    ModelConfig,
    Params,
    Undefined,
    Unset,
    base,
    is_sentinel,
    not_sentinel,
)


class Kind(Enum):
    ONE = "one"
    TWO = 2


MADE: list[str] = []


def _items() -> list[str]:
    MADE.append("items")
    return []


@dataclass(slots=True, frozen=True, init=False, eq=False)
class ParamsAbove(Params):
    label: object = "default"
    of_the_class: ClassVar[str] = "no field"
    _private: int = 0


@dataclass(slots=True, frozen=True, init=False, eq=False)
class MyParams(ParamsAbove):
    given: object = Unset
    items: list[str] = field(default_factory=_items)


@dataclass(slots=True, eq=False)
class DataAbove(DataClass):
    label: object = "default"
    of_the_class: ClassVar[str] = "no field"
    _private: int = 0


@dataclass(slots=True, eq=False)
class MyDataClass(DataAbove):
    given: object = Unset
    items: list[str] = field(default_factory=_items)


BOTH = pytest.mark.parametrize("model", [MyParams, MyDataClass])


def _declare(base_class, **said):
    """A class under `base_class` with these fields, each with its default."""
    how = {"frozen": True, "init": False} if base_class is Params else {}
    space = {"__annotations__": dict.fromkeys(said, object), **said}
    config = space.pop("_config", None)
    if config is not None:
        space["__annotations__"]["_config"] = ClassVar[ModelConfig]
        space["_config"] = config
    return dataclass(slots=True, **how)(type("Declared", (base_class,), space))


def test_an_enum_says_which_values_it_allows():
    assert Kind.allowed() == ("one", 2)


@pytest.mark.parametrize("value", [Undefined, Unset, None, "value", 42])
def test_what_says_nothing(value):
    assert is_sentinel(value) is (value in (Undefined, Unset))
    assert not_sentinel(value) is not is_sentinel(value)


@BOTH
def test_the_fields_are_the_public_ones_in_the_order_they_are_declared(model):
    MADE.clear()
    assert model.field_names() == ("label", "given", "items")
    assert model.allowed() == frozenset(model.field_names())
    assert model.__mro__[1].field_names() == ("label",)
    assert MADE == []


@BOTH
def test_what_is_given_is_held_and_the_rest_is_as_declared(model):
    supplied = ["a"]
    one, other = model(given=42, items=supplied), model(label=None)
    assert (one.label, one.given, one.items) == ("default", 42, supplied)
    assert (one.items is supplied) and (other.label, other.given) == (None, Unset)
    assert other.items == [] and other.items is not model().items


@BOTH
def test_what_is_written(model):
    for empty in (None, False, 0, "", [], {}):
        assert model(given=empty).to_dict() == {"label": "default", "given": empty, "items": []}
    assert list(model(given=1).to_dict(exclude={"given"})) == ["label", "items"]
    assert model(given=Undefined).to_dict() == {"label": "default", "items": []}
    with pytest.raises(ValueError, match="Unsupported serialization mode: 'yaml'"):
        model().to_dict(mode="yaml")


@BOTH
def test_an_update_is_another_instance_that_holds_what_the_first_held(model):
    for held in (Unset, None, 1):
        one = model(given=held)
        MADE.clear()
        updated = one.with_updates(label="new")
        assert type(updated) is model and (updated.label, one.label) == ("new", "default")
        assert updated.given is held and updated.items is one.items
        assert MADE == []


@BOTH
@pytest.mark.parametrize("name", ["unknown", "of_the_class"])
def test_a_name_that_is_no_field_is_refused_before_anything_is_made(model, name):
    one = model()
    MADE.clear()
    with pytest.raises((TypeError, ValueError), match=name):
        model(**{name: 1})
    with pytest.raises((TypeError, ValueError), match=name):
        one.with_updates(**{name: 1})
    assert MADE == []


@BOTH
def test_two_of_one_class_with_equal_fields_are_equal(model):
    one = model(given=1)
    assert one == model(given=1) and one != model(given=2)
    assert one != {"given": 1} and one != "text"
    assert MyParams(given=1) != MyDataClass(given=1)
    gone = model(given=MyDataClass())
    del gone.given.label  # a field that is not there is told apart too
    assert gone != model(given=MyDataClass())


def test_equal_params_have_one_hash():
    model = _declare(Params, value=1)
    assert hash(model()) == hash(model(value=1)) != hash(model(value=2))


def test_the_keywords_of_params_are_one_dict_with_what_their_kwargs_hold():
    model = _declare(Params, a=1, kw=None, kwargs=None)
    assert model(kw={"b": 2}, kwargs={"a": 3, "b": 4}).default_kw() == {"a": 3, "b": 2}


@pytest.mark.parametrize("values", [True, False])
def test_a_member_of_an_enum_is_written_as_its_value_when_the_config_says_so(values):
    model = _declare(DataClass, kind=Kind.ONE, _config=ModelConfig(use_enum_values=values))
    assert model().to_dict() == {"kind": "one" if values else Kind.ONE}


@BOTH
def test_only_undefined_and_unset_are_left_out_unless_the_config_says_more(model):
    for value, left_out in ((Undefined, True), (Unset, True), (None, False), ("", False)):
        assert model._is_sentinel(value) is left_out


@pytest.mark.parametrize("kind", [Params, DataClass])
def test_a_field_without_a_value_is_unset_undefined_or_refused_as_the_config_says(kind):
    assert _declare(kind, missing=Undefined)().missing is Unset
    left = _declare(kind, missing=Undefined, _config=ModelConfig(prefill_unset=False))()
    assert left.missing is Undefined and left.to_dict() == {}
    assert left.with_updates().missing is Undefined
    strict = _declare(kind, a=Undefined, b=Undefined, _config=ModelConfig(strict=True))
    with pytest.raises(ValueError, match="Missing required parameter: a"):
        strict()
    assert strict(a=1, b=None).b is None


def test_a_field_of_params_needs_no_default():
    @dataclass(slots=True, frozen=True, init=False)
    class Bare(Params):
        value: object

    assert Bare().value is Unset and Bare(value=None).to_dict() == {"value": None}


def test_an_update_keeps_a_field_the_constructor_does_not_take_and_checks_it_again():
    @dataclass(slots=True)
    class Derived(DataClass):
        value: int = 1
        derived: int = field(default=1, init=False)

        def __post_init__(self):
            self.derived = self.value
            DataClass.__post_init__(self)

        def _validate(self):
            DataClass._validate(self)
            if self.derived < self.value:
                raise ValueError("derived is too small")

    one = Derived()
    one.derived = 7
    updated = one.with_updates(value=2)
    assert (updated.value, updated.derived) == (2, 7)
    assert one.with_updates(derived=11).derived == 11
    with pytest.raises(ValueError, match="derived is too small"):
        one.with_updates(value=8)


@pytest.mark.parametrize("kind", [Params, DataClass])
@pytest.mark.parametrize("name", ["field_names", "allowed", "with_updates"])
def test_a_field_may_have_the_name_of_a_method(kind, name):
    model = _declare(kind, **{name: "said"}, other=1)
    assert model(other=2).to_dict() == {name: "said", "other": 2}


def test_the_fields_of_a_class_are_read_once_and_not_kept_on_it_or_for_it():
    """A name on the class could be a field of it. An entry that outlives its class would be read for another."""
    models = [_declare(Params, value=n) for n in range(300)]
    read = [base._field_layout(model) for model in models]
    assert all(base._field_layout(model) is one for model, one in zip(models, read, strict=True))
    assert not any(isinstance(held, base._FieldLayout) for held in vars(models[0]).values())

    keys, left = [id(model) for model in models], weakref.ref(models[0])
    models.clear()
    gc.collect()
    assert left() is None
    assert not any(base._LAYOUTS.get(key) is one for key, one in zip(keys, read, strict=True))
