# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The actions a text asks for, and a list of the forms."""

import pytest
from pydantic import BaseModel

from lionagi.operations import fields
from lionagi.operations._forms import _listed
from lionagi.operations.fields import (
    ActionRequestModel,
    ActionResponseModel,
    Reason,
)


class Asked(BaseModel):
    function: str = "f"
    arguments: dict = {"n": 1}


@pytest.mark.parametrize(
    "said",
    [
        '{"function": "f", "arguments": {"n": 1}}',
        '```python\n{"function": "f", "arguments": {"n": 1}}\n```',
        {"function": "f", "arguments": {"n": 1}},
        {"function": "f", "arguments": '{"n": 1}'},
        {"function": {"name": "f"}, "arguments": {"n": 1}},
        {"action_function": "f", "action_arguments": {"n": 1}},
        {"recipient_name": "f", "parameters": {"n": 1}},
        Asked(),
    ],
    ids=["text", "python", "dict", "as text", "nested", "action_", "recipient_", "model"],
)
def test_an_action_is_read_in_each_way_a_model_writes_it(said):
    assert ActionRequestModel.create(said) == [ActionRequestModel(function="f", arguments={"n": 1})]


def test_each_block_of_a_text_is_an_action():
    block = '```json\n{{"function": "{}", "arguments": {{"n": 1}}}}\n```'
    made = ActionRequestModel.create(f"{block.format('f')}\nand\n{block.format('g')}")
    assert [one.function for one in made] == ["f", "g"]


@pytest.mark.parametrize(
    "said",
    [
        "only words",
        '{"function": "f"}',
        {"arguments": {"n": 1}},
        {"function": "f", "arguments": {}},
        {"function": "f", "arguments": "words"},
        {},
        None,
    ],
    ids=str,
)
def test_what_asks_for_no_action_gives_none(said):
    assert ActionRequestModel.create(said) == []


@pytest.mark.parametrize(
    ("form", "one", "other"),
    [
        (
            ActionRequestModel,
            {"function": "f", "arguments": {"n": 1}},
            {"function": "f", "arguments": {"n": 2}},
        ),
        (
            ActionResponseModel,
            {"function": "f", "output": {"n": 1}},
            {"function": "f", "output": {"n": 2}},
        ),
        (Reason, {"title": "same"}, {"title": "different"}),
    ],
)
def test_a_list_of_the_forms_keeps_the_first_of_those_that_are_equal(form, one, other):
    first, same, distinct = form(**one), form(**one), form(**other)
    listed = _listed([first, same, distinct])
    assert listed == [first, distinct]
    assert listed[0] is first


def test_what_the_module_offers():
    assert {*fields.__all__} == {
        "ActionRequestModel",
        "ActionResponseModel",
        "Reason",
    }
