# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A declaration loads nothing it does not use, and the Pydantic adapter no operation."""

import subprocess
import sys
from pathlib import Path

import pytest

_BLOCK = """
import sys
from importlib.abc import MetaPathFinder

sys.path.insert(0, {root!r})
blocked = {blocked!r}
attempted = []


def refused(name):
    return any(name == p or name.startswith(p + ".") for p in blocked)


class Block(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if refused(fullname):
            attempted.append(fullname)
            raise ImportError("blocked " + fullname)


sys.meta_path.insert(0, Block())
{body}
# An import caught inside the package still counts as an attempt.
assert attempted == [], attempted
assert not [name for name in sys.modules if refused(name)]
print("cold-ok")
"""

_DECLARE = """
from lionagi.ln.types import Operable, Spec
spec = Spec(int, name="value", default=2)
declaration = Operable((spec,))
"""
_ADAPTER = "from lionagi.adapters.spec_adapters import PydanticSpecAdapter\n"
_FIELD = _DECLARE + _ADAPTER + "assert PydanticSpecAdapter.create_field(spec).default == 2\n"
_MODEL = (
    _DECLARE
    + _ADAPTER
    + 'assert PydanticSpecAdapter.create_model(declaration, "Cold")().value == 2\n'
)

_NEUTRAL = ("pydantic", "sqlalchemy", "lionhub", "lionagi.studio", "openai", "anthropic")
_ABOVE = ("lionagi.operations", "lionagi.conversation", "lionagi.session")


def _run(body, blocked):
    root = str(Path(__file__).parents[2])
    source = _BLOCK.format(root=root, blocked=blocked, body=body)
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", source], capture_output=True, text=True, timeout=120
    )


@pytest.mark.parametrize(
    ("body", "blocked"),
    [
        pytest.param(_DECLARE, _NEUTRAL + _ABOVE, id="declaration"),
        pytest.param(_ADAPTER, _ABOVE, id="adapter"),
        pytest.param(_FIELD, _ABOVE, id="field"),
        pytest.param(_MODEL, _ABOVE, id="model"),
    ],
)
def test_each_step_runs_without_what_it_does_not_use(body, blocked):
    result = _run(body, blocked)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "cold-ok"


def test_the_block_sees_an_import_that_the_caller_catches():
    body = "try:\n    import lionagi.operations\nexcept ImportError:\n    pass\n"
    result = _run(body, _ABOVE)
    assert result.returncode != 0
    assert "AssertionError: ['lionagi.operations']" in result.stderr
