# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Which key of a model's JSON gives a field its value."""

import json

import pytest
from pydantic import BaseModel, create_model

from lionagi.testing import TestBranch


class Order(BaseModel):
    is_valid: bool


class Quote(BaseModel):
    min_price: int
    note: str = "none"


def a_branch(*replies):
    said = [{"type": "text", "content": json.dumps(one)} for one in replies]
    return TestBranch.from_responses(said)


def ask(branch, name, form):
    if name == "ReAct":
        return branch.ReAct(instruction="go", response_format=form, extension_allowed=False)
    return getattr(branch, name)(instruction="go", response_format=form)


@pytest.mark.parametrize("name", ["operate", "communicate"])
@pytest.mark.parametrize(
    ("form", "wrong", "right"),
    [
        (Order, {"is_invalid": True}, {"is_valid": False}),
        (Quote, {"max_price": 9}, {"min_price": 4}),
    ],
)
async def test_a_key_that_is_only_like_a_field_is_not_taken_for_it(name, form, wrong, right):
    branch = a_branch(wrong, right)
    got = await ask(branch, name, form)
    assert got == form(**right)
    assert len(TestBranch.calls(branch)) == 2


@pytest.mark.parametrize("key", ["minPrice", "Min Price", "min-price", "MIN_PRICE", "minprice"])
async def test_case_and_separators_do_not_matter(key):
    branch = a_branch({key: 4})
    assert await ask(branch, "operate", Quote) == Quote(min_price=4)
    assert await branch.parse(json.dumps({key: 5}), response_format=Quote) == Quote(min_price=5)
    assert len(TestBranch.calls(branch)) == 1


async def test_a_key_of_separators_alone_is_no_field():
    form = create_model("Odd", value=(int, 1))
    assert (await a_branch().parse('{"_": 2, "value": 3}', response_format=form)).value == 3


async def test_a_program_that_names_a_threshold_has_keys_matched_by_likeness():
    text = '{"reponse": "yes"}'
    form = create_model("Said", response=(str, ...))
    branch = a_branch()
    got = await branch.parse(text, response_format=form, similarity_threshold=0.85)
    assert got.response == "yes"
    got = await branch.parse(text, response_format=form, similarity_algo="levenshtein")
    assert got.response == "yes"
    branch = a_branch({"reponse": "yes"})
    asked = {"similarity_threshold": 0.85}
    got = await branch.communicate("go", response_format=form, fuzzy_match_kwargs=asked)
    assert got.response == "yes"
    assert asked == {"similarity_threshold": 0.85}


@pytest.mark.parametrize("name", ["operate", "communicate", "ReAct"])
@pytest.mark.parametrize(
    "form",
    [
        Quote.model_json_schema(),
        {"type": "json_schema", "json_schema": {"name": "q", "schema": Quote.model_json_schema()}},
    ],
    ids=["schema", "wrapped"],
)
async def test_a_json_schema_is_refused_before_the_model_is_asked(name, form):
    branch = a_branch({"min_price": 4})
    with pytest.raises(TypeError, match="response_format is a JSON schema"):
        await ask(branch, name, form)
    with pytest.raises(TypeError, match="response_format is a JSON schema"):
        await branch.parse('{"min_price": 4}', response_format=form)
    assert TestBranch.calls(branch) == []


async def test_a_dict_may_have_a_key_called_type():
    said = {"type": "cat", "properties": ["soft"]}
    form = {"type": "what it is", "properties": "what it is like"}
    assert await a_branch(said).operate(instruction="go", response_format=form) == said
