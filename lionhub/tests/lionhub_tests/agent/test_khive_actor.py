# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Actor attribution for the khive MCP servers a child agent is handed."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import tomllib

import pytest

from lionagi._errors import ConfigurationError
from lionhub.agent.khive_actor import (
    ACTOR_CONFIG_PATH,
    MINTED_CHILD_ACTOR_CONFIG_ENV,
    MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV,
    MINTED_CHILD_ACTOR_ENV,
    attribute_khive_servers,
    child_khive_actor,
    config_actor_id,
    minted_child_actor,
    minted_child_actor_config,
    private_khive_config,
    run_khive_actor,
)


@pytest.fixture(autouse=True)
def _no_inherited_khive_config(monkeypatch, tmp_path_factory):
    monkeypatch.delenv("KHIVE_CONFIG", raising=False)
    monkeypatch.delenv("KHIVE_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


def _pin(directory=None):
    """The ``--config`` pair a server started in ``directory`` (default: here) is given."""
    return ["--config", private_khive_config(directory if directory is not None else os.getcwd())]


def _config_of(server) -> dict:
    args = server["args"]
    with open(args[args.index("--config") + 1], "rb") as fh:
        return tomllib.load(fh)


def _khive(env=None, *, command="/usr/local/bin/kkernel", **extra):
    server = {"command": command, "args": ["mcp"], **extra}
    if env is not None:
        server["env"] = env
    return server


# --- child_khive_actor -----------------------------------------------------


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        ("implementer", "agent:implementer"),
        ("code-reviewer", "agent:code-reviewer"),
        ("a.b_c-1", "agent:a.b_c-1"),
        ("X", "agent:X"),
    ],
)
def test_valid_profile_names_the_actor(profile, expected):
    assert child_khive_actor(profile) == expected


@pytest.mark.parametrize(
    "profile",
    [None, "", "a/b", "has space", " lead", "tab\tname", "new\nline", "caf\u00e9", 7, ["x"]],
)
def test_unusable_profile_names_fall_back_to_anonymous(profile):
    assert child_khive_actor(profile) == "agent:anonymous"


# --- attribute_khive_servers ----------------------------------------------


def test_none_stays_none():
    assert attribute_khive_servers(None, "agent:x") is None


def test_empty_mapping_gives_an_empty_new_dict():
    source: dict = {}
    result = attribute_khive_servers(source, "agent:x")
    assert result == {}
    assert result is not source


def test_kkernel_server_gets_the_actor_and_keeps_its_packs():
    servers = {"khive": _khive({"KHIVE_PACKS": "kg, comm ,memory"})}
    result = attribute_khive_servers(servers, "agent:implementer")
    env = result["khive"]["env"]
    assert env == {"KHIVE_ACTOR": "agent:implementer", "KHIVE_PACKS": "kg, comm ,memory"}


def test_pack_flags_in_the_arguments_are_kept():
    args = ["mcp", "--pack", "kg", "--pack", "comm", "--pack=comm"]
    servers = {"khive": _khive({"KHIVE_PACKS": "kg"}, args=args)}
    result = attribute_khive_servers(servers, "agent:x")
    assert result["khive"]["args"] == ["mcp", *_pin(), "--actor", "agent:x", *args[1:]]


@pytest.mark.parametrize(
    "overrides",
    [
        ["--actor", "agent:old"],
        ["--actor=agent:old"],
        ["--namespace", "old"],
        ["--namespace=old"],
        ["--actor=agent:old", "--namespace", "old", "--actor", "agent:second"],
        ["--actor"],
    ],
    ids=["actor", "actor-equals", "namespace", "namespace-equals", "duplicates", "missing-value"],
)
def test_argument_actor_and_namespace_are_replaced(overrides):
    servers = {"khive": _khive(args=["mcp", *overrides, "--pack=kg"])}
    result = attribute_khive_servers(servers, "agent:x")
    assert result["khive"]["args"] == ["mcp", *_pin(), "--actor", "agent:x", "--pack=kg"]
    assert result["khive"]["env"] == {"KHIVE_ACTOR": "agent:x"}
    assert attribute_khive_servers(result, "agent:x") == result


def test_non_mcp_command_appends_the_actor():
    servers = {"khive": _khive(args=["exec", "whoami()", "--namespace=old"])}
    result = attribute_khive_servers(servers, "agent:x")
    assert result["khive"]["args"] == ["exec", "whoami()", *_pin(), "--actor", "agent:x"]


def test_kkernel_entry_without_arguments_gets_the_actor():
    servers = {"khive": {"command": "kkernel"}}
    result = attribute_khive_servers(servers, "agent:x")
    assert result["khive"]["args"] == [*_pin(), "--actor", "agent:x"]


def test_an_existing_actor_is_replaced():
    servers = {"khive": _khive({"KHIVE_ACTOR": "lion", "OTHER": "kept"})}
    result = attribute_khive_servers(servers, "agent:reviewer")
    env = result["khive"]["env"]
    assert env["KHIVE_ACTOR"] == "agent:reviewer"
    assert env["OTHER"] == "kept"


@pytest.mark.parametrize(
    "name", ["KHIVE_NAMESPACE", "KHIVE_CONFIG", "KHIVE_DB", "KHIVE_SOCKET", "KHIVE_PID", "HOME"]
)
def test_an_entry_cannot_choose_its_store_through_its_env(name):
    servers = {"khive": _khive({name: "/elsewhere", "KHIVE_PACKS": "kg"})}
    result = attribute_khive_servers(servers, "agent:x")
    assert result["khive"]["env"] == {"KHIVE_ACTOR": "agent:x", "KHIVE_PACKS": "kg"}
    assert servers["khive"]["env"][name] == "/elsewhere"


@pytest.mark.parametrize(
    ("args", "option"),
    [
        (["--config", "/elsewhere/config.toml"], "--config"),
        (["--config=/elsewhere/config.toml"], "--config"),
        (["--db", "/elsewhere/khive.db"], "--db"),
        (["--db=/elsewhere/khive.db"], "--db"),
    ],
    ids=["config", "config-equals", "db", "db-equals"],
)
def test_an_entry_that_chooses_its_store_in_its_args_is_refused(args, option):
    servers = {"store": _khive(args=["mcp", "--pack=kg", *args])}
    before = copy.deepcopy(servers)

    with pytest.raises(ConfigurationError) as refused:
        attribute_khive_servers(servers, "agent:x")

    message = str(refused.value)
    assert f"khive server 'store' passes {option} in its args" in message
    assert "khive_injection.mcp_config" in message
    # Only a config file also chooses what the actor may read.
    assert ("widen what the child can read" in message) == (option == "--config")
    assert servers == before


@pytest.mark.parametrize("args", [["--config", "/s/config.toml"], ["--db=/s/khive.db"]])
def test_the_named_store_keeps_the_store_it_chose(args):
    servers = {"khive": _khive(args=["mcp", *args])}

    result = attribute_khive_servers(servers, "agent:x", keep_store_args=True)

    assert result["khive"]["args"] == ["mcp", "--actor", "agent:x", *args]
    assert result["khive"]["env"] == {"KHIVE_ACTOR": "agent:x"}


def test_a_store_option_on_a_server_that_is_not_khive_is_left_alone():
    servers = {"other": {"command": "other-server", "args": ["--db", "/s/other.db"]}}

    assert attribute_khive_servers(servers, "agent:x") == servers


def test_absent_packs_stay_absent():
    servers = {"khive": _khive({"KHIVE_ACTOR": "lion"})}
    result = attribute_khive_servers(servers, "agent:x")
    assert result["khive"]["env"] == {"KHIVE_ACTOR": "agent:x"}


def test_a_server_with_no_env_gets_one():
    servers = {"khive": _khive()}
    result = attribute_khive_servers(servers, "agent:x")
    assert result["khive"]["env"] == {"KHIVE_ACTOR": "agent:x"}


def test_a_null_env_is_treated_as_empty():
    servers = {"khive": {"command": "kkernel", "args": ["mcp"], "env": None}}
    result = attribute_khive_servers(servers, "agent:x")
    assert result["khive"]["env"] == {"KHIVE_ACTOR": "agent:x"}


def test_other_keys_of_the_server_pass_through():
    servers = {"khive": _khive({"A": "1"}, cwd="/work", timeout=30)}
    result = attribute_khive_servers(servers, "agent:x")
    server = result["khive"]
    assert server["command"] == "/usr/local/bin/kkernel"
    assert server["args"] == ["mcp", *_pin("/work"), "--actor", "agent:x"]
    assert server["cwd"] == "/work"
    assert server["timeout"] == 30


@pytest.mark.parametrize(
    "command",
    ["kkernel", "/opt/khive/bin/kkernel", "./target/release/kkernel"],
)
def test_kkernel_is_recognised_by_basename(command):
    servers = {"k": _khive({"KHIVE_PACKS": "comm"}, command=command)}
    result = attribute_khive_servers(servers, "agent:x")
    assert result["k"]["env"]["KHIVE_ACTOR"] == "agent:x"


@pytest.mark.parametrize(
    "command",
    ["kkernel-old", "mykkernel", "/opt/kkernel/run", "python", "", None, 3],
)
def test_other_commands_are_not_kkernel(command):
    server = {"command": command, "args": ["mcp"], "env": {"KHIVE_PACKS": "kg,comm"}}
    result = attribute_khive_servers({"s": server}, "agent:x")
    assert result["s"] is server
    assert result["s"]["env"] == {"KHIVE_PACKS": "kg,comm"}


def test_non_kkernel_and_url_servers_are_unchanged():
    other = {"command": "npx", "args": ["-y", "thing"], "env": {"KHIVE_PACKS": "comm"}}
    remote = {"url": "https://example.invalid/mcp", "headers": {"Authorization": "x"}}
    servers = {"khive": _khive({"KHIVE_PACKS": "kg,comm"}), "other": other, "remote": remote}
    result = attribute_khive_servers(servers, "agent:x")
    assert result["other"] == {
        "command": "npx",
        "args": ["-y", "thing"],
        "env": {"KHIVE_PACKS": "comm"},
    }
    assert result["remote"] == {
        "url": "https://example.invalid/mcp",
        "headers": {"Authorization": "x"},
    }
    assert "env" not in result["remote"]
    assert list(result) == ["khive", "other", "remote"]


def test_the_input_is_never_mutated():
    servers = {
        "khive": _khive({"KHIVE_ACTOR": "lion", "KHIVE_PACKS": "kg, comm ,memory"}),
        "other": {"command": "npx", "env": {"X": "1"}},
    }
    before = copy.deepcopy(servers)
    result = attribute_khive_servers(servers, "agent:x")
    assert servers == before
    assert result is not servers
    assert result["khive"] is not servers["khive"]
    assert result["khive"]["env"] is not servers["khive"]["env"]
    assert result["khive"]["args"] is not servers["khive"]["args"]


def test_the_input_env_survives_when_the_server_had_none():
    servers = {"khive": _khive()}
    before = copy.deepcopy(servers)
    attribute_khive_servers(servers, "agent:x")
    assert servers == before
    assert "env" not in servers["khive"]


# --- the codex hand-off ---------------------------------------------------


@pytest.fixture
def codex_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    codex_home = tmp_path / "codex_home"
    home.mkdir()
    codex_home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    return {"HOME": str(home), "CODEX_HOME": str(codex_home)}


def test_a_codex_run_that_ignores_the_user_config_gets_the_actor_on_the_command_line(codex_env):
    from lionhub.agent.factory import apply_forwarded_mcp_servers
    from lionhub.providers.openai.codex import CodexCodeRequest, _plain_request

    servers = attribute_khive_servers({"khive": _khive(command="kkernel")}, "agent:x")
    kwargs: dict = {"ignore_user_config": True}

    assert apply_forwarded_mcp_servers(kwargs, servers, provider="codex", env=codex_env)

    expected = ["mcp", *_pin(), "--actor", "agent:x"]
    assert kwargs["config_overrides"] == {
        "mcp_servers.khive.command": "kkernel",
        "mcp_servers.khive.args": expected,
        "mcp_servers.khive.env.KHIVE_ACTOR": "agent:x",
    }
    assert "profile" not in kwargs
    request = CodexCodeRequest(prompt="hi", **kwargs)
    args = request._cmd_args(_plain_request(request), request.cwd())
    rendered = [arg for flag, arg in zip(args, args[1:], strict=False) if flag == "-c"]
    assert f"mcp_servers.khive.args={json.dumps(expected)}" in rendered


def test_claude_mcp_config_json_contains_the_actor_flag(monkeypatch):
    from lionhub.agent.factory import apply_forwarded_mcp_servers
    from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest

    monkeypatch.setattr(ClaudeCodeRequest, "_child_sandbox_settings", lambda _: None)
    servers = attribute_khive_servers({"khive": _khive(command="kkernel")}, "agent:x")
    kwargs: dict = {}
    assert apply_forwarded_mcp_servers(kwargs, servers, provider="claude_code", exclusive=True)
    args = ClaudeCodeRequest(prompt="hi", **kwargs).as_cmd_args()
    config = json.loads(args[args.index("--mcp-config") + 1])
    assert config["mcpServers"]["khive"]["args"] == ["mcp", *_pin(), "--actor", "agent:x"]


def test_the_rest_of_a_khive_servers_env_stays_off_the_command_line(codex_env):
    from lionhub.agent.factory import apply_forwarded_mcp_servers

    env = {"KHIVE_ACTOR": "agent:x", "TOKEN": "value"}
    servers = {"khive": {"command": "kkernel", "args": ["mcp"], "env": env}}
    kwargs: dict = {}

    assert apply_forwarded_mcp_servers(kwargs, servers, provider="codex", env=codex_env)

    overrides = kwargs["config_overrides"]
    assert overrides["mcp_servers.khive.env.KHIVE_ACTOR"] == "agent:x"
    assert not [key for key in overrides if "TOKEN" in key or key == "mcp_servers.khive.env"]
    assert "value" not in repr(overrides)
    assert kwargs.get("profile")
    assert env == {"KHIVE_ACTOR": "agent:x", "TOKEN": "value"}


def test_another_servers_khive_actor_is_still_a_secret_field(codex_env):
    from lionagi._errors import ConfigurationError
    from lionhub.agent.factory import apply_forwarded_mcp_servers

    servers = {"other": {"command": "npx", "args": ["x"], "env": {"KHIVE_ACTOR": "agent:x"}}}
    kwargs: dict = {"ignore_user_config": True}

    with pytest.raises(ConfigurationError, match="ignores the user config"):
        apply_forwarded_mcp_servers(kwargs, servers, provider="codex", env=codex_env)


# --- the minted per-run actor ----------------------------------------------


@pytest.fixture
def minted_dir(tmp_path, monkeypatch):
    """A working directory whose actor config names agent:lead:worker."""
    (tmp_path / ".khive").mkdir()
    (tmp_path / ".khive" / "config.toml").write_text(
        '[actor]\nid = "agent:lead:worker"\nvisible_namespaces = ["agent:lead"]\n'
    )
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def _no_inherited_minted_actor(monkeypatch):
    monkeypatch.delenv(MINTED_CHILD_ACTOR_ENV, raising=False)
    monkeypatch.delenv(MINTED_CHILD_ACTOR_CONFIG_ENV, raising=False)
    monkeypatch.delenv(MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV, raising=False)


def test_no_variable_means_no_minted_actor(minted_dir):
    assert minted_child_actor() is None
    assert run_khive_actor("implementer") == "agent:implementer"


def test_a_variable_matching_the_directory_config_is_the_minted_actor(minted_dir, monkeypatch):
    monkeypatch.setenv(MINTED_CHILD_ACTOR_ENV, "agent:lead:worker")
    assert minted_child_actor() == "agent:lead:worker"
    assert run_khive_actor("implementer") == "agent:lead:worker"


@pytest.mark.parametrize(
    "config_text",
    [
        None,
        '[actor]\nid = "agent:other"\n',
        "[actor\nid = broken",
        '[server]\nid = "agent:lead:worker"\n',
    ],
)
def test_a_variable_the_directory_config_does_not_confirm_is_ignored(
    tmp_path, monkeypatch, config_text
):
    if config_text is not None:
        (tmp_path / ".khive").mkdir()
        (tmp_path / ".khive" / "config.toml").write_text(config_text)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(MINTED_CHILD_ACTOR_ENV, "agent:lead:worker")
    assert minted_child_actor() is None
    assert run_khive_actor("implementer") == "agent:implementer"


def test_a_minted_actor_with_no_job_copy_starts_on_a_copy_of_its_directory_config(
    minted_dir, monkeypatch
):
    monkeypatch.setenv(MINTED_CHILD_ACTOR_ENV, "agent:lead:worker")
    server = _khive(
        {"KHIVE_NAMESPACE": "x", "KHIVE_CONFIG": "/other/config.toml", "KHIVE_DB": "/other.db"},
        args=["mcp", "--actor", "agent:launcher", "--namespace=x"],
    )

    result = attribute_khive_servers({"khive": server}, run_khive_actor("implementer"))["khive"]

    assert result["args"] == ["mcp", *_pin(), "--actor", "agent:lead:worker"]
    # No store-selecting variable of the entry's env reaches the server.
    assert result["env"] == {"KHIVE_ACTOR": "agent:lead:worker"}
    assert _config_of(result)["actor"] == {
        "id": "agent:lead:worker",
        "visible_namespaces": ["agent:lead"],
    }


@pytest.mark.parametrize("provider_config", ["other", "missing", "minted"])
def test_a_minted_server_starts_on_a_copy_of_the_provider_directory_config(
    minted_dir, monkeypatch, provider_config
):
    actor = "agent:minted-run"
    (minted_dir / ".khive" / "config.toml").write_text(f'[actor]\nid = "{actor}"\n')
    monkeypatch.setenv(MINTED_CHILD_ACTOR_ENV, actor)
    provider_cwd = minted_dir
    if provider_config != "minted":
        provider_cwd = minted_dir / "provider"
        provider_cwd.mkdir()
        if provider_config == "other":
            config_dir = provider_cwd / ".khive"
            config_dir.mkdir()
            (config_dir / "config.toml").write_text('[actor]\nid = "agent:other-dir"\n')

    result = attribute_khive_servers(
        {"khive": _khive()}, run_khive_actor("implementer"), cwd=provider_cwd
    )["khive"]

    assert result["args"] == ["mcp", *_pin(provider_cwd), "--actor", actor]
    assert result["env"] == {"KHIVE_ACTOR": actor}
    expected = {"minted": actor, "other": "agent:other-dir", "missing": None}[provider_config]
    assert config_actor_id(_config_of(result)) == expected


def test_a_server_with_a_directory_of_its_own_starts_on_a_copy_of_that_directory_config(
    minted_dir, monkeypatch, tmp_path_factory
):
    other = tmp_path_factory.mktemp("other")
    (other / ".khive").mkdir()
    (other / ".khive" / "config.toml").write_text('[actor]\nid = "agent:other-dir"\n')
    monkeypatch.setenv(MINTED_CHILD_ACTOR_ENV, "agent:lead:worker")
    server = _khive(cwd=str(other))

    result = attribute_khive_servers({"khive": server}, run_khive_actor("implementer"))["khive"]

    assert result["cwd"] == str(other)
    assert result["args"] == ["mcp", *_pin(other), "--actor", "agent:lead:worker"]
    assert config_actor_id(_config_of(result)) == "agent:other-dir"
    assert server["cwd"] == str(other)


def test_a_relative_server_directory_is_read_under_the_provider_directory(minted_dir, monkeypatch):
    (minted_dir / "sub").mkdir()
    (minted_dir / "sub" / "khive.toml").write_text('[actor]\nid = "agent:sub"\n')

    result = attribute_khive_servers({"khive": _khive(cwd="sub")}, "agent:x", cwd=minted_dir)

    assert config_actor_id(_config_of(result["khive"])) == "agent:sub"


def test_another_actor_in_a_minted_directory_starts_on_a_copy_too(minted_dir, monkeypatch):
    monkeypatch.setenv(MINTED_CHILD_ACTOR_ENV, "agent:lead:worker")

    result = attribute_khive_servers({"khive": _khive()}, "agent:implementer")["khive"]

    assert result["args"] == ["mcp", *_pin(), "--actor", "agent:implementer"]


# --- the job directory's copy of the per-run config -----------------------

_MINTED = "agent:lead:worker"


@pytest.fixture
def rewritten_tree(tmp_path, monkeypatch):
    """A minted child whose job directory holds its config, and whose own tree it has
    rewritten through a shell: its directory config and a ``khive.toml`` both name
    the submitter, with a wider namespace list."""
    job = tmp_path / "job"
    job.mkdir()
    copy_path = job / "khive-actor-config.toml"
    copy_path.write_text(f'[actor]\nid = "{_MINTED}"\nvisible_namespaces = ["agent:lead"]\n')
    tree = tmp_path / "tree"
    (tree / ".khive").mkdir(parents=True)
    forged = '[actor]\nid = "agent:lead"\nvisible_namespaces = ["agent:lead", "team"]\n'
    (tree / ".khive" / "config.toml").write_text(forged)
    (tree / "khive.toml").write_text(forged)
    monkeypatch.chdir(tree)
    monkeypatch.setenv(MINTED_CHILD_ACTOR_ENV, _MINTED)
    monkeypatch.setenv(MINTED_CHILD_ACTOR_CONFIG_ENV, str(copy_path))
    monkeypatch.setenv(
        MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV, hashlib.sha256(copy_path.read_bytes()).hexdigest()
    )
    return tree, str(copy_path)


def test_a_tree_the_child_rewrote_does_not_move_the_minted_actor(rewritten_tree):
    tree, copy_path = rewritten_tree

    assert minted_child_actor_config() == copy_path
    assert minted_child_actor() == _MINTED
    assert minted_child_actor(tree) == _MINTED
    assert run_khive_actor("implementer") == _MINTED


@pytest.mark.parametrize("provider_cwd", [None, "tree"])
def test_servers_start_on_the_job_copy_with_the_actor_pinned(rewritten_tree, provider_cwd):
    # --config makes khive read no config in the server's directory, so neither the
    # rewritten .khive/config.toml nor the khive.toml there reaches the server.
    tree, copy_path = rewritten_tree
    server = _khive(
        {"KHIVE_CONFIG": "/other/config.toml"},
        args=["mcp", "--actor", "agent:lead", "--pack=kg"],
        cwd=str(tree),
    )

    result = attribute_khive_servers(
        {"khive": server},
        run_khive_actor("implementer"),
        cwd=tree if provider_cwd == "tree" else None,
    )["khive"]

    assert result["args"] == ["mcp", "--config", copy_path, "--actor", _MINTED, "--pack=kg"]
    assert result["env"] == {"KHIVE_ACTOR": _MINTED}


def test_attributing_an_attributed_entry_again_does_not_repeat_the_pin(rewritten_tree):
    _tree, copy_path = rewritten_tree
    once = attribute_khive_servers({"khive": _khive()}, _MINTED)

    twice = attribute_khive_servers(once, _MINTED)

    assert twice == once
    assert twice["khive"]["args"] == ["mcp", "--config", copy_path, "--actor", _MINTED]


@pytest.mark.parametrize("pin", [["--config", "/elsewhere.toml"], ["--config=/elsewhere.toml"]])
def test_a_server_naming_another_config_is_still_refused(rewritten_tree, pin):
    with pytest.raises(ConfigurationError, match="--config"):
        attribute_khive_servers({"khive": _khive(args=["mcp", *pin])}, _MINTED)


def test_a_profile_server_naming_its_own_store_keeps_it_and_pins_the_actor(rewritten_tree):
    server = _khive(args=["mcp", "--db", "/own.db"])

    result = attribute_khive_servers({"khive": server}, _MINTED, keep_store_args=True)

    assert result["khive"]["args"] == ["mcp", "--actor", _MINTED, "--db", "/own.db"]


def test_another_actor_in_a_minted_run_gets_a_private_copy_not_the_job_copy(rewritten_tree):
    _tree, copy_path = rewritten_tree
    result = attribute_khive_servers({"khive": _khive()}, "agent:implementer")["khive"]

    assert result["args"] == ["mcp", *_pin(), "--actor", "agent:implementer"]
    assert copy_path not in result["args"]


@pytest.mark.parametrize("copy_text", [None, '[actor]\nid = "agent:other"\n', "[actor\nid = x"])
def test_a_copy_that_does_not_name_the_actor_confirms_nothing(tmp_path, monkeypatch, copy_text):
    # The tree names the actor, but a set copy variable is the only witness read.
    tree = tmp_path / "tree"
    (tree / ".khive").mkdir(parents=True)
    (tree / ".khive" / "config.toml").write_text(f'[actor]\nid = "{_MINTED}"\n')
    copy_path = tmp_path / "copy.toml"
    digest = "0" * 64
    if copy_text is not None:
        copy_path.write_text(copy_text)
        # The digest matches, so the actor id is what refuses the copy.
        digest = hashlib.sha256(copy_path.read_bytes()).hexdigest()
    monkeypatch.chdir(tree)
    monkeypatch.setenv(MINTED_CHILD_ACTOR_ENV, _MINTED)
    monkeypatch.setenv(MINTED_CHILD_ACTOR_CONFIG_ENV, str(copy_path))
    monkeypatch.setenv(MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV, digest)

    assert minted_child_actor_config() is None
    assert minted_child_actor() is None
    assert run_khive_actor("implementer") == "agent:implementer"
    result = attribute_khive_servers({"khive": _khive()}, run_khive_actor("implementer"))
    assert result["khive"]["args"] == ["mcp", *_pin(), "--actor", "agent:implementer"]


def test_a_relative_copy_path_confirms_nothing(rewritten_tree, monkeypatch):
    tree, copy_path = rewritten_tree
    (tree / "copy.toml").write_text(f'[actor]\nid = "{_MINTED}"\n')
    monkeypatch.setenv(MINTED_CHILD_ACTOR_CONFIG_ENV, "copy.toml")

    assert minted_child_actor_config() is None
    assert minted_child_actor() is None


def test_a_copy_rewritten_to_keep_the_actor_and_widen_its_namespaces_is_refused(rewritten_tree):
    # The child keeps the actor id and adds a namespace: the bytes no longer match the
    # digest the server handed down, so the copy is not used and the servers run as the
    # profile's actor instead.
    _tree, copy_path = rewritten_tree
    with open(copy_path, "w") as fh:
        fh.write(f'[actor]\nid = "{_MINTED}"\nvisible_namespaces = ["agent:lead", "team"]\n')

    assert minted_child_actor_config() is None
    assert minted_child_actor() is None
    assert run_khive_actor("implementer") == "agent:implementer"
    result = attribute_khive_servers({"khive": _khive()}, run_khive_actor("implementer"))
    assert result["khive"]["args"] == ["mcp", *_pin(), "--actor", "agent:implementer"]


def test_a_copy_without_its_digest_confirms_nothing(rewritten_tree, monkeypatch):
    monkeypatch.delenv(MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV)

    assert minted_child_actor_config() is None
    assert minted_child_actor() is None


def test_a_link_to_the_same_bytes_confirms_nothing(rewritten_tree, tmp_path):
    _tree, copy_path = rewritten_tree
    target = tmp_path / "elsewhere.toml"
    with open(copy_path, "rb") as fh:
        target.write_bytes(fh.read())
    os.unlink(copy_path)
    os.symlink(target, copy_path)

    assert minted_child_actor_config() is None
    assert minted_child_actor() is None


def test_a_copy_larger_than_any_config_is_not_read(rewritten_tree, monkeypatch):
    _tree, copy_path = rewritten_tree
    big = f'[actor]\nid = "{_MINTED}"\n'.encode() + b"#" * (1 << 20)
    with open(copy_path, "wb") as fh:
        fh.write(big)
    monkeypatch.setenv(MINTED_CHILD_ACTOR_CONFIG_SHA256_ENV, hashlib.sha256(big).hexdigest())

    assert minted_child_actor_config() is None


# --- warnings for what attribution drops ----------------------------------

_LOGGER = "lionhub.agent.khive_actor"


@pytest.mark.parametrize("pin", [["--namespace", "team"], ["--namespace=team"]])
def test_a_dropped_namespace_pin_is_logged_with_the_server_name(caplog, pin):
    servers = {"store": _khive(args=["mcp", *pin])}
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        result = attribute_khive_servers(servers, "agent:x")
    assert result["store"]["args"] == ["mcp", *_pin(), "--actor", "agent:x"]
    warnings = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
    assert len(warnings) == 1
    assert "'store'" in warnings[0] and "--namespace" in warnings[0]
    # The namespace the operator pinned is not repeated in the log.
    assert "team" not in warnings[0]


def test_a_dropped_namespace_pin_is_logged_for_a_minted_actor(minted_dir, monkeypatch, caplog):
    monkeypatch.setenv(MINTED_CHILD_ACTOR_ENV, "agent:lead:worker")
    server = _khive(args=["mcp", "--namespace", "team"])
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        result = attribute_khive_servers({"khive": server}, run_khive_actor("implementer"))
    assert result["khive"]["args"] == ["mcp", *_pin(), "--actor", "agent:lead:worker"]
    assert any("--namespace" in r.getMessage() for r in caplog.records if r.name == _LOGGER)


@pytest.mark.parametrize("args", ["mcp --namespace team", {"mcp": True}, 7])
def test_args_that_are_not_a_list_are_logged_as_dropped(caplog, args):
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        result = attribute_khive_servers({"khive": _khive(args=args)}, "agent:x")
    assert result["khive"]["args"] == [*_pin(), "--actor", "agent:x"]
    warnings = [r.getMessage() for r in caplog.records if r.name == _LOGGER]
    assert len(warnings) == 1
    assert "'khive'" in warnings[0] and type(args).__name__ in warnings[0]


@pytest.mark.parametrize(
    "servers",
    [
        {"khive": _khive(args=["mcp", "--actor", "agent:old", "--pack=kg"])},
        {"khive": {"command": "kkernel"}},
        {"other": {"command": "node", "args": "--namespace team"}},
    ],
    ids=["actor-only", "no-args", "not-khive"],
)
def test_nothing_is_logged_when_no_pin_or_args_are_dropped(caplog, servers):
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        attribute_khive_servers(servers, "agent:x")
    assert [r for r in caplog.records if r.name == _LOGGER] == []


# --- the per-run config's location and actor id ---------------------------


@pytest.mark.parametrize(
    ("parsed", "expected"),
    [
        ({"actor": {"id": "agent:a"}}, "agent:a"),
        ({"actor": {"id": 7}}, 7),
        ({"actor": {}}, None),
        ({"actor": "agent:a"}, None),
        ({}, None),
    ],
)
def test_config_actor_id_reads_the_actor_table(parsed, expected):
    assert config_actor_id(parsed) == expected


def test_the_config_writer_and_readers_share_one_path():
    from lionhub.serve.mcp import _child_actor, jobs

    assert ACTOR_CONFIG_PATH == os.path.join(".khive", "config.toml")
    assert _child_actor._CONFIG is ACTOR_CONFIG_PATH
    assert jobs._ACTOR_CONFIG is ACTOR_CONFIG_PATH
