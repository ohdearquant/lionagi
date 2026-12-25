# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Under the child_env allow-list codex is told not to hand its login to the commands it runs."""

import sys
import tomllib

import pytest

from lionagi._errors import ConfigurationError
from lionhub.providers.openai import codex
from lionhub.providers.openai._codex_command_env import command_env_exclusions


@pytest.fixture
def launch(tmp_path, monkeypatch):
    """Run a codex request on a stand-in program and return the exclusion it was started with."""
    home, work = tmp_path / "codex", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    program = tmp_path / "stand-in"
    program.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    program.chmod(0o700)
    monkeypatch.setattr(codex, "CODEX_CLI", str(program))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("CODEX_API_KEY", "stand-in-key")
    for name in ("CODEX_ACCESS_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "settings.yaml").write_text("child_env: {mode: allow-list}")

    async def run(**fields):
        request = codex.CodexCodeRequest(prompt="x", repo=work, **fields)
        (argv,) = [seen async for seen in codex._ndjson_from_cli(request)]
        assert argv[-2:] == ["--", "-"] and "stand-in-key" not in " ".join(argv)
        set_to = [
            tomllib.loads(value)["shell_environment_policy"]["exclude"]
            for flag, value in zip(argv, argv[1:], strict=False)
            if flag == "-c" and value.startswith("shell_environment_policy.exclude=")
        ]
        return set_to[-1] if set_to else None  # codex keeps the last

    run.home, run.settings = home, tmp_path / "settings.yaml"
    return run


@pytest.mark.asyncio
async def test_the_login_is_added_to_what_the_user_excludes(launch, monkeypatch):
    assert await launch() == ["CODEX_API_KEY"]
    (launch.home / "config.toml").write_text('shell_environment_policy.exclude = ["MINE_*"]')
    assert await launch() == ["MINE_*", "CODEX_API_KEY"]
    given = {"shell_environment_policy.exclude": ["RUN_*"]}
    assert await launch(config_overrides=given) == ["RUN_*", "MINE_*", "CODEX_API_KEY"]
    assert await launch(ignore_user_config=True) == ["CODEX_API_KEY"]
    monkeypatch.delenv("CODEX_API_KEY")
    assert await launch() is None  # it signs in with the login it stored


@pytest.mark.asyncio
async def test_the_exclusion_is_left_alone_without_the_list(launch):
    launch.settings.write_text("child_env: {mode: inherit}")
    assert await launch() is None


@pytest.mark.asyncio
async def test_an_exclusion_that_is_not_a_list_of_names_starts_nothing(launch):
    (launch.home / "config.toml").write_text('shell_environment_policy.exclude = "MINE"')
    with pytest.raises(ConfigurationError, match="not a list of names"):
        await launch()


def test_a_project_file_keeps_its_entries(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".codex").mkdir()
    config = tmp_path / ".codex" / "config.toml"
    config.write_text('[shell_environment_policy]\nexclude = ["THEIRS"]\n')
    env = {"CODEX_HOME": str(tmp_path / "home"), "HOME": str(tmp_path / "nobody")}
    assert command_env_exclusions(["KEY"], [], cwd=tmp_path, env=env) == ["THEIRS", "KEY"]
    config.write_text("[shell_environment_policy\n")
    with pytest.raises(ConfigurationError, match="cannot be parsed"):
        command_env_exclusions(["KEY"], [], cwd=tmp_path, env=env)
