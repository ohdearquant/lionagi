# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a gate over a tool call decides, and which settings files are read."""

from __future__ import annotations

import copy
import inspect
import logging
import pickle

import pytest
import yaml

from lionagi import _settings
from lionagi.protocols.action import gate as core_gate


@pytest.mark.parametrize("errored", [False, True], ids=["denial", "fault"])
def test_a_denial_comes_back_whole_from_a_pickle_and_a_copy(errored):
    for cls in (
        core_gate.GateResult,
        core_gate.GateDeniedError,
        core_gate.ControlUnavailableError,
    ):
        assert cls.__module__ == "lionagi.protocols.action.gate"
    result = core_gate.GateResult(
        False, "policy", "bash", "run", "refused", mutated_args={"cmd": "ls"}, errored=errored
    )
    error = core_gate.GateDeniedError(result)
    error.seen_by = ["post_hook"]
    payload = pickle.dumps(error, protocol=2)
    restored = pickle.loads(payload)
    copied = copy.deepcopy(error)
    for clone in (restored, copied):
        assert type(clone) is core_gate.GateDeniedError
        assert type(clone.result) is core_gate.GateResult
        assert clone.result == result
        assert clone.seen_by == ["post_hook"]
        assert str(clone) == str(error)
    assert isinstance(restored, PermissionError)


async def test_core_gate_fault_keeps_logger_and_stops_the_pass(caplog):
    calls = []

    async def unavailable(tool_name, action, args):
        raise core_gate.ControlUnavailableError("backend unavailable")

    async def later(tool_name, action, args):
        calls.append(tool_name)
        return core_gate.GateResult(True, "later", tool_name, action, "allow")

    args = {"action": "read"}
    with caplog.at_level(logging.ERROR, logger="lionagi.agent.gate"):
        actual_args, denied = await core_gate.run_gate_pass(
            [core_gate.adapt_tool_hook("guard", unavailable), later], "file", "read", args
        )
    assert actual_args is args
    assert denied.allowed is False
    assert denied.errored is True
    assert denied.reason == "backend unavailable"
    assert calls == []
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert errors[0].name == "lionagi.agent.gate"
    assert "without reaching a verdict" in errors[0].getMessage()


async def test_core_gate_rewrite_reaches_the_next_control():
    rewritten = {"action": "read", "path": "safe.txt"}
    seen = []

    def rewrite(tool_name, action, args):
        return rewritten

    async def deny(tool_name, action, args):
        seen.append((tool_name, action, args))
        return core_gate.GateResult(False, "policy", tool_name, action, "denied")

    actual_args, denied = await core_gate.run_gate_pass(
        [core_gate.adapt_tool_hook("rewrite", rewrite), deny],
        "file",
        "write",
        {"action": "write", "path": "unsafe.txt"},
    )
    assert actual_args is rewritten
    assert seen == [("file", "read", rewritten)]
    assert denied.allowed is False
    assert denied.errored is False


@pytest.mark.parametrize("explicit_project", [False, True], ids=["cwd", "explicit"])
def test_core_reader_merges_only_the_nearest_project(tmp_path, monkeypatch, explicit_project):
    home = tmp_path / "home"
    project = tmp_path / "project"
    nested = project / "child"
    work = nested / "work"
    for directory in (home, project, nested):
        (directory / ".lionagi").mkdir(parents=True)
    work.mkdir()
    (project / ".git").mkdir()
    (home / ".lionagi" / "settings.yaml").write_text("items: [global]\nmode: global\n")
    (project / ".lionagi" / "settings.yaml").write_text("items: [farther]\nfarther: true\n")
    (nested / ".lionagi" / "settings.yaml").write_text("items: [nearest]\nmode: project\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.chdir(work)

    actual = _settings.load_settings(work if explicit_project else None)

    assert actual == {"items": ["global", "nearest"], "mode": "project"}


def test_core_reader_global_only_never_reads_malformed_project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = tmp_path / "project"
    (home / ".lionagi").mkdir(parents=True)
    (project / ".lionagi").mkdir(parents=True)
    (home / ".lionagi" / "settings.yaml").write_text("user: true\n")
    (project / ".lionagi" / "settings.yaml").write_text("value: [\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))

    assert _settings.load_settings(project, include_project=False) == {"user": True}


@pytest.mark.parametrize("malformed_layer", ["global", "project"])
def test_core_reader_keeps_yaml_errors_visible(tmp_path, monkeypatch, malformed_layer):
    home = tmp_path / "home"
    project = tmp_path / "project"
    (home / ".lionagi").mkdir(parents=True)
    (project / ".lionagi").mkdir(parents=True)
    layer = home if malformed_layer == "global" else project
    (layer / ".lionagi" / "settings.yaml").write_text("value: [\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))

    with pytest.raises(yaml.YAMLError):
        _settings.load_settings(project)
