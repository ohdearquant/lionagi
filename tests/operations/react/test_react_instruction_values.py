# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""An ``instruction`` of ``ReAct`` that is not text."""

from copy import copy

import pytest

from lionagi.protocols.messages import Instruction
from lionagi.testing import TestBranch

ROUND = '{"analysis": "a", "extension_needed": false}'
ANSWER = '{"answer": "done"}'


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
    branch = TestBranch.from_text([ROUND, ANSWER])
    assert await branch.ReAct(instruction=instruction) == "done"
    assert instruction == was  # the caller's own is not written to
    first, last = (m.content.instruction for m in branch.messages if isinstance(m, Instruction))
    assert first.startswith(shown + "\n\n") and shown in last
