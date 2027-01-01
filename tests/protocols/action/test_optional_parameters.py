# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A call may leave out a parameter that has a default, and the model is told so."""

import pytest

from lionagi import Branch
from lionagi.protocols.action.tool import Tool


def look(at: str, limit: int | None = None, names: list[str] | None = None) -> str:
    """Looks at something."""
    return f"{at} {limit} {names}"


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("arguments", "output"),
    [
        ({"at": "home"}, "home None None"),
        ({"at": "home", "limit": None, "names": None}, "home None None"),
        ({"at": "home", "limit": 2, "names": ["a"]}, "home 2 ['a']"),
    ],
)
async def test_a_parameter_with_a_default_may_be_left_out(strict, arguments, output):
    tool = Tool(func_callable=look, strict_func_call=strict)
    branch = Branch(chat_model=lambda messages: "seen", tools=[tool])
    assert tool.required_fields == {"at"}
    (response,) = await branch.act({"function": "look", "arguments": arguments})
    assert response.output == output
