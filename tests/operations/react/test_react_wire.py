# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""When a ReAct round shows its context, and when an instruction already carries it."""

from __future__ import annotations

import pytest
import yaml

from lionagi.protocols.messages import Instruction, _context
from lionagi.protocols.messages._context import _carries_context, _render_context

MARKER = "candidate-menu-7f3a"


def test_a_context_that_cannot_be_rendered_is_left_out_of_nothing():
    class Silent:
        def __repr__(self):
            raise ValueError("no text")

    token = _context._react_context.set([Silent()])
    try:
        with pytest.raises(yaml.YAMLError):
            _render_context([Silent()])
        assert _context._shown_once() is None
    finally:
        _context._react_context.reset(token)


@pytest.mark.parametrize(
    ("held", "context", "carries"),
    [
        ([{"menu": MARKER}], [{"menu": MARKER}], True),
        ([MARKER, "codes"], [MARKER, "codes"], True),
        ([MARKER], [MARKER, "codes"], False),
        ([MARKER, "codes"], [MARKER, "menus"], False),
        ([], [MARKER], False),
        ([{"menu": [MARKER, (1, 2)]}], [{"menu": [MARKER, (1, 2)]}], True),
        ([{"menu": True}], [{"menu": 1}], False),
        ([{"menu": [1, 2]}], [{"menu": (1, 2)}], True),
        ([{"menu": 0.0}], [{"menu": -0.0}], False),
        ([{1: MARKER}], [{True: MARKER}], False),
        ([MARKER, "codes"], [MARKER, MARKER], False),
    ],
    ids=[
        "equal copy",
        "every item",
        "some items",
        "another item",
        "none",
        "nested copy",
        "true is not 1",
        "a list renders as a tuple does",
        "0.0 is not -0.0",
        "a key of another type",
        "an item repeated",
    ],
)
def test_an_instruction_carries_the_context_only_when_it_renders_every_item(held, context, carries):
    instruction = Instruction(content={"instruction": "a question", "context": held})

    assert _carries_context(instruction, _render_context(context)) is carries
