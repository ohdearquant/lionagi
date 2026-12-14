# Copyright (c) 2026, HaiyangLi
# SPDX-License-Identifier: Apache-2.0
"""The Operator launches the playbook version shown for approval."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from lionhub.serve.cli import orchestrate
from lionhub.serve.cli.main import main


@pytest.fixture
def approved(tmp_path, monkeypatch):
    from lionhub.serve.daemon.services import launches

    home = tmp_path / "home"
    root = tmp_path / "studio"
    books = root / "playbooks"
    books.mkdir(parents=True)
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(root))
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", root)
    monkeypatch.setattr(orchestrate, "_plugin_playbook_files", dict)

    path = books / "daily.playbook.yaml"
    raw = b"prompt: 'run {sample}'\r\nargs:\r\n  sample: {type: bool, default: true}\r\n"
    path.write_bytes(raw)
    version = f"sha256:{sha256(raw).hexdigest()}"
    request = {
        "action_kind": "play",
        "action_playbook": "global/daily",
        "action_playbook_args": {"sample": False},
        "_playbook_version": version,
    }
    assert "_playbook_version" not in launches.LaunchRequest.model_fields
    spawn = AsyncMock(return_value="inv-1")
    monkeypatch.setattr(launches.leg_host, "enabled", lambda: False)
    monkeypatch.setattr(launches, "resolve_li_executable", lambda: (["li"], None))
    monkeypatch.setattr(launches, "launch_detached_argv", spawn)
    asyncio.run(launches.launch(request))
    spawn.assert_awaited_once()
    args, kwargs = spawn.await_args
    kwargs["pins"].release()
    argv = args[0]
    assert argv[:3] == ["li", "play", "global/daily"]
    assert argv.count(f"--playbook.version={version}") == 1
    run = AsyncMock(return_value=("ok", "completed"))
    monkeypatch.setattr(orchestrate, "_run_flow", run)
    return path, argv[1:], run


@pytest.mark.parametrize("location", ["studio", "project", "home"])
def test_operator_runs_the_approved_playbook(approved, location, tmp_path):
    path, command, run = approved
    if location != "studio":
        parent = tmp_path if location == "project" else Path.home()
        books = parent / ".lionagi" / "playbooks"
        books.mkdir(parents=True, exist_ok=True)
        (books / path.name).write_text("prompt: other\n")
    before = command.copy()
    assert main(command) == 0
    assert command == before
    run.assert_awaited_once()
    assert run.await_args.kwargs["prompt"] == "run False"
    assert run.await_args.kwargs["playbook_resolution"] == {"playbook_path": str(path)}


@pytest.mark.parametrize("case", ["edit", "read", "plugin", "missing", "link", "trust"])
def test_operator_requires_the_approved_version(approved, case, monkeypatch, tmp_path):
    path, command, run = approved
    if case == "edit":
        path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
    elif case == "read":
        read = Path.read_bytes

        def changed(file):
            if file == path:
                path.write_text("prompt: edited\n")
            return read(file)

        monkeypatch.setattr(Path, "read_bytes", changed)
    elif case == "plugin":
        plugin = tmp_path / path.name
        plugin.write_bytes(path.read_bytes())
        monkeypatch.setattr(
            orchestrate, "_plugin_playbook_files", lambda: {"global/daily": ("global", plugin)}
        )
    elif case == "missing":
        path.unlink()
    elif case == "link":
        other = path.rename(tmp_path / path.name)
        path.symlink_to(other)
    elif case == "trust":

        def refuse(what, file, root):
            raise ValueError(str(file))

        monkeypatch.setattr("lionagi._lionagi_dir_trust.check_lionagi_dir", refuse)
    messages = []
    monkeypatch.setattr(import_module("lionhub.serve.cli.main"), "log_error", messages.append)
    monkeypatch.setattr(orchestrate, "_inject_playbook_flags", lambda *_: pytest.fail("projection"))
    assert main(command) == 1
    run.assert_not_called()
    assert messages == ["Cannot verify approved playbook 'daily'"]


def test_operator_projects_and_runs_one_read(approved, monkeypatch):
    path, command, run = approved
    read = Path.read_bytes
    reads = []

    def record(file):
        data = read(file)
        if file == path:
            reads.append(file)
            path.write_text("prompt: later\n")
        return data

    monkeypatch.setattr(Path, "read_bytes", record)
    assert main(command) == 0
    assert reads == [path]
    run.assert_awaited_once()
    assert run.await_args.kwargs["prompt"] == "run False"


@pytest.mark.parametrize(
    "case",
    ["empty", "short", "case", "repeat", "bare", "file", "second", "resume", "graph"],
)
def test_operator_version_requires_a_valid_request(approved, case):
    path, command, run = approved
    version = command[-1]
    assert version.startswith("--playbook.version=sha256:")
    if case == "empty":
        command[-1] = "--playbook.version"
    elif case == "short":
        command[-1] = version[:-1]
    elif case == "case":
        command[-1] = "--playbook.version=sha256:" + "F" * 64
    elif case == "repeat":
        command.append(version)
    elif case == "bare":
        command[1] = "daily"
    elif case == "file":
        command = ["o", "flow", "-f", str(path), version]
    elif case == "second":
        command.extend(["-p", "global/later"])
    elif case == "resume":
        command.extend(["--resume", "later"])
    elif case == "graph":
        command.extend(["--graph", str(path)])
    assert main(command) == 1
    run.assert_not_called()
