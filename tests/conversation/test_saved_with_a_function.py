# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import pytest

from lionagi import Branch


async def test_the_text_of_a_branch_is_read_back_with_its_function():
    def model(messages):
        return "ok"

    def other(messages):
        return "read"

    branch = Branch(chat_model=model, parse_model=other, system="Be brief.")
    await branch.communicate("Hi.")
    text = branch.to_json()
    with pytest.raises(ValueError, match="give it as chat_model"):
        _ = Branch.from_json(text).chat_model
    again = Branch.from_json(text, chat_model=model, parse_model=other)
    assert (again.chat_model, again.parse_model) == (branch.chat_model, branch.parse_model)
    assert again.to_dict(mode="json") == branch.to_dict(mode="json")
    assert Branch.from_json(
        branch.to_json(decode=False), chat_model=model, parse_model=other
    ).messages
    assert await again.chat("Hi.") == "ok"
