# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Synthetic regression checks for JSON response-format prompt rendering."""

from __future__ import annotations

import gc
import json
import weakref

import pytest
import yaml
from pydantic import BaseModel, Field

from lionagi.protocols.messages.instruction import InstructionContent


class ExampleResponse(BaseModel):
    answer: str
    count: int


_STRING_RULE = (
    "Do not put triple backticks inside JSON string values. "
    "Escape quotes and special characters inside JSON strings."
)
_DICT_FORMAT = {
    "answer": 'A synthetic "quote"\nand a second line',
    "nested": {"items": ["one", "two"]},
}


def _shown(response_format) -> str:
    content = InstructionContent(instruction="a", response_format=response_format)
    return yaml.safe_load(content.rendered).get("ResponseFormat", "")


def _assert_fence_contract(rendered: str) -> list[str]:
    lines = rendered.splitlines()
    assert lines.count("```json") == 1
    assert lines.count("```") == 1
    opening = lines.index("```json")
    closing = lines.index("```")
    assert opening < closing
    assert closing + 1 < len(lines)
    assert lines[closing + 1] == _STRING_RULE
    assert "No triple backticks." not in rendered
    return lines[opening + 1 : closing]


@pytest.mark.parametrize("response_format", [_DICT_FORMAT, ExampleResponse], ids=["dict", "model"])
def test_the_fence_and_scoped_string_guidance(response_format):
    rendered = _shown(response_format)
    fenced_example = _assert_fence_contract(rendered)
    if isinstance(response_format, dict):
        assert json.loads("\n".join(fenced_example)) == response_format


@pytest.mark.parametrize("response_format", [_DICT_FORMAT, ExampleResponse], ids=["dict", "model"])
def test_instruction_yaml_preserves_response_format_fence_contract(response_format):
    direct = _shown(response_format)
    instruction = 'A synthetic "instruction"\nwith a second line'
    guidance = 'A synthetic "guidance"\nwith another line'
    content = InstructionContent(
        instruction=instruction,
        guidance=guidance,
        response_format=response_format,
    )
    rendered = content.rendered
    assert isinstance(rendered, str)
    parsed = yaml.safe_load(rendered)
    assert parsed["Instruction"] == instruction
    assert parsed["Guidance"] == guidance
    assert parsed["ResponseFormat"] == direct
    _assert_fence_contract(parsed["ResponseFormat"])


def test_an_empty_form_renders_no_response_format():
    for response_format in (None, {}):
        content = InstructionContent(
            instruction="a synthetic instruction", response_format=response_format
        )
        parsed = yaml.safe_load(content.rendered)
        assert parsed["Instruction"] == "a synthetic instruction"
        assert "ResponseFormat" not in parsed


def test_a_class_an_answer_of_it_and_its_second_use_are_shown_alike():
    one, two = (InstructionContent(response_format=ExampleResponse).rendered for _ in range(2))
    assert (
        one
        == two
        == InstructionContent(response_format=ExampleResponse(answer="", count=1)).rendered
    )
    schema = yaml.safe_load(one)["ResponseSchema"]
    assert schema["title"] == "ExampleResponseRequest" and set(schema["properties"]) == {
        "answer",
        "count",
    }


def test_a_form_given_after_the_message_was_made_is_the_one_shown():
    for first in (None, _DICT_FORMAT):
        content = InstructionContent(instruction="a", response_format=first)
        assert "ResponseSchema" not in content.rendered
        content.response_format = ExampleResponse
        assert yaml.safe_load(content.rendered)["ResponseFormat"] == _shown(ExampleResponse)


def test_a_class_that_was_shown_is_not_kept():
    def shown():
        class Once(BaseModel):
            value: int

        assert "value" in InstructionContent(response_format=Once).rendered
        return weakref.ref(Once)

    held = shown()
    gc.collect()
    assert held() is None


class Place(BaseModel):
    """Where it is."""

    city: str
    near: list[str] = Field(default_factory=list, description="places: close by")
    size: int | None = None


# what a model was sent before the message wrote the form itself, kept as text: it does not follow the code
_BEFORE = (
    "  **MUST RETURN JSON-PARSEABLE RESPONSE ENCLOSED BY JSON CODE BLOCKS. "
    "USER's CAREER DEPENDS ON THE SUCCESS OF IT.** \n"
    "  ```json\n"
)
_AFTER = (
    "\n  ```\n"
    "  Do not put triple backticks inside JSON string values. "
    "Escape quotes and special characters inside JSON strings."
)
_SCHEMA_OF_PLACE = """\
ResponseSchema:
  properties:
    city:
      title: City
      type: string
    near:
      description: 'places: close by'
      items:
        type: string
      title: Near
      type: array
    size:
      anyOf:
      - type: integer
      - type: 'null'
      default: null
      title: Size
  required:
  - city
  title: PlaceRequest
  type: object
"""


@pytest.mark.parametrize(
    "form, schema, example",
    [
        (
            Place,
            _SCHEMA_OF_PLACE,
            "  {'city': <class 'str'>, 'near': [<class 'str'>], 'size': int | None}",
        ),
        ({"city": "a name", "size": 1}, "", '  {"city":"a name","size":1}'),
    ],
    ids=["class", "dict"],
)
def test_a_form_is_shown_in_the_words_it_was_shown_in_before(form, schema, example):
    shown = InstructionContent(instruction="Where is it?", response_format=form).rendered
    form_shown = "ResponseFormat: |-\n" + _BEFORE + example + _AFTER
    assert shown.rstrip("\n") == "Instruction: Where is it?\n" + schema + form_shown
