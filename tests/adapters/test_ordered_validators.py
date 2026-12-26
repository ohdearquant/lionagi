# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A field declared with a list of validators runs them in order in both model builders."""

import pytest
from pydantic import BaseModel, ValidationError

from lionagi.adapters.spec_adapters import PydanticSpecAdapter
from lionagi.ln.types import Meta, Operable, Spec
from lionagi.models import FieldModel, OperableModel

pytestmark = pytest.mark.parametrize("route", ["legacy", "spec"])


def _build(route, *fields, base_type=None, only=None):
    if route == "legacy":
        return OperableModel(extra_fields=list(fields)).new_model(
            "Built", use_fields=only, base_type=base_type
        )
    return PydanticSpecAdapter.create_model(
        Operable(tuple(field.to_spec() for field in fields)),
        "Built",
        include=only,
        base_type=base_type,
    )


def _errors(model, data):
    with pytest.raises(ValidationError) as caught:
        model.model_validate(data)
    return [(e["loc"], e["type"], e["msg"]) for e in caught.value.errors()]


def _keys(model):
    """Every validator the class runs, inherited ones first."""
    return list(model.__pydantic_decorators__.field_validators)


@pytest.fixture
def steps():
    calls = []

    def increment(value):
        calls.append(("increment", value))
        if value < 0:
            raise ValueError("negative input")
        return value + 1

    def double(value):
        calls.append(("double", value))
        return value * 2

    return calls, increment, double


def test_each_result_passes_to_the_next_and_the_first_failure_stops_the_chain(route, steps):
    calls, increment, double = steps
    model = _build(route, FieldModel(int, name="value", validator=[increment, double]))

    assert model(value="2").value == 6
    assert calls == [("increment", 2), ("double", 3)]

    calls.clear()
    assert _errors(model, {"value": -1}) == [
        (("value",), "value_error", "Value error, negative input")
    ]
    assert calls == [("increment", -1)]

    calls.clear()
    assert [(loc, kind) for loc, kind, _ in _errors(model, {"value": "abc"})] == [
        (("value",), "int_parsing")
    ]
    assert calls == []


def test_the_list_order_is_the_run_order(route, steps):
    calls, increment, double = steps
    model = _build(route, FieldModel(int, name="value", validator=[double, increment]))

    assert model(value=2).value == 5
    assert calls == [("double", 2), ("increment", 4)]


def test_one_failing_field_does_not_stop_another_fields_chain(route, steps):
    calls, increment, double = steps
    model = _build(
        route,
        FieldModel(int, name="left", validator=[increment, double]),
        FieldModel(int, name="right", validator=[increment, double]),
    )

    assert [loc for loc, _, _ in _errors(model, {"left": -1, "right": 1})] == [("left",)]
    assert calls == [("increment", -1), ("increment", 1), ("double", 2)]


def test_an_excluded_field_runs_none_of_its_validators(route, steps):
    calls, increment, double = steps

    class Base(BaseModel):
        value: int = 0

    model = _build(
        route,
        FieldModel(int, name="other", default=0),
        FieldModel(int, name="value", validator=[increment, double]),
        base_type=Base,
        only=["other"],
    )

    assert model(value="2").value == 2
    assert calls == []
    assert _keys(model) == []


def test_a_default_is_not_validated(route, steps):
    calls, increment, _ = steps
    model = _build(route, FieldModel(int, name="value", default=-5, validator=[increment]))

    assert model().value == -5
    assert calls == []


def test_an_empty_list_adds_no_validator(route):
    field = FieldModel(int, name="value", validator=[])
    model = _build(route, field)

    assert model(value="2").value == 2
    assert _keys(model) == []
    assert field.field_validator is None
    assert PydanticSpecAdapter.create_validator(field.to_spec()) is None


def test_a_list_of_one_and_a_single_callable_differ_only_in_the_key(route, steps):
    _, increment, _ = steps
    listed = _build(route, FieldModel(int, name="value", validator=[increment]))
    single = _build(route, FieldModel(int, name="value", validator=increment))

    assert listed(value=2).value == single(value=2).value == 3
    assert _keys(listed) == ["value_validator_0"]
    assert _keys(single) == ["value_validator"]


def test_a_repeated_function_runs_once_per_position(route, steps):
    calls, increment, _ = steps
    model = _build(route, FieldModel(int, name="value", validator=[increment] * 3))

    assert model(value=0).value == 3
    assert calls == [("increment", 0), ("increment", 1), ("increment", 2)]
    assert _keys(model) == [f"value_validator_{index}" for index in range(3)]


def test_functions_with_the_same_name_all_run(route):
    def adding(amount):
        def step(value):
            return value * 10 + amount

        return step

    model = _build(route, FieldModel(int, name="value", validator=[adding(1), adding(2)]))

    assert model(value=0).value == 12


def test_keys_come_from_field_names_when_fields_share_an_alias(route, steps):
    _, increment, double = steps
    model = _build(
        route,
        FieldModel(int, name="left", alias="wire", validator=[increment]),
        FieldModel(int, name="right", alias="wire", validator=[double]),
    )

    made = model.model_validate({"wire": 3})
    assert (made.left, made.right) == (4, 6)
    assert _keys(model) == ["left_validator_0", "right_validator_0"]
    assert [loc for loc, _, _ in _errors(model, {"wire": -1})] == [("wire",)]


def test_an_inherited_validator_keeps_its_key_and_still_runs(route, steps):
    calls, increment, double = steps
    base = _build(route, FieldModel(int, name="value", validator=[increment]))
    derived = _build(route, FieldModel(int, name="value", validator=[double]), base_type=base)

    assert _keys(base) == ["value_validator_0"]
    assert _keys(derived) == ["value_validator_0", "value_validator_0_"]
    assert derived(value=1).value == 4
    assert calls == [("increment", 1), ("double", 2)]


def test_a_later_fields_name_is_not_taken_by_a_validator(route, steps):
    _, increment, double = steps
    model = _build(
        route,
        FieldModel(int, name="value", validator=[increment, double]),
        FieldModel(int, name="value_validator_0"),
    )

    assert _keys(model) == ["value_validator_0_", "value_validator_1"]
    made = model(value=2, value_validator_0=7)
    assert (made.value, made.value_validator_0) == (6, 7)


def test_a_list_after_an_earlier_entry_is_the_one_that_counts(route, steps):
    calls, increment, double = steps
    field = FieldModel(
        int,
        metadata=(
            Meta("name", "value"),
            Meta("validator", double),
            Meta("validator", [increment, increment]),
        ),
    )
    if route == "spec":
        with pytest.raises(ValueError, match="Duplicate metadata key: validator"):
            field.to_spec()
        return

    assert _build(route, field)(value=0).value == 2
    assert calls == [("increment", 0), ("increment", 1)]
    last_is_single = field.with_validator(double)
    assert _build(route, last_is_single)(value=3).value == 6


@pytest.mark.parametrize("validator", [[lambda v: v, 3], 3, (lambda v: v,)])
def test_a_member_that_cannot_be_called_is_refused_at_declaration(route, validator):
    declare = FieldModel if route == "legacy" else Spec
    with pytest.raises(ValueError, match="Validators must be a list of functions or a function"):
        declare(int, name="value", validator=validator)


def test_a_list_is_read_when_the_model_is_built(route, steps):
    _, increment, double = steps

    class Base(BaseModel):
        pass

    listed = [increment]
    field = FieldModel(int, name="value", validator=listed)
    first = _build(route, field, base_type=Base)
    listed.append(double)
    second = _build(route, field, base_type=Base)

    assert first is not second
    assert (first(value=2).value, second(value=2).value) == (3, 6)
