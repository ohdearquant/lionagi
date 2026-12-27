# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a Pydantic model built from a ``Spec`` keeps of the declaration."""

from typing import Any

import pytest
from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticUndefined

from lionagi.adapters.spec_adapters import PydanticSpecAdapter
from lionagi.ln.types import Meta, Operable, Spec


def _model(field, *, base_type=None):
    return PydanticSpecAdapter.create_model(Operable((field,)), "Declared", base_type=base_type)


@pytest.mark.parametrize("default", [0, False, "", None])
def test_falsey_defaults_remain_explicit(default):
    model = _model(Spec(name="value", default=default))
    assert model.model_fields["value"].annotation is Any

    assert not model.model_fields["value"].is_required()
    value = model().value
    assert value == default
    assert type(value) is type(default)


@pytest.mark.parametrize("nullable", [False, True])
def test_nullable_requiredness_and_error_locations(nullable):
    model = _model(Spec(int, name="value", nullable=nullable))
    field = model.model_fields["value"]

    assert field.annotation == (int | None if nullable else int)
    assert field.is_required() is (not nullable)
    if nullable:
        assert model().value is None
    else:
        assert field.default is PydanticUndefined
        with pytest.raises(ValidationError) as error:
            model()
        assert [(e["loc"], e["type"]) for e in error.value.errors()] == [(("value",), "missing")]
    with pytest.raises(ValidationError) as error:
        model(value="not-an-integer")
    assert [(e["loc"], e["type"]) for e in error.value.errors()] == [(("value",), "int_parsing")]


@pytest.mark.parametrize("key", ["default", "default_factory"])
def test_callable_defaults_run_per_instance_and_keep_list_annotation(key):
    calls = []

    def factory():
        calls.append(None)
        return []

    field = Spec(list[int], name="value", listable=True, **{key: factory})
    info = PydanticSpecAdapter.create_field(field)
    assert info.annotation == list[int]
    assert info.default is PydanticUndefined
    assert info.default_factory is factory
    model = _model(field)
    assert calls == []
    first, second = model(), model()
    first.value.append(7)
    assert first.value == [7]
    assert second.value == []
    assert len(calls) == 2


def test_alias_and_nested_schema_default_do_not_replace_runtime_default():
    field = Spec(
        int,
        name="value",
        alias="wire",
        default=0,
        json_schema_extra={"default": 999, "x-example": "kept"},
    )
    model = _model(field)

    assert model().value == 0
    assert model.model_validate({"wire": 4}).model_dump(by_alias=True) == {"wire": 4}
    assert model.model_fields["value"].json_schema_extra == {
        "default": 999,
        "x-example": "kept",
    }
    schema = model.model_json_schema()["properties"]["wire"]
    assert schema["default"] == 999
    assert schema["x-example"] == "kept"


def test_plain_named_field_currently_leaks_name_into_schema_extra():
    model = _model(Spec(int, name="value"))

    assert model.model_fields["value"].json_schema_extra == {"name": "value"}
    assert model.model_json_schema()["properties"]["value"]["name"] == "value"


def test_repeated_metadata_is_refused():
    with pytest.raises(ValueError, match="Duplicate metadata key: name"):
        Spec(int, metadata=(Meta("name", "first"), Meta("name", "second")))


def test_a_replaced_validator_does_not_run():
    calls = []

    def first(value):
        calls.append("first")
        return value + 1

    def last(value):
        calls.append("last")
        return value * 10

    model = _model(Spec(int, name="value", validator=first).with_validator(last))

    assert model(value=3).value == 30
    assert calls == ["last"]


def test_single_validator_preserves_value_and_normalized_failure():
    def positive(value):
        if value <= 0:
            raise ValueError("positive only")
        return value + 1

    model = _model(Spec(int, name="value", validator=positive))

    assert model(value=2).value == 3
    with pytest.raises(ValidationError) as error:
        model(value=0)
    assert [(e["loc"], e["type"], e["msg"]) for e in error.value.errors()] == [
        (("value",), "value_error", "Value error, positive only")
    ]


def test_the_base_class_keeps_its_own_field():
    class Base(BaseModel):
        value: int = 10
        retained: str = "base"

    model = _model(Spec(int, name="value", default=2), base_type=Base)

    assert issubclass(model, Base)
    assert model().model_dump() == {"value": 10, "retained": "base"}
    assert Base().value == 10


def test_a_validator_declared_for_a_field_of_the_base_runs_on_the_base_field():
    from pydantic import Field

    class Base(BaseModel):
        prefix: int = 0
        value: int = Field(10, alias="inherited", description="inherited")

    seen = []

    def increment(value):
        seen.append(value)
        return value + 1

    field = Spec(int, name="value", alias="declared", description="declared", validator=increment)
    model = _model(field, base_type=Base)
    assert tuple(model.model_fields) == ("prefix", "value")
    assert model.model_fields["value"].is_required() is False
    schema = model.model_json_schema()
    assert tuple(schema["properties"]) == ("prefix", "inherited")
    assert schema["properties"]["inherited"]["description"] == "inherited"
    assert "required" not in schema
    assert model.model_validate({"inherited": "4"}).model_dump(by_alias=True) == {
        "prefix": 0,
        "inherited": 5,
    }
    assert seen == [4]
    with pytest.raises(ValidationError) as caught:
        model.model_validate({"inherited": "bad"})
    assert [(e["loc"], e["type"]) for e in caught.value.errors()] == [
        (("inherited",), "int_parsing")
    ]
    assert seen == [4]
    assert Base().model_dump(by_alias=True) == {"prefix": 0, "inherited": 10}


def test_filtering_a_collision_retains_the_base_without_the_declaration_validator():
    class Base(BaseModel):
        value: int = 17

    def excluded(value):
        raise AssertionError("an excluded declaration's validator ran")

    fields = [
        Spec(int, name="second"),
        Spec(int, name="value", validator=excluded),
        Spec(int, name="first"),
    ]
    model = PydanticSpecAdapter.create_model(
        Operable(tuple(fields)), "Selected", exclude=["value"], base_type=Base
    )
    assert tuple(model.model_fields) == ("value", "second", "first")
    assert model(first=1, second=2).model_dump(by_alias=True) == {
        "value": 17,
        "second": 2,
        "first": 1,
    }
    assert model(first=1, second=2, value=8).model_dump(by_alias=True) == {
        "value": 8,
        "second": 2,
        "first": 1,
    }
    assert model.model_json_schema()["required"] == ["second", "first"]
