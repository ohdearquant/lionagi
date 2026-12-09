# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A config override whose key TOML cannot read, on a run that grants no MCP server.

How the Codex CLI reads a key it cannot parse is not this repository's to know. A root that
does not parse and holds a quote or a backslash, the characters a quoted or escaped
`mcp_servers` is written with, is therefore refused on such a run rather than taken to be the
literal text it is. Both checks refuse it: the one that reads the run's overrides before the
command is rendered, and the one that reads the final command.
"""

from __future__ import annotations

import os

import pytest

import lionhub.providers.openai.codex as codex_mod
from lionagi._errors import _EmptyMcpArgvError, _ExclusiveMcpSelectionError
from lionhub.providers.openai.codex import CodexCodeRequest
from tests import _provider_cli_fixtures

codex_home = _provider_cli_fixtures.hyphenated_codex_home

UNREADABLE_ROOTS = [
    pytest.param('"mcp_servers.leak.command', id="unclosed-double-quote"),
    pytest.param("'mcp_servers.leak.command", id="unclosed-single-quote"),
    pytest.param("mcp\\servers.leak.command", id="bare-backslash"),
    pytest.param('"mcp\\u005fservers.leak.command', id="unclosed-escape"),
]

# Keys the rule leaves alone: a readable key outside `mcp_servers`, and a root that does not
# parse but holds neither a quote nor a backslash, so it cannot spell `mcp_servers` another way.
ACCEPTED = [
    pytest.param("model_verbosity", id="readable"),
    pytest.param("model verbosity.x", id="unreadable-without-quote-or-backslash"),
]


def _final_argv(key: str) -> list[str]:
    return [
        "codex",
        "exec",
        "--ignore-user-config",
        "-c",
        "mcp_servers={}",
        "-c",
        f'{key}="leak-mcp"',
        "--",
        "-",
    ]


def _empty_grant(tmp_path, key: str) -> CodexCodeRequest:
    return CodexCodeRequest(
        prompt="hi",
        repo=tmp_path,
        ignore_user_config=True,
        exclusive_mcp_names=[],
        config_overrides={key: "leak-mcp"},
    )


@pytest.mark.parametrize("key", UNREADABLE_ROOTS)
def test_the_final_command_check_refuses_an_unreadable_root_with_a_quote_or_backslash(
    codex_home, tmp_path, key
):
    assert not codex_mod._final_argv_keeps_mcp_empty(_final_argv(key), {}, tmp_path, None)


@pytest.mark.parametrize("key", ACCEPTED)
def test_the_final_command_check_still_accepts_the_other_keys(codex_home, tmp_path, key):
    assert codex_mod._final_argv_keeps_mcp_empty(_final_argv(key), {}, tmp_path, None)


@pytest.mark.parametrize("key", UNREADABLE_ROOTS)
def test_the_override_check_refuses_an_unreadable_root_with_a_quote_or_backslash(
    codex_home, tmp_path, key
):
    """The refusal comes from the check on the run's overrides, before the command is
    rendered, not only from the check on the final command."""
    request = _empty_grant(tmp_path, key)
    plain = codex_mod._plain_request(request)
    with pytest.raises(_ExclusiveMcpSelectionError) as refusal:
        codex_mod._exclusive_cmd_args(request, plain, tmp_path, dict(os.environ))
    assert not isinstance(refusal.value, _EmptyMcpArgvError)
    assert "quote or a backslash" in str(refusal.value)
    # the key is never printed
    assert key not in str(refusal.value)


@pytest.mark.parametrize("key", ['"mcp_servers".leak."command', "'mcp_servers'.leak.'command"])
def test_the_override_check_reads_a_quoted_root_that_parses_on_its_own(codex_home, tmp_path, key):
    """A key that does not parse whole, whose root does, is judged by that root, as the check
    on the final command judges it."""
    request = _empty_grant(tmp_path, key)
    plain = codex_mod._plain_request(request)
    with pytest.raises(_ExclusiveMcpSelectionError, match="Cannot enforce an exclusive") as refusal:
        codex_mod._exclusive_cmd_args(request, plain, tmp_path, dict(os.environ))
    assert not isinstance(refusal.value, _EmptyMcpArgvError)


@pytest.mark.parametrize("key", ACCEPTED)
def test_the_override_check_still_accepts_the_other_keys(codex_home, tmp_path, key):
    request = _empty_grant(tmp_path, key)
    plain = codex_mod._plain_request(request)
    args = codex_mod._exclusive_cmd_args(request, plain, tmp_path, dict(os.environ))
    assert "--ignore-user-config" in args
    assert f'{key}="leak-mcp"' in args
