# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The examples of the guide to 2.0.0 run as they are written."""

import ast
import inspect
import re
from pathlib import Path

import pytest

GUIDE = Path(__file__).parents[2] / "docs" / "migration" / "1.x-to-2.0.0-code.md"
EXAMPLES = re.findall(
    r"(?<!<!-- needs a server -->\n)^```python\n(.*?)^```$",
    GUIDE.read_text(encoding="utf-8"),
    re.S | re.M,
)


def test_the_guide_has_examples():
    assert len(EXAMPLES) == 7


@pytest.mark.parametrize("code", EXAMPLES, ids=range(1, len(EXAMPLES) + 1))
async def test_an_example_runs(code):
    program = compile(code, str(GUIDE), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    if inspect.isawaitable(ran := eval(program, {"__name__": "example"})):  # noqa: S307
        await ran
