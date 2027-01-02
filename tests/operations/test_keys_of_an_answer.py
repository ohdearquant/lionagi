# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Which key of a model's JSON gives a field its value."""

import json
import sys

import pytest
from pydantic import AliasChoices, AliasPath, BaseModel, Field, RootModel, create_model

from lionagi import Branch
from lionagi.operations._forms import _same_words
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


def in_out(**fields):
    """An answer in the command language, in each way a field of it can be named."""
    bare = {key: key if key.isidentifier() else json.dumps(key) for key in fields}
    literal = ", ".join(f"{bare[key]}: {json.dumps(value)}" for key, value in fields.items())
    values = {key: one if isinstance(one, str) else json.dumps(one) for key, one in fields.items()}
    said = [f"<lvar answer.{key} v{n}>{one}</lvar>" for n, (key, one) in enumerate(values.items())]
    names = ", ".join(f"v{n}" for n in range(len(fields)))
    return [
        f"OUT{{answer: {{{literal}}}}}",
        "\n".join([*said, f"OUT{{answer: [{names}]}}"]),
        f"<lvar a>{json.dumps(fields)}</lvar>\nOUT{{answer: [a]}}",
    ]


async def operated(form, *texts):
    branch = TestBranch.from_responses([{"type": "text", "content": text} for text in texts])
    got = await branch.operate(instruction="go", response_format=form)
    return got, TestBranch.calls(branch)


@pytest.mark.parametrize("way", range(3), ids=["literal", "by_field", "whole"])
async def test_the_keys_of_an_output_are_read_as_those_of_json(way):
    right = in_out(name="x", can_ship=True)[way]
    for key in ("can_shp", "cannot_ship"):
        got, calls = await operated(Ship, in_out(name="x", **{key: True})[way], right)
        assert got == Ship(name="x", can_ship=True) and len(calls) == 2
        assert f"{key!r} is the name of no field" in str(calls[1].payload)
    for key in ("canShip", "CAN_SHIP", "canship"):
        got, calls = await operated(Ship, in_out(name="x", **{key: True})[way])
        assert got == Ship(name="x", can_ship=True) and len(calls) == 1
    got, calls = await operated(Ship, in_out(name="x", color="red")[way])
    assert got == Ship(name="x") and len(calls) == 1


async def test_a_key_the_class_reads_or_keeps_is_not_taken_for_another():
    class Read(BaseModel):
        price: int = Field(0, validation_alias=AliasChoices("cost", "costs"))
        deep: int = Field(0, validation_alias=AliasPath("deeper", "one"))
        minPrice: int = 0
        min_price: int = 0

    got, _ = await operated(Read, "OUT{read: {costs: 3, deeper: {one: 4}, min_price: 5}}")
    assert (got.price, got.deep, got.minPrice, got.min_price) == (3, 4, 0, 5)
    form = create_model("Open", __config__={"extra": "allow"}, note=(str, ""))
    got, calls = await operated(form, 'OUT{open: {notes: "fragile"}}')
    assert got.notes == "fragile" and len(calls) == 1
    got, _ = await operated(RootModel[dict[str, int]], "OUT{root_model_dict_str_int: {Root: 1}}")
    assert got.root == {"Root": 1}


@pytest.mark.parametrize(
    "way", [json.dumps, *(lambda f, n=n: in_out(**f)[n] for n in range(3))], ids=["json", *"012"]
)
async def test_two_keys_of_one_field_are_told_and_the_exact_one_counts(way):
    right = way({"can_ship": True})
    got, calls = await operated(Ship, way({"CAN_SHIP": True, "canShip": False}), right)
    assert got.can_ship is True and len(calls) == 2
    assert "'CAN_SHIP' and 'canShip' are both 'can_ship'" in str(calls[1].payload)
    for fields in ({"can_ship": True, "canShip": False}, {"canShip": False, "can_ship": True}):
        got, calls = await operated(Ship, way(fields))
        assert got.can_ship is True and len(calls) == 1


EACH_WAY = pytest.mark.parametrize(
    "way", [json.dumps, *(lambda f, n=n: in_out(**f)[n] for n in range(3))], ids=["json", *"012"]
)


@pytest.mark.parametrize("name", ["operate", "communicate", "ReAct"])
@pytest.mark.parametrize("wrong", [{"heading": "x"}, {"result": {"name": "x"}}])
async def test_an_object_of_defaults_is_not_what_the_model_said(name, wrong):
    before = [{"analysis": "Look.", "extension_needed": False}] if name == "ReAct" else []
    branch = a_branch(*before, wrong, {"name": "x"})
    assert await ask(branch, name, Ship) == Ship(name="x")
    (key,) = wrong
    told = str(TestBranch.calls(branch)[-1].payload)
    assert f"{key!r} is the name of no field. The fields are 'name', 'can_ship', 'note'" in told


@EACH_WAY
async def test_keys_that_are_no_fields_are_told_in_each_way_of_writing_an_answer(way):
    got, calls = await operated(Ship, way({"color": "red"}), way({"name": "x"}))
    assert got == Ship(name="x") and len(calls) == 2
    got, calls = await operated({"verdict": "good or bad"}, way({"color": 1}), way({"verdict": 2}))
    assert got == {"verdict": 2} and len(calls) == 2


@EACH_WAY
async def test_a_key_that_may_be_either_of_two_fields_is_told(way):
    class Two(BaseModel):
        user_id: int = 0
        userid: int = 0

    right = {"user_id": 1, "userid": 2}
    for fields in ({"UserId": 3}, {"user_id": 1, "UserId": 3}):
        got, calls = await operated(Two, way(fields), way(right))
        assert got.model_dump() == right and len(calls) == 2
        assert "'UserId' may be 'user_id' or 'userid'" in str(calls[1].payload)
    got, calls = await operated(Two, way({**right, "UserId": 3}))
    assert got.model_dump() == right and len(calls) == 1


async def test_a_key_that_may_be_either_of_two_keys_of_a_dict_is_told():
    right = {"user_id": 1, "userid": 2}
    got, calls = await operated(
        dict.fromkeys(right), '{"UserId": 3, "userid": 2}', json.dumps(right)
    )
    assert got == right and "'UserId' may be" in str(calls[1].payload)


@EACH_WAY
async def test_a_field_read_from_inside_a_key_goes_by_that_key(way):
    class Inside(BaseModel):
        one: int = Field(0, validation_alias=AliasPath("deeper", "one"))
        two: int = Field(0, validation_alias=AliasPath("deeper", "two"))

    right = {"deeper": {"one": 4, "two": 5}}
    for key in ("deeper", "Deeper"):
        got, calls = await operated(Inside, way({key: right["deeper"]}))
        assert (got.one, got.two, len(calls)) == (4, 5, 1)
    got, calls = await operated(Inside, way({"deper": right["deeper"]}), way(right))
    assert (got.one, got.two, len(calls)) == (4, 5, 2)
    assert "there is no 'deeper'" in str(calls[1].payload)


class Cost(BaseModel):
    price: int = Field(validation_alias=AliasChoices("cost", "unit cost"))
    can_ship: bool = Field(False, alias="ships")


@pytest.mark.parametrize(
    "way", [json.dumps, lambda fields: in_out(**fields)[0]], ids=["json", "out"]
)
async def test_a_field_with_an_alias_goes_by_its_alias(way):
    for price in ("cost", "Cost", "unit cost", "Unit_Cost"):
        fields = {price: 3, "Ships": True}
        got, calls = await operated(Cost, way(fields))
        assert (got.price, got.can_ship, len(calls)) == (3, True, 1)
    right = {"cost": 3, "ships": True}
    got, calls = await operated(Cost, way({"cost": 3, "shps": True}), way(right))
    assert (got.can_ship, len(calls)) == (True, 2)
    assert "there is no 'ships'" in str(calls[1].payload)


async def test_parse_reads_a_class_by_its_aliases():
    branch = a_branch()
    for fields in ({"unit cost": 3, "ships": True}, {"Cost": 3, "Ships": True}):
        got = await branch.parse(json.dumps(fields), response_format=Cost)
        assert (got.price, got.can_ship) == (3, True)
    assert TestBranch.calls(branch) == []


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
    letters = [
        c for c in map(chr, range(sys.maxunicode + 1)) if c != c.upper() and len(c.upper()) == 1
    ]
    assert len(letters) > 1000
    assert [c for c in letters if not _same_words(c, c.upper())] == []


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


@pytest.mark.parametrize("text", ["no JSON in here", "5", "[1]", "", '{"other": 1}'])
async def test_an_answer_without_the_fields_asked_for_gives_none_of_them(text):
    branch = Branch(chat_model=lambda messages: text)
    fields = {"name": None}
    found = await branch.communicate(
        "go", request_fields=fields, fuzzy_match_kwargs={"handle_unmatched": "remove"}
    )
    assert found == {}


class Size(BaseModel):
    a: int = 1


@pytest.mark.parametrize("form", [Quote, Size, ["a"]], ids=["required", "default", "keys"])
@pytest.mark.parametrize("text", ["[1]", '["a"]', "[[1]]"])
async def test_a_list_without_an_object_is_no_answer(form, text):
    """A class whose fields all have defaults took it for an object without keys."""
    seen = []

    def model(messages):
        seen.append(messages[-1].content)
        return text

    with pytest.raises(ExtractionError, match="where an object with the fields is wanted"):
        await Branch(chat_model=model).communicate("Go.", response_format=form)
    assert "where an object with the fields is wanted" in seen[-1]
