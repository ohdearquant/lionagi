# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import logging
import traceback

import pytest
import yaml

from lionagi._errors import ConfigurationError
from lionhub.agent import _child_env_settings as child_env
from lionhub.agent._child_env_settings import ChildEnvSettings, resolve_child_env


def test_without_a_block_a_child_inherits():
    assert resolve_child_env({}) == ChildEnvSettings("inherit", frozenset())
    assert resolve_child_env({"child_env": None}) == ChildEnvSettings()
    assert resolve_child_env({"child_env": {}}) == ChildEnvSettings()


def test_the_mode_and_the_names_are_read():
    block = {"mode": "allow-list", "pass": ["SENTRY_DSN", "SSH_AUTH_SOCK"]}
    resolved = resolve_child_env({"child_env": block})
    assert resolved == ChildEnvSettings("allow-list", frozenset({"SENTRY_DSN", "SSH_AUTH_SOCK"}))


@pytest.mark.parametrize(
    "block",
    [
        [],
        "allow-list",
        {"mode": "allowlist"},
        {"mode": None},
        {"mode": ["inherit"]},
        {"modes": "inherit"},
        {"pass": "SENTRY_DSN"},
        {"pass": None},
        {"pass": [1]},
        {"pass": [""]},
        {"pass": ["AWS_*"]},
    ],
)
def test_a_malformed_block_is_refused(block):
    with pytest.raises(ConfigurationError, match="child_env: "):
        resolve_child_env({"child_env": block})


def test_a_value_written_into_the_list_is_not_repeated():
    with pytest.raises(ConfigurationError) as caught:
        resolve_child_env({"child_env": {"pass": ["OK", "PLANTED=hidden-value"]}})
    assert "entry 2" in str(caught.value)
    assert "hidden-value" not in str(caught.value)


@pytest.mark.parametrize(
    "name",
    [
        "LIONAGI_STUDIO_AUTH_TOKEN",
        "lionagi_remote_lab_token",
        "LIONAGI_STATE_DB_URL",
        "LIONAGI_STATE_AUTO_MIGRATE",
        "Declared_Name",
    ],
)
def test_a_name_no_child_is_handed_cannot_be_passed(name):
    with pytest.raises(ConfigurationError, match=name):
        resolve_child_env({"child_env": {"pass": [name]}}, declared=["DECLARED_NAME"])


def test_only_the_user_file_is_read_and_a_project_block_is_reported_once(
    tmp_path, monkeypatch, caplog
):
    home, project = tmp_path / "home", tmp_path / "project"
    for root, name in ((home, "USER_NAME"), (project / ".lionagi", "PROJECT_NAME")):
        root.mkdir(parents=True)
        (root / "settings.yaml").write_text(f"child_env:\n  pass: [{name}]\n")
    monkeypatch.setenv("LIONAGI_HOME", str(home))
    monkeypatch.chdir(project)
    monkeypatch.setattr(child_env, "_warned_project_files", set())
    with caplog.at_level(logging.WARNING, logger=child_env.__name__):
        assert resolve_child_env().passed == {"USER_NAME"}
        assert resolve_child_env().passed == {"USER_NAME"}
    (record,) = caplog.records
    assert str(project) in record.getMessage()
    assert "PROJECT_NAME" not in record.getMessage()


def test_an_unreadable_user_file_is_refused_without_quoting_it(tmp_path, monkeypatch):
    text = "child_env: {}\nkey: hidden-value: x\n"
    (tmp_path / "settings.yaml").write_text(text)
    with pytest.raises(yaml.YAMLError, match="hidden-value"):
        yaml.safe_load(text)
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(
        ConfigurationError, match=r"child_env: cannot read .*Error at line 2\)"
    ) as caught:
        resolve_child_env()
    assert "hidden-value" not in "".join(traceback.format_exception(caught.value))
