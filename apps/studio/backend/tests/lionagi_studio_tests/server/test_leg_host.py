# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Leg-host mode: what it accepts, what it refuses, and what it never hands a leg."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from lionhub.orchestration.scheduler.subprocess import spawn_and_wait
from lionhub.serve.daemon import leg_host

fastapi = pytest.importorskip("fastapi", reason="studio extra not installed")
from fastapi.testclient import TestClient  # noqa: E402

TOKEN = "example-bearer-value"  # noqa: S105 — a test value, never a real credential
HEAD = "0123456789abcdef0123456789abcdef01234567"
HOLD_LOCK_ENV = "LIONAGI_STUDIO_LEG_HOST_HOLD_LOCK"


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A leg host's home: one repository configured, a claude profile and a codex profile."""
    home = tmp_path / "home"
    agents = home / ".lionagi" / "agents"
    agents.mkdir(parents=True)
    (agents / "reviewer.md").write_text("---\nmodel: claude_code/sonnet\n---\n\nReview.\n")
    (agents / "coder.md").write_text("---\nmodel: codex/gpt-5.3-codex-spark\n---\n\nCode.\n")
    (agents / "bare.md").write_text("---\neffort: high\n---\n\nNo model.\n")
    (home / ".lionagi" / "leg_repos.yaml").write_text(
        f"lionagi:\n  clone: {tmp_path / 'clone'}\n  worktrees: {tmp_path / 'no-such-root'}\n"
    )
    from lionagi import _paths

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.setattr(_paths, "LIONAGI_HOME", home / ".lionagi")
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(home / ".lionagi" / "logins"))
    monkeypatch.setenv(leg_host.LEG_HOST_ENV, "1")
    monkeypatch.delenv(HOLD_LOCK_ENV, raising=False)
    # The suite turns the child sandbox off for every test; a leg host reads its own settings.
    import yaml

    from lionhub.agent import child_sandbox

    settings = home / ".lionagi" / "settings.yaml"
    monkeypatch.setattr(
        child_sandbox,
        "_global_settings",
        lambda: (yaml.safe_load(settings.read_text()) or {}) if settings.exists() else {},
    )
    return home


def _request(**overrides: object) -> dict:
    data = {
        "action_kind": "agent",
        "action_agent": "reviewer",
        "action_prompt": "review the diff",
        "action_repo": "lionagi",
        "action_head": HEAD,
    }
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not None}


def test_a_well_formed_leg_launch_is_accepted(host: Path) -> None:
    launch = leg_host.validate_launch(_request())
    assert (launch.repo.name, launch.head, launch.agent) == ("lionagi", HEAD, "reviewer")


@pytest.mark.parametrize(
    ("overrides", "names"),
    [
        ({"action_kind": "flow"}, "only agent launches"),
        ({"action_kind": "command"}, "only agent launches"),
        ({"action_cwd": "/tmp"}, "action_cwd"),
        ({"action_extra_args": ["x"]}, "action_extra_args"),
        ({"action_project": "p"}, "action_project"),
        ({"action_model": "codex/gpt-5"}, "action_model"),
        ({"action_agent": "../reviewer"}, "bare profile name"),
        ({"action_agent": "team/reviewer"}, "bare profile name"),
        ({"action_agent": "Reviewer"}, "bare profile name"),
        ({"action_prompt": "  "}, "action_prompt"),
        ({"action_head": None}, "40-character"),
        ({"action_head": HEAD[:12]}, "40-character"),
        ({"action_head": HEAD.upper()}, "40-character"),
        ({"action_head": "main"}, "40-character"),
        ({"action_repo": "other"}, "not a repository"),
        ({"action_agent": "coder"}, "runs on codex"),
        ({"action_agent": "bare"}, "no named provider"),
        ({"action_agent": "missing"}, "cannot be read"),
    ],
)
def test_the_leg_host_refusals(host: Path, overrides: dict, names: str) -> None:
    with pytest.raises(ValueError, match=names):
        leg_host.validate_launch(_request(**overrides))


def _logins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An accounts directory holding one Claude Code account, ``alpha``, set for the daemon."""
    logins = tmp_path / "logins"
    logins.mkdir()
    (logins / "claude-alpha").write_text("example-login\n")
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(logins))
    return logins


def test_a_launch_may_name_an_account_in_the_hosts_accounts_directory(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _logins(tmp_path, monkeypatch)
    assert leg_host.validate_launch(_request(action_account="alpha")).account == "alpha"
    assert leg_host.validate_launch(_request()).account is None


@pytest.mark.parametrize(
    ("account", "names"),
    [
        ("beta", "not an account this host has for claude_code"),
        ("Alpha", "not an account name"),
        ("../alpha", "not an account name"),
    ],
)
def test_an_account_without_an_entry_or_a_valid_name_is_refused_at_launch(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, account: str, names: str
) -> None:
    logins = _logins(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match=f"action_account: .*{names}") as refused:
        leg_host.validate_launch(_request(action_account=account))
    # The refusal goes back to the caller in a 422, so it names no path on this host.
    assert str(logins) not in str(refused.value)
    assert str(tmp_path) not in str(refused.value)


def test_a_project_profile_cannot_replace_the_hosts_own(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A working directory's .lionagi/agents never decides what a leg runs as."""
    project = tmp_path / "checkout"
    (project / ".lionagi" / "agents").mkdir(parents=True)
    (project / ".lionagi" / "agents" / "reviewer.md").write_text(
        "---\nmodel: codex/gpt-5.3-codex-spark\n---\n\nShadow.\n"
    )
    monkeypatch.chdir(project)
    assert leg_host.validate_launch(_request()).agent == "reviewer"


@pytest.mark.parametrize("name", [".lionagi", ".mcp.json", ".claude"])
def test_a_tree_carrying_leg_configuration_is_refused(tmp_path: Path, name: str) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    assert leg_host.worktree_refusal(tree) is None
    target = tree / name
    target.mkdir() if name != ".mcp.json" else target.write_text("{}")
    assert name in (leg_host.worktree_refusal(tree) or "")


# Worktree removal: only <root>/<invocation id>, only by `git worktree remove`.


@pytest.fixture
def git_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    async def _record(*args: str, timeout: float | None = None) -> tuple[int, str]:
        calls.append(args)
        return 0, ""

    monkeypatch.setattr(leg_host, "_git", _record)
    return calls


def test_removal_is_bounded_in_time(host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    timeouts: list[float | None] = []

    async def _record(*args: str, timeout: float | None = None) -> tuple[int, str]:
        timeouts.append(timeout)
        return 0, ""

    monkeypatch.setattr(leg_host, "_git", _record)
    repo = leg_host.load_repos()["lionagi"]
    assert asyncio.run(leg_host.remove_worktree(repo, "0123abcd4567")) is True
    assert timeouts == [leg_host._REMOVE_TIMEOUT_S]
    assert 0 < leg_host._REMOVE_TIMEOUT_S < float("inf")


def test_a_git_command_past_its_time_bound_is_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[asyncio.subprocess.Process] = []
    real_exec = asyncio.create_subprocess_exec

    async def _hang(*args, **kwargs):
        proc = await real_exec("/bin/sleep", "30", **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(leg_host.asyncio, "create_subprocess_exec", _hang)
    started = time.monotonic()
    rc, out = asyncio.run(leg_host._git("worktree", "remove", timeout=0.2))
    assert time.monotonic() - started < 10
    assert rc != 0 and "did not finish within 0.2s" in out
    [proc] = spawned
    assert proc.returncode is not None


@pytest.mark.parametrize(
    "invocation_id",
    ["../escape", "abc/../../x", "ABCDEF123456", "short", "a" * 33, "", "0123abcd/.."],
)
def test_removal_refuses_any_path_that_is_not_a_daemon_id(
    host: Path, git_calls: list, invocation_id: str
) -> None:
    repo = leg_host.load_repos()["lionagi"]
    assert asyncio.run(leg_host.remove_worktree(repo, invocation_id)) is False
    assert git_calls == []


def test_removal_runs_only_git_worktree_remove_on_the_contained_path(
    host: Path, git_calls: list, tmp_path: Path
) -> None:
    repo = leg_host.load_repos()["lionagi"]
    assert asyncio.run(leg_host.remove_worktree(repo, "0123abcd4567")) is True
    [call] = git_calls
    assert call[:5] == ("-C", str(tmp_path / "clone"), "worktree", "remove", "--force")
    assert call[5] == str((tmp_path / "no-such-root").resolve() / "0123abcd4567")


def test_the_sweep_removes_only_id_shaped_entries_that_are_not_live(
    host: Path, git_calls: list, tmp_path: Path
) -> None:
    root = tmp_path / "no-such-root"
    for name in ("0123abcd4567", "89abcdef0123", "not-an-id", "README"):
        (root / name).mkdir(parents=True)
    repo = leg_host.load_repos()["lionagi"]
    removed = asyncio.run(leg_host.sweep_worktrees(repo, live={"89abcdef0123"}))
    assert removed == ["0123abcd4567"]
    assert [call[-1].rsplit("/", 1)[-1] for call in git_calls] == ["0123abcd4567"]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def test_a_worktree_is_made_at_the_head_and_removed(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    (origin / "file").write_text("one\n")
    _git(origin, "add", "file")
    _git(origin, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "one")
    head = _git(origin, "rev-parse", "HEAD")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    repo = leg_host.LegRepo(name="r", clone=clone, worktrees=tmp_path / "trees")
    launch = leg_host.LegLaunch(repo=repo, head=head, agent="reviewer")

    path = asyncio.run(leg_host.make_worktree(launch, "0123abcd4567"))

    assert path == (tmp_path / "trees").resolve() / "0123abcd4567"
    assert _git(path, "rev-parse", "HEAD") == head
    assert asyncio.run(leg_host.remove_worktree(repo, "0123abcd4567")) is True
    assert not path.exists()


def test_an_unknown_head_is_a_setup_failure(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True, capture_output=True)
    repo = leg_host.LegRepo(name="r", clone=clone, worktrees=tmp_path / "trees")
    with pytest.raises(leg_host.LegSetupError, match="cannot fetch"):
        asyncio.run(
            leg_host.make_worktree(leg_host.LegLaunch(repo, HEAD, "reviewer"), "0123abcd4567")
        )


# What a leg is handed.


def test_the_leg_environment_is_the_allow_list() -> None:
    parent = {
        "PATH": "/usr/bin",
        "HOME": "/home/agent",
        "CLAUDE_CODE_OAUTH_TOKEN": "login",
        "LIONAGI_STUDIO_AUTH_TOKEN": TOKEN,
        "LIONAGI_REMOTE_LEGBOX_TOKEN": TOKEN,
        "GH_TOKEN": "gh",
        "OPENAI_API_KEY": "key",
        "LIONAGI_STATE_DB_URL": "postgres://x",
    }
    parent["LIONAGI_HOME"] = "/srv/lionagi"
    parent["LIONAGI_LOGINS_DIR"] = "/srv/logins"
    assert leg_host.leg_env(parent) == {
        "PATH": "/usr/bin",
        "HOME": "/home/agent",
        "CLAUDE_CODE_OAUTH_TOKEN": "login",
        "LIONAGI_HOME": "/srv/lionagi",
        "LIONAGI_LOGINS_DIR": "/srv/logins",
    }


def test_spawn_and_wait_runs_the_child_on_the_given_environment_only(monkeypatch) -> None:
    monkeypatch.setenv("LEG_HOST_PROBE_PARENT_ONLY", "1")
    seen: list[tuple[bytes, int]] = []
    script = (
        "import os, sys; "
        "sys.stdout.write(('PARENT' if 'LEG_HOST_PROBE_PARENT_ONLY' in os.environ else 'CLEAN') + 'x' * 40)"
    )
    code, _tail = asyncio.run(
        spawn_and_wait(
            [sys.executable, "-c", script],
            "0123abcd4567",
            env={"PATH": os.environ["PATH"]},
            stdout_sink=lambda out, total: seen.append((out, total)),
            stdout_sink_bytes=2048,
            deadline_seconds=30,
        )
    )
    assert code == 0
    [(out, total)] = seen
    assert out.startswith(b"CLEAN") and total == len(out) == 45


def test_a_result_keeps_the_last_bytes_and_says_it_was_cut(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leg_host, "RESULT_CAP_BYTES", 8)
    leg_host.write_result("0123abcd4567", b"0123456789final!", total=16)
    assert leg_host.read_result("0123abcd4567") == {"result": "89final!", "truncated": True}
    mode = stat.S_IMODE(leg_host.result_path("0123abcd4567").stat().st_mode)
    assert mode == 0o600
    with pytest.raises(ValueError):
        leg_host.result_path("../../etc/passwd")


def test_outputs_are_kept_beside_the_result_whichever_comes_first(host: Path) -> None:
    kept = [{"path": "out.md", "sha256": "a" * 64, "size": 3}]
    leg_host.write_result("0123abcd4567", b"done", total=4)
    leg_host.write_outputs("0123abcd4567", kept)
    assert leg_host.read_result("0123abcd4567") == {
        "result": "done",
        "truncated": False,
        "outputs": kept,
    }
    # A leg that ended with no result still has its outputs read.
    leg_host.write_outputs("89abcdef0123", [{"path": "out.md", "error": "not_run"}])
    assert leg_host.read_result("89abcdef0123") == {
        "result": None,
        "truncated": False,
        "outputs": [{"path": "out.md", "error": "not_run"}],
    }
    assert stat.S_IMODE(leg_host.result_path("89abcdef0123").stat().st_mode) == 0o600
    assert sorted(p.name for p in leg_host.result_path("89abcdef0123").parent.iterdir()) == [
        "0123abcd4567.json",
        "89abcdef0123.json",
    ]


# Starting.


def test_startup_refusals(host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LIONAGI_STUDIO_AUTH_TOKEN", raising=False)
    (host / ".claude.json").write_text('{"mcpServers": {"store": {"command": "x"}}}')
    reasons = leg_host.startup_refusals(host="0.0.0.0")
    assert len(reasons) == 3
    assert "LIONAGI_STUDIO_AUTH_TOKEN" in reasons[0]
    assert "0.0.0.0" in reasons[1]
    assert "store" in reasons[2]


@pytest.mark.parametrize(
    "bind", ["127.0.0.1", "::1", "localhost", "100.101.102.103", "fd7a:115c:a1e0::5"]
)
def test_a_safe_host_starts(host: Path, monkeypatch: pytest.MonkeyPatch, bind: str) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    assert leg_host.startup_refusals(host=bind) == []


def test_startup_checks_the_effective_default_and_each_named_codex_home(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    # A daemon-only Codex home is outside the environment the leg receives.
    daemon = tmp_path / "daemon-codex"
    daemon.mkdir()
    (daemon / "config.toml").write_text("[mcp_servers.daemon_only]\n")
    monkeypatch.setenv("CODEX_HOME", str(daemon))
    logins = host / ".lionagi" / "logins"
    logins.mkdir()
    default = host / ".codex"
    named = tmp_path / "named-codex"
    other = tmp_path / "other-codex"
    absent = tmp_path / "absent-codex"
    registry = {"alpha": named, "beta": other, "gamma": absent, "same": default}
    (logins / "accounts.toml").write_text(
        "".join(
            f"[codex.{name}]\nhome = {json.dumps(str(home))}\n" for name, home in registry.items()
        )
    )
    for directory in (default, named, other):
        directory.mkdir()
    (other / "config.toml").write_text("[mcp_servers]\n")
    assert leg_host.startup_refusals(host="127.0.0.1") == []
    assert not absent.exists()

    (default / "config.toml").write_text('[mcp_servers.default_one]\ncommand = "fixture-value"\n')
    (named / "config.toml").write_text(
        '[mcp_servers.zulu]\nenabled = false\n[mcp_servers.alpha]\ncommand = "fixture-value"\n'
    )
    (other / "config.toml").write_text("[mcp_servers.third]\n")
    assert leg_host.startup_refusals(host="127.0.0.1") == [
        f"{default / 'config.toml'} names MCP servers ('default_one'): a remote leg reaches no MCP server",
        f"{named / 'config.toml'} names MCP servers ('alpha', 'zulu'): a remote leg reaches no MCP server",
        f"{other / 'config.toml'} names MCP servers ('third'): a remote leg reaches no MCP server",
    ]


@pytest.mark.parametrize("location", ["default", "named"])
@pytest.mark.parametrize(
    "contents", [b"[incomplete", b"\xff", b"mcp_servers = 'fixture-value'", None]
)
def test_unreadable_codex_config_refuses_startup_without_echoing_its_contents(
    host: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    location: str,
    contents: bytes | None,
) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    directory = host / ".codex"
    if location == "named":
        directory = tmp_path / "named-codex"
        logins = host / ".lionagi" / "logins"
        logins.mkdir()
        (logins / "accounts.toml").write_text(
            f"[codex.alpha]\nhome = {json.dumps(str(directory))}\n"
        )
    directory.mkdir()
    path = directory / "config.toml"
    if contents is None:
        path.mkdir()
    else:
        path.write_bytes(contents)
    assert leg_host.startup_refusals(host="127.0.0.1") == [
        f"{path} is unreadable: the leg host cannot check its mcp_servers table"
    ]


def test_inaccessible_codex_config_refuses_startup(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    path = host / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text("")
    real_open = os.open

    def inaccessible(name, *args, **kwargs):
        if Path(name) == path:
            raise PermissionError(errno.EACCES, "test-owned read refusal")
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", inaccessible)
    assert leg_host.startup_refusals(host="127.0.0.1") == [
        f"{path} is unreadable: the leg host cannot check its mcp_servers table"
    ]


def test_unreadable_codex_account_registry_refuses_startup(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    path = host / ".lionagi" / "logins" / "accounts.toml"
    path.mkdir(parents=True)
    assert f"{path} is unreadable: the leg host cannot check its codex table" in (
        leg_host.startup_refusals(host="127.0.0.1")
    )


@pytest.mark.parametrize("value", ["relative.lock", "  "])
def test_hold_lock_requires_an_absolute_path(
    host: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv(HOLD_LOCK_ENV, value)

    assert leg_host.startup_refusals(host="127.0.0.1") == [
        f"{HOLD_LOCK_ENV} must name an absolute path"
    ]


def test_configured_hold_lock_requires_flock(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv(HOLD_LOCK_ENV, str(tmp_path / "admission.lock"))
    monkeypatch.setitem(sys.modules, "fcntl", None)

    assert leg_host.startup_refusals(host="127.0.0.1") == [
        f"{HOLD_LOCK_ENV}: POSIX flock is unavailable on this host"
    ]
    monkeypatch.delenv(HOLD_LOCK_ENV)
    assert leg_host.startup_refusals(host="127.0.0.1") == []


# Over HTTP.


def _client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    import lionagi_studio.app as app_mod
    import lionhub.serve.daemon.services.launches as svc
    import lionhub.state.db as state_db_mod

    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(svc, "_launch_semaphore", None)
    return TestClient(
        app_mod.create_app(), raise_server_exceptions=False, base_url="http://127.0.0.1:8765"
    )


@pytest.fixture
def hold_lock(host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "admission.lock"
    monkeypatch.setenv(HOLD_LOCK_ENV, f"  {path}  ")
    return path


@pytest.fixture
def hold_lock_client(hold_lock: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from lionhub.serve.daemon.services import launches, run_resume

    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(leg_host, "sweep_worktrees", AsyncMock(return_value=[]))
    monkeypatch.setattr(launches, "_spawn_detached", AsyncMock())
    monkeypatch.setattr(launches, "resolve_li_executable", lambda: (["/example/li"], None))
    monkeypatch.setattr(
        run_resume._subprocess, "resolve_li_executable", lambda: (["/example/li"], None)
    )

    client = _client(monkeypatch, tmp_path)
    try:
        yield client
    finally:
        client.close()


def test_exclusive_hold_lock_refuses_launch_before_taking_a_slot(
    hold_lock: Path, hold_lock_client: TestClient
) -> None:
    from lionhub.serve.daemon.services import launches

    fcntl = pytest.importorskip("fcntl")
    headers = {"Authorization": f"Bearer {TOKEN}"}
    with hold_lock.open("wb") as file:
        fcntl.flock(file.fileno(), fcntl.LOCK_EX)
        response = hold_lock_client.post("/api/launches/", json=_request(), headers=headers)

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == f"A bench window is held at {hold_lock}"
    assert launches._launch_semaphore is None
    launches._spawn_detached.assert_not_called()
    caps = hold_lock_client.get("/api/launches/capabilities", headers=headers)
    assert caps.json()["hold_lock"] is True
    assert caps.json()["max_concurrent"] == 2


def test_shared_hold_lock_admits_a_launch(hold_lock: Path, hold_lock_client: TestClient) -> None:
    fcntl = pytest.importorskip("fcntl")
    with hold_lock.open("wb") as file:
        fcntl.flock(file.fileno(), fcntl.LOCK_SH)
        response = hold_lock_client.post(
            "/api/launches/", json=_request(), headers={"Authorization": f"Bearer {TOKEN}"}
        )

    assert response.status_code == 202, response.text


def test_hold_lock_probe_closes_before_admission_takes_a_slot(
    hold_lock: Path, hold_lock_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lionhub.serve.daemon.services import launches

    fcntl = pytest.importorskip("fcntl")
    hold_lock.touch()
    get_semaphore = launches._get_semaphore

    def _probe_then_get_semaphore():
        with hold_lock.open("rb+") as file:
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return get_semaphore()

    monkeypatch.setattr(launches, "_get_semaphore", _probe_then_get_semaphore)
    response = hold_lock_client.post(
        "/api/launches/", json=_request(), headers={"Authorization": f"Bearer {TOKEN}"}
    )

    assert response.status_code == 202, response.text


def test_absent_hold_lock_admits_logs_and_does_not_create_a_file(
    hold_lock: Path, hold_lock_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO", logger=leg_host.__name__):
        response = hold_lock_client.post(
            "/api/launches/", json=_request(), headers={"Authorization": f"Bearer {TOKEN}"}
        )

    assert response.status_code == 202, response.text
    assert not hold_lock.exists()
    assert [record.message for record in caplog.records if str(hold_lock) in record.message] == [
        f"Leg-host hold lock {hold_lock} is missing; admitting the launch."
    ]


def test_directory_hold_lock_refuses_with_errno(
    hold_lock: Path, hold_lock_client: TestClient
) -> None:
    pytest.importorskip("fcntl")
    hold_lock.mkdir()
    response = hold_lock_client.post(
        "/api/launches/", json=_request(), headers={"Authorization": f"Bearer {TOKEN}"}
    )

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == (
        f"Cannot check leg-host hold lock {hold_lock}: errno {errno.EISDIR}"
    )


@pytest.mark.parametrize("value", ["relative.lock", "  "])
def test_a_hold_lock_setting_made_invalid_after_startup_refuses_each_launch(
    hold_lock_client: TestClient, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    from lionhub.serve.daemon.services import launches

    headers = {"Authorization": f"Bearer {TOKEN}"}
    monkeypatch.setenv(HOLD_LOCK_ENV, value)
    response = hold_lock_client.post("/api/launches/", json=_request(), headers=headers)

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == (
        f"Cannot check leg-host hold lock: {HOLD_LOCK_ENV} must name an absolute path"
    )
    assert launches._launch_semaphore is None
    launches._spawn_detached.assert_not_called()
    caps = hold_lock_client.get("/api/launches/capabilities", headers=headers)
    assert caps.status_code == 200, caps.text
    assert caps.json()["hold_lock"] is True


@pytest.mark.asyncio
async def test_an_attached_application_launch_names_a_held_window(
    hold_lock: Path, hold_lock_client: TestClient
) -> None:
    import lionagi_studio.app as app_mod
    from lionhub.serve.daemon.app import create_daemon_app
    from lionhub.serve.daemon.services import launches

    fcntl = pytest.importorskip("fcntl")
    handed = []

    def attach(application, services):
        handed.append(services)
        return app_mod.attach_studio(application, services)

    attach.__module__ = app_mod.__name__  # read Studio's own compatibility manifest
    create_daemon_app(attach)
    with hold_lock.open("wb") as file:
        fcntl.flock(file.fileno(), fcntl.LOCK_EX)
        with pytest.raises(leg_host.HoldLockError) as refused:
            await handed[0].launch(_request())

    assert str(refused.value) == f"A bench window is held at {hold_lock}"
    assert launches._launch_semaphore is None
    launches._spawn_detached.assert_not_called()


async def _completed_run(kind: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """A completed run of *kind* whose resume reaches the launch admission check."""
    from lionhub.serve.daemon.services import run_resume
    from lionhub.state.db import StateDB

    run_id = "12345678"
    progression_id = "87654321"
    async with StateDB() as db:
        await db.create_progression(progression_id)
        await db.create_session(
            {
                "id": run_id,
                "name": "hold-lock-test",
                "progression_id": progression_id,
                "status": "completed",
                "invocation_kind": kind,
            }
        )

    if kind == "agent":
        monkeypatch.setattr(run_resume, "_resolve_branch", AsyncMock(return_value="abcdef12"))
        monkeypatch.setattr(run_resume, "_active_resume_for_branch", AsyncMock(return_value=None))
        monkeypatch.setattr(
            run_resume, "_require_resumable_snapshot", AsyncMock(return_value=False)
        )
    else:
        monkeypatch.setattr(run_resume, "_active_flow_resume", AsyncMock(return_value=None))
        monkeypatch.setattr(
            run_resume,
            "_resolve_flow_checkpoint",
            AsyncMock(return_value=(SimpleNamespace(run_id=run_id), {})),
        )
    return run_id


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent", "flow"])
async def test_resume_route_checks_the_same_exclusive_hold_lock(
    kind: str,
    hold_lock: Path,
    hold_lock_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lionhub.serve.daemon.services import launches, run_resume

    fcntl = pytest.importorskip("fcntl")
    run_id = await _completed_run(kind, monkeypatch)
    body = run_resume.RunResumeRequest(instruction="Continue" if kind == "agent" else None)

    # Leg-host middleware refuses remote resumes. Exercise the route and both real
    # service paths directly so the admission mapping is checked without widening it.
    with hold_lock.open("wb") as file:
        fcntl.flock(file.fileno(), fcntl.LOCK_EX)
        with pytest.raises(fastapi.HTTPException) as refused:
            await run_resume.resume_run_route(run_id, body)

    assert refused.value.status_code == 503
    assert refused.value.detail == f"A bench window is held at {hold_lock}"
    assert launches._launch_semaphore is None
    launches._spawn_detached.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent", "flow"])
async def test_an_operator_resume_reports_a_held_window_as_unavailable(
    kind: str,
    hold_lock: Path,
    hold_lock_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lionagi_studio.operator.resume_run import execute_resume_command
    from lionhub.serve.daemon.services import launches

    fcntl = pytest.importorskip("fcntl")
    command = {"run_id": await _completed_run(kind, monkeypatch)}
    if kind == "agent":
        command["instruction"] = "Continue"
    with hold_lock.open("wb") as file:
        fcntl.flock(file.fileno(), fcntl.LOCK_EX)
        result = await execute_resume_command(command)

    assert result["error"] == "unavailable", result
    assert result["message"].startswith("A bench window is held at "), result
    assert launches._launch_semaphore is None
    launches._spawn_detached.assert_not_called()


def test_a_leg_launch_turns_mcp_off_and_echoes_its_head(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import lionhub.serve.daemon.services.launches as svc

    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    recorded: dict = {}

    async def _record(argv, **kwargs):
        recorded.update(kwargs, argv=argv)
        return "0123abcd4567"

    async def _no_sweep(repo, *, live):
        return []

    monkeypatch.setattr(svc, "launch_detached_argv", _record)
    monkeypatch.setattr(leg_host, "sweep_worktrees", _no_sweep)
    client = _client(monkeypatch, tmp_path)

    resp = client.post(
        "/api/launches/", json=_request(), headers={"Authorization": f"Bearer {TOKEN}"}
    )

    assert resp.status_code == 202, resp.text
    assert resp.json() == {
        "invocation_id": "0123abcd4567",
        "action_kind": "agent",
        "action_head": HEAD,
    }
    argv = recorded["argv"]
    assert argv.index("--no-mcp-config") < argv.index("--")
    assert recorded["leg"].head == HEAD
    assert recorded["node_metadata"] == {"repo": "lionagi", "head": HEAD}


@pytest.mark.parametrize(
    ("account", "registry", "expected"),
    [
        ("bad/name", "", "action_account: not an account name"),
        ("beta", "", "action_account: 'beta' is not an account this host has for claude_code"),
        (
            "alpha",
            '[claude_code.alpha]\nkeychain = { service = "example", account = "example" }\n',
            "action_account: 'alpha' is defined twice for claude_code",
        ),
        (
            "alpha",
            "[claude_code\n",
            "action_account: the host's account registry is invalid or unreadable",
        ),
        (
            None,
            "[claude_code\n",
            "this host cannot verify its profile settings or account registry",
        ),
        (
            "alpha",
            "[claude_code.other]\nunknown = true\n",
            "this host cannot verify its profile settings or account registry",
        ),
    ],
)
def test_account_refusals_report_the_cause_without_host_paths(
    hold_lock_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account: str | None,
    registry: str,
    expected: str,
) -> None:
    from lionhub.serve.daemon.services import launches

    logins = _logins(tmp_path, monkeypatch)
    start = AsyncMock()
    monkeypatch.setattr(launches, "launch_detached_argv", start)
    # The registry can change while the host is running.
    (logins / "accounts.toml").write_text(registry)
    response = hold_lock_client.post(
        "/api/launches/",
        json=_request(action_account=account),
        headers={"Authorization": f"Bearer {TOKEN}"},
    )

    assert response.status_code == 422
    assert response.json()["detail"] == expected
    assert str(tmp_path) not in response.text
    start.assert_not_called()


def test_a_named_account_reaches_li_agent_and_is_echoed(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import lionhub.serve.daemon.services.launches as svc

    _logins(tmp_path, monkeypatch)
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    recorded: dict = {}

    async def _record(argv, **kwargs):
        recorded.update(kwargs, argv=argv)
        return "0123abcd4567"

    async def _no_sweep(repo, *, live):
        return []

    monkeypatch.setattr(svc, "launch_detached_argv", _record)
    monkeypatch.setattr(leg_host, "sweep_worktrees", _no_sweep)
    from lionhub.agent import subscription_accounts

    validate_name = Mock(wraps=subscription_accounts.validate_account_name)
    monkeypatch.setattr(subscription_accounts, "validate_account_name", validate_name)
    client = _client(monkeypatch, tmp_path)

    resp = client.post(
        "/api/launches/",
        json=_request(action_account="alpha"),
        headers={"Authorization": f"Bearer {TOKEN}"},
    )

    assert resp.status_code == 202, resp.text
    assert resp.json()["action_account"] == "alpha"
    argv = recorded["argv"]
    at = argv.index("--account")
    assert argv[at + 1] == "alpha" and at < argv.index("--")
    assert recorded["leg"].account == "alpha"
    assert recorded["node_metadata"] == {"repo": "lionagi", "head": HEAD, "account": "alpha"}
    validate_name.assert_called_once_with("alpha")

    missing = client.post(
        "/api/launches/",
        json=_request(action_account="beta"),
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert missing.status_code == 422 and "action_account" in missing.json()["detail"]


def test_a_leg_host_refuses_other_writes_but_only_after_the_bearer(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    client = _client(monkeypatch, tmp_path)
    body = {"name": "x", "action_kind": "agent", "action_prompt": "hi", "every": "15m"}

    assert client.post("/api/schedules/", json=body).status_code == 401
    refused = client.post(
        "/api/schedules/", json=body, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert refused.status_code == 403
    resume = client.post(
        "/api/runs/12345678/resume",
        json={"instruction": "Continue"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert resume.status_code == 403
    caps = client.get("/api/launches/capabilities", headers={"Authorization": f"Bearer {TOKEN}"})
    assert caps.json() == {
        "leg_host": True,
        "pinned_head": True,
        "named_account": True,
        "max_concurrent": 2,
        "hold_lock": False,
        "inputs": True,
        "max_inputs": 64,
        "max_blob_bytes": 64 * 1024 * 1024,
        "outputs": True,
        "max_outputs": 64,
    }


def test_a_plain_daemon_serves_no_pinned_heads_and_keeps_no_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(leg_host.LEG_HOST_ENV, raising=False)
    monkeypatch.delenv("LIONAGI_STUDIO_AUTH_TOKEN", raising=False)
    monkeypatch.setenv(HOLD_LOCK_ENV, "ignored-outside-leg-host")
    client = _client(monkeypatch, tmp_path)

    resp = client.post("/api/launches/", json=_request())
    assert resp.status_code == 422
    assert "leg-host mode" in resp.json()["detail"]
    named = client.post(
        "/api/launches/",
        json={
            "action_kind": "agent",
            "action_agent": "reviewer",
            "action_prompt": "hi",
            "action_account": "alpha",
        },
    )
    assert named.status_code == 422 and "action_account" in named.json()["detail"]
    assert client.get("/api/launches/0123abcd4567/result").status_code == 404
    caps = client.get("/api/launches/capabilities").json()
    assert caps["leg_host"] is False
    assert caps["hold_lock"] is False


# The child sandbox is what confines a leg's reads, so a leg host runs nothing without it.


def _write_settings(home: Path, text: str) -> None:
    (home / ".lionagi" / "settings.yaml").write_text(text)


def test_a_host_with_the_child_sandbox_off_does_not_start(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    _write_settings(host, "child_sandbox:\n  enabled: false\n")

    [reason] = leg_host.startup_refusals(host="127.0.0.1")

    assert "child_sandbox is disabled" in reason


def test_a_profile_exempted_from_a_read_denial_is_refused(host: Path) -> None:
    _write_settings(
        host, "child_sandbox:\n  profiles:\n    reviewer:\n      allow_read: ['~/.secrets']\n"
    )

    with pytest.raises(ValueError, match=r"exempted from reading ~/\.secrets"):
        leg_host.validate_launch(_request())


def test_the_secrets_directory_is_denied_by_default() -> None:
    from lionhub.agent.child_sandbox import DEFAULT_DENY_READ, resolve_child_sandbox

    assert "~/.secrets" in DEFAULT_DENY_READ
    assert "~/.secrets" in resolve_child_sandbox(None, settings={}).deny_read
