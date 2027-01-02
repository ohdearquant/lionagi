# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What `ReAct` and `ReActStream` do with the arguments they declare."""

import inspect
from copy import copy

import pytest

from lionagi import Branch
from lionagi.conversation.message import Instruction
from lionagi.operations import react
from lionagi.testing import TestBranch

ROUND = '{"analysis": "a", "extension_needed": false}'
ANSWER = '{"answer": "done"}'


def a_branch():
    return TestBranch.from_responses([{"type": "text", "content": one} for one in (ROUND, ANSWER)])


async def test_the_task_is_what_the_model_is_asked():
    given = dict(instruction="count the ships", guidance="be exact", context={"port": "Oslo"})
    branch = a_branch()
    assert await branch.ReAct(**given) == "done"
    first, last = (str(call.payload["messages"]) for call in TestBranch.calls(branch))
    assert "count the ships" in first and "be exact" in first and "Oslo" in first
    assert "count the ships" in last

    branch = a_branch()
    said = [one async for one in branch.ReActStream(**given)]
    assert said[-1].answer == "done"
    assert "count the ships" in branch.messages[0].content.instruction


@pytest.mark.parametrize(
    "task",
    [
        {"instruction": "count the ships", "guidance": "be exact"},
        Instruction(content={"instruction": "count the ships"}),
    ],
    ids=["dict", "message"],
)
async def test_a_task_in_one_object_is_refused_before_a_model_is_asked(task):
    branch = a_branch()
    with pytest.raises(TypeError, match="instruction=, guidance= and context="):
        await branch.ReAct(task)
    assert TestBranch.calls(branch) == [] and branch.messages == ()


@pytest.mark.parametrize(
    ("instruction", "shown"),
    [
        ({"question": "how many", "of": ["ships"]}, "question: how many\nof:\n- ships"),
        (["count", "sort"], "- count\n- sort"),
        (3, "3"),
    ],
    ids=["object", "list", "number"],
)
async def test_an_instruction_may_be_any_json_value(instruction, shown):
    was = copy(instruction)
    branch = a_branch()
    assert await branch.ReAct(instruction) == "done"
    assert instruction == was  # the caller's own is not written to
    first, last = (m.content.instruction for m in branch.messages if isinstance(m, Instruction))
    assert first.startswith(shown + "\n\n") and shown in last


async def test_the_answer_may_skip_its_validation():
    said = await a_branch().ReAct(instruction="go", response_kwargs={"skip_validation": True})
    assert said == ANSWER


async def test_react_gives_its_stream_every_argument_it_declares(monkeypatch):
    got = {}

    async def stream(branch, **given):
        got.update(given)
        yield "said"

    monkeypatch.setattr(react, "ReActStream", stream)
    declared = [
        name
        for name, one in inspect.signature(Branch.ReAct).parameters.items()
        if one.kind is not one.VAR_KEYWORD and name not in ("self", "return_analysis")
    ]
    given = {name: object() for name in declared}
    assert await Branch().ReAct(**given, seed=1) == "said"
    assert {"intermediate_listable", "display_as", "verbose_length", "verbose"} <= set(declared)
    assert got == given | {"options": {"seed": 1}}
