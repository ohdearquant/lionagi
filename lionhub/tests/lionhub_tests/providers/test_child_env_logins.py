# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Which login the child_env allow-list selects from each program's own configuration."""

import pytest

from lionagi._errors import ConfigurationError
from lionhub.providers.google.gemini_code import _agy_login
from lionhub.providers.openai.codex import CodexCodeRequest, _codex_login, _plain_request

_PROVIDERS = """
model_provider = "mine"
[model_providers.mine]
env_key = "MY_KEY"
[model_providers.other]
env_key = "OTHER_KEY"
"""


def codex_login(home, env=None, **fields):
    request = CodexCodeRequest(prompt="x", **fields)
    env = {"CODEX_HOME": str(home), "MY_KEY": "a", "CODEX_API_KEY": "b", **(env or {})}
    return _codex_login(request, _plain_request(request), env)


def test_codex_is_handed_the_key_of_the_selected_model_provider(tmp_path):
    assert codex_login(tmp_path).selected == {"CODEX_API_KEY"}
    (tmp_path / "config.toml").write_text(_PROVIDERS)
    login = codex_login(tmp_path)
    assert login.selected == {"MY_KEY"} and "CODEX_API_KEY" in login.alternatives
    other = codex_login(tmp_path, config_overrides={"model_provider": "other"})
    assert other.selected == {"OTHER_KEY"}
    assert [stop.names for stop in other.stops] == [("OTHER_KEY",)]
    assert codex_login(tmp_path, ignore_user_config=True).selected == {"CODEX_API_KEY"}


def test_codex_on_a_named_home_uses_the_login_stored_there(tmp_path):
    (tmp_path / "config.toml").write_text(_PROVIDERS)
    skip = frozenset({"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"})
    assert not codex_login(tmp_path, secret_fill_skip=skip).selected


def test_codex_configuration_that_cannot_be_read_stops_the_launch(tmp_path):
    (tmp_path / "config.toml").write_text("model_provider = ")
    with pytest.raises(ConfigurationError, match="which login codex would use"):
        codex_login(tmp_path)


def test_antigravity_reads_the_key_only_when_its_settings_select_it(tmp_path):
    env = {"HOME": str(tmp_path), "GEMINI_API_KEY": "k"}
    assert not _agy_login(env).selected
    folder = tmp_path / ".gemini" / "antigravity-cli"
    folder.mkdir(parents=True)
    (folder / "settings.json").write_text('{"modelProvider": "gemini"}')
    assert _agy_login(env).selected == {"GEMINI_API_KEY"} and not _agy_login(env).stops
    assert _agy_login({"HOME": str(tmp_path)}).stops
    (folder / "settings.json").write_text('{"hidden-value')
    with pytest.raises(ConfigurationError, match="could not be read") as caught:
        _agy_login(env)
    assert "hidden-value" not in str(caught.value)
