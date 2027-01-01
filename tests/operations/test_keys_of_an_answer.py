# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Which key of a model's JSON gives a field its value."""

import json
import sys

import pytest
from pydantic import BaseModel, create_model

from lionagi.operations._matching import _same_words
from lionagi.operations.types import ExtractionError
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


class Ship(BaseModel):
    name: str = "n"
    can_ship: bool = False
    note: str | None = None


@pytest.mark.parametrize("name", ["operate", "communicate"])
@pytest.mark.parametrize(
    ("form", "wrong", "right"),
    [
        (Ship, {"name": "x", "can_shp": True}, {"name": "x", "can_ship": True}),
        (Ship, {"name": "x", "cannot_ship": True}, {"name": "x"}),
        ({"response": "the text"}, {"reponse": "hello"}, {"response": "hello"}),
    ],
)
async def test_a_value_is_not_lost_where_the_field_may_be_left_out(name, form, wrong, right):
    branch = a_branch(wrong, right)
    got = await ask(branch, name, form)
    assert got == (right if isinstance(form, dict) else form(**right))
    stray = next(key for key in wrong if key != "name")
    assert f"{stray!r} is the name of no field" in str(TestBranch.calls(branch)[1].payload)


async def test_a_key_that_is_like_no_field_is_left_out_and_one_the_class_takes_is_kept():
    branch = a_branch({"name": "x", "color": "red"})
    assert await ask(branch, "operate", Ship) == Ship(name="x")
    form = create_model("Open", __config__={"extra": "allow"}, note=(str, ""))
    got = await ask(a_branch({"notes": "fragile"}), "operate", form)
    assert got.notes == "fragile"


async def test_the_fields_of_a_request_are_matched_by_their_words():
    branch = a_branch({"is_invalid": True, "maxPrice": 9})
    fields = {"is_valid": "bool", "max_price": "int"}
    assert await branch.communicate("go", request_fields=fields) == {"max_price": 9}
    asked = {"similarity_threshold": 0.85}
    branch = a_branch({"reponse": "yes"})
    got = await branch.communicate(
        "go", request_fields={"response": "str"}, fuzzy_match_kwargs=asked
    )
    assert got == {"response": "yes"}


@pytest.mark.parametrize(
    ("key", "field"),
    [
        *(("दान", "दिन"), ("C++", "c"), ("v10", "v1.0"), ("!important", "important")),
        ("strasse", "straße"),
    ],
)
async def test_another_letter_or_mark_makes_another_key(key, field):
    fields = {field: "a text"}
    assert await a_branch({key: "x"}).communicate("go", request_fields=fields) == {}


@pytest.mark.parametrize("key", ["minPrice", "Min Price", "min-price", "MIN_PRICE", "minprice"])
async def test_case_and_separators_do_not_matter(key):
    branch = a_branch({key: 4})
    assert await ask(branch, "operate", Quote) == Quote(min_price=4)
    assert await branch.parse(json.dumps({key: 5}), response_format=Quote) == Quote(min_price=5)
    assert len(TestBranch.calls(branch)) == 1


@pytest.mark.parametrize(
    ("key", "field"), [("ΟΔΟΣ", "οδος"), ("ΟΔΟΣ_Α", "οδοσα"), ("STRAẞE", "straße")]
)
async def test_case_does_not_matter_in_any_alphabet(key, field):
    fields = {field: "a text"}
    assert await a_branch({key: "x"}).communicate("go", request_fields=fields) == {field: "x"}


def test_a_letter_and_its_capital_are_one():
    letters = [c for c in map(chr, range(sys.maxunicode + 1)) if len(c.upper()) == 1]
    apart = [c for c in letters if not _same_words(c, c.upper())]
    assert apart == ["ı"]  # the i without a dot, whose capital is that of the i with one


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


async def test_a_last_answer_with_such_a_key_is_one_that_does_not_fit():
    wrong, raises = {"can_shp": True}, {"handle_validation": "raise"}
    branch, why = a_branch(*[wrong] * 40), "'can_shp' is the name of no field"
    with pytest.raises(ExtractionError, match=why):
        await branch.parse(json.dumps(wrong), response_format=Ship, **raises)
    with pytest.raises(ExtractionError, match=why):
        await branch.operate(instruction="go", response_format=Ship, **raises)
    with pytest.raises(ValueError, match=why):
        await branch.communicate("go", response_format=Ship)
    assert await ask(branch, "ReAct", Ship) == json.dumps(wrong)


@pytest.mark.parametrize("name", ["operate", "communicate", "ReAct"])
@pytest.mark.parametrize(
    "form",
    [
        Quote.model_json_schema(),
        {"type": "json_schema", "json_schema": {"name": "q", "schema": Quote.model_json_schema()}},
        {"type": "object", "required": ["min_price"]},
        {"type": "object", "additionalProperties": False},
        {"type": "array", "items": Quote.model_json_schema()},
        {"$ref": "#/$defs/Quote", "$defs": {"Quote": Quote.model_json_schema()}},
        {"type": "object"},
        {"type": "json_object"},
        {"anyOf": [Quote.model_json_schema(), Order.model_json_schema()]},
        {"properties": {"min_price": {"type": "integer"}}, "required": ["min_price"]},
        {**Quote.model_json_schema(), "type": ["object", "null"]},
        {"type": "json_schema", "name": "q", "schema": Quote.model_json_schema()},
    ],
    ids=[
        *("schema", "wrapped", "required", "closed", "list", "by_reference", "bare", "json_mode"),
        *("one_of_two", "no_type", "or_null", "flat"),
    ],
)
async def test_a_json_schema_is_refused_before_the_model_is_asked(name, form):
    branch = a_branch({"min_price": 4})
    with pytest.raises(TypeError, match="response_format is a JSON schema"):
        await ask(branch, name, form)
    with pytest.raises(TypeError, match="response_format is a JSON schema"):
        await branch.parse('{"min_price": 4}', response_format=form)
    assert TestBranch.calls(branch) == []


@pytest.mark.parametrize("name", ["operate", "communicate"])
async def test_a_schema_is_shown_where_nobody_reads_the_answer(name):
    schema = Quote.model_json_schema()
    branch = a_branch({"min_price": 4})
    said = await getattr(branch, name)(
        instruction="go", response_format=schema, skip_validation=True
    )
    assert said == '{"min_price": 4}'


@pytest.mark.parametrize("kind", ["what it is", "object", ["cat", "dog"], ["object", "null"]])
async def test_a_dict_may_have_a_key_called_type(kind):
    said = {"type": "cat", "properties": ["soft"]}
    form = {"type": kind, "properties": "what it is like"}
    assert await a_branch(said).operate(instruction="go", response_format=form) == said
