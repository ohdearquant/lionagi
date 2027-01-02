# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A text read into a form, and why one is not: it holds no JSON, or the form refuses the JSON it holds."""

import copy
import enum
import json
import pickle
import typing

import pytest
from pydantic import BaseModel, Field, RootModel, create_model

from lionagi import Branch
from lionagi.operations._forms import in_form
from lionagi.operations.types import ExtractionError, SchemaRejectedError, UnparsedResponse


class Course(BaseModel):
    name: str
    credits: int


class Transcript(BaseModel):
    student: str
    courses: list[Course]


class Settings(BaseModel):
    """One field to answer, and others that have a default."""

    name: str
    note: str | None
    retries: int = 3
    tags: list[str] = Field(default_factory=lambda: ["none"])
    level: str | None = "low"


class AllDefaults(BaseModel):
    retries: int = 3
    level: str = "low"


FITS = """Here is the transcript from the image:

```json
{"student": "A. Rivera", "courses": [{"name": "Algebra", "credits": 4}, {"name": "Physics", "credits": 3}]}
```"""
REFUSED = FITS.replace('"Physics"', "null")
NO_JSON = "I'm sorry, I can't read that image clearly enough to extract a transcript."


# --- one text ----------------------------------------------------------------------------------------


def test_the_json_in_a_text_is_read_and_what_the_form_refuses_is_named():
    assert [course.name for course in in_form(FITS, Transcript).courses] == ["Algebra", "Physics"]
    with pytest.raises(SchemaRejectedError) as refused:
        in_form(REFUSED, Transcript)
    (wrong,) = refused.value.validation_error.errors()
    assert (wrong["loc"], wrong["type"]) == (("courses", 1, "name"), "string_type")


def test_a_field_the_reply_leaves_out_keeps_its_default():
    got = in_form('{"name": "a"}', Settings, True)
    assert (got.note, got.retries, got.tags, got.level) == (None, 3, ["none"], "low")


@pytest.mark.parametrize(
    "text, form",
    [
        ('{"note": "x"}', Settings),  # name has no default
        ('{"name": "a", "retries": null}', Settings),  # said to be null, not left out
        ('{"error": "I cannot"}', AllDefaults),  # an answer to something else
    ],
)
def test_a_default_does_not_make_an_answer_of_another_reply(text, form):
    with pytest.raises(SchemaRejectedError):
        in_form(text, form, True)


def test_a_value_named_to_fill_with_is_used():
    params = {"handle_unmatched": "force", "fill_value": "9", "fill_mapping": {"level": "high"}}
    got = in_form('{"name": "a", "tags": []}', Settings, params)
    assert (got.note, got.retries, got.level) == ("9", 9, "high")
    got = in_form('{"name": "a"}', Settings, {**params, "fill_value": None})
    assert (got.retries, got.level) == (3, "high")


def test_the_keys_of_a_dict_are_filled_and_may_be_matched_by_likeness():
    assert in_form('{"a": 1}', {"a": int, "b": int}, True) == {"a": 1, "b": None}
    params = {"similarity_threshold": 0.6, "handle_unmatched": "ignore"}
    assert in_form('{"nam": "Charlie"}', {"name": str}, params) == {"name": "Charlie"}


@pytest.mark.parametrize("key", ["Course", "course", "COURSE"])
def test_the_name_of_the_class_may_stand_around_its_fields(key):
    one = {"name": "Algebra", "credits": 4}
    assert in_form(json.dumps({key: one}), Course, True) == Course(**one)
    own = create_model("Name", name=(dict, ...))  # here it is a field
    assert in_form(json.dumps({"name": one}), own, True).name == one


@pytest.mark.parametrize("extra", ["allow", "forbid", "ignore"])
def test_the_class_says_what_becomes_of_a_key_that_is_no_field(extra):
    form = create_model("Form", __config__={"extra": extra}, name=(str, ...))
    text = '{"Name": "a", "color": "red"}'
    if extra == "forbid":
        with pytest.raises(SchemaRejectedError, match="color"):
            in_form(text, form, True)
    else:
        left = {"color": "red"} if extra == "allow" else {}
        assert in_form(text, form, True).model_dump() == {"name": "a", **left}


# --- two answers, and answers that are no object -----------------------------------------------------


def blocks(*values):
    return "\nor\n".join(f"```json\n{json.dumps(value)}\n```" for value in values)


class Names(RootModel[list[str]]):
    pass


class Score(RootModel[int]):
    pass


class Counts(RootModel[dict[str, int]]):
    pass


class Options(RootModel[dict[str, typing.Any]]):
    pass


DRAFT, FINAL = {"name": "draft", "credits": 1}, {"name": "final", "credits": 2}


@pytest.mark.parametrize(
    ("form", "text"),
    [
        (Course, blocks(DRAFT, FINAL)),
        (Course, json.dumps([DRAFT, FINAL])),
        (["name", "credits"], blocks(DRAFT, FINAL)),
        (Names, blocks(["a"], ["b"])),
    ],
)
async def test_of_two_answers_that_differ_none_is_taken(form, text):
    with pytest.raises(ExtractionError, match="holds 2 answers where one is wanted"):
        in_form(text, form, True)
    right = json.dumps(["b"] if form is Names else FINAL)
    said = iter([text, right])
    got = await Branch(chat_model=lambda _: next(said)).communicate("go", response_format=form)
    assert got == in_form(right, form, True) and next(said, None) is None


def test_the_one_that_fits_is_taken_and_so_is_one_that_is_said_twice():
    shape = {"name": "its name", "credits": "a number"}
    for text in (blocks(shape, FINAL), blocks(FINAL, shape), blocks(FINAL, FINAL)):
        assert in_form(text, Course, True) == Course(**FINAL)
    with pytest.raises(SchemaRejectedError, match="credits"):
        in_form(blocks(shape, shape), Course, True)


@pytest.mark.parametrize(
    ("want", "texts"),
    [
        (
            Names(["a", "b"]),
            [
                '["a", "b"]',
                blocks(["a", "b"]),
                '{"root": ["a", "b"]}',
                '{"Names": ["a", "b"]}',
                'OUT{names: ["a", "b"]}',
                'OUT{names: {root: ["a", "b"]}}',
                '<lvar v>["a", "b"]</lvar>\nOUT{names: [v]}',
                '<lvar names.root v>["a", "b"]</lvar>\nOUT{names: [v]}',
                "<lvar v>a</lvar><lvar w>b</lvar>\nOUT{names: [v, w]}",
            ],
        ),
        (Names(["a"]), ['["a"]', "<lvar v>a</lvar>\nOUT{names: [v]}"]),
        (Names([]), ["[]", "OUT{names: []}"]),
        (Score(5), ["5", '{"score": 5}', "OUT{score: 5}", "<lvar v>5</lvar>\nOUT{score: [v]}"]),
        (Counts({"x": 1}), ['{"x": 1}', '{"counts": {"x": 1}}', "OUT{counts: {x: 1}}"]),
        (Counts({"root": 1}), ['{"root": 1}', "OUT{counts: {root: 1}}"]),
        (Counts({"counts": 1}), ['{"counts": 1}']),
        (Options({"options": 1}), ['{"options": 1}', '{"Options": {"options": 1}}']),
        (
            Options({"x": {"y": 1}}),
            [
                '{"x": {"y": 1}}',
                '{"options": {"x": {"y": 1}}}',
                '{"Options": {"x": {"y": 1}}}',
                '{"root": {"x": {"y": 1}}}',
            ],
        ),
    ],
    ids=repr,
)
async def test_an_answer_that_is_no_object_is_read(want, texts):
    for text in texts:
        branch, sent = _branch(text)
        got = await branch.operate(instruction="go", response_format=type(want))
        assert (got, len(sent)) == (want, 1), text
        assert await branch.parse(text, response_format=type(want)) == want, text


async def test_an_answer_that_a_root_model_refuses_is_told():
    branch, sent = _branch('{"heading": ["a"]}')
    got = await branch.operate(instruction="go", response_format=Names)
    assert type(got) is UnparsedResponse and len(sent) == 5
    assert "should be a valid list" in sent[1]


@pytest.mark.parametrize(
    "form", [int, list[str], enum.Enum("Color", "RED"), typing.Literal["a"], [Course], "name", 5]
)
async def test_what_cannot_be_a_form_is_refused_before_the_model_is_asked(form):
    branch, sent = _branch("5")
    for call in (
        branch.operate(instruction="go", response_format=form),
        branch.communicate("go", response_format=form),
        branch.ReAct(instruction="go", response_format=form),
        branch.parse("5", response_format=form),
    ):
        with pytest.raises(TypeError, match="response_format takes a pydantic class"):
            await call
    assert sent == []


# --- Branch.parse ------------------------------------------------------------------------------------


def _branch(reply=None):
    """A Branch whose model always gives this, and the list of what the model was sent."""
    sent = []

    def model(view):
        sent.append("\n".join(message.content for message in view[1:]))
        return reply

    return Branch(chat_model=model), sent


async def test_a_model_that_repeats_what_is_refused_is_told_why_each_time():
    branch, sent = _branch(REFUSED)
    got = await branch.parse(REFUSED, response_format=Transcript, max_retries=3)
    assert len(sent) == len({*sent}) == 4  # as in 1.x: the first request, and three more
    assert all("courses.1.name" in one for one in sent)

    assert type(got) is UnparsedResponse and got == REFUSED
    assert got.failure_kind == "validation" and "courses.1.name" in got.reason
    assert got.validation_error.errors()[0]["loc"] == ("courses", 1, "name")

    with pytest.raises(SchemaRejectedError, match="courses.1.name") as refused:
        await branch.parse(REFUSED, response_format=Transcript, handle_validation="raise")
    assert refused.value.validation_error is not None
    how = {"response_format": Transcript, "handle_validation": "return_none"}
    assert await branch.parse(REFUSED, **how) is None


@pytest.mark.parametrize(("retries", "asked"), [(0, 1), (1, 2), (None, 4)])
async def test_the_model_is_asked_once_and_again_as_often_as_the_program_says(retries, asked):
    branch, sent = _branch(REFUSED)
    await branch.parse(REFUSED, response_format=Transcript, max_retries=retries)
    assert len(sent) == asked


async def test_a_text_without_json_is_an_extraction_failure():
    got = await _branch(NO_JSON)[0].parse(NO_JSON, response_format=Transcript)
    assert type(got) is UnparsedResponse and got == NO_JSON
    assert got.failure_kind == "extraction" and got.reason and got.validation_error is None


@pytest.mark.parametrize("text", ["", "  \n\t"])
@pytest.mark.parametrize("fuzzy", [True, False])
async def test_no_model_is_asked_about_an_empty_text(text, fuzzy):
    """Without the matching of keys an empty text reads as a value that the form refuses. It is still no JSON."""
    branch, sent = _branch()
    how = {"response_format": Course, "fuzzy_match": fuzzy}
    got = await branch.parse(text, **how)
    assert type(got) is UnparsedResponse and got == text
    assert (got.failure_kind, got.validation_error) == ("extraction", None)
    assert "no text to parse" in got.reason
    with pytest.raises(ExtractionError, match="no text to parse"):
        await branch.parse(text, handle_validation="raise", **how)
    assert sent == []


# --- the text it gives back --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "again",
    [lambda one: one, copy.copy, copy.deepcopy, lambda one: pickle.loads(pickle.dumps(one))],
)
def test_an_unparsed_response_is_the_text_and_keeps_why_when_it_is_copied(again):
    with pytest.raises(SchemaRejectedError) as refused:
        in_form('{"name": null, "credits": 3}', Course)
    error = refused.value.validation_error
    one = again(
        UnparsedResponse("a text", failure_kind="validation", validation_error=error, reason="why")
    )
    assert type(one) is UnparsedResponse
    assert (one.failure_kind, one.reason) == ("validation", "why")
    assert str(one.validation_error) == str(error)
    assert one == "a text" and hash(one) == hash("a text")
    assert (f"{one}", json.dumps(one)) == ("a text", '"a text"')
