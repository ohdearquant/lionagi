# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A version 2 written graph with flow nodes through the flow command (ADR-0069 Amendment 6
H4, H6, H9).

Each item of a flow node runs the nodes of the file it names in its own scope: they get the
item's inputs, receive only the results of the nodes they name, and work in the item's own
workspace, made by the first of them to start. The flow node runs as its scope controller,
after every node of its items has ended, and reports on each item. A node of a run's own
scope works in the run's workspace, with its output directory writable beside it.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import lionhub.orchestration.flow.checkpoint as checkpoint_mod
from lionagi.session.branch import Branch
from lionhub.orchestration.flow.checkpoint import FlowResumeError
from lionhub.orchestration.flow.command import make_workspace
from lionhub.orchestration.flow.graph import load_graph
from lionhub.serve.cli.orchestrate import flow as flow_module
from lionhub.serve.cli.orchestrate.flow import _run_flow_inner
from tests._checkpoint_test_support import temp_db_path as temp_db_path

from .test_flow_written_graph import _engine_env
from .test_flow_written_graph import runtime as runtime  # noqa: F401 -- fixture
from .test_flow_written_graph_v2 import _RUN_ID, _l17_env, _v5_run


def _node(node_id: str, needs: list[str] | None = None, **extra) -> dict:
    return {
        "id": node_id,
        "agent": "worker",
        "prompt": f"do {node_id}",
        "needs": needs or [],
        **extra,
    }


def _write(path: Path, document: dict) -> str:
    path.write_text(json.dumps(document))
    return str(path)


def _file(tmp_path: Path, name: str, nodes: list[dict], output: str) -> str:
    return _write(tmp_path / name, {"version": 2, "output": output, "nodes": nodes})


def _graph(tmp_path: Path, flow_node: dict):
    """``start``, then the flow node ``F`` (which may need it), then ``z``, which needs F."""
    nodes = [_node("start"), flow_node, _node("z", ["F"])]
    return load_graph(_write(tmp_path / "graph.json", {"version": 2, "nodes": nodes}))


def _env(tmp_path: Path, monkeypatch, *, fail: str | None = None, workspace=None):
    """An engine env with a run state directory and the run's own workspace, as the flow
    command makes it before the run (H6)."""
    env, seen, result = _engine_env(tmp_path, monkeypatch, fail=fail)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    env.run.state_root = state
    env.run.checkpoint_path = tmp_path / "checkpoint.json"
    env.command_workspace = workspace or make_workspace(state / "workspace")
    return env, seen, result


async def _run(env, source, **kwargs):
    return await _run_flow_inner(
        "codex/gpt-5.5",
        "",
        env=env,
        reactive_spec="off",
        graph_source=source,
        checkpoint_config={"graph": source.record(), "with_synthesis": False},
        **kwargs,
    )


def _checkpoint(path: Path) -> dict:
    return json.loads(path.read_text())


def _statuses(checkpoint: dict) -> dict[str, str]:
    return {key: op["status"] for key, op in checkpoint["ops"].items()}


def _given(context, key: str):
    """*key* in a worker's context: a dict, or a list of dicts the executor wrapped."""
    if isinstance(context, dict):
        if key in context:
            return context[key]
        context = context.get("original_context", [])
    for part in context:
        if isinstance(part, dict) and key in part:
            return part[key]
    raise KeyError(key)


_RETAINED = {"state": "retained", "cleanup": "not_requested"}
_NOT_CREATED = {"state": "not_created", "cleanup": "not_requested"}


@pytest.mark.asyncio
async def test_a_flow_nodes_inputs_reach_its_file_and_its_report_reaches_the_node_needing_it(
    tmp_path, monkeypatch, runtime
):
    env, seen, _ = _env(tmp_path, monkeypatch)
    child = _file(tmp_path, "child.json", [_node("c1"), _node("c2", ["c1"])], output="c2")
    source = _graph(tmp_path, {"id": "F", "needs": ["start"], "flow": child, "inputs": {"t": 1}})

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint) == dict.fromkeys(
        ["start", "F/_/c1", "F/_/c2", "F", "z"], "completed"
    )
    # The file's nodes get the flow node's inputs and only the results they name; the first
    # waits for start without receiving its result.
    assert (_given(seen["F/_/c1"], "inputs"), _given(seen["F/_/c1"], "results")) == ({"t": 1}, {})
    assert _given(seen["F/_/c2"], "results") == {"c1": "F/_/c1 output"}
    assert _given(seen["start"], "inputs") == {}
    report = {
        "_": {
            "status": "completed",
            "reason": None,
            "output": "F/_/c2 output",
            "failed": [],
            "artifacts": [],
            "artifacts_complete": True,
            "workspace": _RETAINED,
        }
    }
    assert _given(seen["z"], "results") == {"F": report}
    assert checkpoint["ops"]["F"]["response"] == report


@pytest.mark.asyncio
async def test_a_failed_node_of_a_flow_node_is_named_and_what_needs_the_flow_node_is_skipped(
    tmp_path, monkeypatch, runtime
):
    env, seen, _ = _env(tmp_path, monkeypatch, fail="F/_/c1")
    child = _file(tmp_path, "child.json", [_node("c1"), _node("c2", ["c1"])], output="c2")
    source = _graph(tmp_path, {"id": "F", "needs": [], "flow": child})

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint) == {
        "start": "completed",
        "F/_/c1": "failed",
        "F/_/c2": "skipped",
        "F": "failed",
        "z": "skipped",
    }
    assert set(seen) == {"start", "F/_/c1"}
    assert checkpoint["ops"]["F"]["response"] == {
        "_": {
            "status": "failed",
            "reason": "failed",
            "output": None,
            "failed": ["F/_/c1"],
            "artifacts": [],
            "artifacts_complete": True,
            "workspace": _RETAINED,
        }
    }


@pytest.mark.asyncio
async def test_an_item_needing_a_failed_item_never_starts_and_an_unrelated_item_completes(
    tmp_path, monkeypatch, runtime
):
    """L10: items a, b, c (needs a and b) and d, with a failing."""
    env, seen, _ = _env(tmp_path, monkeypatch, fail="F/a/w")
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    items = [
        {"id": "a", "needs": []},
        {"id": "b", "needs": []},
        {"id": "c", "needs": ["a", "b"]},
        {"id": "d", "needs": []},
    ]
    source = _graph(tmp_path, {"id": "F", "needs": [], "flow": child, "items": items})

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint) == {
        "start": "completed",
        "F/a/w": "failed",
        "F/b/w": "completed",
        "F/c/w": "skipped",
        "F/d/w": "completed",
        "F": "failed",
        "z": "skipped",
    }
    assert "F/c/w" not in seen
    report = checkpoint["ops"]["F"]["response"]
    assert {item: row["status"] for item, row in report.items()} == {
        "a": "failed",
        "b": "completed",
        "c": "skipped",
        "d": "completed",
    }
    assert (report["c"]["reason"], report["c"]["failed"]) == ("upstream_failed", ["F/a/w"])
    assert report["d"]["output"] == "F/d/w output"
    # Each item that started has its own owner-only workspace; c, which never started, none.
    assert report["c"]["workspace"] == _NOT_CREATED
    recorded = checkpoint["config"]["scope_workspaces"]
    assert sorted(recorded) == ["F/a", "F/b", "F/d"]
    state = env.run.state_root
    for item in ("a", "b", "d"):
        path = state / "scopes" / "F" / item / "workspace"
        assert recorded[f"F/{item}"]["path"] == str(path)
        assert stat.S_IMODE(os.lstat(path).st_mode) == 0o700
        assert report[item]["workspace"] == _RETAINED
    assert not (state / "scopes" / "F" / "c").exists()


@pytest.mark.asyncio
async def test_an_item_workspace_that_cannot_be_made_is_tried_once_and_fails_each_node(
    tmp_path, monkeypatch, runtime
):
    env, seen, _ = _env(tmp_path, monkeypatch)
    calls: list[str] = []

    def cannot_make(state_root, scope):
        calls.append(scope)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(flow_module, "make_scope_workspace", cannot_make)
    nodes = [_node("c1"), _node("c2"), _node("c3", ["c1", "c2"])]
    child = _file(tmp_path, "child.json", nodes, output="c3")
    source = _graph(tmp_path, {"id": "F", "needs": [], "flow": child})

    await _run(env, source)

    assert calls == ["F/_"], "a node retried the item's workspace"
    assert set(seen) == {"start"}, "a node ran without its workspace"
    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint) == {
        "start": "completed",
        "F/_/c1": "failed",
        "F/_/c2": "failed",
        "F/_/c3": "skipped",
        "F": "failed",
        "z": "skipped",
    }
    for node in ("F/_/c1", "F/_/c2"):
        assert checkpoint["ops"][node]["response"]["reason"] == "workspace.create_failed"
    assert checkpoint["config"]["scope_workspaces"]["F/_"]["error"] == "workspace.create_failed"
    row = checkpoint["ops"]["F"]["response"]["_"]
    assert (row["status"], row["reason"], row["workspace"]) == (
        "failed",
        "workspace.create_failed",
        _NOT_CREATED,
    )


@pytest.mark.asyncio
async def test_a_node_whose_item_workspace_was_replaced_fails_without_running(
    tmp_path, monkeypatch, runtime
):
    env, seen, _ = _env(tmp_path, monkeypatch)
    made = make_workspace(tmp_path / "elsewhere")
    # The record names a directory that is no longer the one made for it.
    env.scope_workspaces = {"F/_": {**made, "inode": made["inode"] + 1}}
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    source = _graph(tmp_path, {"id": "F", "needs": [], "flow": child})

    await _run(env, source)

    assert set(seen) == {"start"}
    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert checkpoint["ops"]["F/_/w"]["status"] == "failed"
    assert checkpoint["ops"]["F/_/w"]["response"]["reason"] == "workspace.replaced"
    assert checkpoint["ops"]["F"]["response"]["_"]["reason"] == "workspace.replaced"


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [None, "start"], ids=["need-completed", "need-failed"])
async def test_a_flow_node_with_no_items_ends_as_what_it_needs_ended(
    tmp_path, monkeypatch, runtime, fail
):
    env, _, _ = _env(tmp_path, monkeypatch, fail=fail)
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    source = _graph(tmp_path, {"id": "F", "needs": ["start"], "flow": child, "items": []})

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    if fail is None:
        assert _statuses(checkpoint) == dict.fromkeys(["start", "F", "z"], "completed")
        assert checkpoint["ops"]["F"]["response"] == {}
    else:
        assert _statuses(checkpoint) == {"start": "failed", "F": "failed", "z": "skipped"}


@pytest.mark.asyncio
async def test_a_resume_reruns_only_the_failed_node_of_a_nested_item_with_the_same_results(
    tmp_path, monkeypatch, runtime
):
    """L14: F runs a file whose flow node G runs two items; one node of item q fails."""
    inner = _file(tmp_path, "inner.json", [_node("v"), _node("w", ["v"])], output="w")
    items = [{"id": "p", "needs": []}, {"id": "q", "needs": [], "inputs": {"n": 2}}]
    middle = _file(
        tmp_path,
        "middle.json",
        [{"id": "G", "needs": [], "flow": inner, "items": items}],
        output="G",
    )
    source = _graph(tmp_path, {"id": "F", "needs": [], "flow": middle})
    with monkeypatch.context() as first:
        env, _, _ = _env(tmp_path, first, fail="F/_/G/q/w")
        await _run(env, source)
    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint) == {
        "start": "completed",
        "F/_/G/p/v": "completed",
        "F/_/G/p/w": "completed",
        "F/_/G/q/v": "completed",
        "F/_/G/q/w": "failed",
        "F/_/G": "failed",
        "F": "failed",
        "z": "skipped",
    }
    workspaces = checkpoint["config"]["scope_workspaces"]
    assert workspaces["F/_/G/q"]["path"] == str(
        env.run.state_root / "scopes" / "F" / "_" / "scopes" / "G" / "q" / "workspace"
    )

    made: list[str] = []
    monkeypatch.setattr(flow_module, "make_scope_workspace", lambda root, scope: made.append(scope))
    resumed, seen, _ = _env(tmp_path, monkeypatch, workspace=env.command_workspace)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    # What the flow command does with the checkpoint's records before the run (H6).
    resumed.scope_workspaces = dict(workspaces)
    await _run(resumed, source, resume_checkpoint=checkpoint, retry_failed=True)

    assert set(seen) == {"F/_/G/q/w", "z"}, "a completed node ran again"
    assert made == [], "a resume made an item workspace a second time"
    assert _given(seen["F/_/G/q/w"], "results") == {"v": "F/_/G/q/v output"}
    assert _given(seen["F/_/G/q/w"], "inputs") == {"n": 2}
    ops = _checkpoint(resumed.run.checkpoint_path)["ops"]
    assert set(_statuses({"ops": ops}).values()) == {"completed"}
    assert (ops["F/_/G/q/w"]["execution"], ops["F/_/G/q/v"]["execution"]) == (2, 1)
    assert ops["F"]["response"]["_"]["output"]["q"]["output"] == "F/_/G/q/w output"


@pytest.mark.asyncio
async def test_a_resume_hands_the_runs_item_workspaces_back_to_the_run(tmp_path, monkeypatch):
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    source = _graph(tmp_path, {"id": "F", "needs": [], "flow": child})
    run_dir = _v5_run(tmp_path, source)
    records = {
        "F/_": {"path": str(run_dir / "scopes" / "F" / "_" / "workspace"), "device": 1, "inode": 2}
    }
    checkpoint = _checkpoint(run_dir / "checkpoint.json")
    checkpoint["config"]["scope_workspaces"] = records
    (run_dir / "checkpoint.json").write_text(json.dumps(checkpoint))
    monkeypatch.setattr(checkpoint_mod, "RUNS_ROOT", tmp_path / "runs")
    resumed = AsyncMock(return_value=("ok", "completed"))
    monkeypatch.setattr(flow_module, "_run_flow", resumed)

    await flow_module._resume_flow(_RUN_ID)

    assert resumed.call_args.kwargs["scope_workspaces"] == records


def _made_at(where: str):
    def record(state_root: Path) -> dict:
        return {"path": str(state_root / where), "device": 1, "inode": 2}

    return record


def _failed_at(where: str):
    def record(state_root: Path) -> dict:
        made = _made_at(where)(state_root)
        return {"error": "seed.changed", "message": "changed", "workspace": made}

    return record


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "record", "kept"),
    [
        ("F/x", _made_at("scopes/F/x/workspace"), True),
        ("F/x", lambda _root: {"error": "workspace.create_failed", "message": "full"}, True),
        ("F/x", _made_at("scopes/F/y/workspace"), False),
        ("F/x", _made_at("workspace"), False),
        ("", _made_at("workspace"), False),
        ("F/../x", _made_at("x/workspace"), False),
        ("F/x", lambda _root: {"error": "other", "message": "full"}, False),
        ("F/x", _failed_at("scopes/F/x/workspace"), True),
        ("F/x", _failed_at("scopes/F/y/workspace"), False),
    ],
    ids=[
        "its-own",
        "a-failure",
        "another-item",
        "the-run",
        "no-scope",
        "unsafe",
        "unknown",
        "a-failure-naming-its-workspace",
        "a-failure-naming-another-items",
    ],
)
async def test_a_resume_keeps_an_item_workspace_only_where_its_scope_puts_it(
    temp_db_path: Path, tmp_path: Path, scope, record, kept
):
    from .test_flow_checkpoint_resume import _env_for_run_flow

    env = _env_for_run_flow(tmp_path)
    state_root = tmp_path / "state"
    state_root.mkdir()
    env.run.state_root = state_root
    source = load_graph(
        _write(tmp_path / "graph.json", {"version": 2, "nodes": [_node("a")]}),
    )
    held: dict = {}

    async def inner(*args, **kwargs):
        held.update(env.scope_workspaces)
        return "ok"

    records = {scope: record(state_root)}
    with (
        patch.object(flow_module, "setup_orchestration", AsyncMock(return_value=env)),
        patch.object(flow_module, "_run_flow_inner", inner),
        patch.object(flow_module, "start_live_persist", AsyncMock()),
        patch.object(flow_module, "stop_live_persist", AsyncMock()),
    ):
        if kept:
            await flow_module._run_flow(
                "claude", "", reactive_spec="off", graph_source=source, scope_workspaces=records
            )
        else:
            with pytest.raises(FlowResumeError, match="invalid item workspace record"):
                await flow_module._run_flow(
                    "claude", "", reactive_spec="off", graph_source=source, scope_workspaces=records
                )

    assert held == (records if kept else {})


def _real_worker_build(monkeypatch) -> None:
    """The real worker build, on a profile whose model runs a CLI, with no planner."""
    from lionhub.orchestration.spawn import AgentProfile

    profile = AgentProfile(
        name="worker", model="claude_code/sonnet", system_prompt="Work.", raw_body="Work."
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )

    async def no_planner(*args, **kwargs):
        raise AssertionError("a written graph called the planner")

    monkeypatch.setattr(flow_module, "plan", no_planner)
    monkeypatch.setattr(flow_module, "finalize_orchestration", MagicMock())


def _write_x_and_y(monkeypatch, *, output_dir: bool) -> None:
    """Each worker writes ``./x`` where its CLI would run and, when it is told its output
    directory, ``y`` there."""

    async def operate(self, *, instruction=None, context=None, **kwargs):
        (Path(self.chat_model.endpoint.config.kwargs["repo"]) / "x").write_text(self.name)
        if output_dir:
            (Path(_given(context, "output_dir")) / "y").write_text(self.name)
        return f"{self.name} output"

    monkeypatch.setattr(Branch, "operate", operate)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [2, None], ids=["version-2", "no-version"])
async def test_a_top_level_node_writes_relative_paths_in_the_runs_workspace(
    tmp_path, monkeypatch, version
):
    """A version 2 node's working directory is the run's workspace, its output directory
    beside it; a file without a version keeps its output directory as working directory."""
    _real_worker_build(monkeypatch)
    env, _, _ = _env(tmp_path, monkeypatch)
    env.worker_settings = {}
    _write_x_and_y(monkeypatch, output_dir=version == 2)
    document = {"nodes": [_node("a")]} | ({"version": 2} if version else {})
    source = load_graph(_write(tmp_path / "graph.json", document))

    await _run(env, source)

    workspace = Path(env.command_workspace["path"])
    output = env.run.agent_artifact_dir("a")
    if version == 2:
        assert (workspace / "x").read_text() == "a"
        assert (output / "y").read_text() == "a"
        assert not (output / "x").exists()
    else:
        assert (output / "x").read_text() == "a"
        assert not (workspace / "x").exists()


@pytest.mark.asyncio
async def test_an_item_node_writes_relative_paths_in_its_items_workspace(tmp_path, monkeypatch):
    _real_worker_build(monkeypatch)
    env, _, _ = _env(tmp_path, monkeypatch)
    env.worker_settings = {}
    _write_x_and_y(monkeypatch, output_dir=True)
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    items = [{"id": "p", "needs": []}, {"id": "q", "needs": []}]
    source = _graph(tmp_path, {"id": "F", "needs": [], "flow": child, "items": items})

    await _run(env, source)

    scopes = env.run.state_root / "scopes" / "F"
    for item in ("p", "q"):
        assert (scopes / item / "workspace" / "x").read_text() == f"F/{item}/w"
        output = env.run.agent_artifact_dir(f"F/{item}/w")
        assert (output / "y").read_text() == f"F/{item}/w"
        assert not (output / "x").exists()
    # The run's own nodes write in the run's workspace.
    assert (Path(env.command_workspace["path"]) / "x").read_text() in {"start", "z"}


@pytest.mark.asyncio
async def test_a_workers_khive_servers_are_attributed_from_the_directory_it_runs_in(
    tmp_path, monkeypatch
):
    """Whether a server may drop its actor flag is read from the CLI's working directory:
    the workspace when it has one, else its output directory."""
    from lionhub.orchestration.spawn import AgentProfile
    from lionhub.serve.cli.orchestrate import _orchestration

    profile = AgentProfile(
        name="worker", model="claude_code/sonnet", system_prompt="W", raw_body="W"
    )
    monkeypatch.setattr(_orchestration, "load_agent_profile", lambda _name: profile)
    read_from: list = []

    def attribute(servers, actor, *, cwd=None, **kwargs):
        read_from.append(cwd)
        return servers

    monkeypatch.setattr(_orchestration, "attribute_khive_servers", attribute)
    env = _l17_env(tmp_path)

    await _orchestration.build_worker_branch(
        env, agent_id="a", role="worker", explicit_name="a", workspace=tmp_path / "workspace"
    )
    await _orchestration.build_worker_branch(env, agent_id="b", role="worker", explicit_name="b")

    assert read_from == [tmp_path / "workspace", tmp_path / "b"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "takes_it"),
    [
        ("claude_code/sonnet", True),
        ("gemini-cli/gemini-4-neon", True),
        ("codex/gpt-5.4", False),
    ],
)
async def test_a_worker_with_a_workspace_gets_its_output_directory_as_a_write_root(
    tmp_path, monkeypatch, model, takes_it
):
    """Claude Code's file-tool hook and the Antigravity CLI's sandbox do not read add_dir, so
    a node with a workspace hands them its output directory as a write root of its own; codex
    writes its add_dir directories already. A node without a workspace works in its output
    directory and is handed none."""
    from lionhub.orchestration.spawn import AgentProfile
    from lionhub.serve.cli.orchestrate import _orchestration

    profile = AgentProfile(name="worker", model=model, system_prompt="W", raw_body="W")
    monkeypatch.setattr(_orchestration, "load_agent_profile", lambda _name: profile)
    env = _l17_env(tmp_path)
    (tmp_path / "workspace").mkdir()

    branch, *_ = await _orchestration.build_worker_branch(
        env, agent_id="a", role="worker", explicit_name="a", workspace=tmp_path / "workspace"
    )
    plain, *_ = await _orchestration.build_worker_branch(
        env, agent_id="b", role="worker", explicit_name="b"
    )

    endpoint = branch.chat_model.endpoint
    assert str(tmp_path / "a") in endpoint.config.kwargs["add_dir"]
    held = getattr(endpoint, "_runtime_state", {})
    assert held.get("output_dir") == (str(tmp_path / "a") if takes_it else None)
    # Held as runtime state, never in the config a saved branch carries.
    assert "output_dir" not in endpoint.config.kwargs
    assert "output_dir" not in json.dumps(branch.chat_model.to_dict(), default=str)
    assert "output_dir" not in getattr(plain.chat_model.endpoint, "_runtime_state", {})
    if takes_it:
        payload, _ = branch.chat_model.endpoint.create_payload(
            {"messages": [{"role": "user", "content": "hi"}]}
        )
        assert payload["request"].output_dir == str(tmp_path / "a")


@pytest.mark.asyncio
async def test_a_light_codex_worker_is_refused_a_workspace(tmp_path, monkeypatch):
    """It can write only its working directory, so the output directory beside its
    workspace would be out of its reach (H6)."""
    from lionagi._errors import ConfigurationError
    from lionhub.orchestration.spawn import AgentProfile
    from lionhub.serve.cli.orchestrate._orchestration import build_worker_branch

    profile = AgentProfile(name="worker", model="codex/gpt-5.4", system_prompt="W", raw_body="W")
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )
    env = _l17_env(tmp_path)
    light = {"model": "codex/gpt-5.4", "workload": "light"}

    with pytest.raises(ConfigurationError, match="light codex worker"):
        await build_worker_branch(
            env,
            agent_id="a",
            role="worker",
            explicit_name="a",
            node_settings=light,
            workspace=tmp_path / "workspace",
        )
    # Without a workspace it works in its output directory, as before.
    branch, *_ = await build_worker_branch(
        env, agent_id="b", role="worker", explicit_name="b", node_settings=light
    )
    assert branch.chat_model.endpoint.config.kwargs["repo"] == tmp_path / "b"


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_id", ["b", "F/x/b"])
async def test_a_workers_output_directory_is_made_owner_only_and_never_through_a_link(
    tmp_path, tmp_path_factory, monkeypatch, agent_id
):
    """Each directory of a worker's output directory is made owner-only when the worker is
    built, and a link left under its name is refused rather than followed (H4, H6)."""
    from lionhub.orchestration.spawn import AgentProfile
    from lionhub.serve.cli.orchestrate import _orchestration

    profile = AgentProfile(
        name="worker", model="claude_code/sonnet", system_prompt="W", raw_body="W"
    )
    monkeypatch.setattr(_orchestration, "load_agent_profile", lambda _name: profile)
    from lionhub.orchestration.runs import RunDir

    env = _l17_env(tmp_path)
    # The run's own directory check, as a run has it.
    env.run.agent_artifact_dir = RunDir(
        run_id="r", state_root=tmp_path / "state", artifact_root=tmp_path
    ).agent_artifact_dir
    segments = agent_id.split("/")

    await _orchestration.build_worker_branch(
        env, agent_id=agent_id, role="worker", explicit_name=segments[-1]
    )

    for depth in range(1, len(segments) + 1):
        directory = tmp_path.joinpath(*segments[:depth])
        assert stat.S_IMODE(os.lstat(directory).st_mode) == 0o700, directory

    # A link out of the run is refused by the run's own directory check; a link to another
    # directory of the run passes it and is refused by the walk, never followed.
    outside = tmp_path_factory.mktemp("outside")
    inside = tmp_path / "inside"
    inside.mkdir()
    (tmp_path / "c").symlink_to(outside, target_is_directory=True)
    (tmp_path / "d").symlink_to(inside, target_is_directory=True)
    with pytest.raises(ValueError):
        await _orchestration.build_worker_branch(
            env, agent_id="c", role="worker", explicit_name="c"
        )
    with pytest.raises(NotADirectoryError):
        await _orchestration.build_worker_branch(
            env, agent_id="d", role="worker", explicit_name="d"
        )
    assert list(outside.iterdir()) == []
    assert list(inside.iterdir()) == []
