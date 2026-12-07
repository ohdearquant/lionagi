# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Seeds and artifacts of a version 2 written graph through the flow command (ADR-0069
Amendment 6 H6).

An item's workspace is seeded from the listing its flow node's seed got at submit, and a
seed that changed since fails the item. What a node leaves in its output directory is
collected when it ends: on its checkpoint entry, and for a node of an item on the item's row
of its flow node's report. An item's nodes share the item's limits; a node outside any item
has its own.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionagi.session.branch import Branch
from lionhub.orchestration.flow import graph as graph_module
from lionhub.orchestration.flow import workspace_files
from lionhub.orchestration.flow.command import scope_workspace_path
from lionhub.orchestration.flow.graph import check_graph_seeds, load_graph
from lionhub.orchestration.runs import RunDir
from lionhub.serve.cli.orchestrate import flow as flow_module
from lionhub.serve.cli.orchestrate.flow import FlowPlanError

from .test_flow_written_graph import runtime as runtime  # noqa: F401 -- fixture
from .test_flow_written_graph_flow_nodes import (
    _RETAINED,
    _checkpoint,
    _env,
    _file,
    _graph,
    _node,
    _run,
    _statuses,
    _write,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _seed(tmp_path: Path) -> Path:
    seed = tmp_path / "seed"
    (seed / "data").mkdir(parents=True)
    (seed / "data" / "in.txt").write_bytes(b"seeded")
    return seed


@pytest.fixture
def seeds(monkeypatch):
    """Seeds are listed as at submit, with the host's limit set high."""
    monkeypatch.setattr(graph_module, "_max_seed_total_bytes", lambda: 1 << 30)
    return check_graph_seeds


def _workers(env, monkeypatch, *, writes=None, fail: str | None = None) -> dict[str, object]:
    """Each worker reads its item's seeded file, if any, writes into its output directory
    what *writes* gives for it (name to bytes, or to None for a subdirectory), and fails when
    it is *fail*, after writing."""
    seen: dict[str, object] = {}

    async def operate(self, *, instruction=None, context=None, **kwargs):
        name = self.name
        scope = name.rsplit("/", 1)[0] if "/" in name else ""
        if scope:
            workspace = scope_workspace_path(env.run.state_root, scope)
            seeded = workspace / "data" / "in.txt"
            seen[name] = seeded.read_bytes() if seeded.exists() else None
            # Items share one file name in their own workspaces.
            (workspace / "out.txt").write_text(name)
            seen[f"{name} reads"] = (workspace / "out.txt").read_text()
        else:
            seen[name] = None
        output = env.run.agent_artifact_dir(name)
        output.mkdir(parents=True, exist_ok=True)
        for file_name, data in (writes or {}).get(name, {}).items():
            if data is None:
                (output / file_name).mkdir()
            else:
                (output / file_name).write_bytes(data)
        if name == fail:
            raise RuntimeError(f"{name} failed")
        return f"{name} output"

    monkeypatch.setattr(Branch, "operate", operate)
    return seen


def _record(env, node: str, name: str, data: bytes, execution: int = 1) -> dict:
    store = env.run.state_root / "artifact-store" / Path(*node.split("/")) / str(execution)
    return {
        "name": name,
        "path": str(store / name),
        "size": len(data),
        "sha256": _sha(data),
        "node": node,
    }


@pytest.mark.asyncio
async def test_items_are_seeded_and_each_keeps_its_own_file_and_artifact(
    tmp_path, monkeypatch, runtime, seeds
):
    """L13: two items write out.txt; each reads its own, and each lists its own artifact."""
    env, _, _ = _env(tmp_path, monkeypatch)
    writes = {"F/a/w": {"out.txt": b"from a"}, "F/b/w": {"out.txt": b"from b!"}}
    seen = _workers(env, monkeypatch, writes=writes)
    seed = _seed(tmp_path)
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    items = [{"id": "a", "needs": []}, {"id": "b", "needs": []}]
    source = seeds(
        _graph(tmp_path, {"id": "F", "needs": [], "flow": child, "items": items, "seed": str(seed)})
    )

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert set(_statuses(checkpoint).values()) == {"completed"}
    assert (seen["F/a/w"], seen["F/b/w"]) == (b"seeded", b"seeded")
    assert (seen["F/a/w reads"], seen["F/b/w reads"]) == ("F/a/w", "F/b/w")
    report = checkpoint["ops"]["F"]["response"]
    for item, data in (("a", b"from a"), ("b", b"from b!")):
        record = _record(env, f"F/{item}/w", "out.txt", data)
        assert Path(record["path"]).read_bytes() == data
        assert report[item]["artifacts"] == [record]
        assert (report[item]["artifacts_complete"], report[item]["workspace"]) == (True, _RETAINED)
        entry = checkpoint["ops"][f"F/{item}/w"]
        assert (entry["artifacts"], entry["artifacts_complete"]) == ([record], True)
    # The seed copy is the workspace's own, owner-only.
    copied = scope_workspace_path(env.run.state_root, "F/a") / "data" / "in.txt"
    assert (copied.stat().st_mode & 0o077, copied.parent.stat().st_mode & 0o077) == (0, 0)


@pytest.mark.asyncio
async def test_a_seed_changed_since_submit_fails_its_items_with_the_workspace_kept(
    tmp_path, monkeypatch, runtime, seeds
):
    env, _, _ = _env(tmp_path, monkeypatch)
    seen = _workers(env, monkeypatch)
    seed = _seed(tmp_path)
    child = _file(tmp_path, "child.json", [_node("w1"), _node("w2")], output="w2")
    source = seeds(_graph(tmp_path, {"id": "F", "needs": [], "flow": child, "seed": str(seed)}))
    (seed / "data" / "in.txt").write_bytes(b"SEEDED")

    await _run(env, source)

    assert set(seen) == {"start"}, "a node ran in a workspace its seed did not fill"
    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint) == {
        "start": "completed",
        "F/_/w1": "failed",
        "F/_/w2": "failed",
        "F": "failed",
        "z": "skipped",
    }
    for node in ("F/_/w1", "F/_/w2"):
        assert checkpoint["ops"][node]["response"]["reason"] == "seed.changed"
    recorded = checkpoint["config"]["scope_workspaces"]["F/_"]
    workspace = scope_workspace_path(env.run.state_root, "F/_")
    assert (recorded["error"], recorded["workspace"]["path"]) == ("seed.changed", str(workspace))
    row = checkpoint["ops"]["F"]["response"]["_"]
    assert (row["reason"], row["workspace"], row["artifacts"]) == (
        "seed.changed",
        _RETAINED,
        [],
    )


@pytest.mark.asyncio
async def test_a_graph_whose_seed_was_not_listed_never_starts(tmp_path, monkeypatch, runtime):
    env, _, _ = _env(tmp_path, monkeypatch)
    seen = _workers(env, monkeypatch)
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    source = _graph(tmp_path, {"id": "F", "needs": [], "flow": child, "seed": str(_seed(tmp_path))})

    with pytest.raises(FlowPlanError, match=r"flow node\(s\) F have no listing of their seed"):
        await _run(env, source)

    assert seen == {}


@pytest.mark.asyncio
async def test_a_node_outside_any_item_lists_its_artifacts_on_its_own_entry(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch, writes={"start": {"r.md": b"report"}})
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    source = _graph(tmp_path, {"id": "F", "needs": ["start"], "flow": child})

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    entry = checkpoint["ops"]["start"]
    assert (entry["status"], entry["artifacts"], entry["artifacts_complete"]) == (
        "completed",
        [_record(env, "start", "r.md", b"report")],
        True,
    )
    assert set(checkpoint["ops"]["F"]["response"]) == {"_"}
    assert checkpoint["ops"]["F"]["response"]["_"]["artifacts"] == []


@pytest.mark.asyncio
async def test_a_version_2_graph_without_a_flow_node_collects_each_nodes_artifacts(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    seen = _workers(env, monkeypatch, writes={"a": {"x.txt": b"x"}})
    source = load_graph(
        _write(tmp_path / "graph.json", {"version": 2, "nodes": [_node("a"), _node("b", ["a"])]})
    )

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint) == {"a": "completed", "b": "completed"}
    assert checkpoint["ops"]["a"]["artifacts"] == [_record(env, "a", "x.txt", b"x")]
    assert checkpoint["ops"]["b"]["artifacts"] == []
    assert set(seen) == {"a", "b"}
    operations = {node.operation for node in env.builder.get_graph().internal_nodes}
    assert operations == {"flow_operate"}


@pytest.mark.asyncio
async def test_a_node_run_again_lists_the_same_artifacts_beside_an_earlier_response_file(
    tmp_path, monkeypatch, runtime
):
    """An agent node's response file, written by the run after the graph ends, is no
    artifact: a node that finds an earlier run's response file in its output directory lists
    only what it wrote itself."""
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch, writes={"F/_/w": {"y.txt": b"y"}, "start": {"x.txt": b"x"}})
    for node in ("F/_/w", "start"):
        output = env.run.agent_artifact_dir(node)
        output.mkdir(parents=True)
        (output / flow_module._response_file(node)).write_text("an earlier run's response")
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    source = _graph(tmp_path, {"id": "F", "needs": ["start"], "flow": child})

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert (_statuses(checkpoint)["start"], _statuses(checkpoint)["F/_/w"]) == (
        "completed",
        "completed",
    )
    assert checkpoint["ops"]["start"]["artifacts"] == [_record(env, "start", "x.txt", b"x")]
    item = [_record(env, "F/_/w", "y.txt", b"y")]
    assert checkpoint["ops"]["F/_/w"]["artifacts"] == item
    assert checkpoint["ops"]["F"]["response"]["_"]["artifacts"] == item
    # The run wrote this run's response over the earlier one once the graph ended.
    response = (env.run.agent_artifact_dir("F/_/w") / "w.md").read_text()
    assert "F/_/w output" in response


@pytest.mark.asyncio
async def test_a_node_of_a_graph_without_a_flow_node_leaves_out_its_response_file(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch, writes={"a": {"x.txt": b"x"}})
    output = env.run.agent_artifact_dir("a")
    output.mkdir(parents=True)
    (output / "a.md").write_text("an earlier run's response")
    source = load_graph(_write(tmp_path / "graph.json", {"version": 2, "nodes": [_node("a")]}))

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert checkpoint["ops"]["a"]["status"] == "completed"
    assert checkpoint["ops"]["a"]["artifacts"] == [_record(env, "a", "x.txt", b"x")]


@pytest.mark.timeout(60)
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file link", "directory link", "fifo"])
async def test_what_a_node_leaves_under_its_response_file_name_is_replaced_not_written_through(
    tmp_path, tmp_path_factory, monkeypatch, runtime, kind
):
    """A link under the response file's name pointing outside the run, to a file or to a
    directory, leaves its target as it was; a FIFO there does not hold the run. Either way
    the name ends as a regular, owner-only file holding the node's response."""
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch)
    outside = tmp_path_factory.mktemp("outside")
    (outside / "victim.txt").write_text("kept")
    output = env.run.agent_artifact_dir("a")
    output.mkdir(parents=True)
    name = output / "a.md"
    if kind == "file link":
        name.symlink_to(outside / "victim.txt")
    elif kind == "directory link":
        name.symlink_to(outside, target_is_directory=True)
    else:
        os.mkfifo(name)
    source = load_graph(_write(tmp_path / "graph.json", {"version": 2, "nodes": [_node("a")]}))

    await _run(env, source)

    entry = _checkpoint(env.run.checkpoint_path)["ops"]["a"]
    # The name is checked when the node's files are collected, like any other entry.
    assert (entry["status"], entry["response"]["reason"]) == ("failed", "artifact.collection")
    info = os.lstat(name)
    assert (stat.S_ISREG(info.st_mode), stat.S_IMODE(info.st_mode)) == (True, 0o600)
    assert "a output" in name.read_text()
    assert sorted(os.listdir(output)) == ["a.md"]
    assert sorted(os.listdir(outside)) == ["victim.txt"]
    assert (outside / "victim.txt").read_text() == "kept"


@pytest.mark.asyncio
async def test_a_response_file_that_cannot_be_put_in_place_is_logged_and_the_run_ends(
    tmp_path, monkeypatch, runtime, caplog
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch)
    output = env.run.agent_artifact_dir("a")
    (output / "a.md").mkdir(parents=True)
    (output / "a.md" / "kept.txt").write_text("kept")
    source = load_graph(_write(tmp_path / "graph.json", {"version": 2, "nodes": [_node("a")]}))

    with caplog.at_level(logging.WARNING, logger=flow_module.logger.name):
        await _run(env, source)

    assert _statuses(_checkpoint(env.run.checkpoint_path))["a"] == "failed"
    assert (output / "a.md" / "kept.txt").read_text() == "kept"
    assert sorted(os.listdir(output)) == ["a.md"]
    logged = [
        r for r in caplog.records if r.getMessage() == "the response file of a was not written"
    ]
    assert len(logged) == 1
    assert logged[0].exc_info is not None


@pytest.mark.asyncio
async def test_an_output_directory_replaced_by_a_link_out_of_the_run_gets_no_response_file(
    tmp_path, tmp_path_factory, monkeypatch, runtime, caplog
):
    """A later worker that can write the artifact root replaces an earlier node's output
    directory with a link pointing outside it: that node's response file is refused and
    logged, nothing is written where the link points, and the nodes after it still get
    theirs."""
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch)
    # The run's own directory check, which refuses a directory resolving outside its root.
    env.run.agent_artifact_dir = lambda agent_id: RunDir.agent_artifact_dir(env.run, agent_id)
    outside = tmp_path_factory.mktemp("outside")
    worker = Branch.operate

    async def replacing_a(self, **kwargs):
        if self.name == "b":
            shutil.rmtree(env.run.artifact_root / "a")
            (env.run.artifact_root / "a").symlink_to(outside, target_is_directory=True)
        return await worker(self, **kwargs)

    monkeypatch.setattr(Branch, "operate", replacing_a)
    graph = {"version": 2, "nodes": [_node("a"), _node("b", ["a"])]}
    source = load_graph(_write(tmp_path / "graph.json", graph))

    with caplog.at_level(logging.WARNING, logger=flow_module.logger.name):
        await _run(env, source)

    assert list(outside.iterdir()) == []
    assert "b output" in (env.run.artifact_root / "b" / "b.md").read_text()
    logged = [
        r for r in caplog.records if r.getMessage() == "the response file of a was not written"
    ]
    assert len(logged) == 1
    # Refused by the artifact root check, before any directory is opened.
    assert logged[0].exc_info[0] is ValueError


@pytest.mark.asyncio
async def test_an_output_directory_replaced_by_a_link_inside_the_run_gets_no_response_file(
    tmp_path, monkeypatch, runtime, caplog
):
    """A link to another directory of the run passes the run's own directory check; the
    directory is then opened from the artifact root one segment at a time, so the link is
    refused rather than followed and nothing is written where it points."""
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch)
    env.run.agent_artifact_dir = lambda agent_id: RunDir.agent_artifact_dir(env.run, agent_id)
    inside = env.run.artifact_root / "elsewhere"
    worker = Branch.operate

    async def replacing_a(self, **kwargs):
        if self.name == "b":
            shutil.rmtree(env.run.artifact_root / "a")
            inside.mkdir()
            (env.run.artifact_root / "a").symlink_to(inside, target_is_directory=True)
        return await worker(self, **kwargs)

    monkeypatch.setattr(Branch, "operate", replacing_a)
    graph = {"version": 2, "nodes": [_node("a"), _node("b", ["a"])]}
    source = load_graph(_write(tmp_path / "graph.json", graph))

    with caplog.at_level(logging.WARNING, logger=flow_module.logger.name):
        await _run(env, source)

    assert list(inside.iterdir()) == []
    assert "b output" in (env.run.artifact_root / "b" / "b.md").read_text()
    logged = [
        r for r in caplog.records if r.getMessage() == "the response file of a was not written"
    ]
    assert len(logged) == 1
    assert logged[0].exc_info[0] is NotADirectoryError


@pytest.mark.asyncio
async def test_an_output_directory_holding_a_subdirectory_fails_its_node_keeping_its_result(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch, writes={"start": {"a.txt": b"a", "sub": None}})
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    source = _graph(tmp_path, {"id": "F", "needs": ["start"], "flow": child})

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint)["start"] == "failed"
    assert _statuses(checkpoint)["z"] == "skipped"
    entry = checkpoint["ops"]["start"]
    response = entry["response"]
    assert (response["status"], response["reason"], response["result"]) == (
        "failed",
        "artifact.collection",
        "start output",
    )
    assert "'sub'" in response["message"]
    assert entry["artifacts"] == [_record(env, "start", "a.txt", b"a")]


@pytest.mark.asyncio
async def test_an_items_nodes_share_its_limits_and_the_cut_list_says_it_is_incomplete(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(workspace_files, "MAX_ARTIFACT_FILES", 2)
    writes = {
        "F/_/w1": {"1.txt": b"1", "2.txt": b"2"},
        "F/_/w2": {"3.txt": b"3"},
        "start": {"s1": b"s", "s2": b"s"},
    }
    _workers(env, monkeypatch, writes=writes)
    child = _file(tmp_path, "child.json", [_node("w1"), _node("w2", ["w1"])], output="w2")
    source = _graph(tmp_path, {"id": "F", "needs": ["start"], "flow": child})

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    # start, outside the item, has limits of its own.
    assert _statuses(checkpoint)["start"] == "completed"
    assert _statuses(checkpoint)["F/_/w2"] == "failed"
    response = checkpoint["ops"]["F/_/w2"]["response"]
    assert response["reason"] == "artifact.limit"
    assert "item 'F/_' would leave more than 2 artifact files" in response["message"]
    row = checkpoint["ops"]["F"]["response"]["_"]
    assert (row["status"], row["reason"], row["artifacts_complete"]) == (
        "failed",
        "artifact.limit",
        False,
    )
    assert [a["name"] for a in row["artifacts"]] == ["1.txt", "2.txt"]
    assert checkpoint["ops"]["F/_/w2"]["artifacts_complete"] is False


@pytest.mark.asyncio
async def test_a_failed_node_keeps_its_own_reason_and_what_it_left_is_listed(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch, writes={"F/_/w": {"partial.txt": b"half"}}, fail="F/_/w")
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    source = _graph(tmp_path, {"id": "F", "needs": [], "flow": child})

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    row = checkpoint["ops"]["F"]["response"]["_"]
    assert (row["status"], row["reason"]) == ("failed", "failed")
    assert row["artifacts"] == [_record(env, "F/_/w", "partial.txt", b"half")]


@pytest.mark.asyncio
async def test_an_item_cut_at_an_earlier_node_stays_incomplete_after_a_later_one(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(workspace_files, "MAX_ARTIFACT_FILES", 2)
    _workers(env, monkeypatch, writes={"F/_/w1": {"1.txt": b"1", "2.txt": b"2", "3.txt": b"3"}})
    child = _file(tmp_path, "child.json", [_node("w1"), _node("w2")], output="w2")
    source = _graph(tmp_path, {"id": "F", "needs": [], "flow": child})

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint)["F/_/w1"] == "failed"
    row = checkpoint["ops"]["F"]["response"]["_"]
    assert ([a["name"] for a in row["artifacts"]], row["artifacts_complete"]) == (
        ["1.txt", "2.txt"],
        False,
    )


def _artifact(node: str, size: int) -> dict:
    return {"name": "f", "path": "/store/f", "size": size, "sha256": "0" * 64, "node": node}


@pytest.mark.parametrize(
    ("collected", "entry", "expected"),
    [
        ({"artifacts": [_artifact("n", 1)], "complete": False}, None, ([_artifact("n", 1)], False)),
        (None, None, ([], True)),
        (None, {"artifacts": [{"name": "f"}], "artifacts_complete": True}, ([], True)),
        (
            None,
            {"artifacts": [_artifact("n", 1)], "artifacts_complete": False},
            ([_artifact("n", 1)], False),
        ),
        (None, {"artifacts": [_artifact("n", 1)]}, ([_artifact("n", 1)], True)),
    ],
    ids=["collected", "no-entry", "invalid-records", "recorded-cut", "recorded-whole"],
)
def test_a_nodes_artifacts_come_from_this_run_else_from_its_checkpoint_entry(
    collected, entry, expected
):
    env = SimpleNamespace(node_artifacts={} if collected is None else {"n": collected})
    writer = SimpleNamespace(ops={} if entry is None else {"n": entry})

    assert flow_module._node_artifacts(env, writer, "n") == expected


@pytest.mark.asyncio
async def test_a_collection_counts_the_items_other_nodes_and_stores_under_its_execution(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(workspace_files, "MAX_ARTIFACT_BYTES", 100)
    state = tmp_path / "state"
    state.mkdir()
    outputs = tmp_path / "outputs"
    env = SimpleNamespace(
        run=SimpleNamespace(state_root=state, agent_artifact_dir=lambda node: outputs / node),
        # The item's other node left 90 bytes. This node's entry holds its earlier
        # execution's 50, which its new collection does not count.
        node_artifacts={"F/i/a": {"artifacts": [_artifact("F/i/a", 90)], "complete": True}},
        command_checkpoint=SimpleNamespace(
            ops={"F/i/b": {"execution": 3, "artifacts": [_artifact("F/i/b", 50)]}}
        ),
        scope_locks={},
        scope_nodes={"F/i": ["F/i/a", "F/i/b"]},
    )
    output = outputs / "F" / "i" / "b"
    output.mkdir(parents=True)
    (output / "x.txt").write_bytes(b"x" * 10)

    fits = await flow_module._collect(env, "F/i/b", "F/i")

    assert fits.reason is None
    assert [a["path"] for a in fits.artifacts] == [
        str(state / "artifact-store" / "F" / "i" / "b" / "3" / "x.txt")
    ]
    (output / "x.txt").unlink()
    (output / "y.txt").write_bytes(b"y" * 11)

    past = await flow_module._collect(env, "F/i/b", "F/i")

    assert (past.reason, env.node_artifacts["F/i/b"]["complete"]) == ("artifact.limit", False)
    (output / "y.txt").unlink()
    (output / "sub").mkdir()

    refused = await flow_module._collect(env, "F/i/b", "F/i")

    # A collection stopped by what the directory holds is not one a limit cut.
    assert (refused.reason, env.node_artifacts["F/i/b"]["complete"]) == (
        "artifact.collection",
        True,
    )


@pytest.mark.asyncio
async def test_a_failed_node_keeps_its_own_failure_when_its_collection_raises(monkeypatch):
    async def broken(env, node_id, scope, **kwargs):
        raise ValueError("collection broke")

    async def work():
        raise RuntimeError("own failure")

    monkeypatch.setattr(flow_module, "_collect", broken)

    with pytest.raises(RuntimeError, match="own failure"):
        await flow_module._with_artifacts(SimpleNamespace(), "F/i/w", "F/i", work)


@pytest.mark.asyncio
async def test_a_seed_copy_that_fails_on_the_workspace_names_the_workspace(tmp_path, monkeypatch):
    def full(listing, workspace):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(flow_module, "copy_seed", full)
    workspace = {"path": str(tmp_path), "device": 1, "inode": 2}

    record = await flow_module._seeded(workspace, {}, "F/i")

    assert (record["error"], record["workspace"]) == ("workspace.create_failed", workspace)
    assert "could not be seeded" in record["message"]


def test_a_flow_node_expansion_with_a_broken_seed_listing_is_not_resumed(tmp_path, seeds):
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    source = seeds(
        _graph(tmp_path, {"id": "F", "needs": [], "flow": child, "seed": str(_seed(tmp_path))})
    )
    expansion = dict(zip(source.plan()[1], source.node_entries(), strict=True))["F"]
    broken = {**expansion, "controller": {**expansion["controller"], "seed": {"path": "x"}}}
    # A plan entry carrying the whole listing, as one written before the run directory kept
    # it, is not resumed either.
    listing = workspace_files.list_seed(str(tmp_path / "seed"))
    inline = {**expansion, "controller": {**expansion["controller"], "seed": listing}}

    assert [flow_module._valid_expansion(each) for each in (expansion, broken, inline)] == [
        True,
        False,
        False,
    ]


def _seeded_graph(tmp_path, seeds):
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    return seeds(
        _graph(tmp_path, {"id": "F", "needs": [], "flow": child, "seed": str(_seed(tmp_path))})
    )


def _kept_listing(env, source) -> Path:
    record = workspace_files.seed_listing_record(source.seeds["F"])
    return env.run.state_root / workspace_files.SEED_LISTINGS_DIRNAME / f"{record['sha256']}.json"


@pytest.mark.asyncio
async def test_a_seed_listing_is_kept_in_the_run_directory_and_the_checkpoint_names_it(
    tmp_path, monkeypatch, runtime, seeds
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch)
    source = _seeded_graph(tmp_path, seeds)

    await _run(env, source)

    kept = _kept_listing(env, source)
    assert (
        workspace_files.read_seed_listing(
            env.run.state_root, workspace_files.seed_listing_record(source.seeds["F"])
        )
        == source.seeds["F"]
    )
    assert stat.S_IMODE(os.lstat(kept).st_mode) == 0o600
    text = env.run.checkpoint_path.read_text()
    assert kept.stem in text
    assert "data/in.txt" not in text, "the checkpoint carries the seed's listing"


@pytest.mark.asyncio
async def test_a_resume_reads_the_seed_listing_back_from_the_run_directory(
    tmp_path, monkeypatch, runtime, seeds
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch, fail="F/_/w")
    source = _seeded_graph(tmp_path, seeds)
    await _run(env, source)
    checkpoint = _checkpoint(env.run.checkpoint_path)
    resumed, _, _ = _env(tmp_path, monkeypatch, workspace=env.command_workspace)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    resumed.scope_workspaces = dict(checkpoint["config"]["scope_workspaces"])
    seen = _workers(resumed, monkeypatch)
    read: list[dict] = []
    real = flow_module.read_seed_listing

    def reading(directory, record):
        read.append(record)
        return real(directory, record)

    monkeypatch.setattr(flow_module, "read_seed_listing", reading)

    await _run(resumed, source, resume_checkpoint=checkpoint, retry_failed=True)

    assert read == [workspace_files.seed_listing_record(source.seeds["F"])]
    assert seen["F/_/w"] == b"seeded"
    assert set(_statuses(_checkpoint(resumed.run.checkpoint_path)).values()) == {"completed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing", "tampered", "another seed"])
async def test_a_resume_whose_seed_listing_is_not_the_one_recorded_is_refused(
    tmp_path, monkeypatch, runtime, seeds, change
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch, fail="F/_/w")
    source = _seeded_graph(tmp_path, seeds)
    await _run(env, source)
    checkpoint = _checkpoint(env.run.checkpoint_path)
    kept = _kept_listing(env, source)
    if change == "missing":
        kept.unlink()
    elif change == "tampered":
        kept.write_bytes(kept.read_bytes().replace(b"in.txt", b"IN.txt"))
    else:
        expansions = [entry.get("expansion") or {} for entry in checkpoint["plan"]]
        records = [
            expansion["controller"]["seed"]
            for expansion in expansions
            if "seed" in expansion.get("controller", {})
        ]
        assert len(records) == 1
        records[0]["path"] = str(tmp_path / "another")
    resumed, _, _ = _env(tmp_path, monkeypatch, workspace=env.command_workspace)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    seen = _workers(resumed, monkeypatch)

    with pytest.raises(flow_module.FlowResumeError, match="Cannot resume this written-graph run"):
        await _run(resumed, source, resume_checkpoint=checkpoint, retry_failed=True)

    assert seen == {}


@pytest.mark.asyncio
async def test_each_run_keeps_the_seed_listing_so_a_resume_of_a_resume_reads_it(
    tmp_path, monkeypatch, runtime, seeds
):
    """Run 1 fails, run 2 resumes it and fails again, run 3 resumes run 2 and completes;
    each run has its own run directory, as the flow command gives a resume."""
    source = _seeded_graph(tmp_path, seeds)
    record = workspace_files.seed_listing_record(source.seeds["F"])
    runs: list = []
    checkpoint: dict | None = None
    workspaces: dict = {}
    for number, fail in enumerate(("F/_/w", "F/_/w", None), start=1):
        where = tmp_path / f"run-{number}"
        where.mkdir()
        with monkeypatch.context() as patch:
            first = runs[0].command_workspace if runs else None
            env, _, _ = _env(where, patch, fail=fail, workspace=first)
            if checkpoint is None:
                await _run(env, source)
                workspaces = dict(
                    _checkpoint(env.run.checkpoint_path)["config"]["scope_workspaces"]
                )
            else:
                # The flow command hands each resume the item workspaces the run made.
                env.scope_workspaces = dict(workspaces)
                await _run(
                    env,
                    source,
                    resume_checkpoint=checkpoint,
                    retry_failed=True,
                    resume_source_run=runs[-1].run,
                )
        runs.append(env)
        checkpoint = _checkpoint(env.run.checkpoint_path)

    roots = [env.run.state_root for env in runs]
    assert len(set(roots)) == 3, roots
    for root in roots:
        assert workspace_files.read_seed_listing(root, record) == source.seeds["F"]
    assert [_statuses(_checkpoint(env.run.checkpoint_path))["F"] for env in runs] == [
        "failed",
        "failed",
        "completed",
    ]


@pytest.mark.asyncio
async def test_a_resume_that_cannot_keep_the_seed_listing_is_refused(
    tmp_path, monkeypatch, runtime, seeds
):
    env, _, _ = _env(tmp_path, monkeypatch)
    _workers(env, monkeypatch, fail="F/_/w")
    source = _seeded_graph(tmp_path, seeds)
    await _run(env, source)
    checkpoint = _checkpoint(env.run.checkpoint_path)
    resumed, _, _ = _env(tmp_path, monkeypatch, workspace=env.command_workspace)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    seen = _workers(resumed, monkeypatch)

    def full(directory, listing):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(flow_module, "write_seed_listing", full)

    with pytest.raises(flow_module.FlowResumeError, match="cannot be kept in the run directory"):
        await _run(resumed, source, resume_checkpoint=checkpoint, retry_failed=True)

    assert seen == {}


@pytest.mark.asyncio
async def test_a_run_whose_seed_listing_cannot_be_kept_never_starts(
    tmp_path, monkeypatch, runtime, seeds
):
    env, _, _ = _env(tmp_path, monkeypatch)
    seen = _workers(env, monkeypatch)
    source = _seeded_graph(tmp_path, seeds)
    kept = _kept_listing(env, source)
    kept.parent.mkdir()
    kept.write_bytes(b"{}")

    with pytest.raises(FlowPlanError, match="cannot be kept in the run directory"):
        await _run(env, source)

    assert seen == {}
    assert kept.read_bytes() == b"{}"
