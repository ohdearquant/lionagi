# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Which tools of an MCP server are warned of, as 2.0.0 reads them. tests/test_removed_uses.py has the warning."""

import pytest

from lionagi.protocols.action._mcp_rule import _why_not

TEXT = {"type": "string"}


def _patterned(pattern, value=TEXT):
    return {"type": "object", "patternProperties": {pattern: value}}


@pytest.mark.parametrize(
    "pattern",
    [
        "^command$",
        "^cmd",
        "command",
        ".*",
        "^shell_?command$",
        r"^shell\x2ecommand$",
        "^[a-z]+$",
        "^x$|^command$",
        "(",
    ],
)
def test_a_pattern_that_may_let_a_command_in_counts_as_one(pattern):
    assert "what it takes" in _why_not("maintenance", _patterned(pattern), None)


@pytest.mark.parametrize(
    ("pattern", "value"),
    [("^x-", TEXT), ("^env_[A-Z]+$", TEXT), ("^command$", {"type": "integer"})],
)
def test_a_pattern_that_lets_no_command_in_is_not_warned_of(pattern, value):
    assert _why_not("maintenance", _patterned(pattern, value), None) is None


def test_a_pattern_is_not_run():
    assert _why_not("maintenance", _patterned("^x(a+)+$"), None) is None
    assert _why_not("maintenance", _patterned("^(c|o|m|a|n|d)+!$"), None)


@pytest.mark.parametrize(
    "said",
    [
        "Runs any command a model writes",
        "Executes shell commands",
        "Running command",
        "Spawn a process",
    ],
)
def test_a_description_that_says_it_runs_commands_counts(said):
    assert "its description" in _why_not("maintenance", {}, said)


@pytest.mark.parametrize("said", ["Runs the tests", "Stop a running command", None, 7])
def test_another_description_does_not(said):
    assert _why_not("maintenance", {}, said) is None
