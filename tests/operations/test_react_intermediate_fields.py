# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Characterize the synchronous intermediate response declaration boundary."""

from typing import get_args, get_origin

import pytest
from pydantic import BaseModel, ValidationError, create_model
from pydantic_core import PydanticUndefined

from lionagi.operations.ReAct.ReAct import handle_field_models


@pytest.mark.parametrize("nullable", [False, True])
@pytest.mark.parametrize("listable", [False, True])
def test_intermediate_fields_are_ordered_required_nullable_models(nullable, listable):
    class Alpha(BaseModel):
        value: int

    class Beta(BaseModel):
        value: str

    fields = handle_field_models(
        None,
        intermediate_response_options=[Beta, Alpha],
        intermediate_nullable=nullable,
        intermediate_listable=listable,
    )

    assert len(fields) == 1
    ((name, info),) = fields[0].model_fields.items()
    assert name == "intermediate_response_options"
    inner = info.annotation
    if nullable:
        inner, none = get_args(inner)
        assert none is type(None)
    if listable:
        assert get_origin(inner) is list
        (inner,) = get_args(inner)
    assert inner.__name__ == "IntermediateResponseOptions"
    assert tuple(inner.model_fields) == ("beta", "alpha")
    assert inner.model_fields["beta"].annotation == Beta | None
    assert inner.model_fields["alpha"].annotation == Alpha | None
    assert all(info.is_required() for info in inner.model_fields.values())
    assert inner(beta=None, alpha={"value": 3}).model_dump() == {
        "beta": None,
        "alpha": {"value": 3},
    }
    with pytest.raises(ValidationError) as error:
        inner()
    assert [(e["loc"], e["type"]) for e in error.value.errors()] == [
        (("beta",), "missing"),
        (("alpha",), "missing"),
    ]
    assert info.is_required() is (not nullable)
    assert info.default is (None if nullable else PydanticUndefined)


def test_the_callers_list_is_left_as_it_was():
    class Alpha(BaseModel):
        value: int

    mine = [create_model("Mood", mood=str)]
    assert [name for one in handle_field_models(mine, Alpha) for name in one.model_fields] == [
        "mood",
        "intermediate_response_options",
    ]
    assert len(mine) == 1


def test_two_options_of_one_name_are_refused():
    first = type("Alpha", (BaseModel,), {})
    second = type("ALPHA", (BaseModel,), {})
    with pytest.raises(ValueError, match="Field 'alpha' already exists"):
        handle_field_models(None, [first, second])


def test_without_options_the_fields_are_the_callers():
    mine = [create_model("Mood", mood=str)]
    assert handle_field_models(mine, None) == mine
    assert handle_field_models(None, None) == []
