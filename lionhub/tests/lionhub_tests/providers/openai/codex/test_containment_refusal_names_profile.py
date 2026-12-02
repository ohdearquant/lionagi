# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A containment refusal names the agent profile the launch read its containment from.

The profile name is carried for the refusal's text alone: it never reaches the command
line, and a request that names no profile keeps the advice to launch through one.
"""

from __future__ import annotations

import pytest

from lionagi._errors import ContainmentRefusedError
from lionhub.orchestration.spawn import (
    _parse_profile,
    build_chat_model,
    resolve_account_integrations,
)
from lionhub.providers.openai import codex as codex_mod
from lionhub.providers.openai.codex import CodexCodeRequest

_PROFILED_TAIL = (
    " Agent profile 'reviewer' contains this launch: it sets contain_account_integrations"
    " to true, or leaves it unset and names no account_connectors. To run without"
    " containment, set contain_account_integrations: false in that profile."
)
_UNPROFILED_TAIL = (
    " To run without containment, launch through an agent profile that sets"
    " contain_account_integrations: false."
)


@pytest.fixture
def no_git(monkeypatch):
    monkeypatch.setattr(codex_mod, "_linked_worktree_git_writable_roots", lambda _cwd: ())
    return monkeypatch


def _refusal(tmp_path, **kwargs) -> str:
    """The refusal a contained request that selects a codex profile gets at the command line."""
    request = CodexCodeRequest(
        prompt="hi", repo=tmp_path, contain_account_integrations=True, profile="work", **kwargs
    )
    with pytest.raises(ContainmentRefusedError) as refused:
        request.as_cmd_args()
    return str(refused.value)


def test_a_refusal_names_the_profile_containment_was_read_from(tmp_path, no_git):
    message = _refusal(tmp_path, containment_profile="reviewer")
    assert message.startswith("contain_account_integrations cannot be combined with profile='work'")
    assert message.endswith(_PROFILED_TAIL)
    assert _UNPROFILED_TAIL not in message


def test_a_refusal_without_a_profile_keeps_the_advice_to_launch_through_one(tmp_path, no_git):
    message = _refusal(tmp_path)
    assert message.endswith(_UNPROFILED_TAIL)
    assert "Agent profile" not in message


def test_a_working_directory_refusal_names_the_profile(tmp_path):
    with pytest.raises(ContainmentRefusedError) as refused:
        CodexCodeRequest(
            prompt="hi",
            repo=tmp_path / "missing",
            contain_account_integrations=True,
            containment_profile="reviewer",
        )
    assert str(refused.value).endswith(_PROFILED_TAIL)


def test_the_profile_name_never_reaches_the_command_line(tmp_path, no_git):
    named = CodexCodeRequest(
        prompt="hi",
        repo=tmp_path,
        contain_account_integrations=True,
        containment_profile="reviewer-profile-marker",
    )
    unnamed = CodexCodeRequest(prompt="hi", repo=tmp_path, contain_account_integrations=True)
    args = named.as_cmd_args()
    assert args == unnamed.as_cmd_args()
    assert not any("reviewer-profile-marker" in arg or "containment_profile" in arg for arg in args)
    assert "containment_profile" not in named.model_dump()


def test_a_profile_that_opts_out_builds_no_containment_and_is_not_refused(tmp_path, no_git):
    profile = _parse_profile(
        "reviewer", "---\nmodel: codex/gpt-5.5\ncontain_account_integrations: false\n---\n\nWork.\n"
    )
    connectors, contained = resolve_account_integrations(profile)
    assert contained is False
    model = build_chat_model(
        "codex",
        "gpt-5.5",
        False,
        False,
        None,
        account_connectors=connectors,
        contain_account_integrations=contained,
        containment_profile=profile.name,
    )
    # Nothing to hand codex: the model stays a spec string, so no containment and no name.
    assert model == "codex/gpt-5.5"
    args = CodexCodeRequest(prompt="hi", repo=tmp_path, profile="work").as_cmd_args()
    assert args[args.index("-p") + 1] == "work"
