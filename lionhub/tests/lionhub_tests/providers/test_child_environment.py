# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The list of variables a CLI child agent inherits, and the one login it is handed."""

import ast
import os
import re
import sys
from pathlib import Path

import pytest

import lionhub.providers
from lionhub.agent.subscription_accounts import codex_home_child_env
from lionhub.providers._child_environment import (
    _CLAUDE_BACKENDS,
    _COMMON_NAMES,
    _INHERITED_NAMES_ENV,
    inherit,
    select_antigravity_login,
    select_claude_code_login,
    select_codex_login,
    select_pi_login,
    take_inherited_names,
    with_child_values,
)
from lionhub.providers._cli_subprocess import claude_code_auth_env, ndjson_from_cli


def claude(source, *, passed=(), declared=(), **kwargs):
    login = select_claude_code_login(source, passed=passed, **kwargs)
    return inherit(source, login, passed=passed, declared=declared)


def codex(source, *, passed=(), declared=(), **kwargs):
    return inherit(source, select_codex_login(source, **kwargs), passed=passed, declared=declared)


def stopped(result):
    return {name for stop in result.stops for name in stop.names}


def test_the_record_holds_the_inherited_names_and_not_the_chosen_ones(monkeypatch):
    for name in list(os.environ):
        monkeypatch.delenv(name)
    monkeypatch.setenv("PLANTED", "x")
    monkeypatch.setenv("TMPDIR", "launcher")
    monkeypatch.setenv(_INHERITED_NAMES_ENV, "FORGED")
    env = with_child_values(None, {"TMPDIR": "mine", _INHERITED_NAMES_ENV: "FORGED"})
    env = with_child_values(env, {"CODEX_HOME": "h"})
    assert take_inherited_names(env) == {"PLANTED"}
    assert env == {"PLANTED": "x", "TMPDIR": "mine", "CODEX_HOME": "h"}
    # Nothing inherited is an empty record, which is not the same as none.
    assert take_inherited_names(with_child_values(None, dict(os.environ))) == set()


def test_a_mapping_a_caller_built_gets_no_record():
    env = with_child_values({"PLANTED": "x"}, {"TMPDIR": "mine"})
    assert env == {"PLANTED": "x", "TMPDIR": "mine"}
    assert take_inherited_names(env) is None


def test_a_named_account_keeps_the_record(tmp_path, monkeypatch):
    monkeypatch.setenv("PLANTED", "x")
    monkeypatch.setenv("CODEX_HOME", "launcher")
    names = take_inherited_names(codex_home_child_env(str(tmp_path)))
    assert "PLANTED" in names and "CODEX_HOME" not in names


@pytest.mark.asyncio
async def test_the_child_is_not_handed_the_record():
    code = "import json, os; print(json.dumps({'names': sorted(os.environ)}))"
    env = with_child_values(None, {"CHOSEN": "1"})
    seen = [item async for item in ndjson_from_cli([sys.executable, "-c", code], env=env)]
    assert "CHOSEN" in seen[0]["names"]
    assert _INHERITED_NAMES_ENV not in seen[0]["names"]
    assert _INHERITED_NAMES_ENV in env


def test_a_listed_name_passes_and_an_unlisted_one_does_not():
    source = {"PATH": "/bin", "SENTRY_DSN": "x", "LC_ALL": "C", "LC_PLANTED": "x", "path": "x"}
    result = claude(source)
    assert result.env == {"PATH": "/bin", "LC_ALL": "C"}
    assert set(result.left_out) == {"SENTRY_DSN", "LC_PLANTED", "path"}
    assert not result.stops
    assert claude(source, passed=["SENTRY_DSN"]).env["SENTRY_DSN"] == "x"


def test_a_provider_name_reaches_that_provider_only():
    source = {"CLAUDE_CONFIG_DIR": "c", "CODEX_HOME": "h", "GOOGLE_CLOUD_PROJECT": "p"}
    assert set(claude(source).env) == {"CLAUDE_CONFIG_DIR"}
    assert set(codex(source).env) == {"CODEX_HOME"}
    vertex = {**source, "CLAUDE_CODE_USE_VERTEX": "1"}
    assert "GOOGLE_CLOUD_PROJECT" in claude(vertex).env
    assert "KHIVE_ACTOR" not in claude({"KHIVE_ACTOR": "a"}).env


def test_the_subagent_limits_pass_by_exact_name():
    forms = ("", "_HEAVY", "_CLAUDE", "_CODEX", "_GEMINI", "_PI")
    limits = {f"LIONAGI_MAX_SUBAGENTS{form}": "2" for form in forms}
    source = {**limits, "LIONAGI_MAX_SUBAGENTS_PLANTED": "x", "LIONAGI_X": "1"}
    assert claude(source).env == limits


def test_the_names_are_the_ones_in_the_decision_record():
    record = next(
        path
        for parent in Path(__file__).resolve().parents
        if (path := parent / "docs/adr/ADR-0041-agent-specification-and-branch-construction.md")
        and path.is_file()
    )
    text = record.read_text(encoding="utf-8")
    table = text.split("\nThe list:\n", 1)[1].split("\n\nlionagi sets the agent depth", 1)[0]
    # lionagi starts no Gemini CLI: its gemini-cli provider runs Antigravity CLI.
    rows = [
        row for row in table.splitlines() if row.startswith("| `") and "| Gemini CLI |" not in row
    ]
    written = {name for row in rows for name in re.findall(r"`(\w+)`", row.split("|")[1])}
    assert {"PATH", "CODEX_HOME", "AGY_ADC_AUTH", "AWS_SESSION_TOKEN"} <= written

    logins = [
        select_codex_login({}),
        select_claude_code_login({}),
        *(select_claude_code_login({switch: "1"}) for switch in _CLAUDE_BACKENDS),
        select_antigravity_login({}, api_key=True),
        select_antigravity_login({"AGY_ADC_AUTH": "true"}),
    ]
    listed = _COMMON_NAMES.union(*(login.names for login in logins))
    known = listed.union(*(login.selected | login.alternatives for login in logins))
    assert written - known == set()
    # Its own row, since another provider's row may hold a name this one's lacks.
    (row,) = (row for row in rows if row.startswith("| `AGY_ADC_AUTH`"))
    handed = set().union(*(login.selected | login.names for login in logins[-2:]))
    assert handed - {"GEMINI_API_KEY"} == set(re.findall(r"`(\w+)`", row.split("|")[1]))
    assert {n for n in listed - written if not n.startswith("LIONAGI_MAX_SUBAGENTS_")} == set()


ORDER = [
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_FEDERATION_RULE_ID",
]


@pytest.mark.parametrize("first", range(len(ORDER)))
def test_claude_code_is_handed_the_first_login_that_is_set(first):
    result = claude(dict.fromkeys(ORDER[first:], "x"))
    assert set(result.env) == {ORDER[first]}
    assert not result.stops


def test_an_empty_login_is_not_the_selected_one():
    result = claude({"ANTHROPIC_API_KEY": " ", "CLAUDE_CODE_OAUTH_TOKEN": "x"})
    assert set(result.env) == {"CLAUDE_CODE_OAUTH_TOKEN"}


def test_an_interactive_session_stops_when_the_api_key_could_be_declined():
    source = {"ANTHROPIC_API_KEY": "x", "CLAUDE_CODE_OAUTH_TOKEN": "y"}
    assert not claude(source).stops
    assert stopped(claude(source, interactive=True)) == set(source)
    assert not claude({"ANTHROPIC_API_KEY": "x"}, interactive=True).stops
    earlier = {"ANTHROPIC_AUTH_TOKEN": "x", "ANTHROPIC_API_KEY": "y"}
    assert not claude(earlier, interactive=True).stops
    assert not claude({**earlier, "CLAUDE_CODE_OAUTH_TOKEN": "z"}, interactive=True).stops


def test_a_cloud_backend_gets_its_own_names_only():
    source = {
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "AWS_REGION": "r",
        "AWS_ACCESS_KEY_ID": "a",
        "AWS_SECRET_ACCESS_KEY": "s",
        "ANTHROPIC_API_KEY": "k",
    }
    result = claude(source)
    assert set(result.env) == set(source) - {"ANTHROPIC_API_KEY"}
    assert not result.stops
    off = claude({**source, "CLAUDE_CODE_USE_BEDROCK": "0"})
    assert set(off.env) == {"ANTHROPIC_API_KEY"}


def test_an_unlisted_name_of_the_selected_cloud_stops_the_launch():
    source = {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_ROLE_ARN": "x"}
    assert stopped(claude(source)) == {"AWS_ROLE_ARN"}
    named = claude(source, passed=["AWS_ROLE_ARN"])
    assert "AWS_ROLE_ARN" in named.env and not named.stops
    assert not claude({"AWS_ROLE_ARN": "x"}).stops
    foundry = {"CLAUDE_CODE_USE_FOUNDRY": "1", "AZURE_CLIENT_ID": "x"}
    assert stopped(claude(foundry)) == {"AZURE_CLIENT_ID"}


def test_a_gemini_name_beside_vertex_is_left_out_without_a_stop():
    result = claude({"CLAUDE_CODE_USE_VERTEX": "1", "GOOGLE_API_KEY": "x"})
    assert set(result.env) == {"CLAUDE_CODE_USE_VERTEX"}
    assert not result.stops


def test_a_login_choice_the_list_does_not_cover_stops_the_launch():
    source = {"CLAUDE_CODE_USE_MANTLE": "1"}
    assert stopped(claude(source)) == {"CLAUDE_CODE_USE_MANTLE"}
    named = claude(source, passed=source)
    assert named.env == source and not named.stops
    both = {**source, "ANTHROPIC_API_KEY": "x"}
    assert stopped(claude(both, passed=source)) == set(both)
    descriptor = "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"
    assert stopped(claude({descriptor: "3"})) == {descriptor}


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_a_documented_on_value_selects_the_backend(value):
    source = {"CLAUDE_CODE_USE_BEDROCK": value, "AWS_ACCESS_KEY_ID": "a", "ANTHROPIC_API_KEY": "k"}
    assert set(claude(source).env) == {"CLAUDE_CODE_USE_BEDROCK", "AWS_ACCESS_KEY_ID"}
    assert "AWS_ACCESS_KEY_ID" in claude_code_auth_env(source)


@pytest.mark.parametrize("value", ["", "0", "false", "No", "off"])
def test_a_documented_off_value_selects_no_backend(value):
    source = {"CLAUDE_CODE_USE_BEDROCK": value, "AWS_ACCESS_KEY_ID": "a", "ANTHROPIC_API_KEY": "k"}
    result = claude(source)
    assert set(result.env) == {"ANTHROPIC_API_KEY"} and not result.stops
    assert "AWS_ACCESS_KEY_ID" not in claude_code_auth_env(source)


@pytest.mark.parametrize("name", ["CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_MANTLE"])
def test_a_switch_value_that_is_neither_on_nor_off_stops_the_launch(name):
    assert stopped(claude({name: "enabled"}, passed=[name])) == {name}


@pytest.mark.parametrize("value", ["0", "1", "enabled"])
def test_an_antigravity_mode_value_with_no_documented_meaning_stops_the_launch(value):
    source = {"AGY_ADC_AUTH": value}
    assert stopped(inherit(source, select_antigravity_login(source))) == {"AGY_ADC_AUTH"}


def test_every_engine_a_provider_spawns_has_its_limit_on_the_list():
    root = Path(lionhub.providers.__file__).parent
    engines = {
        keyword.value.value
        for path in root.rglob("*.py")
        for call in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "ndjson_from_cli"
        for keyword in call.keywords
        if keyword.arg == "engine"
    }
    assert {"claude", "codex", "gemini", "pi"} <= engines
    assert {f"LIONAGI_MAX_SUBAGENTS_{engine.upper()}" for engine in engines} <= _COMMON_NAMES


def test_two_backends_at_once_stop_the_launch():
    source = {"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "1"}
    assert stopped(claude(source)) == set(source)


def test_a_bedrock_bearer_token_beside_an_access_key_stops_the_launch():
    source = {
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "AWS_BEARER_TOKEN_BEDROCK": "b",
        "AWS_ACCESS_KEY_ID": "a",
        "AWS_SECRET_ACCESS_KEY": "s",
    }
    result = claude(source)
    assert set(result.env) == {"CLAUDE_CODE_USE_BEDROCK", "AWS_BEARER_TOKEN_BEDROCK"}
    assert stopped(result) == {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"}


def test_antigravity_is_handed_the_names_of_the_selected_mode():
    key = {"GEMINI_API_KEY": "k", "GOOGLE_GEMINI_BASE_URL": "u"}
    adc = {
        "AGY_ADC_AUTH": "true",
        "GOOGLE_APPLICATION_CREDENTIALS": "f",
        "GOOGLE_CLOUD_QUOTA_PROJECT": "p",
        "GOOGLE_CLOUD_LOCATION": "l",
    }
    source = {**key, **adc, "GOOGLE_API_KEY": "g"}

    def env(source, **kwargs):
        return inherit(source, select_antigravity_login(source, **kwargs)).env

    assert env(source, api_key=True) == key
    assert env(source) == adc
    assert env({**source, "AGY_ADC_AUTH": ""}) == {}


def test_pi_is_handed_its_own_key_only():
    source = {"OPENAI_API_KEY": "o", "ANTHROPIC_API_KEY": "a"}
    assert inherit(source, select_pi_login("OPENAI_API_KEY")).env == {"OPENAI_API_KEY": "o"}


def test_pass_never_adds_a_second_login():
    source = {"ANTHROPIC_AUTH_TOKEN": "x", "ANTHROPIC_API_KEY": "y"}
    result = claude(source, passed=["ANTHROPIC_API_KEY"])
    assert "ANTHROPIC_API_KEY" not in result.env
    assert stopped(result) == {"ANTHROPIC_API_KEY"}
    # It selects nothing for another provider.
    other = codex(source, passed=["ANTHROPIC_API_KEY"])
    assert set(other.env) == {"ANTHROPIC_API_KEY"} and not other.stops


def test_a_named_account_is_the_only_login():
    source = {"CLAUDE_CODE_OAUTH_TOKEN": "t", "ANTHROPIC_API_KEY": "k"}
    result = claude(source, account=True)
    assert set(result.env) == {"CLAUDE_CODE_OAUTH_TOKEN"} and not result.stops
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_MANTLE"):
        named = claude({**source, name: "1"}, account=True, passed=[name])
        assert name not in named.env and stopped(named) == {name}


def test_an_address_beside_a_named_account_stops_unless_it_is_named():
    source = {"CLAUDE_CODE_OAUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "https://gateway"}
    assert claude(source).env == source
    assert stopped(claude(source, account=True)) == {"ANTHROPIC_BASE_URL"}
    named = claude(source, account=True, passed=["ANTHROPIC_BASE_URL"])
    assert named.env == source and not named.stops


def test_codex_is_handed_one_login():
    source = {"CODEX_API_KEY": "a", "CODEX_ACCESS_TOKEN": "b", "OPENAI_API_KEY": "c", "MY_KEY": "d"}
    assert set(codex(source).env) == {"CODEX_API_KEY"}
    assert set(codex(source, env_key="MY_KEY").env) == {"MY_KEY"}
    assert set(codex(source, env_key="OPENAI_API_KEY").env) == {"OPENAI_API_KEY"}
    assert not codex(source, account=True).env
    assert stopped(codex(source, interactive=True)) == {"CODEX_API_KEY", "CODEX_ACCESS_TOKEN"}
    assert "CODEX_PLANTED" not in codex({"CODEX_PLANTED": "x"}).env


def test_a_declared_name_passes_only_as_the_selected_login():
    source = {"ANTHROPIC_API_KEY": "k", "Hook_Url": "u", "PATH": "/bin"}
    declared = ["ANTHROPIC_API_KEY", "HOOK_URL"]
    assert set(claude(source, declared=declared, passed=["Hook_Url"]).env) == {
        "ANTHROPIC_API_KEY",
        "PATH",
    }
    assert set(codex(source, declared=declared).env) == {"PATH"}


@pytest.mark.parametrize("value", ["http://u:p@h:1", "u@h:1", "http://[bad@h"])
def test_a_proxy_address_with_a_user_name_stops_the_launch(value):
    result = claude({"HTTPS_PROXY": value, "https_proxy": "http://h:1"})
    assert result.env == {"https_proxy": "http://h:1"}
    assert stopped(result) == {"HTTPS_PROXY"}
    named = claude({"HTTPS_PROXY": value}, passed=["HTTPS_PROXY"])
    assert named.env == {"HTTPS_PROXY": value} and not named.stops


@pytest.mark.parametrize(
    "value", ["https://u:p@h/simple", "https://h/a https://u@h/b", "private=https://u:p@h/simple"]
)
def test_a_package_index_with_a_user_name_is_left_out(value):
    result = claude({"UV_INDEX": value, "PIP_INDEX_URL": "https://h/simple"})
    assert result.env == {"PIP_INDEX_URL": "https://h/simple"}
    assert "UV_INDEX" in result.left_out and not result.stops


def test_no_message_and_no_repr_holds_a_value():
    source = {
        "HTTPS_PROXY": "http://planted:planted@h",
        "CLAUDE_CODE_OAUTH_TOKEN": "planted",
        "SENTRY_DSN": "planted",
        "ANTHROPIC_API_KEY": "planted",
    }
    result = claude(source, interactive=True)
    assert result.stops and result.left_out
    assert "planted" not in repr(result) + repr(result.left_out)
