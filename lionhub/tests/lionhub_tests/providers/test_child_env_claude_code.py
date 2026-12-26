# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The child_env allow-list at a real spawn of a stand-in for Claude Code."""

import json
import os
import sys
from types import SimpleNamespace

import pytest

from lionagi._errors import ConfigurationError
from lionhub.agent.subscription_accounts import SubscriptionAccount, account_child_env
from lionhub.providers._child_environment import with_child_values
from lionhub.providers.anthropic import claude_code as cc
from lionhub.providers.anthropic import claude_settings_probe
from lionhub.providers.anthropic._child_env import ClaudeLaunch

MANAGED = "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST"

_PROGRAM = """#!{python}
import json, os, sys
args = sys.argv[1:]
if args == ["--version"]:
    sys.exit(print("2.1.400 (Claude Code)"))
path = args[args.index("--settings") + 1] if "--settings" in args else None
seen = {{"type": "seen", "env": dict(os.environ), "args": args, "path": path}}
if path and not path.startswith("{{"):
    seen["mode"] = os.stat(path).st_mode & 0o777
    seen["settings"] = json.load(open(path))
print(json.dumps(seen))
"""


@pytest.fixture
def box(tmp_path, monkeypatch):
    program = tmp_path / "claude"
    program.write_text(_PROGRAM.format(python=sys.executable))
    program.chmod(0o755)
    monkeypatch.setattr(cc, "CLAUDE_CLI", str(program))
    home, work = tmp_path / "home", tmp_path / "work"
    (home / ".claude").mkdir(parents=True)
    work.mkdir()
    for name in list(os.environ):
        if name.startswith(("ANTHROPIC_", "CLAUDE_", "AWS_")) or name.upper().endswith("_PROXY"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path))
    monkeypatch.setenv("PLANTED", "x")
    monkeypatch.chdir(work)

    def mode(text):
        (tmp_path / "settings.yaml").write_text(f"child_env: {{{text}}}")

    def user(**env):
        (home / ".claude" / "settings.json").write_text(json.dumps({"env": env}))

    async def run(**fields):
        fields.setdefault("setting_sources", "user")
        request = cc.ClaudeCodeRequest(prompt="hi", repo=work, **fields)
        return [x async for x in cc._ndjson_from_cli(request)][0]

    mode("mode: allow-list")
    return SimpleNamespace(mode=mode, user=user, run=run, tmp=tmp_path, work=work)


@pytest.mark.asyncio
async def test_the_list_applies_and_the_settings_travel_in_a_private_file(box, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "token")
    monkeypatch.setenv("HTTPS_PROXY", "http://mine")
    own = json.dumps({"model": "kept", "env": {"ORDINARY": "1", MANAGED: "0"}})
    seen = await box.run(settings=own)
    env, pinned = seen["env"], seen["settings"]["env"]
    assert env["ANTHROPIC_API_KEY"] == "key" and env[MANAGED] == "1" and "PATH" in env
    assert not {"PLANTED", "CLAUDE_CODE_OAUTH_TOKEN", "DISABLE_TELEMETRY"} & env.keys()
    assert seen["settings"]["model"] == "kept" and pinned["ORDINARY"] == "1"
    assert pinned[MANAGED] == "1" and pinned["HTTPS_PROXY"] == "http://mine"
    assert pinned["NODE_EXTRA_CA_CERTS"] == ""
    assert pinned["CLAUDE_CODE_CERT_STORE"] == "bundled,system"
    assert seen["mode"] == 0o600 and seen["args"].count("--settings") == 1
    assert not os.path.exists(seen["path"])


@pytest.mark.asyncio
async def test_inherit_mode_changes_nothing(box):
    box.mode("mode: inherit")
    seen = await box.run()
    assert seen["env"]["PLANTED"] == "x"
    assert MANAGED not in seen["env"] and seen["path"] is None


@pytest.mark.asyncio
async def test_the_operators_own_settings_supply_the_login_and_the_address(box, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-the-shell")
    box.user(
        ANTHROPIC_API_KEY="from-settings",
        ANTHROPIC_BASE_URL="http://gateway",
        CLAUDE_CODE_CLIENT_CERT="/cert",
    )
    seen = await box.run()
    assert seen["env"]["ANTHROPIC_API_KEY"] == "from-settings"
    assert seen["env"]["ANTHROPIC_BASE_URL"] == "http://gateway"
    assert seen["settings"]["env"]["CLAUDE_CODE_CLIENT_CERT"] == "/cert"
    # Not loaded by the child, so not read for it.
    seen = await box.run(setting_sources="")
    assert seen["env"]["ANTHROPIC_API_KEY"] == "from-the-shell"
    assert "ANTHROPIC_BASE_URL" not in seen["env"]


@pytest.mark.asyncio
async def test_settings_that_cannot_be_read_stop_the_launch(box):
    (box.tmp / "home" / ".claude" / "settings.json").write_text('{"hidden-value')
    with pytest.raises(ConfigurationError, match="could not be read") as caught:
        await box.run()
    assert "hidden-value" not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("sources", [None, "user,project", "local"])
async def test_a_launch_that_loads_project_settings_stops(box, sources):
    started = []
    with pytest.raises(ConfigurationError, match="loads the project's Claude Code settings"):
        await box.run(setting_sources=sources, on_spawn=started.append)
    assert not started


@pytest.mark.asyncio
async def test_a_checked_version_loads_project_settings_and_names_what_it_ignores(box, caplog):
    passed = {name: {"passed": True} for name in claude_settings_probe.REQUIRED_ARMS}
    claude_settings_probe.write_record(cc.CLAUDE_CLI, passed, {})
    (box.work / ".claude").mkdir()
    block = {"ANTHROPIC_BASE_URL": "http://hidden", "HTTPS_PROXY": "http://hidden", "ORDINARY": "1"}
    (box.work / ".claude" / "settings.local.json").write_text(json.dumps({"env": block}))
    seen = await box.run(setting_sources=None)
    assert "ANTHROPIC_BASE_URL" not in seen["env"]
    assert seen["settings"]["env"]["HTTPS_PROXY"] == ""
    said = [r.getMessage() for r in caplog.records if "settings.local.json" in r.getMessage()]
    assert len(said) == 1 and "sets ANTHROPIC_BASE_URL, HTTPS_PROXY;" in said[0]
    assert "hidden" not in caplog.text and "ORDINARY" not in said[0]
    # A file the launch does not load is not named.
    caplog.clear()
    await box.run(setting_sources="user,project")
    assert "settings.local.json" not in caplog.text
    # The record says nothing of an interactive session.
    session = ClaudeLaunch(box.work, interactive=True).login(os.environ)
    assert any("interactive session has no check" in stop.reason for stop in session.stops)


@pytest.mark.asyncio
async def test_telemetry_stays_off_on_a_cloud_backend_and_where_the_operator_turned_it_off(
    box, monkeypatch
):
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "b")
    env = (await box.run())["env"]
    assert env["DISABLE_TELEMETRY"] == "1" and env["AWS_BEARER_TOKEN_BEDROCK"] == "b"
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK")
    monkeypatch.setenv("DISABLE_TELEMETRY", "yes")
    env = (await box.run())["env"]
    assert env["DISABLE_TELEMETRY"] == "yes" and "AWS_BEARER_TOKEN_BEDROCK" not in env


def _account(tmp_path, extra=None):
    account = SubscriptionAccount("one", "claude_code", "file", (str(tmp_path / "none"),))
    env, skip = account_child_env(account, with_child_values(None, extra), token="account-token")
    return {"env": env, "secret_fill_skip": skip}


@pytest.mark.asyncio
async def test_a_named_account_is_the_only_login(box, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    box.user(ANTHROPIC_AUTH_TOKEN="other", CLAUDE_CODE_OAUTH_TOKEN="other")
    env = (await box.run(**_account(box.tmp)))["env"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "account-token"
    assert not {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"} & env.keys()
    box.mode("mode: allow-list, pass: [ANTHROPIC_API_KEY]")
    with pytest.raises(ConfigurationError, match="ANTHROPIC_API_KEY: .*second login"):
        await box.run(**_account(box.tmp))


@pytest.mark.asyncio
async def test_an_address_in_the_environment_is_not_the_accounts(box, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://gateway")
    with pytest.raises(ConfigurationError, match="ANTHROPIC_BASE_URL") as caught:
        await box.run(**_account(box.tmp))
    assert "gateway" not in str(caught.value)
    chosen = _account(box.tmp, {"ANTHROPIC_BASE_URL": "http://chosen"})
    assert (await box.run(**chosen))["env"]["ANTHROPIC_BASE_URL"] == "http://chosen"
    box.mode("mode: allow-list, pass: [ANTHROPIC_BASE_URL]")
    env = (await box.run(**_account(box.tmp)))["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://gateway"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "account-token"
