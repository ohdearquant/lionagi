# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
from typing import Literal

import pytest
from pydantic import BaseModel

from lionagi.conversation.message import Instruction, InstructionContent, MessageRole


class _Person(BaseModel):
    name: str
    age: int = 3


class _Team(BaseModel):
    lead: _Person


def test_content_is_given_as_an_object_a_dict_or_nothing():
    given = InstructionContent(instruction="add", guidance="be exact", prompt_context=["one"])
    assert Instruction(content=given).content is given
    made = Instruction(content={"instruction": "add", "guidance": "be exact", "context": ["one"]})
    assert made.content == given
    assert made.role is given.role is MessageRole.USER
    empty = Instruction(content=None).content
    assert empty == InstructionContent() == InstructionContent.from_dict({})
    assert empty.to_dict() == {} and empty.rendered == "{}"
    assert (empty.prompt_context, empty.tool_schemas, empty.images) == ([], [], [])
    with pytest.raises(TypeError, match="content must be dict or InstructionContent"):
        Instruction(content="add")
    with pytest.raises(AttributeError):
        given.unknown = 1


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ({"context": "one"}, {"prompt_context": ["one"]}),
        ({"context": {"a": 1}}, {"prompt_context": [{"a": 1}]}),
        ({"context": None, "prompt_context": ["not read"]}, {}),
        ({"prompt_context": ["one", 2]}, {"prompt_context": ["one", 2]}),
        ({"tool_schemas": {"name": "t"}}, {"tool_schemas": [{"name": "t"}]}),
        ({"tool_schemas": {"tools": [{"name": "t"}]}}, {"tool_schemas": [{"name": "t"}]}),
        ({"images": "abc"}, {"images": ["abc"], "image_detail": "auto"}),
        ({"images": ["abc"], "image_detail": "low"}, {"images": ["abc"], "image_detail": "low"}),
        ({"response_format": {"a": 1}}, {"response_format": {"a": 1}}),
        ({"response_format": _Person}, {}),  # a class is no data, and is not written
        ({"instruction": "", "guidance": None}, {}),
    ],
)
def test_what_is_read_from_a_dict(given, kept):
    content = InstructionContent.from_dict(given)
    assert content.to_dict() == kept
    assert InstructionContent.from_dict(kept).to_dict() == kept


@pytest.mark.parametrize("form", ["text", int, [1]])
def test_what_is_no_form_to_answer_in_is_refused(form):
    with pytest.raises(ValueError, match="a Pydantic model or a dict, not"):
        InstructionContent.from_dict({"response_format": form})


def test_an_instruction_may_be_no_or_zero():
    for given, text in ((0, "Instruction: 0"), (False, "Instruction: false")):
        assert Instruction(content={"instruction": given}).rendered == text


@pytest.mark.parametrize("form", [_Person, _Person(name="a"), {"a": 1}])
def test_an_update_and_a_clone_keep_the_form_to_answer_in(form):
    sent = Instruction(content={"instruction": "add", "context": ["one"], "response_format": form})
    sent.update(guidance="be exact", context="two")
    assert sent.content == InstructionContent(
        instruction="add", guidance="be exact", prompt_context=["two"], response_format=form
    )
    clone = sent.clone()
    assert clone.content == sent.content and clone.rendered == sent.rendered
    clone.content.prompt_context.append("three")
    assert sent.content.prompt_context == ["two"]


def test_the_text_has_a_part_for_each_field_in_order():
    content = InstructionContent(
        tool_schemas=[{"name": "t"}],
        prompt_context=["one", {"a": {"b": [1]}}],
        instruction="add",
        guidance="be exact",
    )
    text = (
        "Guidance: be exact\nInstruction: add\n"
        "Context:\n- one\n- a:\n    b:\n    - 1\nTools:\n- name: t"
    )
    assert content.rendered == text
    assert Instruction(content=content).chat_msg == {"role": "user", "content": text}
    assert content.with_updates(plain_content="only this").rendered == "only this"


def test_what_is_empty_inside_a_part_is_shown():
    def shown(context, **given):
        return Instruction(
            content={"instruction": "any errors?", "context": context, **given}
        ).rendered

    asked = "Instruction: any errors?"
    found = {"errors": [], "note": "", "owner": None, "more": {}, "n": 0}
    text = "- errors: []\n  note: ''\n  owner: null\n  more: {}\n  n: 0"
    assert shown(found) == f"{asked}\nContext:\n{text}"
    rows = [{"a": 1, "b": None}, {"a": None, "b": 2}, {}, None]
    text = "- a: 1\n  b: null\n- a: null\n  b: 2\n- {}\n- null"
    assert shown(rows) == f"{asked}\nContext:\n{text}"
    for number in (0, False):
        assert shown(number) == f"{asked}\nContext:\n- {str(number).lower()}"
    # a part that holds nothing else says nothing
    for nothing in (None, [], {}, "", " \n", (), [None, {}, ""]):
        assert shown(nothing, guidance=" ", tool_schemas=[]) == asked


def test_the_schema_of_a_class_keeps_its_empty_choices():
    class _Answer(BaseModel):
        kind: Literal["a", "", None] = None

    text = InstructionContent(response_format=_Answer).rendered
    assert "default: null\n      enum:\n      - a\n      - ''\n      - null\n" in text


def test_a_class_to_answer_with_is_shown_as_its_schema_and_an_example():
    content = InstructionContent(instruction="add", response_format=_Team)
    text = content.rendered
    assert text.startswith("Instruction: add\nResponseSchema:\n")
    assert "title: _TeamRequest" in text and "_Person:" in text
    assert "{'lead': {'name': <class 'str'>, 'age': <class 'int'>}}" in text
    example = _Team(lead=_Person(name="a"))
    assert content.with_updates(response_format=example).rendered == text


def test_a_dict_to_answer_with_is_shown_as_it_is():
    text = InstructionContent(instruction="add", response_format={"a": [1]}).rendered
    assert "ResponseSchema" not in text
    assert '```json\n  {"a":[1]}\n  ```' in text
    assert InstructionContent(instruction="add", response_format={}).rendered == "Instruction: add"
    odd = {(1, 2): "JSON has no such key"}
    assert str(odd) in InstructionContent(response_format=odd).rendered


def test_with_updates_keeps_what_it_is_not_given():
    first = InstructionContent(
        instruction="add", tool_schemas=[{"name": "t"}], response_format=_Person
    )
    second = first.with_updates(instruction="sort")
    assert (second.instruction, first.instruction) == ("sort", "add")
    assert second.response_format is _Person and second.tool_schemas == first.tool_schemas
    assert second.with_updates(response_format=None).response_format is None


def test_an_instruction_is_read_back_from_what_it_writes():
    sent = Instruction(
        content={"instruction": "add", "context": Path("/x"), "response_format": _Person},
        sender="user",
        recipient="assistant",
    )
    written = sent.to_dict(mode="json")
    assert written["content"] == {"instruction": "add", "prompt_context": ["/x"]}
    assert sent.content.to_dict(mode="json") == written["content"]
    assert sent.content.to_dict()["prompt_context"] == [Path("/x")]
    read = Instruction.from_dict(written)
    assert read.id == sent.id and read.to_dict(mode="json") == written
