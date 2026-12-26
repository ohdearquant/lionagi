# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A tool with a parameter that may be None is registered and called, on both classes of Branch."""

import pytest

from lionagi import Branch
from lionagi.conversation.branch import Branch as NewBranch
from lionagi.testing import TextResponse, scripted_imodel


def look(at: str, limit: int | None = None, names: list[str] | None = None) -> str:
    """Looks at something.

    Args:
        at (str): Where to look.
        limit (int | None): How far to look.
        names (list[str] | None): What to look for.
    """
    return f"{at} {limit} {names}"


@pytest.mark.parametrize("new", [False, True], ids=["1.x", "2.0"])
@pytest.mark.parametrize(
    ("arguments", "output"),
    [
        ({"at": "home"}, "home None None"),
        ({"at": "home", "limit": None, "names": None}, "home None None"),
        ({"at": "home", "limit": 2, "names": ["a"]}, "home 2 ['a']"),
    ],
)
async def test_a_parameter_that_may_be_none(new, arguments, output):
    if new:
        branch = NewBranch(chat_model=lambda messages: "seen", tools=[look])
    else:
        model = scripted_imodel([TextResponse(content="seen")])
        branch = Branch(chat_model=model, tools=[look])
    schema = branch.tools["look"].tool_schema
    assert schema["function"]["parameters"]["properties"]["limit"]["anyOf"] == [
        {"type": "number"},
        {"type": "null"},
    ]
    (response,) = await branch.act({"function": "look", "arguments": arguments})
    assert response.output == output
