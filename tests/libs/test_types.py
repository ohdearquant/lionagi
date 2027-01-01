"""The fields of a `Params` and of a `DataClass`: how they are given, held, compared and written."""

import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

import pytest

from lionagi.ln.types import (
    DataClass,
    Enum,
    ModelConfig,
    Params,
    Undefined,
    Unset,
    is_sentinel,
    not_sentinel,
)


class Kind(Enum):
    ONE = "one"
    TWO = 2


def test_an_enum_says_which_values_it_allows():
    assert Kind.allowed() == ("one", 2)


@dataclass(slots=True, frozen=True, init=False)
class MyParams(Params):
    label: str = "default"
    given: int = Unset
    items: list[str] = field(default_factory=list)


@dataclass(slots=True)
class MyDataClass(DataClass):
    label: str = "default"
    given: int = Unset
    items: list[str] = field(default_factory=list)


BOTH = pytest.mark.parametrize("model", [MyParams, MyDataClass])


@BOTH
def test_what_is_given_is_held_and_the_rest_is_as_declared(model):
    supplied = ["a"]
    one, other = model(given=42, items=supplied), model(label="given")
    assert (one.label, one.given, one.items) == ("default", 42, supplied)
    assert (one.items is supplied) and (other.label, other.given) == ("given", Unset)
    assert other.items == [] and other.items is not model().items


@BOTH
def test_what_is_written(model):
    assert model(given=1).to_dict() == {"label": "default", "given": 1, "items": []}
    assert model().to_dict(exclude={"items"}) == {"label": "default"}


@BOTH
def test_an_update_is_another_instance(model):
    one = model(given=1)
    updated = one.with_updates(given=2)
    assert type(updated) is model and (updated.label, updated.given, one.given) == ("default", 2, 1)


@BOTH
def test_a_name_that_is_no_field_is_refused(model):
    with pytest.raises((TypeError, ValueError), match="unknown"):
        model(unknown=1)
    with pytest.raises((TypeError, ValueError), match="unknown"):
        model().with_updates(unknown=1)


@BOTH
def test_two_of_one_class_with_equal_fields_are_equal(model):
    one = model(given=1)
    assert one == model(given=1) and one != model(given=2)
    assert one != {"given": 1} and one != "text"
    assert MyParams(given=1) != MyDataClass(given=1)


@pytest.mark.parametrize("values", [True, False])
def test_a_member_of_an_enum_is_written_as_its_value_when_the_config_says_so(values):
    @dataclass(slots=True)
    class Chosen(DataClass):
        _config: ClassVar[ModelConfig] = ModelConfig(use_enum_values=values)
        kind: Kind = Kind.ONE

    assert Chosen().to_dict() == {"kind": "one" if values else Kind.ONE}


def test_equal_params_have_one_hash():
    @dataclass(slots=True, frozen=True, init=False)
    class Hashed(Params):
        value: int = 1

    assert hash(Hashed()) == hash(Hashed(value=1)) != hash(Hashed(value=2))


def test_the_keywords_of_params_are_one_dict_with_what_their_kwargs_hold():
    @dataclass(slots=True, frozen=True, init=False)
    class Keyworded(Params):
        a: int = 1
        kw: dict = field(default_factory=lambda: {"b": 2})
        kwargs: dict = field(default_factory=lambda: {"a": 3, "b": 4})

    assert Keyworded().default_kw() == {"a": 3, "b": 2}


@BOTH
def test_only_undefined_and_unset_are_left_out_unless_the_config_says_more(model):
    for value, left_out in ((Undefined, True), (Unset, True), (None, False), ("", False)):
        assert model._is_sentinel(value) is left_out


def test_params_rejects_unknown_key_before_calling_default_factory():
    calls = 0

    def make_items() -> list[str]:
        nonlocal calls
        calls += 1
        return []

    @dataclass(slots=True, frozen=True, init=False)
    class CountingParams(Params):
        items: list[str] = field(default_factory=make_items)

    with pytest.raises(ValueError, match="Invalid parameter"):
        CountingParams(unknown=True)

    assert calls == 0


def test_dataclass_equality_handles_deleted_nested_fields():
    @dataclass(slots=True, eq=False)
    class Item(DataClass):
        value: str

    @dataclass(slots=True, eq=False)
    class Box(DataClass):
        item: Item

    first_item = Item("value")
    second_item = Item("value")
    del first_item.value

    assert Box(first_item) != Box(second_item)


@dataclass(slots=True, frozen=True, init=False)
class InheritedParamsBase(Params):
    inherited: str = "base"
    class_only: ClassVar[str] = "not-a-field"


@dataclass(slots=True, frozen=True, init=False)
class InheritedParams(InheritedParamsBase):
    own: int = 1
    items: list[str] = field(default_factory=list)


@dataclass(slots=True)
class InheritedDataClassBase(DataClass):
    inherited: str = "base"
    class_only: ClassVar[str] = "not-a-field"


@dataclass(slots=True)
class InheritedDataClass(InheritedDataClassBase):
    own: int = 1
    items: list[str] = field(default_factory=list)


def test_params_and_dataclass_share_ordered_field_discovery():
    expected = ("inherited", "own", "items")

    assert InheritedParams.field_names() == expected
    assert InheritedDataClass.field_names() == expected
    assert tuple(InheritedParams().to_dict()) == expected
    assert tuple(InheritedDataClass().to_dict()) == expected
    assert "class_only" not in InheritedParams.allowed()
    assert "class_only" not in InheritedDataClass.allowed()


def test_params_rejects_public_classvar_as_constructor_input():
    with pytest.raises(ValueError, match="Invalid parameter: class_only"):
        InheritedParams(class_only="not-instance-state")


def test_allowed_is_immutable_membership_view():
    assert InheritedParams.allowed() == frozenset({"inherited", "own", "items"})
    assert InheritedDataClass.allowed() == frozenset({"inherited", "own", "items"})

    with pytest.raises(AttributeError):
        InheritedParams.allowed().add("injected")  # type: ignore[attr-defined]


def test_field_discovery_does_not_run_factories():
    calls = 0

    def make_value() -> list[str]:
        nonlocal calls
        calls += 1
        return []

    @dataclass(slots=True, frozen=True, init=False)
    class FactoryParams(Params):
        value: list[str] = field(default_factory=make_value)

    assert FactoryParams.field_names() == ("value",)
    assert FactoryParams.allowed() == frozenset({"value"})
    assert calls == 0


@dataclass(slots=True, frozen=True, init=False)
class AbsenceParams(Params):
    missing: object
    unresolved: object = Unset
    explicit_null: object = None
    false_value: bool = False
    zero_value: int = 0
    empty_string: str = ""
    empty_list: list[object] = field(default_factory=list)
    empty_dict: dict[str, object] = field(default_factory=dict)


def test_wire_projection_preserves_three_state_absence_and_falsy_values():
    value = AbsenceParams()

    assert value.missing is Unset
    assert value.unresolved is Unset
    assert value.to_dict() == {
        "explicit_null": None,
        "false_value": False,
        "zero_value": 0,
        "empty_string": "",
        "empty_list": [],
        "empty_dict": {},
    }


def test_constructor_preserves_explicit_null_instead_of_unset():
    @dataclass(slots=True, frozen=True, init=False)
    class NullableParams(Params):
        value: object

    missing = NullableParams()
    explicit = NullableParams(value=None)

    assert missing.value is Unset
    assert explicit.value is None
    assert "value" not in missing.to_dict()
    assert explicit.to_dict()["value"] is None


@dataclass(slots=True, frozen=True, init=False)
class NoPrefillParams(Params):
    _config: ClassVar[ModelConfig] = ModelConfig(prefill_unset=False)
    missing: object


def test_missing_field_can_remain_undefined_without_prefill():
    value = NoPrefillParams()

    assert value.missing is Undefined
    assert "missing=Undefined" in repr(value)
    assert value.to_dict() == {}

    updated = value.with_updates()
    assert updated.missing is Undefined


def test_strict_validation_reports_first_missing_field_in_declaration_order():
    @dataclass(slots=True, frozen=True, init=False)
    class OrderedStrictParams(Params):
        _config: ClassVar[ModelConfig] = ModelConfig(strict=True)
        alpha: object
        beta: object

    with pytest.raises(ValueError, match="Missing required parameter: alpha"):
        OrderedStrictParams()

    @dataclass(slots=True)
    class OrderedStrictDataClass(DataClass):
        _config: ClassVar[ModelConfig] = ModelConfig(strict=True)
        alpha: object = Undefined
        beta: object = Undefined

    with pytest.raises(ValueError, match="Missing required parameter: alpha"):
        OrderedStrictDataClass()


@dataclass(slots=True)
class AbsenceDataClass(DataClass):
    missing: object = Undefined
    unresolved: object = Unset
    explicit_null: object = None
    false_value: bool = False
    zero_value: int = 0
    empty_string: str = ""
    empty_list: list[object] = field(default_factory=list)
    empty_dict: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True)
class NoPrefillDataClass(DataClass):
    _config: ClassVar[ModelConfig] = ModelConfig(prefill_unset=False)
    missing: object = Undefined


def test_dataclass_wire_projection_matches_params_absence_rules():
    value = AbsenceDataClass()

    assert value.missing is Unset
    assert value.unresolved is Unset
    assert value.to_dict() == {
        "explicit_null": None,
        "false_value": False,
        "zero_value": 0,
        "empty_string": "",
        "empty_list": [],
        "empty_dict": {},
    }


def test_dataclass_update_preserves_undefined_without_prefill():
    value = NoPrefillDataClass()

    updated = value.with_updates()

    assert value.missing is Undefined
    assert updated.missing is Undefined


def test_dataclass_unknown_key_fails_before_default_factory():
    calls = 0

    def make_items() -> list[str]:
        nonlocal calls
        calls += 1
        return []

    @dataclass(slots=True)
    class CountingDataClass(DataClass):
        items: list[str] = field(default_factory=make_items)

    with pytest.raises(TypeError, match="unexpected keyword argument"):
        CountingDataClass(unknown=True)  # type: ignore[call-arg]

    assert calls == 0


def test_exclude_is_membership_only_and_preserves_declaration_order():
    expected = ("inherited", "items")

    assert tuple(InheritedParams().to_dict(exclude={"own"})) == expected
    assert tuple(InheritedDataClass().to_dict(exclude={"own"})) == expected


@dataclass(slots=True, frozen=True, init=False)
class StatefulParams(Params):
    value: object = "declared-default"
    other: int = 1


@dataclass(slots=True)
class StatefulDataClass(DataClass):
    value: object = "declared-default"
    other: int = 1


@dataclass(slots=True)
class DerivedDataClass(DataClass):
    value: int = 1
    derived: int = field(default=2, init=False)


@dataclass(slots=True)
class ValidatedDerivedDataClass(DataClass):
    value: int = 1
    derived: int = field(default=1, init=False)

    def __post_init__(self):
        self.derived = self.value
        DataClass.__post_init__(self)

    def _validate(self):
        DataClass._validate(self)
        if self.value != self.derived:
            raise ValueError("derived must match value")


@pytest.mark.parametrize("model_type", [StatefulParams, StatefulDataClass])
def test_with_updates_preserves_unset_in_memory_state(model_type):
    original = model_type(value=Unset)

    updated = original.with_updates(other=2)

    assert updated.value is Unset
    assert updated.other == 2


@pytest.mark.parametrize("model_type", [StatefulParams, StatefulDataClass])
def test_with_updates_preserves_explicit_null(model_type):
    original = model_type(value=None)

    updated = original.with_updates(other=2)

    assert updated.value is None
    assert updated.other == 2


def test_dataclass_with_updates_preserves_and_can_change_public_init_false_state():
    original = DerivedDataClass(value=1)
    original.derived = 7

    preserved = original.with_updates(value=2)
    changed = original.with_updates(value=3, derived=11)

    assert (preserved.value, preserved.derived) == (2, 7)
    assert (changed.value, changed.derived) == (3, 11)


def test_dataclass_with_updates_revalidates_restored_init_false_state():
    original = ValidatedDerivedDataClass(value=1)

    with pytest.raises(ValueError, match="derived must match value"):
        original.with_updates(value=2)

    valid = original.with_updates(value=2, derived=2)
    assert (valid.value, valid.derived) == (2, 2)


def test_with_updates_does_not_rerun_factory_for_unset_value():
    calls = 0

    def make_unset():
        nonlocal calls
        calls += 1
        return Unset

    @dataclass(slots=True, frozen=True, init=False)
    class FactoryParams(Params):
        value: object = field(default_factory=make_unset)
        other: int = 1

    original = FactoryParams()
    updated = original.with_updates(other=2)

    assert calls == 1
    assert updated.value is Unset


def test_declared_field_serialization_is_stable_across_hash_seeds():
    script = """
from dataclasses import dataclass
from typing import ClassVar
from lionagi.ln.types import DataClass, Params

@dataclass(slots=True, frozen=True, init=False)
class PBase(Params):
    alpha: str = "a"
    public_class_var: ClassVar[str] = "not-a-field"

@dataclass(slots=True, frozen=True, init=False)
class P(PBase):
    beta: str = "b"
    gamma: str = "c"

@dataclass(slots=True)
class DBase(DataClass):
    alpha: str = "a"
    public_class_var: ClassVar[str] = "not-a-field"

@dataclass(slots=True)
class D(DBase):
    beta: str = "b"
    gamma: str = "c"

print(",".join(P.field_names()))
print(",".join(P().to_dict()))
print(",".join(D.field_names()))
print(",".join(D().to_dict()))
"""
    repo_root = Path(__file__).parents[2]

    for seed in ("1", "7", "29", "101"):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        result = subprocess.run(  # noqa: S603 - fixed interpreter and inline fixture
            [sys.executable, "-c", script],
            cwd=repo_root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert result.stdout.splitlines() == [
            "alpha,beta,gamma",
            "alpha,beta,gamma",
            "alpha,beta,gamma",
            "alpha,beta,gamma",
        ]


@pytest.mark.parametrize("value", [Undefined, Unset, None, "value", 42])
def test_what_says_nothing(value):
    assert is_sentinel(value) is (value in (Undefined, Unset))
    assert not_sentinel(value) is not is_sentinel(value)


def test_a_public_field_called_field_names_does_not_break_its_own_class():
    """`field_names` is an ordinary name; slots turns a field of that name into a
    descriptor that shadows the classmethod, so internals must not route through it."""

    @dataclass(slots=True, frozen=True, init=False)
    class ShadowingParams(Params):
        field_names: str = "shadow"
        other: int = 1

    @dataclass(slots=True)
    class ShadowingDataClass(DataClass):
        field_names: str = "shadow"
        other: int = 1

    assert ShadowingParams(field_names="a", other=2).to_dict() == {
        "field_names": "a",
        "other": 2,
    }
    assert ShadowingDataClass(field_names="a", other=2).to_dict() == {
        "field_names": "a",
        "other": 2,
    }


def test_the_layout_cache_does_not_evict_under_a_fixed_cap():
    """It was an lru_cache(maxsize=256): past the cap every access recomputed."""
    from lionagi.ln.types import base as _base

    classes = []
    for i in range(300):
        classes.append(
            dataclass(slots=True, frozen=True, init=False)(
                type(f"CapParams{i}", (Params,), {"__annotations__": {"value": int}})
            )
        )

    first = [_base._field_layout(cls) for cls in classes]
    again = [_base._field_layout(cls) for cls in classes]
    recomputed = sum(1 for a, b in zip(first, again) if a is not b)
    assert recomputed == 0, f"{recomputed} of {len(classes)} layouts were recomputed"


def test_a_subclass_does_not_inherit_its_parents_cached_layout():
    """The cache lives on the type, so it must be read from that type's own __dict__."""
    from lionagi.ln.types import base as _base

    @dataclass(slots=True, frozen=True, init=False)
    class BaseLayout(Params):
        a: int = 1

    @dataclass(slots=True, frozen=True, init=False)
    class ChildLayout(BaseLayout):
        b: int = 2

    assert _base._field_layout(BaseLayout).names == ("a",)
    assert _base._field_layout(ChildLayout).names == ("a", "b")


def test_no_private_field_name_can_be_mistaken_for_the_layout_cache():
    """A field named like the cache became a slot descriptor that read back as a layout."""

    @dataclass(slots=True, frozen=True, init=False)
    class CacheNameParams(Params):
        _field_layout_cache: int = 0
        value: int = 1

    assert CacheNameParams(value=2).to_dict() == {"value": 2}
    assert CacheNameParams.field_names() == ("value",)


def test_the_layout_is_not_stored_in_the_class_namespace():
    """Closes the class, not the one name: any attribute the cache used could be declared as a field."""
    from lionagi.ln.types import base as _base

    @dataclass(slots=True, frozen=True, init=False)
    class NamespaceParams(Params):
        value: int = 1

    layout = _base._field_layout(NamespaceParams)
    stored = [
        name
        for name, value in vars(NamespaceParams).items()
        if isinstance(value, _base._FieldLayout)
    ]
    assert stored == [], f"layout reachable in the class namespace as {stored}"
    assert _base._field_layout(NamespaceParams) is layout


def test_a_cached_layout_does_not_keep_its_model_type_alive():
    """Keyed on id(): the int pins nothing, and the finalizer clears the entry before the id can be reused."""
    import gc
    import weakref

    from lionagi.ln.types import base as _base

    @dataclass(slots=True, frozen=True, init=False)
    class TransientParams(Params):
        value: int = 1

    key = id(TransientParams)
    _base._field_layout(TransientParams)
    assert key in _base._LAYOUTS
    ref = weakref.ref(TransientParams)

    del TransientParams
    gc.collect()

    assert ref() is None, "the layout cache kept the model type alive"
    assert key not in _base._LAYOUTS, "the cache entry outlived its type and its id can be reused"
