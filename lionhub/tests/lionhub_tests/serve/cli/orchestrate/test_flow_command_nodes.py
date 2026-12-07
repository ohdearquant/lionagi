# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A written graph's command node run by the flow, and resumed (ADR-0069 Amendment 6 H3, H9).

The Seatbelt policy is replaced by none here, so these arms run on any POSIX host; the arms
that run a command under the real policy carry the ``seatbelt`` marker elsewhere.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lionagi.ln._proc import raw_create_time
from lionhub.orchestration.flow.checkpoint import FlowResumeError
from lionhub.orchestration.flow.command import make_workspace
from lionhub.orchestration.flow.graph import check_graph_commands, load_graph
from lionhub.serve.cli.orchestrate.flow import _run_flow_inner
from lionhub.tools import _seatbelt
from tests._checkpoint_test_support import temp_db_path as temp_db_path

from .test_flow_written_graph import _engine_env
from .test_flow_written_graph import runtime as runtime  # noqa: F401 -- fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX")

PY = sys.executable

# Reads the input file the flow wrote, keeps it in the output directory and prints a's result.
_STEP = (
    "import json, os\n"
    "document = json.load(open(os.environ['FLOW_INPUT_FILE']))\n"
    "with open(os.path.join(os.environ['FLOW_OUTPUT_DIR'], 'seen.json'), 'w') as out:\n"
    "    json.dump(document, out)\n"
    "print('step saw', document['results']['a'])\n"
)


@pytest.fixture
def approved(tmp_path: Path, monkeypatch) -> list[str]:
    """A host that approves ``[python, step.py]`` and builds no Seatbelt policy."""
    home = tmp_path / "home"
    settings = home / ".lionagi" / "settings.yaml"
    settings.parent.mkdir(parents=True)
    step = tmp_path / "step.py"
    step.write_text(_STEP)
    argv = [PY, str(step)]
    settings.write_text(json.dumps({"flow_commands": [{"argv": argv}]}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("LIONAGI_HOME", str(settings.parent))
    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(
        _seatbelt.SeatbeltPolicy, "for_command", classmethod(lambda cls, *a, **k: None)
    )
    return argv


def _source(tmp_path: Path, argv: list[str]):
    path = tmp_path / "graph.json"
    nodes = [
        {"id": "a", "agent": "worker", "prompt": "do a", "needs": []},
        {"id": "c", "needs": ["a"], "command": {"argv": argv, "deadline_seconds": 30}},
        {"id": "d", "agent": "worker", "prompt": "do d", "needs": ["c"]},
    ]
    path.write_text(json.dumps({"version": 2, "nodes": nodes}))
    return check_graph_commands(load_graph(str(path)))


def _env(tmp_path: Path, monkeypatch, name: str):
    env, seen, _ = _engine_env(tmp_path, monkeypatch)
    env.run.checkpoint_path = tmp_path / f"{name}.json"
    env.run.state_root = tmp_path / f"{name}-state"
    env.run.state_root.mkdir()
    env.run.agent_artifact_dir = lambda agent: tmp_path / name / agent
    return env, seen


async def _run(env, source, workspace, **kwargs):
    env.command_workspace = workspace
    return await _run_flow_inner(
        "codex/gpt-5.5",
        "",
        env=env,
        reactive_spec="off",
        graph_source=source,
        checkpoint_config={"graph": source.record(), "with_synthesis": False},
        **kwargs,
    )


@pytest.mark.asyncio
async def test_a_command_node_runs_between_agent_nodes_and_is_recorded(
    tmp_path, monkeypatch, runtime, approved
):
    source = _source(tmp_path, approved)
    workspace = make_workspace(tmp_path / "workspace")
    env, seen = _env(tmp_path, monkeypatch, "first")

    await _run(env, source, workspace)

    assert list(seen) == ["a", "d"], "the command node ran as an agent, or d did not run"
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    plan = {entry["agent_id"]: entry for entry in checkpoint["plan"]}
    assert plan["c"]["command"] == source.node_commands()[1]
    assert "command" not in plan["a"] or plan["a"]["command"] is None
    ops = checkpoint["ops"]
    assert {key: (op["status"], op["execution"]) for key, op in ops.items()} == {
        "a": ("completed", 1),
        "c": ("completed", 1),
        "d": ("completed", 1),
    }
    result = ops["c"]["response"]
    assert result["exit_code"] == 0
    assert base64.b64decode(result["stdout"]).decode() == "step saw a output\n"
    assert set(ops["c"]["group"]) == {"pgid", "pid", "start_time"}
    seen_input = json.loads((tmp_path / "first" / "c" / "seen.json").read_text())
    assert seen_input == {"inputs": {}, "results": {"a": "a output"}}
    assert (env.run.state_root / "commands" / "c" / "1" / "input.json").is_file()
    # The node that needs the command is given the command's result record as written.
    handed = [value for key, value in seen["d"].items() if key.endswith("_result")]
    assert handed == [result]
    assert checkpoint["config"].get("graph") == source.record()


@pytest.mark.asyncio
async def test_a_command_node_of_an_item_gets_the_items_inputs_in_the_items_directories(
    tmp_path, monkeypatch, runtime, approved
):
    child = tmp_path / "child.json"
    nodes = [
        {"id": "a", "agent": "worker", "prompt": "do a", "needs": []},
        {"id": "c", "needs": ["a"], "command": {"argv": approved, "deadline_seconds": 30}},
    ]
    child.write_text(json.dumps({"version": 2, "output": "c", "nodes": nodes}))
    graph = tmp_path / "graph.json"
    items = [{"id": "x", "needs": [], "inputs": {"n": 1}}]
    flow_node = {"id": "F", "needs": [], "flow": str(child), "items": items}
    graph.write_text(json.dumps({"version": 2, "nodes": [flow_node]}))
    source = check_graph_commands(load_graph(str(graph)))
    env, _ = _env(tmp_path, monkeypatch, "items")

    await _run(env, source, make_workspace(tmp_path / "workspace"))

    ops = json.loads(env.run.checkpoint_path.read_text())["ops"]
    assert {key: op["status"] for key, op in ops.items()} == {
        "F/x/a": "completed",
        "F/x/c": "completed",
        "F": "completed",
    }
    # Its input file holds the item's inputs and the result it names, by its id in its file.
    seen_input = json.loads((tmp_path / "items" / "F" / "x" / "c" / "seen.json").read_text())
    assert seen_input == {"inputs": {"n": 1}, "results": {"a": "F/x/a output"}}
    assert (env.run.state_root / "commands" / "F" / "x" / "c" / "1" / "input.json").is_file()
    assert (env.run.state_root / "scopes" / "F" / "x" / "workspace").is_dir()


def _dead_group() -> dict:
    """The recorded group of a command whose leader has exited and left nothing behind."""
    import psutil

    leader = subprocess.Popen(
        [PY, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    group = {
        "pgid": leader.pid,
        "pid": leader.pid,
        "start_time": raw_create_time(psutil.Process(leader.pid)),
    }
    leader.communicate(b"", timeout=30)
    deadline = time.monotonic() + 10
    while psutil.pid_exists(leader.pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return group


@pytest.mark.asyncio
async def test_a_command_found_started_is_reopened_by_retry_failed_once_its_group_is_gone(
    tmp_path, monkeypatch, runtime, approved
):
    source = _source(tmp_path, approved)
    workspace = make_workspace(tmp_path / "workspace")
    with monkeypatch.context() as first:
        env, _ = _env(tmp_path, first, "first")
        await _run(env, source, workspace)
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    # What a process killed while c ran leaves: c's start and group on disk, and no end.
    checkpoint["ops"]["c"] = {
        "agent_id": "c",
        "status": "started",
        "response": None,
        "execution": 1,
        "group": _dead_group(),
    }
    del checkpoint["ops"]["d"]

    refused, _ = _env(tmp_path, monkeypatch, "refused")
    with pytest.raises(FlowResumeError, match=r"\[c\]"):
        await _run(refused, source, workspace, resume_checkpoint=checkpoint)

    resumed, seen = _env(tmp_path, monkeypatch, "resumed")
    await _run(resumed, source, workspace, resume_checkpoint=checkpoint, retry_failed=True)

    assert list(seen) == ["d"]
    ops = json.loads(resumed.run.checkpoint_path.read_text())["ops"]
    assert {key: (op["status"], op["execution"]) for key, op in ops.items()} == {
        "a": ("completed", 1),
        "c": ("completed", 2),
        "d": ("completed", 1),
    }
    assert (resumed.run.state_root / "commands" / "c" / "2" / "input.json").is_file()


@pytest.mark.asyncio
async def test_a_command_whose_workspace_was_replaced_fails_and_its_dependent_is_skipped(
    tmp_path, monkeypatch, runtime, approved
):
    source = _source(tmp_path, approved)
    workspace = make_workspace(tmp_path / "workspace")
    # The old directory is kept, so the new one cannot reuse its inode.
    (tmp_path / "workspace").rename(tmp_path / "workspace.old")
    (tmp_path / "workspace").mkdir()
    env, seen = _env(tmp_path, monkeypatch, "first")

    await _run(env, source, workspace)

    assert list(seen) == ["a"]
    ops = json.loads(env.run.checkpoint_path.read_text())["ops"]
    assert ops["c"]["status"] == "failed"
    assert ops["c"]["response"]["reason"] == "workspace.replaced"
    assert ops["d"]["status"] == "skipped"
    assert "group" not in ops["c"]
