# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Trusted project ``.lionagi`` directories (ADR-0088 Amendment 2): the setting, the record,
the check, and the project settings layer that the check guards."""

from __future__ import annotations

import os
import pickle
from pathlib import Path

import pytest
import yaml

from lionagi import _lionagi_dir_trust as trust
from lionagi._settings import load_settings


@pytest.fixture
def world(monkeypatch, tmp_path: Path):
    home = tmp_path / "home"
    (home / ".lionagi").mkdir(parents=True)
    project = tmp_path / "project"
    (project / ".lionagi").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.delenv(trust.GATE_ENV_VAR, raising=False)
    monkeypatch.chdir(project)
    return home, project


def _user_settings(home: Path, text: str) -> None:
    (home / ".lionagi" / "settings.yaml").write_text(text)


# The setting


# Which processes check


def test_the_variable_alone_gates_whatever_the_setting_says(world, monkeypatch):
    home, project = world
    _user_settings(home, "lionagi_dir_trust:\n  gate: off\n")
    monkeypatch.setenv(trust.GATE_ENV_VAR, "1")
    with pytest.raises(trust.UntrustedLionagiDirError):
        trust.check_lionagi_dir(
            "agent profile", project / ".lionagi" / "a.md", project / ".lionagi"
        )


# The check


def test_an_ungated_process_checks_nothing(world):
    _, project = world
    trust.check_lionagi_dir("playbook", project / ".lionagi" / "p", project / ".lionagi")


def test_the_refusal_is_no_error_a_resolver_falls_back_on():
    assert not issubclass(trust.UntrustedLionagiDirError, (ValueError, OSError))


def test_the_refusal_survives_a_process_boundary(world):
    _, project = world
    err = trust.UntrustedLionagiDirError(
        "playbook", project / ".lionagi" / "p", project / ".lionagi"
    )
    copy = pickle.loads(pickle.dumps(err))
    assert str(copy) == str(err)
    assert copy.lionagi_dir == err.lionagi_dir


def test_an_unreadable_record_trusts_nothing(world):
    home, project = world
    _user_settings(home, f"{trust.RECORD_KEY}: [\n")
    assert trust.trusted_lionagi_dirs() == ()
    assert not trust.is_trusted(project / ".lionagi")


# The project settings layer

_SETTINGS_FILES = {
    "notify": "notify:\n  on_terminal:\n    adapter:\n      kind: exec\n      argv: [echo, done]\n",
    "dispatch": "dispatch:\n  notify_template: [echo, '{run_id}']\n",
    "hooks_external": (
        "hooks_external:\n  PreToolUse:\n    - hooks:\n        - type: command\n"
        "          command: [echo, hi]\n"
    ),
}
