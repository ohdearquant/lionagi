# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The field a round of ReAct may answer in with something it has so far."""

from typing import get_args, get_origin

import pytest
from pydantic import BaseModel, ValidationError

from lionagi.operations.react import intermediate_fields


@pytest.mark.parametrize("listable", [False, True])
def test_intermediate_fields_are_ordered_required_nullable_models(listable):
    class Alpha(BaseModel):
        value: int

    class Beta(BaseModel):
        value: str

    fields = intermediate_fields([Beta, Alpha], listable)

    assert len(fields) == 1
    ((name, info),) = fields[0].model_fields.items()
    assert name == "intermediate_response_options"
    inner = info.annotation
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
    assert info.is_required()


def test_two_options_of_one_name_are_refused():
    first = type("Alpha", (BaseModel,), {})
    second = type("ALPHA", (BaseModel,), {})
    with pytest.raises(ValueError, match="Field 'alpha' already exists"):
        intermediate_fields([first, second])


def test_without_options_there_is_no_field():
    assert intermediate_fields(None) == intermediate_fields([]) == []
