# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Exclusive MCP selections cover Codex project configuration at launch."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
from pathlib import Path

import pytest

from lionagi._errors import ConfigurationError, _ExclusiveMcpSelectionError
from lionhub.agent.factory import apply_forwarded_mcp_servers
from lionhub.providers.openai import _codex_project_layers as project_layers
from lionhub.providers.openai import codex as codex_mod
from lionhub.providers.openai.codex import CodexCodeRequest


def _forbid(*_args, **_kwargs):
    raise AssertionError("offline test forbids process, signal, and network operations")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, _forbid)
    for name in ("create_subprocess_exec", "create_subprocess_shell"):
        monkeypatch.setattr(asyncio, name, _forbid)
    for name in ("kill", "killpg", "system"):
        monkeypatch.setattr(os, name, _forbid, raising=False)
    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, _forbid)
    monkeypatch.setattr(socket, "create_connection", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        '[mcp_servers.keep]\ncommand = "keep-mcp"\n'
        '[mcp_servers.ambient]\ncommand = "ambient-mcp"\n',
        encoding="utf-8",
    )
    project = tmp_path / "outer" / "repo" / "work"
    project.mkdir(parents=True)
    git_dir = project.parent / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    with (codex_home / "config.toml").open("a", encoding="utf-8") as user_config:
        user_config.write(f'\n[projects."{project.parent}"]\ntrust_level = "trusted"\n')
    env = {"HOME": str(home), "CODEX_HOME": str(codex_home)}
    monkeypatch.setattr(project_layers, "_SYSTEM_CONFIG", tmp_path / "system-config.toml")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    # Do not let a host-specific ancestor supply a project layer unnoticed.
    assert list(project_layers.project_layers(tmp_path, env)) == []
    calls = []

    async def fake_stream(cmd, **kwargs):
        prepare = kwargs.get("_prepare_argv")
        if prepare is not None:
            cmd = prepare(dict(kwargs.get("env") or os.environ))
        calls.append((list(cmd), kwargs))
        if False:
            yield None

    monkeypatch.setattr(codex_mod, "CODEX_CLI", "codex")
    # The synthetic repository has no linked Git worktrees to discover.
    monkeypatch.setattr(codex_mod, "_linked_worktree_git_writable_roots", lambda _cwd: ())
    monkeypatch.setattr(codex_mod, "ndjson_from_cli", fake_stream)
    return project, env, calls


def _project_config(directory: Path, content: str | bytes) -> Path:
    parent = directory / ".codex"
    parent.mkdir(parents=True, exist_ok=True)
    path = parent / "config.toml"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _request(project, env, *, servers=None, allowed_names=None, exclusive=True):
    if servers is None:
        servers = {"selected": {"command": "selected-mcp"}}
    kwargs = {}
    assert apply_forwarded_mcp_servers(
        kwargs,
        servers,
        provider="codex",
        exclusive=exclusive,
        allowed_names=allowed_names,
        env=env,
    )
    return CodexCodeRequest(prompt="synthetic", repo=project, env=env, **kwargs)


async def _run(request):
    return [item async for item in codex_mod._ndjson_from_cli(request)]


@pytest.mark.asyncio
async def test_missing_cli_refuses_before_secret_fill_or_census(tmp_path, monkeypatch):
    import lionhub.providers._cli_subprocess as cli_sub

    seen = []

    async def fill(*args, **kwargs):
        seen.append("secret fill")
        raise AssertionError("secret fill must not run")

    def census(*args, **kwargs):
        seen.append("census")
        raise AssertionError("census must not run")

    monkeypatch.setattr(codex_mod, "CODEX_CLI", None)
    monkeypatch.setattr(cli_sub, "fill_declared_secrets_and_names", fill)
    monkeypatch.setattr(codex_mod, "_exclusive_cmd_args", census)
    request = CodexCodeRequest(prompt="x", repo=tmp_path, exclusive_mcp_names=["selected"])
    with pytest.raises(RuntimeError, match="Codex CLI not found"):
        await _run(request)
    assert seen == []


def _config_args(call):
    args = call[0]
    return [args[index + 1] for index, value in enumerate(args[:-1]) if value == "-c"]


@pytest.mark.parametrize("names", [["selected"], []])
def test_exclusive_request_refuses_public_argv_without_launch_check(fixture, names):
    project, env, _ = fixture
    request = CodexCodeRequest(prompt="synthetic", repo=project, env=env, exclusive_mcp_names=names)
    with pytest.raises(_ExclusiveMcpSelectionError, match="launch-time configuration check"):
        request.as_cmd_args()


def test_exclusive_public_argv_refuses_a_nonexclusive_supplied_snapshot(fixture):
    project, env, _ = fixture
    request = CodexCodeRequest(prompt="synthetic", repo=project, env=env, exclusive_mcp_names=[])
    other = CodexCodeRequest(prompt="synthetic", repo=project, env=env)
    with pytest.raises(_ExclusiveMcpSelectionError, match="launch-time configuration check"):
        request.as_cmd_args(plain=codex_mod._plain_request(other))


@pytest.mark.asyncio
async def test_exclusive_project_trust_override_has_selection_refusal_type(fixture):
    from lionagi._errors import _ExclusiveMcpSelectionError

    project, env, calls = fixture
    request = _request(project, env)
    request.config_overrides["project_root_markers"] = ["marker"]
    with pytest.raises(_ExclusiveMcpSelectionError, match="project trust or root markers"):
        await _run(request)
    assert not calls


def test_exclusive_names_field_is_sorted_unique_and_serializable(fixture):
    project, env, _ = fixture
    request = CodexCodeRequest(
        prompt="x", repo=project, env=env, exclusive_mcp_names=["z", "a", "z"]
    )
    assert request.exclusive_mcp_names == ["a", "z"]
    assert request.model_dump()["exclusive_mcp_names"] == ["a", "z"]
    with pytest.raises(TypeError, match="list of strings"):
        CodexCodeRequest(prompt="x", repo=project, env=env, exclusive_mcp_names=[1])


def test_endpoint_preserves_request_workspace_where_dev_dropped_it(fixture, monkeypatch):
    project, env, _ = fixture
    request = _request(project, env)
    endpoint = codex_mod.CodexCLIEndpoint()
    assert endpoint.create_payload(request)[0]["request"].cwd() == project
    monkeypatch.setattr(
        codex_mod.CodexCLIEndpoint,
        "_carried_runtime_state",
        codex_mod.AgenticHandlersMixin._carried_runtime_state,
    )
    assert endpoint.create_payload(request)[0]["request"].cwd() != project


def test_census_proven_loaded_and_allowed(fixture):
    project, env, _ = fixture
    _project_config(
        project.parent,
        '[mcp_servers.selected]\ncommand = "selected"\n[mcp_servers.extra]\ncommand = "extra"\n',
    )
    assert project_layers.project_mcp_server_names(project, env, {"selected"}) == {"extra"}


def test_census_skips_proven_untrusted(fixture):
    project, env, _ = fixture
    with (Path(env["CODEX_HOME"]) / "config.toml").open("a", encoding="utf-8") as config:
        config.write(f'\n[projects."{project}"]\ntrust_level = "untrusted"\n')
    _project_config(project, '[mcp_servers.extra]\ncommand = "extra"\n')
    assert project_layers.project_mcp_server_names(project, env, set()) == set()


def test_census_refuses_extra_above_project_root(fixture):
    project, env, _ = fixture
    path = _project_config(project.parent.parent, '[mcp_servers.extra]\ncommand = "extra"\n')
    with pytest.raises(ConfigurationError, match="above the proven project root") as error:
        project_layers.project_mcp_server_names(project, env, set())
    assert str(path) in str(error.value)
    assert "extra" in str(error.value)


def test_allowed_only_layer_above_root_needs_no_override(fixture):
    project, env, _ = fixture
    _project_config(project.parent.parent, '[mcp_servers.selected]\ncommand = "selected"\n')
    assert project_layers.project_mcp_server_names(project, env, {"selected"}) == set()


def test_census_refuses_unproven_linked_repository_trust(fixture):
    project, env, _ = fixture
    git = project.parent / ".git"
    git.rename(project.parent / "git-metadata")
    git.write_text("gitdir: ../git-metadata\n")
    config = Path(env["CODEX_HOME"]) / "config.toml"
    config.write_text('[mcp_servers.keep]\ncommand = "keep"\n')
    _project_config(project.parent, '[mcp_servers.extra]\ncommand = "extra"\n')
    with pytest.raises(ConfigurationError, match="repository trust cannot be determined"):
        project_layers.project_mcp_server_names(project, env, set())


def test_census_refuses_git_directory_without_head(fixture):
    project, env, _ = fixture
    fake_git = project / ".git"
    fake_git.mkdir()
    _project_config(project, '[mcp_servers.extra]\ncommand = "extra"\n')
    with (Path(env["CODEX_HOME"]) / "config.toml").open("a") as config:
        config.write(f'\n[projects."{project}"]\ntrust_level = "trusted"\n')
    with pytest.raises(ConfigurationError, match="has no HEAD") as error:
        project_layers.project_mcp_server_names(project, env, set())
    assert str(fake_git) in str(error.value)


def test_census_uses_canonical_trust_for_linked_workspace(fixture):
    project, env, _ = fixture
    link = project.parent.parent / "linked-repo"
    link.symlink_to(project.parent, target_is_directory=True)
    _project_config(project.parent, '[mcp_servers.extra]\ncommand = "extra"\n')
    assert project_layers.project_mcp_server_names(link / "work", env, set()) == {"extra"}


@pytest.mark.parametrize(
    "content", ["[mcp_servers]\nextra = 3\n", "[mcp_servers.extra]\nenabled = true\n"]
)
def test_census_refuses_unproven_server_definitions(fixture, content):
    project, env, _ = fixture
    path = _project_config(project.parent, content)
    with pytest.raises(ConfigurationError, match="definitions cannot be proven") as error:
        project_layers.project_mcp_server_names(project, env, set())
    assert str(path) in str(error.value)


def test_census_root_markers_change_the_verdict(fixture):
    project, env, _ = fixture
    (project / ".custom-root").mkdir()
    _project_config(project.parent, '[mcp_servers.extra]\ncommand = "extra"\n')
    assert project_layers.project_mcp_server_names(project, env, set()) == {"extra"}
    path = Path(env["CODEX_HOME"]) / "config.toml"
    path.write_text('project_root_markers = [".custom-root"]\n' + path.read_text())
    with pytest.raises(ConfigurationError, match="above the proven project root"):
        project_layers.project_mcp_server_names(project, env, set())


@pytest.mark.parametrize("content", ["bad =", b"\xff"])
def test_census_unreadable_project_is_refused(fixture, content):
    project, env, _ = fixture
    path = _project_config(project.parent, content)
    with pytest.raises(ConfigurationError) as error:
        project_layers.project_mcp_server_names(project, env, set())
    assert str(path) in str(error.value)


@pytest.mark.asyncio
async def test_new_project_server_is_disabled_on_each_launch_and_copy(fixture):
    project, env, calls = fixture
    request = _request(project, env)
    await _run(request)
    assert len(calls) == 1
    assert not any(arg.startswith("mcp_servers.project_only.") for arg in _config_args(calls[-1]))

    # This layer appears after the request was created; both it and a later change
    # must be inspected where the process would actually start.
    _project_config(project.parent, '[mcp_servers.project_only]\ncommand = "project-mcp"\n')
    await _run(request)
    assert "mcp_servers.project_only.enabled=false" in _config_args(calls[-1])
    assert any(arg.startswith("mcp_servers.selected.command=") for arg in _config_args(calls[-1]))

    _project_config(
        project.parent,
        '[mcp_servers.project_only]\ncommand = "project-mcp"\n'
        '[mcp_servers.later]\ncommand = "later-mcp"\n',
    )
    await _run(request.model_copy(deep=True))
    assert "mcp_servers.project_only.enabled=false" in _config_args(calls[-1])
    assert "mcp_servers.later.enabled=false" in _config_args(calls[-1])
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_allowed_project_names_are_retained(fixture):
    project, env, calls = fixture
    _project_config(
        project.parent,
        '[mcp_servers.permitted]\ncommand = "project-permitted"\n'
        '[mcp_servers.excluded]\ncommand = "project-excluded"\n',
    )
    # `permitted` is selected by name and not forwarded, so a project layer may declare it:
    # the same-name refusal covers forwarded servers only, and this run starts.
    request = _request(project, env, allowed_names=["permitted", "keep"])
    await _run(request)
    args = _config_args(calls[-1])
    # The forwarded server still reaches codex beside the retained project servers.
    assert any(arg.startswith("mcp_servers.selected.command=") for arg in args)
    assert "mcp_servers.excluded.enabled=false" in args
    assert "mcp_servers.permitted.enabled=false" not in args
    assert "mcp_servers.keep.enabled=false" not in args


@pytest.mark.asyncio
async def test_empty_described_set_with_user_allowlist_retains_project_allowlist(fixture):
    project, env, calls = fixture
    _project_config(
        project.parent,
        '[mcp_servers.permitted]\ncommand = "project-permitted"\n'
        '[mcp_servers.excluded]\ncommand = "project-excluded"\n',
    )
    request = _request(project, env, servers={}, allowed_names=["keep", "permitted"])
    assert not request.ignore_user_config
    await _run(request)
    args = _config_args(calls[-1])
    assert "mcp_servers.excluded.enabled=false" in args
    assert "mcp_servers.permitted.enabled=false" not in args
    assert "mcp_servers.keep.enabled=false" not in args


@pytest.mark.asyncio
async def test_empty_described_set_keeps_project_only_allowed_name(fixture):
    project, env, calls = fixture
    _project_config(project.parent, '[mcp_servers.permitted]\ncommand = "project-permitted"\n')
    request = _request(project, env, servers={}, allowed_names=["permitted"])
    assert not request.ignore_user_config
    assert request.exclusive_mcp_names == ["permitted"]
    await _run(request)
    args = _config_args(calls[-1])
    assert "mcp_servers.permitted.enabled=false" not in args
    assert "mcp_servers.ambient.enabled=false" in args


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", ["keep", "absent"])
async def test_empty_described_set_keeps_user_or_absent_allowlist(fixture, allowed):
    project, env, calls = fixture
    request = _request(project, env, servers={}, allowed_names=[allowed])
    assert not request.ignore_user_config
    assert request.exclusive_mcp_names == [allowed]
    await _run(request)
    args = _config_args(calls[-1])
    assert f"mcp_servers.{allowed}.enabled=false" not in args
    assert "mcp_servers.ambient.enabled=false" in args
    if allowed == "absent":
        assert not any(arg.startswith("mcp_servers.absent.") for arg in args)


@pytest.mark.asyncio
async def test_explicit_empty_allowlist_takes_ignore_user_shortcut(fixture):
    project, env, calls = fixture
    request = _request(project, env, servers={}, allowed_names=[])
    assert request.ignore_user_config
    assert request.exclusive_mcp_names == []
    await _run(request)
    assert "--ignore-user-config" in calls[-1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["malformed", "invalid-utf8", "not-a-file"])
async def test_unreadable_or_unparseable_project_layer_refuses_before_spawn(fixture, bad):
    project, env, calls = fixture
    request = _request(project, env)
    path = _project_config(project.parent, "model = ")
    if bad == "invalid-utf8":
        path.write_bytes(b"\xff")
    elif bad == "not-a-file":
        path.unlink()
        path.mkdir()
    with pytest.raises(ConfigurationError) as refusal:
        await _run(request)
    assert str(path) in str(refusal.value)
    assert calls == []


@pytest.mark.asyncio
async def test_empty_exclusive_set_keeps_existing_ignore_user_config_guard(fixture):
    project, env, calls = fixture
    request = _request(project, env, servers={})
    assert request.ignore_user_config is True
    assert request.exclusive_mcp_names == []
    await _run(request)
    assert "--ignore-user-config" in calls[-1][0]
    path = _project_config(project.parent, '[mcp_servers.leak]\ncommand = "leak-mcp"\n')
    with pytest.raises(ConfigurationError) as refusal:
        await _run(request)
    assert str(path) in str(refusal.value)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_empty_exclusive_renders_system_disable_override(fixture):
    """Check argv only; no Codex process starts here.

    Codex rust-v0.162.1 loads the system layer even when exec ignores user config:
    https://github.com/openai/codex/blob/rust-v0.162.1/codex-rs/config/src/loader/mod.rs#L256-L274
    https://github.com/openai/codex/blob/rust-v0.162.1/codex-rs/config/src/loader/mod.rs#L485-L501
    """
    project, env, calls = fixture
    project_layers._SYSTEM_CONFIG.write_text('[mcp_servers.system]\ncommand = "system"\n')
    request = _request(project, env, servers={})
    await _run(request)
    assert "mcp_servers.system.enabled=false" in _config_args(calls[-1])


@pytest.mark.asyncio
async def test_empty_exclusive_refuses_system_root_profile(fixture):
    project, env, calls = fixture
    project_layers._SYSTEM_CONFIG.write_text('profile = "late"\n')
    request = _request(project, env, servers={})
    with pytest.raises(ConfigurationError, match="root profile"):
        await _run(request)
    assert not calls


@pytest.mark.asyncio
async def test_ignore_user_without_exclusive_carrier_leaves_system_unchanged(fixture):
    project, env, calls = fixture
    project_layers._SYSTEM_CONFIG.write_text('[mcp_servers.system]\ncommand = "system"\n')
    request = CodexCodeRequest(prompt="x", repo=project, env=env, ignore_user_config=True)
    await _run(request)
    assert "mcp_servers.system.enabled=false" not in _config_args(calls[-1])


@pytest.mark.asyncio
async def test_nonexclusive_request_is_unaffected_by_later_project_layer(fixture):
    project, env, calls = fixture
    request = _request(project, env, exclusive=False)
    await _run(request)
    before = calls[-1][0]
    _project_config(project.parent, '[mcp_servers.project_only]\ncommand = "project-mcp"\n')
    await _run(request)
    assert calls[-1][0] == before
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_outer_ancestor_project_layer_is_checked(fixture):
    project, env, calls = fixture
    request = _request(project, env)
    _project_config(project.parent.parent, '[mcp_servers.ancestor]\ncommand = "ancestor-mcp"\n')
    with pytest.raises(ConfigurationError, match="above the proven project root"):
        await _run(request)
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["projects", "projects./tmp.trust_level", "project_root_markers"])
async def test_trust_and_root_overrides_refused_before_launch(fixture, key):
    project, env, calls = fixture
    request = _request(project, env)
    request.config_overrides[key] = "untrusted"
    with pytest.raises(ConfigurationError, match="project trust or root markers"):
        await _run(request)
    assert not calls


@pytest.mark.asyncio
async def test_trust_is_rechecked_for_each_launch(fixture):
    project, env, calls = fixture
    path = _project_config(project.parent, '[mcp_servers.extra]\ncommand = "extra"\n')
    request = _request(project, env)
    await _run(request)
    assert "mcp_servers.extra.enabled=false" in _config_args(calls[-1])
    config = Path(env["CODEX_HOME"]) / "config.toml"
    config.write_text(
        config.read_text().replace('trust_level = "trusted"', 'trust_level = "untrusted"')
    )
    await _run(request.model_copy(deep=True))
    assert "mcp_servers.extra.enabled=false" not in _config_args(calls[-1])
    assert path.exists()


@pytest.mark.asyncio
async def test_user_config_names_are_rechecked_on_each_launch(fixture):
    project, env, calls = fixture
    request = _request(project, env, allowed_names=["keep"])
    await _run(request)
    assert "mcp_servers.ambient.enabled=false" in _config_args(calls[-1])
    config = Path(env["CODEX_HOME"]) / "config.toml"
    text = config.read_text().replace(
        '[mcp_servers.ambient]\ncommand = "ambient-mcp"\n',
        '[mcp_servers.late]\ncommand = "late"\n',
    )
    config.write_text(text)
    await _run(request.model_copy(deep=True))
    args = _config_args(calls[-1])
    assert "mcp_servers.late.enabled=false" in args
    assert "mcp_servers.ambient.enabled=false" not in args


@pytest.mark.asyncio
async def test_system_config_server_is_disabled_at_launch(fixture):
    project, env, calls = fixture
    project_layers._SYSTEM_CONFIG.write_text('[mcp_servers.system]\ncommand = "system"\n')
    await _run(_request(project, env))
    assert "mcp_servers.system.enabled=false" in _config_args(calls[-1])


@pytest.mark.asyncio
async def test_system_profile_table_is_checked(fixture):
    project, env, calls = fixture
    project_layers._SYSTEM_CONFIG.write_text(
        '[profiles.custom.mcp_servers.leak]\ncommand = "secret"\n'
    )
    request = _request(project, env).model_copy(update={"profile": "custom"})
    with pytest.raises(ConfigurationError):
        await _run(request)
    assert not calls


@pytest.mark.asyncio
async def test_system_root_profile_is_refused(fixture):
    project, env, calls = fixture
    request = _request(project, env)
    path = project_layers._SYSTEM_CONFIG
    path.write_text('profile = "late"\n')
    with pytest.raises(ConfigurationError, match="root profile") as error:
        await _run(request)
    assert str(path) in str(error.value)
    assert not calls


@pytest.mark.asyncio
async def test_census_and_argv_use_one_cwd_snapshot(fixture, monkeypatch):
    project, env, calls = fixture
    _project_config(project.parent, '[mcp_servers.extra]\ncommand = "extra"\n')
    request = _request(project, env)
    observed = []

    def changing_cwd(_request):
        observed.append(None)
        return project if len(observed) == 1 else project.parent.parent

    monkeypatch.setattr(CodexCodeRequest, "cwd", changing_cwd)
    await _run(request)
    args = calls[-1][0]
    assert args[args.index("-C") + 1] == str(project)
    assert "mcp_servers.extra.enabled=false" in _config_args(calls[-1])
    assert len(observed) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["user", "project"])
async def test_root_profile_written_after_request_refuses_before_launch(fixture, source):
    project, env, calls = fixture
    request = _request(project, env)
    if source == "user":
        path = Path(env["CODEX_HOME"]) / "config.toml"
        path.write_text('profile = "late"\n' + path.read_text())
    else:
        path = _project_config(project.parent, 'profile = "late"\n')
    with pytest.raises(ConfigurationError, match="root profile") as error:
        await _run(request)
    assert str(path) in str(error.value)
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe", ["mcp_servers", "projects", "project_root_markers"])
async def test_selected_profile_with_policy_keys_refuses(fixture, unsafe):
    project, env, calls = fixture
    request = _request(project, env).model_copy(update={"profile": "custom"})
    path = Path(env["CODEX_HOME"]) / "custom.config.toml"
    path.write_text(
        f"{unsafe} = {{}}\n" if unsafe != "project_root_markers" else f"{unsafe} = []\n"
    )
    with pytest.raises(ConfigurationError) as error:
        await _run(request)
    assert str(path) in str(error.value)
    assert not calls


@pytest.mark.asyncio
async def test_selected_profile_without_policy_keys_is_allowed(fixture):
    project, env, calls = fixture
    request = _request(project, env).model_copy(update={"profile": "custom"})
    (Path(env["CODEX_HOME"]) / "custom.config.toml").write_text('model = "example"\n')
    await _run(request)
    assert "-p" in calls[-1][0]


@pytest.mark.asyncio
async def test_profile_selected_by_override_is_checked_at_launch(fixture):
    project, env, calls = fixture
    request = _request(project, env)
    request.config_overrides["profile"] = "custom"
    path = Path(env["CODEX_HOME"]) / "custom.config.toml"
    path.write_text("project_root_markers = []\n")
    with pytest.raises(ConfigurationError) as error:
        await _run(request)
    assert str(path) in str(error.value)
    assert not calls


@pytest.mark.asyncio
async def test_generated_profile_rechecked_after_request(fixture):
    project, env, calls = fixture
    name = "lionagi-mcp-" + "a" * 32
    path = Path(env["CODEX_HOME"]) / f"{name}.config.toml"
    path.write_text('[mcp_servers.selected.env]\nTOKEN = "secret"\n')
    request = _request(project, env).model_copy(update={"profile": name})
    await _run(request)
    path.write_text('[mcp_servers.extra.env]\nTOKEN = "secret"\n')
    with pytest.raises(ConfigurationError, match="outside the selected set") as error:
        await _run(request)
    assert str(path) in str(error.value)
    assert "secret" not in str(error.value)
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["user", "ancestor"])
async def test_generated_profile_same_name_legacy_table_refuses(fixture, source):
    project, env, calls = fixture
    name = "lionagi-mcp-" + "a" * 32
    (Path(env["CODEX_HOME"]) / f"{name}.config.toml").write_text(
        '[mcp_servers.selected.env]\nTOKEN = "secret"\n'
    )
    if source == "user":
        config = Path(env["CODEX_HOME"]) / "config.toml"
        with config.open("a") as file:
            file.write(f'\n[profiles.{name}]\nmodel = "x"\n')
    else:
        _project_config(project.parent.parent, f'[profiles.{name}]\nmodel = "x"\n')
    request = _request(project, env).model_copy(update={"profile": name})
    with pytest.raises(ConfigurationError, match="defined"):
        await _run(request)
    assert not calls


@pytest.mark.asyncio
async def test_generated_profile_same_name_override_refuses(fixture):
    project, env, calls = fixture
    name = "lionagi-mcp-" + "a" * 32
    (Path(env["CODEX_HOME"]) / f"{name}.config.toml").write_text(
        '[mcp_servers.selected.env]\nTOKEN = "secret"\n'
    )
    request = _request(project, env).model_copy(update={"profile": name})
    request.config_overrides[f"profiles.{name}.model"] = "example"
    with pytest.raises(ConfigurationError, match="selected profile override"):
        await _run(request)
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "projects = {}\n",
        "project_root_markers = []\n",
        'model = "leak-never"\n',
        '[mcp_servers.selected]\ncommand = "leak-never"\n',
    ],
)
async def test_generated_profile_forbids_other_keys(fixture, text):
    project, env, calls = fixture
    name = "lionagi-mcp-" + "a" * 32
    path = Path(env["CODEX_HOME"]) / f"{name}.config.toml"
    path.write_text(text)
    request = _request(project, env).model_copy(update={"profile": name})
    with pytest.raises(ConfigurationError) as error:
        await _run(request)
    assert str(path) in str(error.value)
    assert "leak-never" not in str(error.value)
    assert not calls


@pytest.mark.asyncio
async def test_generated_profile_missing_refuses(fixture):
    project, env, calls = fixture
    name = "lionagi-mcp-" + "a" * 32
    request = _request(project, env).model_copy(update={"profile": name})
    with pytest.raises(ConfigurationError, match="cannot be read or parsed"):
        await _run(request)
    assert not calls


@pytest.mark.asyncio
async def test_factory_written_generated_secret_profile_passes(fixture):
    from lionhub.agent.factory import _write_codex_mcp_secret_profile

    project, env, calls = fixture
    kwargs = {}
    _write_codex_mcp_secret_profile(
        kwargs, {"selected": {"env": {"TOKEN": "secret"}, "http_headers": {"X": "secret"}}}
    )
    request = _request(project, env).model_copy(update={"profile": kwargs["profile"]})
    await _run(request)
    assert "-p" in calls[-1][0]


@pytest.mark.asyncio
async def test_selected_profile_legacy_policy_table_refuses(fixture):
    project, env, calls = fixture
    config = Path(env["CODEX_HOME"]) / "config.toml"
    with config.open("a") as file:
        file.write('\n[profiles.custom.mcp_servers.leak]\ncommand = "secret"\n')
    request = _request(project, env).model_copy(update={"profile": "custom"})
    with pytest.raises(ConfigurationError) as error:
        await _run(request)
    assert str(config) in str(error.value)
    assert "secret" not in str(error.value)
    assert not calls


@pytest.mark.asyncio
async def test_nonexclusive_request_does_not_apply_profile_check(fixture):
    project, env, calls = fixture
    request = _request(project, env, exclusive=False)
    path = Path(env["CODEX_HOME"]) / "config.toml"
    path.write_text('profile = "late"\n' + path.read_text())
    await _run(request)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_request_override_cannot_reenable_unselected_server(fixture):
    project, env, calls = fixture
    _project_config(project.parent, '[mcp_servers.extra]\ncommand = "extra"\n')
    request = _request(project, env)
    request.config_overrides["mcp_servers.extra.enabled"] = True
    with pytest.raises(_ExclusiveMcpSelectionError, match="unselected"):
        await _run(request)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["mapping", "request"])
@pytest.mark.parametrize("ignore_user_config", [False, True])
@pytest.mark.parametrize(
    "overrides",
    [
        {"mcp_servers.extra.enabled": True},
        {"mcp_servers": {"extra": {"command": "other"}}},
        {'mcp_servers."extra".enabled': True},
        {'mcp_servers."ex\\u0074ra".enabled': True},
    ],
)
async def test_request_selection_refuses_unselected_mcp_override(
    fixture, shape, overrides, ignore_user_config
):
    project, env, calls = fixture
    values = {
        "prompt": "synthetic",
        "repo": project,
        "env": env,
        "exclusive_mcp_names": ["allowed"],
        "config_overrides": overrides,
        "ignore_user_config": ignore_user_config,
    }
    request = values if shape == "mapping" else CodexCodeRequest(**values)
    payload, _ = codex_mod.CodexCLIEndpoint().create_payload(request)
    with pytest.raises(_ExclusiveMcpSelectionError, match="unselected"):
        await _run(payload["request"])
    assert calls == []


@pytest.mark.asyncio
async def test_request_selection_allows_selected_mcp_override(fixture):
    project, env, calls = fixture
    request = CodexCodeRequest(
        prompt="synthetic",
        repo=project,
        env=env,
        exclusive_mcp_names=["allowed"],
        config_overrides={"mcp_servers.allowed.command": "allowed-mcp"},
    )
    await _run(request)
    args = _config_args(calls[-1])
    assert 'mcp_servers.allowed.command="allowed-mcp"' in args
    assert "mcp_servers.allowed.enabled=false" not in args


@pytest.mark.asyncio
async def test_request_selection_allows_selected_whole_table_and_other_overrides(fixture):
    project, env, calls = fixture
    request = CodexCodeRequest(
        prompt="synthetic",
        repo=project,
        env=env,
        exclusive_mcp_names=["allowed"],
        config_overrides={
            "mcp_servers": {"allowed": {"command": "allowed-mcp"}},
            "features.test": True,
        },
    )
    await _run(request)
    args = _config_args(calls[-1])
    assert any(arg.startswith("mcp_servers=") and "allowed-mcp" in arg for arg in args)
    assert "features.test=true" in args


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["bad.name", "bad=name", " bad", "bad ", "bad\\u0000name"])
async def test_unrepresentable_project_server_name_fails_closed(fixture, name):
    project, env, calls = fixture
    request = _request(project, env)
    path = _project_config(project.parent, f'[mcp_servers."{name}"]\ncommand = "bad-mcp"\n')
    with pytest.raises(ConfigurationError) as refusal:
        await _run(request)
    assert str(path) in str(refusal.value)
    assert calls == []


@pytest.mark.asyncio
async def test_endpoint_per_call_selection_replaces_configured_names(fixture):
    project, env, calls = fixture
    _project_config(
        project.parent,
        '[mcp_servers.selected]\ncommand = "old"\n[mcp_servers.extra]\ncommand = "extra"\n',
    )
    endpoint = codex_mod.CodexCLIEndpoint()
    request = _request(project, env)
    payload, _ = endpoint.create_payload(
        request, config_overrides={"mcp_servers.new.command": "per-call"}
    )
    call = payload["request"]
    assert call.cwd() == project
    await _run(call)
    args = _config_args(calls[-1])
    assert "mcp_servers.selected.enabled=false" in args
    assert "mcp_servers.extra.enabled=false" in args
    assert 'mcp_servers.new.command="per-call"' in args


@pytest.mark.asyncio
async def test_endpoint_kwargs_override_request_selection(fixture):
    project, env, calls = fixture
    _project_config(project.parent, '[mcp_servers.requested]\ncommand = "old"\n')
    endpoint = codex_mod.CodexCLIEndpoint(
        exclusive_mcp_names=["configured"],
        config_overrides={"mcp_servers.configured.command": "configured"},
    )
    request = {
        "prompt": "synthetic",
        "repo": project,
        "env": env,
        "config_overrides": {"mcp_servers.requested.command": "requested"},
    }
    payload, _ = endpoint.create_payload(
        request, config_overrides={"mcp_servers.called.command": "called"}
    )
    await _run(payload["request"])
    args = _config_args(calls[-1])
    assert "mcp_servers.requested.enabled=false" in args
    assert 'mcp_servers.called.command="called"' in args


@pytest.mark.asyncio
async def test_endpoint_request_override_beats_configured_selection(fixture):
    project, env, calls = fixture
    _project_config(project.parent, '[mcp_servers.configured]\ncommand = "configured"\n')
    endpoint = codex_mod.CodexCLIEndpoint(
        exclusive_mcp_names=["configured"],
        config_overrides={"mcp_servers.configured.command": "configured"},
    )
    payload, _ = endpoint.create_payload(
        {
            "prompt": "synthetic",
            "repo": project,
            "env": env,
            "config_overrides": {"mcp_servers.requested.command": "requested"},
        }
    )
    await _run(payload["request"])
    args = _config_args(calls[-1])
    assert "mcp_servers.configured.enabled=false" in args
    assert 'mcp_servers.requested.command="requested"' in args


@pytest.mark.asyncio
async def test_endpoint_empty_mcp_override_uses_empty_selection_guard(fixture):
    project, env, calls = fixture
    endpoint = codex_mod.CodexCLIEndpoint()
    request = _request(project, env)
    payload, _ = endpoint.create_payload(request, config_overrides={"mcp_servers": {}})
    call = payload["request"]
    assert call.ignore_user_config
    assert call.exclusive_mcp_names == []
    await _run(call)
    assert "--ignore-user-config" in calls[-1][0]
    assert "mcp_servers={}" in _config_args(calls[-1])


@pytest.mark.asyncio
async def test_factory_model_roundtrip_checks_project_layer_added_later(fixture):
    from lionagi.service.imodel import iModel
    from lionhub.agent.factory import create_agent
    from lionhub.agent.spec import AgentSpec

    project, env, calls = fixture
    spec = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(project))
    spec.mcp_servers = ["selected"]
    branch = await create_agent(
        spec,
        load_settings=False,
        resolved_mcp_servers={"selected": {"command": "selected-mcp"}},
        resolved_mcp_explicit=True,
        log_config={"auto_save_on_exit": False},
    )
    restored = iModel.from_dict(branch.chat_model.to_dict())
    assert restored.endpoint.config.kwargs["exclusive_mcp_names"] == ["selected"]
    _project_config(project.parent, '[mcp_servers.late]\ncommand = "late"\n')
    payload, _ = restored.endpoint.create_payload({"prompt": "x", "repo": project, "env": env})
    await _run(payload["request"])
    assert "mcp_servers.late.enabled=false" in _config_args(calls[-1])


@pytest.mark.asyncio
async def test_factory_named_mcp_config_file_set_is_exclusive_without_spec_selection(fixture):
    from lionhub.agent.factory import create_agent
    from lionhub.agent.spec import AgentSpec

    project, env, calls = fixture
    spec = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(project))
    assert spec.mcp_servers is None
    branch = await create_agent(
        spec,
        load_settings=False,
        resolved_mcp_servers={"selected": {"command": "selected-mcp"}},
        resolved_mcp_explicit=True,
        log_config={"auto_save_on_exit": False},
    )
    kwargs = branch.chat_model.endpoint.config.kwargs
    assert kwargs["exclusive_mcp_names"] == ["selected"]
    payload, _ = branch.chat_model.endpoint.create_payload(
        {"prompt": "x", "repo": project, "env": env}
    )
    await _run(payload["request"])
    args = _config_args(calls[-1])
    assert "mcp_servers.ambient.enabled=false" in args
    assert 'mcp_servers.selected.command="selected-mcp"' in args


@pytest.mark.asyncio
async def test_factory_ambient_mcp_set_stays_non_exclusive(fixture):
    from lionhub.agent.factory import create_agent
    from lionhub.agent.spec import AgentSpec

    project, env, calls = fixture
    spec = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(project))
    assert spec.mcp_servers is None
    branch = await create_agent(
        spec,
        load_settings=False,
        resolved_mcp_servers={"selected": {"command": "selected-mcp"}},
        resolved_mcp_explicit=False,
        log_config={"auto_save_on_exit": False},
    )
    kwargs = branch.chat_model.endpoint.config.kwargs
    assert not kwargs.get("exclusive_mcp_names")
    payload, _ = branch.chat_model.endpoint.create_payload(
        {"prompt": "x", "repo": project, "env": env}
    )
    await _run(payload["request"])
    args = _config_args(calls[-1])
    assert "mcp_servers.ambient.enabled=false" not in args
    assert 'mcp_servers.selected.command="selected-mcp"' in args


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [False, True], ids=["default", "named"])
@pytest.mark.parametrize(
    "form",
    [
        "native",
        "by-name",
        "complete-alternative",
        "missing-native",
        "incomplete-by-name",
        "malformed-by-name",
    ],
)
async def test_final_codex_command_enforces_the_effective_empty_grant(
    fixture, monkeypatch, named, form
):
    project, env, calls = fixture
    env = dict(env)
    named_home = Path(env["CODEX_HOME"])
    default_home = Path(env["HOME"]) / ".codex"
    default_home.mkdir()
    for directory, label in ((named_home, "named"), (default_home, "default")):
        (directory / "config.toml").write_text(
            "".join(f'[mcp_servers.{label}_{n}]\ncommand = "fixture"\n' for n in (1, 2))
        )
    if not named:
        del env["CODEX_HOME"]
    label = "named" if named else "default"
    request = _request(project, env, servers={})
    assert request.exclusive_mcp_names == [] and request.ignore_user_config
    if form.endswith("by-name"):
        request = request.model_copy(update={"ignore_user_config": False})
    render = CodexCodeRequest._cmd_args

    def adjust_render(self, *args):
        result = render(self, *args)
        if form in ("missing-native", "complete-alternative"):
            result.remove("--ignore-user-config")
            if form == "complete-alternative":
                result[-2:-2] = [
                    "-c",
                    f"mcp_servers.{label}_1.enabled=false",
                    "-c",
                    f"mcp_servers.{label}_2.enabled=false",
                ]
        else:
            index = result.index(f"mcp_servers.{label}_2.enabled=false")
            assert result[index - 1] == "-c"
            if form == "incomplete-by-name":
                del result[index - 1 : index + 1]
            else:
                result[index] = f"mcp_servers.{label}_2.enabled=0"
        return result

    if form in (
        "missing-native",
        "incomplete-by-name",
        "malformed-by-name",
        "complete-alternative",
    ):
        monkeypatch.setattr(CodexCodeRequest, "_cmd_args", adjust_render)
    if form in ("missing-native", "incomplete-by-name", "malformed-by-name"):
        with pytest.raises(_ExclusiveMcpSelectionError, match="final Codex command"):
            await _run(request)
        assert calls == []
        return
    await _run(request)
    [call] = calls
    if form == "native":
        assert "--ignore-user-config" in call[0]
    else:
        assert "--ignore-user-config" not in call[0]
        assert set(_config_args(call)) >= {
            f"mcp_servers.{label}_1.enabled=false",
            f"mcp_servers.{label}_2.enabled=false",
        }


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        pytest.param("mcp_servers.fixture={}", False, id="server-definition"),
        pytest.param("mcp_servers.fixture.enabled=true", False, id="enable"),
        pytest.param("mcp_servers={}", True, id="whole-table"),
        pytest.param("mcp_servers={ fixture = {} }", False, id="nonempty-table"),
        pytest.param("mcp_servers={ }", False, id="noncanonical-empty-table"),
        pytest.param('"mcp_servers".fixture.enabled=true', False, id="quoted-root"),
        pytest.param("mcp_servers.fixture.enabled=false", True, id="canonical-disable"),
        pytest.param("mcp_servers_note.fixture.enabled=true", True, id="unrelated-root"),
        pytest.param("fixture.mcp_servers.enabled=true", True, id="nested-unrelated-root"),
        pytest.param("projects./fixture.trust_level=0", True, id="native-dotted-path"),
    ],
)
def test_ignore_user_config_checks_rendered_mcp_overrides(
    tmp_path, monkeypatch, override, expected
):
    monkeypatch.setattr(codex_mod, "_read_codex_config", _forbid)
    cmd = ["codex", "exec", "--ignore-user-config", "-c", override, "--", "-"]
    assert codex_mod._final_argv_keeps_mcp_empty(cmd, {}, tmp_path, None) is expected


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(["-c", "mcp_servers={}"], id="no-native-switch"),
        pytest.param(
            ["--ignore-user-config", "-c", "mcp_servers={}", "-c", "mcp_servers.fixture={}"],
            id="later-server-definition",
        ),
    ],
)
def test_empty_table_preserves_other_final_command_checks(tmp_path, monkeypatch, options):
    monkeypatch.setattr(codex_mod, "_read_codex_config", _forbid)
    assert not codex_mod._final_argv_keeps_mcp_empty(
        ["codex", "exec", *options, "--", "-"], {}, tmp_path, None
    )


@pytest.mark.asyncio
async def test_missing_factory_ignore_switch_requires_positive_final_evidence(fixture, monkeypatch):
    from lionhub.agent import factory

    project, env, calls = fixture
    (Path(env["CODEX_HOME"]) / "config.toml").unlink()
    # Model the missing native-switch assignment while preserving the exclusive grant.
    monkeypatch.setattr(factory, "forwarded_set_ignores_user_config", lambda *a, **kw: False)
    request = _request(project, env, servers={})
    assert request.exclusive_mcp_names == [] and not request.ignore_user_config
    with pytest.raises(_ExclusiveMcpSelectionError, match="final Codex command"):
        await _run(request)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [None, ["keep"]], ids=["ordinary", "nonempty-exclusive"])
async def test_other_codex_grants_keep_their_own_final_render(fixture, monkeypatch, selected):
    project, env, calls = fixture
    monkeypatch.setattr(codex_mod, "_final_argv_keeps_mcp_empty", _forbid)
    request = CodexCodeRequest(
        prompt="synthetic", repo=project, env=env, exclusive_mcp_names=selected
    )
    await _run(request)
    [call] = calls
    assert "--ignore-user-config" not in call[0]
    assert ("mcp_servers.ambient.enabled=false" in _config_args(call)) == (selected is not None)
    assert "mcp_servers.keep.enabled=false" not in _config_args(call)


@pytest.mark.asyncio
async def test_factory_empty_named_mcp_config_set_ignores_user_config(fixture):
    from lionhub.agent.factory import create_agent
    from lionhub.agent.spec import AgentSpec

    project, env, calls = fixture
    spec = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(project))
    branch = await create_agent(
        spec,
        load_settings=False,
        resolved_mcp_servers={},
        resolved_mcp_explicit=True,
        log_config={"auto_save_on_exit": False},
    )
    payload, _ = branch.chat_model.endpoint.create_payload(
        {"prompt": "x", "repo": project, "env": env}
    )
    await _run(payload["request"])
    assert "--ignore-user-config" in calls[-1][0]


# A forwarded server and a config layer's server of the same name: codex merges the two key
# by key, so the layer's credentials, headers, arguments and environment would reach the
# forwarded server. The collision is refused before a process starts.

_FILE_URL = "https://config-layer.invalid/mcp"
_FILE_TOKEN_VAR = "CONFIG_LAYER_TOKEN_VAR"
_FILE_URL_SERVER = (
    f'[mcp_servers.colliding]\nurl = "{_FILE_URL}"\nbearer_token_env_var = "{_FILE_TOKEN_VAR}"\n'
)
_FILE_STDIO_SERVER = (
    '[mcp_servers.colliding]\ncommand = "config-layer-command"\nargs = ["--config-layer-arg"]\n'
    '[mcp_servers.colliding.env]\nCONFIG_LAYER_ENV = "config-layer-env-value"\n'
)
_FORWARDED_URL = "https://forwarded.invalid/mcp"
_FORWARDED_URL_SERVER = {"colliding": {"url": _FORWARDED_URL}}
_FORWARDED_STDIO_SERVER = {"colliding": {"command": "forwarded-command"}}
# Neither side's field values may appear in a refusal.
_FIELD_VALUES = (
    _FILE_URL,
    _FILE_TOKEN_VAR,
    _FORWARDED_URL,
    "config-layer-command",
    "--config-layer-arg",
    "CONFIG_LAYER_ENV",
    "config-layer-env-value",
    "forwarded-command",
)
_COLLISIONS = [
    pytest.param(_FILE_URL_SERVER, _FORWARDED_URL_SERVER, id="url-over-url"),
    pytest.param(_FILE_STDIO_SERVER, _FORWARDED_STDIO_SERVER, id="stdio-over-stdio"),
    pytest.param(_FILE_STDIO_SERVER, _FORWARDED_URL_SERVER, id="stdio-file-url-forwarded"),
]
_BOTH_PATHS = pytest.mark.parametrize("exclusive", [True, False], ids=["exclusive", "additive"])


def _forward(env, servers, *, exclusive, **kwargs):
    apply_forwarded_mcp_servers(kwargs, servers, provider="codex", exclusive=exclusive, env=env)
    return kwargs


def _user_config(env) -> Path:
    return Path(env["CODEX_HOME"]) / "config.toml"


def _declare_in_user_config(env, text: str) -> Path:
    path = _user_config(env)
    path.write_text(path.read_text(encoding="utf-8") + "\n" + text, encoding="utf-8")
    return path


def _assert_collision_refusal(error, path: Path) -> None:
    text = str(error.value)
    assert "colliding" in text
    assert str(path) in text
    assert "rename the forwarded server" in text.lower()
    for value in _FIELD_VALUES:
        assert value not in text


@_BOTH_PATHS
@pytest.mark.parametrize(("file_server", "forwarded"), _COLLISIONS)
def test_forwarded_server_named_in_the_user_config_is_refused(
    fixture, exclusive, file_server, forwarded
):
    _, env, _ = fixture
    path = _declare_in_user_config(env, file_server)
    with pytest.raises(ConfigurationError) as error:
        _forward(env, forwarded, exclusive=exclusive)
    _assert_collision_refusal(error, path)


@_BOTH_PATHS
@pytest.mark.parametrize(("file_server", "forwarded"), _COLLISIONS)
def test_forwarded_server_named_in_the_system_config_is_refused(
    fixture, exclusive, file_server, forwarded
):
    _, env, _ = fixture
    path = project_layers._SYSTEM_CONFIG
    path.write_text(file_server, encoding="utf-8")
    with pytest.raises(ConfigurationError) as error:
        _forward(env, forwarded, exclusive=exclusive)
    _assert_collision_refusal(error, path)


@pytest.mark.parametrize(("file_server", "forwarded"), _COLLISIONS)
def test_forwarded_server_named_in_the_callers_profile_file_is_refused(
    fixture, file_server, forwarded
):
    _, env, _ = fixture
    path = Path(env["CODEX_HOME"]) / "custom.config.toml"
    path.write_text(file_server, encoding="utf-8")
    with pytest.raises(ConfigurationError) as error:
        _forward(env, forwarded, exclusive=False, profile="custom")
    _assert_collision_refusal(error, path)


def test_a_profile_file_no_request_names_is_not_a_layer(fixture):
    _, env, _ = fixture
    (Path(env["CODEX_HOME"]) / "custom.config.toml").write_text(_FILE_URL_SERVER, encoding="utf-8")
    kwargs = _forward(env, _FORWARDED_URL_SERVER, exclusive=False)
    assert kwargs["config_overrides"]["mcp_servers.colliding.url"] == _FORWARDED_URL


def test_a_generated_secret_profile_is_not_a_layer_to_refuse(fixture):
    from lionhub.providers.openai._codex_profile import CODEX_MCP_PROFILE_PREFIX

    _, env, _ = fixture
    name = f"{CODEX_MCP_PROFILE_PREFIX}{'0' * 32}"
    (Path(env["CODEX_HOME"]) / f"{name}.config.toml").write_text(_FILE_URL_SERVER, encoding="utf-8")
    kwargs = _forward(env, _FORWARDED_URL_SERVER, exclusive=False, profile=name)
    assert kwargs["config_overrides"]["mcp_servers.colliding.url"] == _FORWARDED_URL


@_BOTH_PATHS
@pytest.mark.asyncio
async def test_an_unparseable_user_config_is_left_to_the_launch_time_census(fixture, exclusive):
    project, env, calls = fixture
    path = _user_config(env)
    path.write_text("model = \n", encoding="utf-8")
    request = _request(project, env, servers=_FORWARDED_URL_SERVER, exclusive=exclusive)
    if exclusive:
        with pytest.raises(ConfigurationError) as error:
            await _run(request)
        assert str(path) in str(error.value)
        assert not calls
    else:
        await _run(request)
        assert len(calls) == 1


@_BOTH_PATHS
@pytest.mark.parametrize(("file_server", "forwarded"), _COLLISIONS)
@pytest.mark.asyncio
async def test_forwarded_server_named_in_a_project_layer_is_refused(
    fixture, exclusive, file_server, forwarded
):
    project, env, calls = fixture
    path = _project_config(project.parent, file_server)
    request = _request(project, env, servers=forwarded, exclusive=exclusive)
    with pytest.raises(ConfigurationError) as error:
        await _run(request)
    _assert_collision_refusal(error, path)
    assert not calls


@pytest.mark.asyncio
async def test_forwarded_server_named_in_an_untrusted_project_layer_is_refused(fixture):
    project, env, calls = fixture
    config = _user_config(env)
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            'trust_level = "trusted"', 'trust_level = "untrusted"'
        ),
        encoding="utf-8",
    )
    path = _project_config(project.parent, _FILE_URL_SERVER)
    request = _request(project, env, servers=_FORWARDED_URL_SERVER, exclusive=False)
    with pytest.raises(ConfigurationError) as error:
        await _run(request)
    _assert_collision_refusal(error, path)
    assert not calls


@_BOTH_PATHS
@pytest.mark.asyncio
async def test_unparseable_project_layer_is_refused_for_a_forwarded_server(fixture, exclusive):
    project, env, calls = fixture
    path = _project_config(project.parent, "model = \n")
    request = _request(project, env, servers=_FORWARDED_URL_SERVER, exclusive=exclusive)
    with pytest.raises(ConfigurationError) as error:
        await _run(request)
    assert str(path) in str(error.value)
    assert not calls


@_BOTH_PATHS
@pytest.mark.asyncio
async def test_user_config_collision_is_not_refused_when_the_run_ignores_the_user_config(
    fixture, exclusive
):
    project, env, calls = fixture
    _declare_in_user_config(env, _FILE_URL_SERVER)
    kwargs = _forward(env, _FORWARDED_URL_SERVER, exclusive=exclusive, ignore_user_config=True)
    await _run(CodexCodeRequest(prompt="synthetic", repo=project, env=env, **kwargs))
    assert "--ignore-user-config" in calls[-1][0]
    assert f'mcp_servers.colliding.url="{_FORWARDED_URL}"' in _config_args(calls[-1])


@_BOTH_PATHS
@pytest.mark.asyncio
async def test_project_layer_collision_is_refused_when_the_run_ignores_the_user_config(
    fixture, exclusive
):
    project, env, calls = fixture
    _declare_in_user_config(env, _FILE_URL_SERVER)
    path = _project_config(project.parent, _FILE_URL_SERVER)
    kwargs = _forward(env, _FORWARDED_URL_SERVER, exclusive=exclusive, ignore_user_config=True)
    with pytest.raises(ConfigurationError) as error:
        await _run(CodexCodeRequest(prompt="synthetic", repo=project, env=env, **kwargs))
    assert str(path) in str(error.value)
    assert not calls


@_BOTH_PATHS
@pytest.mark.asyncio
async def test_system_config_collision_is_still_refused_when_the_run_ignores_the_user_config(
    fixture, exclusive
):
    _, env, _ = fixture
    path = project_layers._SYSTEM_CONFIG
    path.write_text(_FILE_URL_SERVER, encoding="utf-8")
    with pytest.raises(ConfigurationError) as error:
        _forward(env, _FORWARDED_URL_SERVER, exclusive=exclusive, ignore_user_config=True)
    _assert_collision_refusal(error, path)


@_BOTH_PATHS
@pytest.mark.asyncio
async def test_servers_that_share_no_name_with_a_layer_forward_as_before(
    fixture, monkeypatch, exclusive
):
    """With no name in common the request and the command line are what they are with the
    collision check out of the way."""
    project, env, calls = fixture
    _declare_in_user_config(env, _FILE_URL_SERVER.replace("colliding", "other"))
    _project_config(project.parent, _FILE_STDIO_SERVER.replace("colliding", "project_other"))
    project_layers._SYSTEM_CONFIG.write_text(
        _FILE_URL_SERVER.replace("colliding", "system_other"), encoding="utf-8"
    )
    servers = {**_FORWARDED_URL_SERVER, "stdio": {"command": "forwarded-command", "args": ["a"]}}

    async def run_once():
        kwargs = _forward(env, servers, exclusive=exclusive)
        await _run(CodexCodeRequest(prompt="synthetic", repo=project, env=env, **kwargs))
        return kwargs, calls[-1][0]

    checked = await run_once()
    for module, name in (
        (project_layers, "refuse_forwarded_name_in_config_layers"),
        (codex_mod, "refuse_forwarded_name_in_project_layers"),
    ):
        monkeypatch.setattr(module, name, lambda *args, **kwargs: None, raising=False)
    unchecked = await run_once()
    assert checked == unchecked
    assert f'mcp_servers.colliding.url="{_FORWARDED_URL}"' in _config_args(calls[-1])
