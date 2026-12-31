# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A keyword an operation does not declare is an option of its requests, whatever its name is."""

import pytest
from pydantic import BaseModel

from lionagi import Branch
from lionagi.testing import TestBranch

ROUND = '{"analysis": "a", "extension_needed": false}'
ANSWER = '{"answer": "done"}'


class Answer(BaseModel):
    answer: str


def a_branch(*replies, **given):
    return TestBranch.from_responses([{"type": "text", "content": one} for one in replies], **given)


def payloads(branch):
    return [call.payload for call in TestBranch.calls(branch)]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("clear_messages", True),
        ("reason", True),
        ("invoke_actions", False),
        ("skip_validation", True),
        ("plain_content", "other"),
        ("chat_model", "other"),
        ("parse_model", "other"),
        ("branch", "other"),
        ("options", "other"),
    ],
)
async def test_a_keyword_of_operate_given_to_react_is_an_option(name, value):
    ran = []

    def note(x: int = 0) -> int:
        ran.append(x)
        return x

    branch = a_branch("kept", "<lact c1>note(x=1)</lact>", ROUND, ANSWER, tools=[note])
    await branch.chat_and_record("remember me")
    assert await branch.ReAct(instruction="go", **{name: value}) == "done"
    assert ran == [1]
    assert branch.messages[0].content.instruction == "remember me"
    _, *asked = payloads(branch)
    assert len(asked) == 3
    assert all(one[name] == value for one in asked)


async def test_operate_sends_plain_content_as_an_option_and_keeps_the_instruction():
    branch = a_branch(ANSWER)
    await branch.operate(instruction="summarise", plain_content="other", response_format=Answer)
    [asked] = payloads(branch)
    assert asked["plain_content"] == "other"
    assert "summarise" in str(asked["messages"]) and "other" not in str(asked["messages"])


async def test_the_answer_of_react_may_have_options_of_its_own_or_none():
    for own, seen in (({"seed": 2}, 2), ({}, None), (None, None)):
        branch = a_branch(ROUND, ANSWER)
        said = await branch.ReAct(instruction="go", seed=1, response_kwargs={"imodel_kw": own})
        assert said == "done"
        assert [one.get("seed") for one in payloads(branch)] == [1, seen]


async def test_operate_takes_a_strategy_of_none_for_the_usual_one():
    def note(x: int = 0) -> int:
        return x

    branch = a_branch(ANSWER, tools=[note])
    got = await branch.operate(
        instruction="go", actions=True, action_strategy=None, response_format=Answer
    )
    assert got.answer == "done"


async def test_run_asks_the_model_it_is_given_though_that_is_falsy():
    class Quiet:
        def __bool__(self):
            return False

        async def __call__(self, messages):
            return "the one given"

    async def own(messages):
        return "the one of the Branch"

    said = [one async for one in Branch(chat_model=own).run("hi", chat_model=Quiet())]
    assert said[-1].response == "the one given"
