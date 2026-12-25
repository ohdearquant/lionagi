# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li doctor --child-env` and the notice at a launch: both say what the launch itself would do."""

import argparse
import json
import logging
import os
import sys
from types import SimpleNamespace

import pytest

from lionagi._errors import ConfigurationError
from lionhub.agent import child_sandbox
from lionhub.agent.interactive_sessions import InteractiveSessionError, plan_launch
from lionhub.agent.subscription_accounts import account_child_env, list_accounts
from lionhub.providers import _cli_subprocess
from lionhub.providers._child_environment import _INHERITED_NAMES_ENV, select_codex_login
from lionhub.providers._cli_subprocess import ndjson_from_cli
from lionhub.providers.anthropic import claude_code as cc
from lionhub.providers.google import gemini_code as agy
from lionhub.providers.openai import _codex_project_layers, codex
from lionhub.providers.pi import cli as pi
from lionhub.serve.cli.doctor import add_doctor_subparser, run_doctor

_PRINT_ENV = "import json, os; print(json.dumps(dict(os.environ)))"


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    home, logins, work = tmp_path / "home", tmp_path / "logins", tmp_path / "work"
    for folder in (home / ".claude", home / "codex", logins, work):
        folder.mkdir(parents=True)
    (logins / "claude-one").write_text("hidden-token")
    (logins / "accounts.toml").write_text(f'[codex.two]\nhome = "{home / "codex"}"\n')
    keep = {"PATH", "TMPDIR", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"}
    for name in os.environ.keys() - keep:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(logins))
    monkeypatch.setenv("PLANTED", "hidden-planted")
    monkeypatch.chdir(work)

    def settings(text):
        (tmp_path / "settings.yaml").write_text(text)

    def doctor(*argv):
        parser = argparse.ArgumentParser()
        add_doctor_subparser(parser.add_subparsers(dest="command"))
        status = run_doctor(parser.parse_args(["doctor", "--child-env", *argv]))
        printed = capsys.readouterr()
        assert "hidden" not in printed.out + printed.err
        return status, printed

    def preview(provider):
        status, printed = doctor(provider, "--json")
        assert status == 0, printed.err
        return {row["launch"]: row for row in json.loads(printed.out)}

    return SimpleNamespace(settings=settings, doctor=doctor, preview=preview, home=home)


def test_each_kind_of_launch_is_named(box, monkeypatch):
    monkeypatch.setenv("CODEX_API_KEY", "hidden-1")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "hidden-2")
    monkeypatch.setenv("GH_TOKEN", "hidden-3")
    rows = box.preview("codex")
    assert list(rows) == ["ordinary", "interactive", "account two"]
    ordinary = rows["ordinary"]
    assert ordinary["login"] == ["CODEX_API_KEY"] and not ordinary["stops"]
    left_out = {name for name in ordinary["left_out"] if not name.startswith(("PYTHON", "PYTEST"))}
    assert left_out == {"PLANTED", "CODEX_ACCESS_TOKEN"}
    assert ordinary["withheld"] == ["GH_TOKEN"]
    assert rows["interactive"]["stops"][0]["names"] == ["CODEX_API_KEY", "CODEX_ACCESS_TOKEN"]
    assert not rows["account two"]["stops"] and not rows["account two"]["login"]


def test_a_named_account_and_a_second_login(box, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "hidden-1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://hidden-2")
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})  # confined, the default
    box.settings("child_env: {pass: [ANTHROPIC_API_KEY]}")
    rows = box.preview("claude_code")
    assert list(rows) == ["ordinary", "interactive", "account one"]
    assert rows["ordinary"]["login"] == ["ANTHROPIC_API_KEY"] and not rows["ordinary"]["stops"]
    assert "project's Claude Code settings" in rows["interactive"]["stops"][0]["reason"]
    stopped = [stop["names"] for stop in rows["account one"]["stops"]]
    assert stopped == [["ANTHROPIC_BASE_URL"], ["ANTHROPIC_API_KEY"]]


def test_a_login_the_secret_lookup_supplies_counts_without_a_lookup(box):
    box.settings("secrets: {lookup: {argv: [/bin/false, '{name}'], names: [CODEX_API_KEY]}}")
    assert box.preview("codex")["ordinary"]["login"] == ["CODEX_API_KEY"]
    assert box.preview("codex")["interactive"]["login"] == []


def test_the_text_form_covers_every_provider(box):
    status, printed = box.doctor()
    assert status == 0
    for provider in ("antigravity", "claude_code", "codex", "pi"):
        assert f"\n{provider}, " in printed.out
    assert "PLANTED" in printed.out and "signs in with" in printed.out
    box.settings("child_env: {mode: everything}")
    status, printed = box.doctor()
    assert status == 1 and "mode must be" in printed.err


def test_a_configuration_that_hides_the_login_is_a_stop(box):
    (box.home / "codex" / "config.toml").write_text("model_provider = ")
    (stop,) = box.preview("codex")["ordinary"]["stops"]
    assert "which login codex would use" in stop["reason"]


@pytest.fixture
def start(box, tmp_path, monkeypatch):
    """Start one kind of launch on a stand-in program: the environment it was handed."""
    program = tmp_path / "stand-in"
    program.write_text(f"#!{sys.executable}\n{_PRINT_ENV}\n")
    program.chmod(0o700)
    for module, name in (
        (cc, "CLAUDE_CLI"),
        (codex, "CODEX_CLI"),
        (agy, "AGY_CLI"),
        (pi, "PI_CLI"),
    ):
        monkeypatch.setattr(module, name, str(program))
    # The macOS sandbox around it is another file's test, and does not run inside another sandbox.
    monkeypatch.setattr(agy, "_confined_agy_command", lambda binary, _request: [binary])
    work = tmp_path / "work"

    async def run(provider, launch):
        if launch == "interactive":
            return plan_launch(provider, model=None, effort=None, account=None, cwd=work).env
        fields = {}
        if launch.startswith("account "):
            (account,) = [a for a in list_accounts()[0] if f"account {a.name}" == launch]
            fields["env"], fields["secret_fill_skip"] = account_child_env(account)
        if provider == "claude_code":
            request = cc.ClaudeCodeRequest(prompt="x", repo=work, setting_sources="user", **fields)
            stream = cc._ndjson_from_cli(request)
        elif provider == "codex":
            stream = codex._ndjson_from_cli(codex.CodexCodeRequest(prompt="x", repo=work, **fields))
        elif provider == "antigravity":
            stream = agy._ndjson_from_cli(agy.GeminiCodeRequest(prompt="x", repo=work))
        else:
            stream = pi._ndjson_from_cli(pi.PiCodeRequest(prompt="x", repo=work, provider="google"))
        return [seen async for seen in stream][0]

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["antigravity", "claude_code", "codex", "pi"])
async def test_every_program_is_handed_the_list(box, start, monkeypatch, provider):
    monkeypatch.setenv("LANG", "C")
    assert (await start(provider, "ordinary"))["PLANTED"] == "hidden-planted"
    box.settings("child_env: {mode: allow-list}")
    env = await start(provider, "ordinary")
    assert env["LANG"] == "C" and "PLANTED" not in env
    box.settings("child_env: {mode: allow-list, pass: [PLANTED]}")
    assert (await start(provider, "ordinary"))["PLANTED"] == "hidden-planted"


@pytest.mark.asyncio
@pytest.mark.parametrize("launch", ["ordinary", "interactive"])
async def test_codex_reads_its_provider_from_the_system_config_and_not_a_project_s(
    box, start, monkeypatch, tmp_path, launch
):
    config = 'model_provider = "{0}"\nmodel_providers.{0}.env_key = "{1}"\n'
    for name in ("CODEX_API_KEY", "SYSTEM_KEY", "PROJECT_KEY"):
        monkeypatch.setenv(name, "hidden")
    monkeypatch.setattr(_codex_project_layers, "_SYSTEM_CONFIG", tmp_path / "system.toml")
    monkeypatch.setattr(_cli_subprocess, "discover_cli", lambda name: (True, name))
    project = tmp_path / "work" / ".codex"
    project.mkdir()
    (project / "config.toml").write_text(config.format("theirs", "PROJECT_KEY"))
    box.settings("child_env: {mode: allow-list}")

    async def keys():
        return {name for name in await start("codex", launch) if name.endswith("_KEY")}

    assert await keys() == {"CODEX_API_KEY"}
    (tmp_path / "system.toml").write_text(config.format("ours", "SYSTEM_KEY"))
    assert await keys() == {"SYSTEM_KEY"}
    assert box.preview("codex")[launch]["login"] == ["SYSTEM_KEY"]


@pytest.mark.asyncio
async def test_a_record_a_caller_writes_never_adds_a_variable(box, monkeypatch):
    """A mapping a caller built is not filtered. One that carries a record of its own is, so the
    record can only take names away, and it does not reach the child."""
    monkeypatch.setenv("CODEX_API_KEY", "hidden")
    monkeypatch.setenv("GH_TOKEN", "hidden")
    box.settings("child_env: {mode: allow-list}")

    async def child(env):
        cmd = [sys.executable, "-c", _PRINT_ENV]
        auth = frozenset({"CODEX_API_KEY"})
        stream = ndjson_from_cli(cmd, env=env, auth_env=auth, select_login=select_codex_login)
        return {name async for seen in stream for name in seen}

    whole = await child(dict(os.environ))
    assert "PLANTED" in whole and "GH_TOKEN" not in whole
    for record in ("", "PATH", "PLANTED", "=".join(os.environ)):
        assert await child({**os.environ, _INHERITED_NAMES_ENV: record}) <= whole
    monkeypatch.setenv(_INHERITED_NAMES_ENV, "PATH")
    assert "PLANTED" not in await child(None)


_OFF = {"enabled": False}
_BEDROCK = {"CLAUDE_CODE_USE_BEDROCK": "1"}
_API_KEY = {"ANTHROPIC_API_KEY": "hidden"}
_ENV_KEY = 'model_provider = "mine"\nmodel_providers.mine.env_key = "MY_KEY"'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "launch", "env", "names"),
    [
        (
            "claude_code",
            "ordinary",
            {"CLAUDE_CODE_USE_VERTEX": "hidden"},
            ["CLAUDE_CODE_USE_VERTEX"],
        ),
        (
            "claude_code",
            "ordinary",
            {**_BEDROCK, "CLAUDE_CODE_USE_VERTEX": "1"},
            ["CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"],
        ),
        ("claude_code", "ordinary", {"CLAUDE_CODE_USE_MANTLE": "1"}, ["CLAUDE_CODE_USE_MANTLE"]),
        ("claude_code", "ordinary", {**_BEDROCK, "AWS_ROLE_ARN": "hidden"}, ["AWS_ROLE_ARN"]),
        (
            "claude_code",
            "ordinary",
            {"ANTHROPIC_AUTH_TOKEN": "hidden", **_API_KEY},
            ["ANTHROPIC_API_KEY"],
        ),
        (
            "claude_code",
            "interactive",
            {**_API_KEY, "CLAUDE_CODE_OAUTH_TOKEN": "hidden"},
            ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"],
        ),
        ("claude_code", "account one", {"ANTHROPIC_BASE_URL": "hidden"}, ["ANTHROPIC_BASE_URL"]),
        ("claude_code", "account one", _API_KEY, ["ANTHROPIC_API_KEY"]),
        ("codex", "ordinary", {"CONFIG": _ENV_KEY}, ["MY_KEY"]),
        ("codex", "ordinary", {"HTTPS_PROXY": "http://hidden@proxy"}, ["HTTPS_PROXY"]),
        (
            "codex",
            "interactive",
            {"CODEX_API_KEY": "hidden", "CODEX_ACCESS_TOKEN": "hidden"},
            ["CODEX_API_KEY", "CODEX_ACCESS_TOKEN"],
        ),
        ("antigravity", "ordinary", {"AGY_ADC_AUTH": "hidden"}, ["AGY_ADC_AUTH"]),
        ("pi", "ordinary, model provider google", {"ALL_PROXY": "http://hidden@p"}, ["ALL_PROXY"]),
    ],
)
async def test_a_launch_stops_on_what_the_preview_named(
    box, start, monkeypatch, provider, launch, env, names
):
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})  # confined, the default
    if "CONFIG" in env:
        (box.home / "codex" / "config.toml").write_text(env["CONFIG"])
    else:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
    passed = "pass: [ANTHROPIC_API_KEY]" if launch != "interactive" else "pass: []"
    box.settings(f"child_env: {{mode: inherit, {passed}}}")
    named = [stop["names"] for stop in box.preview(provider)[launch]["stops"] if stop["names"]]
    assert named == [names]
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {"child_sandbox": _OFF})
    box.settings(f"child_env: {{mode: allow-list, {passed}}}")
    with pytest.raises((ConfigurationError, InteractiveSessionError)) as caught:
        await start(provider, launch)
    said = str(caught.value)
    assert f"stops this launch. {', '.join(names)}: " in said and "hidden" not in said


async def _launch(select_login=select_codex_login):
    cmd = [sys.executable, "-c", _PRINT_ENV]
    auth = frozenset({"CODEX_API_KEY"})
    return [x async for x in ndjson_from_cli(cmd, auth_env=auth, select_login=select_login)][0]


@pytest.fixture
def notices(monkeypatch, caplog, _no_child_env_notice):
    _no_child_env_notice()
    monkeypatch.setattr(_cli_subprocess, "_warned_of_the_list", False)
    caplog.set_level(logging.WARNING)
    return lambda: [r.getMessage() for r in caplog.records if "child_env" in r.getMessage()]


@pytest.mark.asyncio
async def test_the_first_launch_the_list_would_change_is_logged_once(box, monkeypatch, notices):
    monkeypatch.setenv("HTTPS_PROXY", "http://hidden@proxy")
    lost = len(box.preview("codex")["ordinary"]["left_out"])
    assert (await _launch())["PLANTED"] == "hidden-planted"
    await _launch()
    (said,) = notices()
    assert f"lose {lost} of" in said and "HTTPS_PROXY" in said and "li doctor --child-env" in said
    assert "hidden" not in said


@pytest.mark.asyncio
async def test_a_launch_the_list_would_not_change_logs_nothing(box, monkeypatch, notices):
    monkeypatch.delenv("PLANTED")
    kept = ", ".join(sorted(os.environ.keys() | {"PYTEST_CURRENT_TEST"}))
    box.settings(f"child_env: {{pass: [{kept}]}}")
    await _launch()
    assert not notices()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, ConfigurationError])
async def test_the_notice_never_stops_a_launch(box, notices, error):
    def broken(_env):
        raise error("cannot tell")

    assert (await _launch(broken))["PLANTED"] == "hidden-planted"
    assert len(notices()) == (error is ConfigurationError)
