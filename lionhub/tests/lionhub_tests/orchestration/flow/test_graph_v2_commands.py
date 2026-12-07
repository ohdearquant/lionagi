# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A version 2 graph's command nodes: their shape, and the host's approval of each (H3, H10)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from lionhub.orchestration.flow import command as command_module
from lionhub.orchestration.flow.command import RESERVED_ENV_NAMES, check_before_launch
from lionhub.orchestration.flow.graph import (
    COMMAND_ASSIGNEE,
    FlowGraphError,
    check_graph,
    check_graph_commands,
    load_graph,
)
from lionhub.tools import _seatbelt


def _command(node_id: str, argv: list, deadline=10, needs: list[str] | None = None) -> dict:
    return {
        "id": node_id,
        "needs": needs or [],
        "command": {"argv": argv, "deadline_seconds": deadline},
    }


def _agent(node_id: str, needs: list[str] | None = None) -> dict:
    return {"id": node_id, "agent": "worker", "prompt": f"do {node_id}", "needs": needs or []}


def _graph(tmp_path: Path, *nodes: dict) -> Path:
    path = tmp_path / "g.json"
    path.write_text(json.dumps({"version": 2, "nodes": list(nodes)}))
    return path


class _Host:
    """A host with its own ``LIONAGI_HOME``, a project with one agent profile, and a tool."""

    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.settings = self.home / ".lionagi" / "settings.yaml"
        self.settings.parent.mkdir(parents=True)
        self.project = tmp_path / "project"
        agents = self.project / ".lionagi" / "agents"
        agents.mkdir(parents=True)
        (agents / "worker.md").write_text("---\nmodel: claude_code/sonnet\n---\nWork.\n")
        tools = tmp_path / "tools"
        tools.mkdir()
        self.tool = tools / "build.sh"
        self.tool.write_text("#!/bin/sh\necho built\n")
        self.tool.chmod(0o755)
        self.link = tools / "build"
        self.link.symlink_to(self.tool)

    def approve(self, *entries) -> None:
        self.settings.write_text(json.dumps({"flow_commands": list(entries)}))

    def check(self, path: Path):
        source = load_graph(str(path))
        check_graph(source, cwd=self.project)
        return check_graph_commands(source)


@pytest.fixture
def host(tmp_path: Path, monkeypatch) -> _Host:
    made = _Host(tmp_path)
    monkeypatch.setenv("HOME", str(made.home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: made.home))
    monkeypatch.setenv("LIONAGI_HOME", str(made.settings.parent))
    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: True)
    return made


def _refusal(host: _Host, path: Path) -> FlowGraphError:
    with pytest.raises(FlowGraphError) as caught:
        host.check(path)
    return caught.value


def test_a_command_node_rides_the_plan_with_its_approval_beside_it(tmp_path, host):
    host.approve({"argv": [str(host.link), "--release"], "max_deadline_seconds": 60})
    path = _graph(
        tmp_path,
        _agent("a"),
        _command("c", [str(host.link), "--release"], deadline=30, needs=["a"]),
    )
    source = host.check(path)

    fields, agent_ids, dep_indices = source.plan()
    assert agent_ids == ["a", "c"]
    assert dep_indices == [[], [0]]
    assert fields[1] == {
        "task": f"{host.link} --release",
        "assignee": COMMAND_ASSIGNEE,
        "exit_criteria": None,
    }
    record = {
        "argv": [str(host.link), "--release"],
        "deadline_seconds": 30,
        "entry": {
            "argv": [str(host.link), "--release"],
            "network": False,
            "max_deadline_seconds": 60,
            "env": {},
        },
        "executable": os.path.realpath(host.tool),
        "sha256": hashlib.sha256(host.tool.read_bytes()).hexdigest(),
    }
    assert source.node_commands() == [None, record]
    assert check_before_launch(record) is None


def test_a_graph_without_a_command_node_reads_no_settings(tmp_path, host, monkeypatch):
    # Malformed for flow_commands, and still a settings file the rest of lionagi reads.
    host.settings.write_text("flow_commands: 7\n")
    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: False)
    source = load_graph(str(_graph(tmp_path, _agent("a"))))
    check_graph(source, cwd=host.project)
    assert check_graph_commands(source) is source
    assert source.node_commands() == [None]


def test_a_host_without_seatbelt_refuses_a_command_node(tmp_path, host, monkeypatch):
    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: False)
    host.approve({"argv": [str(host.tool)]})
    refusal = _refusal(host, _graph(tmp_path, _command("c", [str(host.tool)])))
    assert refusal.rule == "command-sandbox"
    assert "node 'c' is a command node, and this host cannot build the Seatbelt policy" in str(
        refusal
    )


def test_an_argv_equal_to_no_entry_is_refused(tmp_path, host):
    host.approve({"argv": [str(host.tool), "--release"]})
    refusal = _refusal(host, _graph(tmp_path, _command("c", [str(host.tool), "--debug"])))
    assert refusal.rule == "command-unapproved"
    assert f"node 'c': the argv {[str(host.tool), '--debug']!r} equals no flow_commands" in str(
        refusal
    )
    assert str(host.settings) in str(refusal)


@pytest.mark.parametrize(("limit", "deadline"), [(60, 61), (None, 3601)])
def test_a_deadline_past_the_entrys_limit_is_refused(tmp_path, host, limit, deadline):
    entry = {"argv": [str(host.tool)]}
    if limit is not None:
        entry["max_deadline_seconds"] = limit
    host.approve(entry)
    refusal = _refusal(host, _graph(tmp_path, _command("c", [str(host.tool)], deadline=deadline)))
    assert refusal.rule == "command-deadline"
    if limit is not None:
        assert f"deadline_seconds {deadline} is more than the {limit}" in str(refusal)
    else:
        assert "'deadline_seconds' to be an integer from 1 to 3600" in str(refusal)


def test_an_approved_executable_that_is_missing_or_not_a_file_is_refused(tmp_path, host):
    missing = str(tmp_path / "tools" / "gone")
    directory = str(tmp_path / "tools")
    host.approve({"argv": [missing]}, {"argv": [directory]})
    refusal = _refusal(host, _graph(tmp_path, _command("c", [missing])))
    assert refusal.rule == "command-executable"
    assert f"node 'c': the executable {missing!r} cannot be opened" in str(refusal)
    refusal = _refusal(host, _graph(tmp_path, _command("d", [directory])))
    assert refusal.rule == "command-executable"
    assert "which is not a regular file" in str(refusal)


def test_an_entry_may_set_path_and_the_locale(tmp_path, host):
    env = {"PATH": "/opt/tools/bin:/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}
    host.approve({"argv": [str(host.tool)], "network": True, "env": env})
    source = host.check(_graph(tmp_path, _command("c", [str(host.tool)])))
    assert source.commands["c"]["entry"] == {
        "argv": [str(host.tool)],
        "network": True,
        "max_deadline_seconds": None,
        "env": env,
    }


_GOOD = {"argv": ["/bin/echo"]}


@pytest.mark.parametrize(
    ("second", "rule", "needle"),
    [
        ("echo", "command-settings", "flow_commands[1] is not a mapping"),
        (
            {"argv": ["/bin/ls"], "cwd": "/"},
            "command-settings",
            "flow_commands[1] has key(s) an entry does not take: cwd",
        ),
        ({"argv": []}, "command-settings", "flow_commands[1].argv must be a non-empty list"),
        ({"argv": "/bin/ls"}, "command-settings", "flow_commands[1].argv must be a non-empty"),
        ({"argv": ["/bin/ls", 3]}, "command-settings", "flow_commands[1].argv must be a non"),
        (
            {"argv": ["ls"]},
            "command-settings",
            "flow_commands[1].argv[0] must be an absolute path, and is 'ls'",
        ),
        (
            {"argv": ["/bin/ls"], "network": "yes"},
            "command-settings",
            "flow_commands[1].network must be true or false",
        ),
        *(
            (
                {"argv": ["/bin/ls"], "max_deadline_seconds": value},
                "command-settings",
                "flow_commands[1].max_deadline_seconds must be an integer from 1 to 3600",
            )
            for value in (0, 3601, True, "60", None)
        ),
        (
            {"argv": ["/bin/ls"], "env": ["A=B"]},
            "command-env",
            "flow_commands[1].env must be a map of variable names to strings",
        ),
        (
            {"argv": ["/bin/ls"], "env": {"A": 1}},
            "command-env",
            "flow_commands[1].env must be a map of variable names to strings",
        ),
        *(
            (
                {"argv": ["/bin/ls"], "env": {name: "x"}},
                "command-env",
                f"flow_commands[1].env names {name}, which lionagi sets for every command",
            )
            for name in RESERVED_ENV_NAMES
        ),
        (
            {"argv": ["/bin/ls"], "env": {"A=B": "x"}},
            "command-env",
            "flow_commands[1].env holds 'A=B', which a process environment cannot carry",
        ),
        (
            {"argv": ["/bin/echo"]},
            "command-settings",
            "flow_commands[1].argv repeats flow_commands[0].argv",
        ),
    ],
)
def test_a_malformed_entry_is_refused_by_its_index_and_field(tmp_path, host, second, rule, needle):
    tool = str(host.tool)
    host.approve(_GOOD, second, {"argv": [tool]})
    refusal = _refusal(host, _graph(tmp_path, _command("c", [tool])))
    assert refusal.rule == rule
    assert needle in str(refusal)
    assert str(host.settings) in str(refusal)


def test_the_group_marker_is_one_of_the_reserved_names():
    assert RESERVED_ENV_NAMES == (
        "HOME",
        "TMPDIR",
        "FLOW_INPUT_FILE",
        "FLOW_OUTPUT_DIR",
        "LIONAGI_INTERNAL_PROCESS_GROUP_TOKEN",
    )


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("flow_commands: [", "cannot be read"),
        ("- one\n- two\n", "does not hold a mapping"),
        ("flow_commands: {argv: [/bin/ls]}\n", "flow_commands must be a list of entries"),
    ],
)
def test_a_settings_file_that_cannot_hold_entries_is_refused(tmp_path, host, text, needle):
    host.settings.write_text(text)
    refusal = _refusal(host, _graph(tmp_path, _command("c", [str(host.tool)])))
    assert refusal.rule == "command-settings"
    assert needle in str(refusal)


def test_no_settings_file_approves_nothing(tmp_path, host):
    refusal = _refusal(host, _graph(tmp_path, _command("c", [str(host.tool)])))
    assert refusal.rule == "command-unapproved"


@pytest.mark.parametrize(
    ("command", "rule", "needle"),
    [
        ("/bin/ls", "schema", "needs 'command' to be an object with argv and deadline_seconds"),
        (
            {"argv": ["/bin/ls"], "deadline_seconds": 5, "cwd": "/", "env": {}},
            "schema",
            "has key(s) a command does not take: cwd, env; a command has no shell",
        ),
        ({"argv": [], "deadline_seconds": 5}, "schema", "argv"),
        ({"argv": "/bin/ls", "deadline_seconds": 5}, "schema", "argv"),
        ({"argv": ["/bin/ls", None], "deadline_seconds": 5}, "schema", "argv"),
        ({"argv": ["/bin/l\u0000s"], "deadline_seconds": 5}, "schema", "argv"),
        *(
            (
                {"argv": ["/bin/ls"], "deadline_seconds": value},
                "command-deadline",
                "node 'c' needs 'deadline_seconds' to be an integer from 1 to 3600",
            )
            for value in (0, 3601, "10", True, 1.5, None)
        ),
    ],
)
def test_the_command_shape_is_refused_at_load(tmp_path, command, rule, needle):
    path = tmp_path / "g.json"
    path.write_text(
        json.dumps({"version": 2, "nodes": [{"id": "c", "needs": [], "command": command}]})
    )
    with pytest.raises(FlowGraphError) as caught:
        load_graph(str(path))
    assert caught.value.rule == rule
    assert needle in str(caught.value)


def test_a_changed_or_withdrawn_approval_is_found_before_launch(tmp_path, host):
    host.approve({"argv": [str(host.link)]})
    source = host.check(_graph(tmp_path, _command("c", [str(host.link)])))
    record = source.commands["c"]

    host.approve({"argv": [str(host.link)], "network": True})
    reason, message = check_before_launch(record)
    assert reason == "command.withdrawn"
    assert "no longer holds the flow_commands entry" in message

    host.approve({"argv": [str(host.link)]})
    host.tool.write_text("#!/bin/sh\necho changed\n")
    reason, message = check_before_launch(record)
    assert reason == "command.changed"
    assert record["sha256"] in message

    host.tool.write_text("#!/bin/sh\necho built\n")
    other = host.tool.with_name("other.sh")
    other.write_text("#!/bin/sh\necho built\n")
    host.link.unlink()
    host.link.symlink_to(other)
    reason, message = check_before_launch(record)
    assert reason == "command.changed"
    assert repr(os.path.realpath(other)) in message


def test_the_reserved_names_are_refused_when_the_environment_is_built():
    for name in RESERVED_ENV_NAMES:
        with pytest.raises(command_module.CommandApprovalError) as caught:
            command_module.build_command_env(
                {name: "x"}, home="/h", tmpdir="/t", input_file="/i", output_dir="/o"
            )
        assert caught.value.rule == "command-env"
