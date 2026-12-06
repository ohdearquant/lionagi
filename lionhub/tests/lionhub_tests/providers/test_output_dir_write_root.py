# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A written graph node's output directory lies outside its working directory (ADR-0069
Amendment 6 H6). Claude Code's file-tool hook and the Antigravity CLI's sandbox do not read
``add_dir``, so each takes the output directory as a write root of its own, and only from below
the directory of the run this process records under or the artifact root it allocated for that
run, which ``--save`` puts elsewhere.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from lionagi._errors import ConfigurationError

child_sandbox = importlib.import_module("lionhub.agent.child_sandbox")
claude_code = importlib.import_module("lionhub.providers.anthropic.claude_code")
gemini_code = importlib.import_module("lionhub.providers.google.gemini_code")
runs = importlib.import_module("lionhub.orchestration.runs")
seatbelt = importlib.import_module("lionhub.tools._seatbelt")

AGY = "/opt/agy"
RUN = "20261206T120000-abcdef"


@pytest.fixture
def home(monkeypatch, tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home / ".lionagi")
    return home


@pytest.fixture
def run_root(monkeypatch, tmp_path):
    """The runs directory, with this process recording under the run ``RUN``."""
    root = tmp_path / "runs"
    (root / RUN).mkdir(parents=True)
    monkeypatch.setattr(runs, "RUNS_ROOT", root)
    monkeypatch.setattr(runs, "_ALLOCATED_RUN_ID", RUN)
    monkeypatch.setattr(runs, "_ALLOCATED_ARTIFACT_ROOT", None)
    monkeypatch.delenv(runs._RUN_ID_ENV_VAR, raising=False)
    return root


@pytest.fixture
def claude(monkeypatch, home):
    """As the child-sandbox tests do: a Claude binary at the floor, no backend check."""
    monkeypatch.setattr(claude_code, "resolve_claude_cli", lambda: "claude")
    monkeypatch.setattr(
        child_sandbox, "_cli_version", lambda binary: child_sandbox.CLAUDE_CLI_FLOOR
    )
    monkeypatch.setattr(child_sandbox, "check_sandbox_backend", lambda: None)


@pytest.fixture
def agy(monkeypatch, home):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)


def _dirs(run_root: Path) -> tuple[Path, Path]:
    """A scope workspace and a node's output directory, both in the run's directory."""
    workspace = run_root / RUN / "workspace"
    workspace.mkdir()
    output = run_root / RUN / "artifacts" / "node"
    output.mkdir(parents=True)
    return workspace, output


def _claude_settings(workspace: Path, **kwargs) -> dict:
    policy = child_sandbox.ChildSandboxPolicy(True, ("~/.ssh",), ("~/.cache/uv",))
    request = claude_code.ClaudeCodeRequest(
        prompt="hi", repo=workspace, child_sandbox=policy.to_dict(), **kwargs
    )
    args = request.as_cmd_args()
    (value,) = [args[i + 1] for i, arg in enumerate(args) if arg == "--settings"]
    return json.loads(value)


def _agy_argv(workspace: Path, **kwargs) -> list[str]:
    request = gemini_code.GeminiCodeRequest(prompt="hi", repo=workspace, **kwargs)
    return gemini_code._confined_agy_command(AGY, request)


def _hook(settings: dict, target: Path) -> int:
    """The exit code of the file-tool hook ``settings`` carry, run on a Write to ``target``."""
    (entry,) = settings["hooks"]["PreToolUse"]
    (hook,) = entry["hooks"]
    event = {"tool_name": "Write", "tool_input": {"file_path": str(target), "content": "y"}}
    return subprocess.run(  # noqa: S603 -- the hook command the settings carry, run as Claude Code runs it
        ["/bin/sh", "-c", hook["command"]],
        input=json.dumps(event),
        text=True,
        capture_output=True,
        check=False,
    ).returncode


def _writable(argv: list[str]) -> set[str]:
    params = dict(argv[i + 1].split("=", 1) for i, arg in enumerate(argv) if arg == "-D")
    return {value for name, value in params.items() if name.startswith("WRITABLE_ROOT_")}


@pytest.mark.usefixtures("claude")
def test_claudes_file_tools_may_write_the_output_directory_and_nothing_beside_it(
    run_root, tmp_path
):
    workspace, output = _dirs(run_root)
    beside = output.parent / "beside"
    beside.mkdir()
    with_output = _claude_settings(workspace, output_dir=str(output))
    without = _claude_settings(workspace)

    assert _hook(with_output, output / "y.txt") == 0
    assert _hook(with_output, workspace / "x.txt") == 0
    assert _hook(with_output, beside / "y.txt") == 2
    # Without it the hook refuses the output directory, as the shell write beside it passed.
    assert _hook(without, output / "y.txt") == 2
    added = [
        path
        for path in with_output["sandbox"]["filesystem"]["allowWrite"]
        if path not in without["sandbox"]["filesystem"]["allowWrite"]
    ]
    assert added == [os.path.realpath(output)]
    # Given through a linked parent, the root is the resolved directory.
    (tmp_path / "linked").symlink_to(run_root)
    linked = tmp_path / "linked" / RUN / "artifacts" / "node"
    assert _claude_settings(workspace, output_dir=str(linked))["sandbox"] == with_output["sandbox"]


@pytest.mark.usefixtures("agy")
def test_the_antigravity_sandbox_takes_the_output_directory_as_a_writable_root(run_root):
    workspace, output = _dirs(run_root)

    assert str(output.resolve()) in _writable(_agy_argv(workspace, output_dir=str(output)))
    assert str(output.resolve()) not in _writable(_agy_argv(workspace))


def _launch(provider: str, workspace: Path, output: Path) -> None:
    if provider == "claude":
        _claude_settings(workspace, output_dir=str(output))
    else:
        _agy_argv(workspace, output_dir=str(output))


def _not_a_directory(run_root: Path, output: Path, kind: str) -> Path:
    given = output.parent / "given"
    if kind == "link":
        given.symlink_to(output)
    elif kind == "file":
        given.write_text("")
    return given


@pytest.mark.usefixtures("claude", "agy")
@pytest.mark.parametrize("provider", ["claude", "agy"])
@pytest.mark.parametrize("kind", ["link", "file", "missing"])
def test_an_output_directory_that_is_not_a_directory_is_refused(run_root, provider, kind):
    workspace, output = _dirs(run_root)
    with pytest.raises(ConfigurationError, match="output directory .* does not exist"):
        _launch(provider, workspace, _not_a_directory(run_root, output, kind))


def _outside(run_root: Path, tmp_path: Path, where: str) -> Path:
    if where == "elsewhere":
        path = tmp_path / "elsewhere"
    elif where == "another run":
        path = run_root / "20261206T120001-fedcba" / "artifacts" / "node"
    else:
        return run_root / RUN
    path.mkdir(parents=True)
    return path


@pytest.mark.usefixtures("claude", "agy")
@pytest.mark.parametrize("provider", ["claude", "agy"])
@pytest.mark.parametrize("where", ["elsewhere", "another run", "the run directory itself"])
def test_an_output_directory_outside_this_runs_directory_is_refused_naming_it(
    run_root, tmp_path, provider, where
):
    workspace, _ = _dirs(run_root)
    outside = _outside(run_root, tmp_path, where)
    with pytest.raises(ConfigurationError) as refused:
        _launch(provider, workspace, outside)
    assert f"output directory {outside.resolve()} is not inside this run's directory" in str(
        refused.value
    )
    assert str((run_root / RUN).resolve()) in str(refused.value)


@pytest.mark.usefixtures("claude", "agy")
@pytest.mark.parametrize("provider", ["claude", "agy"])
def test_with_no_run_active_an_output_directory_is_refused(monkeypatch, run_root, provider):
    workspace, output = _dirs(run_root)
    monkeypatch.setattr(runs, "_ALLOCATED_RUN_ID", None)
    with pytest.raises(ConfigurationError, match="no run is active"):
        _launch(provider, workspace, output)


@pytest.mark.usefixtures("agy")
def test_a_run_inherited_from_the_parent_owns_the_output_directory(monkeypatch, run_root):
    workspace, output = _dirs(run_root)
    monkeypatch.setattr(runs, "_ALLOCATED_RUN_ID", None)
    monkeypatch.setenv(runs._RUN_ID_ENV_VAR, RUN)
    assert str(output.resolve()) in _writable(_agy_argv(workspace, output_dir=str(output)))


def _granted(provider: str, workspace: Path, output: Path) -> bool:
    """Whether the child the provider builds may write a file into ``output``."""
    if provider == "claude":
        return _hook(_claude_settings(workspace, output_dir=str(output)), output / "y.txt") == 0
    return str(output.resolve()) in _writable(_agy_argv(workspace, output_dir=str(output)))


def _saved_run(tmp_path: Path, name: str = "save") -> tuple[runs.RunDir, Path, Path]:
    """A run this process allocates with ``--save``, its workspace and a node's output
    directory, which lies in the save directory, outside the run's directory."""
    run = runs.allocate_run(save_dir=tmp_path / name)
    workspace = run.state_root / "workspace"
    workspace.mkdir()
    output = run.agent_artifact_dir("node")
    output.mkdir(parents=True)
    return run, workspace, output


@pytest.mark.usefixtures("claude", "agy", "run_root")
@pytest.mark.parametrize("provider", ["claude", "agy"])
def test_a_node_of_a_saved_run_may_write_its_output_directory(tmp_path, provider):
    _, workspace, output = _saved_run(tmp_path)
    assert not os.path.realpath(output).startswith(os.path.realpath(runs.RUNS_ROOT))
    assert _granted(provider, workspace, output)


@pytest.mark.usefixtures("claude", "agy", "run_root")
@pytest.mark.parametrize("provider", ["claude", "agy"])
@pytest.mark.parametrize("where", ["beside", "itself"])
def test_a_directory_beside_the_save_directory_or_the_save_directory_is_refused(
    tmp_path, provider, where
):
    run, workspace, _ = _saved_run(tmp_path)
    target = tmp_path / "save-beside" if where == "beside" else run.artifact_root
    target.mkdir(exist_ok=True)
    with pytest.raises(ConfigurationError) as refused:
        _launch(provider, workspace, target)
    assert (
        f"output directory {target.resolve()} is not inside this run's directory "
        f"{run.state_root.resolve()} or its artifact root {(tmp_path / 'save').resolve()}"
    ) in str(refused.value)


@pytest.mark.usefixtures("claude", "agy", "run_root")
@pytest.mark.parametrize("provider", ["claude", "agy"])
def test_the_save_directory_of_another_run_of_this_process_is_refused(tmp_path, provider):
    _, _, first_output = _saved_run(tmp_path, "first")
    _, workspace, output = _saved_run(tmp_path, "second")
    assert _granted(provider, workspace, output)
    with pytest.raises(ConfigurationError, match="is not inside this run's directory"):
        _launch(provider, workspace, first_output)


@pytest.mark.usefixtures("claude", "agy", "run_root")
@pytest.mark.parametrize("provider", ["claude", "agy"])
def test_an_allocation_that_fails_drops_the_artifact_root_of_the_run_before_it(tmp_path, provider):
    run, workspace, output = _saved_run(tmp_path)
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    with pytest.raises((OSError, RuntimeError, ValueError)):
        runs.allocate_run(save_dir=loop / "save")
    assert runs._ALLOCATED_RUN_ID != run.run_id
    with pytest.raises(ConfigurationError, match="is not inside this run's directory"):
        _launch(provider, workspace, output)


@pytest.mark.usefixtures("claude", "agy")
@pytest.mark.parametrize("provider", ["claude", "agy"])
def test_a_run_inherited_from_the_parent_brings_no_artifact_root(
    monkeypatch, run_root, tmp_path, provider
):
    workspace, _ = _dirs(run_root)
    monkeypatch.setattr(runs, "_ALLOCATED_RUN_ID", None)
    monkeypatch.setenv(runs._RUN_ID_ENV_VAR, RUN)
    saved = tmp_path / "save" / "node"
    saved.mkdir(parents=True)
    with pytest.raises(ConfigurationError) as refused:
        _launch(provider, workspace, saved)
    assert str(refused.value).endswith(
        f"is not inside this run's directory {(run_root / RUN).resolve()}; the child is not started"
    )


def test_the_output_directory_is_never_serialized(tmp_path):
    claude_request = claude_code.ClaudeCodeRequest(prompt="hi", output_dir=str(tmp_path))
    gemini_request = gemini_code.GeminiCodeRequest(prompt="hi", output_dir=str(tmp_path))
    assert "output_dir" not in claude_request.model_dump()
    assert "output_dir" not in gemini_request.model_dump()
