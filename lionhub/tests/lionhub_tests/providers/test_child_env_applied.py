# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The child_env setting at a real spawn of a stand-in program."""

import subprocess
import sys

import pytest

from lionagi._errors import ConfigurationError
from lionhub.providers._child_environment import (
    Login,
    select_codex_login,
    select_pi_login,
    with_child_values,
)
from lionhub.providers._cli_subprocess import ndjson_from_cli

# The program starts a second one, so the check is on what a command it runs would inherit.
_CODE = (
    "import subprocess, sys; subprocess.run([sys.executable, '-c', "
    "'import json, os; print(json.dumps(dict(os.environ)))'])"
)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PLANTED", "x")
    for name in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_API_KEY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)

    def write(text):
        (tmp_path / "settings.yaml").write_text(text)

    return write


async def child(env=None, login=select_codex_login, **kwargs):
    kwargs.setdefault("auth_env", frozenset({"CODEX_API_KEY", "OPENAI_API_KEY"}))
    cmd = [sys.executable, "-c", _CODE]
    (seen,) = [x async for x in ndjson_from_cli(cmd, env=env, select_login=login, **kwargs)]
    return seen


@pytest.mark.asyncio
async def test_the_list_decides_only_in_its_mode(settings):
    settings("child_env: {mode: inherit}")
    assert (await child())["PLANTED"] == "x"
    settings("child_env: {mode: allow-list}")
    seen = await child()
    assert "PLANTED" not in seen and "PATH" in seen and "LIONAGI_HOME" in seen
    settings("child_env: {mode: allow-list, pass: [PLANTED]}")
    assert (await child())["PLANTED"] == "x"


@pytest.mark.asyncio
async def test_a_child_keeps_the_project_search_bound_and_not_the_seat_profiles(
    settings, monkeypatch, tmp_path
):
    monkeypatch.setenv("LIONAGI_PROJECT_SEARCH_ROOT", str(tmp_path))
    monkeypatch.setenv("LIONAGI_SEAT_PROFILES", "someone")
    settings("child_env: {mode: allow-list}")
    seen = await child()
    assert seen["LIONAGI_PROJECT_SEARCH_ROOT"] == str(tmp_path)
    assert "LIONAGI_SEAT_PROFILES" not in seen


@pytest.mark.asyncio
async def test_a_passed_name_that_reads_as_a_credential_arrives(settings, monkeypatch):
    monkeypatch.setenv("PLANTED_TOKEN", "x")
    settings("child_env: {mode: allow-list, pass: [PLANTED_TOKEN]}")
    assert (await child())["PLANTED_TOKEN"] == "x"


@pytest.mark.asyncio
async def test_only_the_selected_login_arrives(settings, monkeypatch):
    monkeypatch.setenv("CODEX_API_KEY", "a")
    monkeypatch.setenv("OPENAI_API_KEY", "b")
    settings("child_env: {mode: inherit}")
    assert {"CODEX_API_KEY", "OPENAI_API_KEY"} <= (await child()).keys()
    settings("child_env: {mode: allow-list}")
    seen = await child()
    assert seen["CODEX_API_KEY"] == "a" and "OPENAI_API_KEY" not in seen
    seen = await child(login=lambda _env: select_pi_login("OPENAI_API_KEY"))
    assert seen["OPENAI_API_KEY"] == "b" and "CODEX_API_KEY" not in seen


@pytest.mark.asyncio
async def test_what_a_caller_set_is_not_filtered(settings):
    settings("child_env: {mode: allow-list}")
    seen = await child(with_child_values(None, {"CHOSEN": "1", "OPENAI_API_KEY": "b"}))
    assert seen["CHOSEN"] == "1" and seen["OPENAI_API_KEY"] == "b" and "PLANTED" not in seen
    whole = {"PLANTED": "mine", "OTHER_TOKEN": "x"}
    seen = await child(whole)
    assert seen["PLANTED"] == "mine" and "OTHER_TOKEN" not in seen


@pytest.mark.asyncio
async def test_a_stop_starts_no_process_and_shows_no_value(settings, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://someone:hidden-value@proxy")
    settings("child_env: {mode: allow-list}")
    started = []
    with pytest.raises(ConfigurationError, match="HTTPS_PROXY") as caught:
        await child(on_spawn=started.append)
    assert "hidden-value" not in str(caught.value) and not started
    with pytest.raises(ConfigurationError, match="not available"):
        await child(login=None, on_spawn=started.append)
    assert not started
    settings("child_env: {mode: allow-list, pass: [HTTPS_PROXY]}")
    assert "HTTPS_PROXY" in await child()


@pytest.mark.asyncio
async def test_a_malformed_setting_starts_no_process(settings):
    settings("child_env: {mode: everything}")
    started = []
    with pytest.raises(ConfigurationError, match="mode must be"):
        await child(login=lambda _env: Login(), on_spawn=started.append)
    assert not started
