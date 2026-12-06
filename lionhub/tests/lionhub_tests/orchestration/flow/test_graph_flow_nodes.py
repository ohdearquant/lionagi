# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A version 2 flow node: the file it runs, its items and their expansion into one plan
(ADR-0069 Amendment 6 H4, H10 groups 3 to 5), and the directories a qualified id names (H6).
"""

from __future__ import annotations

import errno
import json
import os
import stat
from pathlib import Path

import pytest

from lionhub.orchestration.flow.command import (
    make_execution_dirs,
    make_private_dirs,
    make_scope_workspace,
    scope_workspace_path,
)
from lionhub.orchestration.flow.graph import FlowGraphError, check_graph, load_graph
from lionhub.orchestration.runs import RunDir

from .test_graph_v2 import project as project  # noqa: F401 -- fixture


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


def _child(
    tmp_path: Path, nodes: list[dict] | None = None, output: str = "c2", name: str = "child.json"
) -> str:
    nodes = nodes if nodes is not None else [_node("c1"), _node("c2", ["c1"])]
    return _write(tmp_path / name, {"version": 2, "output": output, "nodes": nodes})


def _parent(tmp_path: Path, flow_node: dict):
    document = {"version": 2, "nodes": [_node("a"), flow_node, _node("z", ["F"])]}
    return load_graph(_write(tmp_path / "graph.json", document))


def _items(*specs: tuple[str, list[str]]) -> list[dict]:
    return [{"id": item, "needs": needs, "inputs": {"item": item}} for item, needs in specs]


def test_each_item_runs_the_files_nodes_in_its_own_scope_and_the_flow_node_reports(tmp_path):
    child = _child(tmp_path)
    source = _parent(
        tmp_path,
        {"id": "F", "needs": ["a"], "flow": child, "items": _items(("x", []), ("y", ["x"]))},
    )

    _, agent_ids, deps = source.plan()

    assert agent_ids == ["a", "F/x/c1", "F/x/c2", "F/y/c1", "F/y/c2", "F", "z"]
    position = {qid: index for index, qid in enumerate(agent_ids)}

    def waits_for(qid: str) -> list[str]:
        return [agent_ids[j] for j in deps[position[qid]]]

    # An item's first node waits for what the flow node needs and for the items it needs.
    assert waits_for("F/x/c1") == ["a"]
    assert waits_for("F/y/c1") == ["a", "F/x/c2"]
    assert waits_for("F/y/c2") == ["F/y/c1"]
    # The flow node runs as its controller, after every node of its items.
    assert set(waits_for("F")) == {"a", "F/x/c1", "F/x/c2", "F/y/c1", "F/y/c2"}
    assert waits_for("z") == ["F"]

    entries = dict(zip(agent_ids, source.node_entries(), strict=True))
    assert entries["F/y/c1"] == {
        "identity": {
            "parent_scope": "",
            "flow_node": "F",
            "item": "y",
            "phase": None,
            "local_id": "c1",
        },
        "scope": "F/y",
        "receives": {},
        "inputs": {"item": "y"},
    }
    # A node receives the results of the nodes it names, by their ids in its file.
    assert entries["F/y/c2"]["receives"] == {"F/y/c1": "c1"}
    assert entries["z"]["receives"] == {"F": "F"}
    assert (entries["a"]["scope"], entries["a"]["inputs"]) == ("", None)
    assert entries["F"]["controller"] == {
        "flow": child,
        "waits": ["a"],
        "items": {
            "x": {
                "scope": "F/x",
                "needs": [],
                "waits": ["a"],
                "nodes": ["F/x/c1", "F/x/c2"],
                "output": "F/x/c2",
            },
            "y": {
                "scope": "F/y",
                "needs": ["x"],
                "waits": ["a", "F/x/c2"],
                "nodes": ["F/y/c1", "F/y/c2"],
                "output": "F/y/c2",
            },
        },
    }


def test_a_flow_node_with_inputs_runs_its_file_once_as_the_item_underscore(tmp_path):
    source = _parent(
        tmp_path, {"id": "F", "needs": [], "flow": _child(tmp_path), "inputs": {"topic": "t"}}
    )

    _, agent_ids, _ = source.plan()

    assert agent_ids == ["a", "F/_/c1", "F/_/c2", "F", "z"]
    entries = dict(zip(agent_ids, source.node_entries(), strict=True))
    assert entries["F/_/c1"]["inputs"] == {"topic": "t"}
    assert list(entries["F"]["controller"]["items"]) == ["_"]


def test_a_graph_without_a_flow_node_keeps_its_own_plan(tmp_path):
    document = {"version": 2, "nodes": [_node("a"), _node("b", ["a"])]}
    source = load_graph(_write(tmp_path / "graph.json", document))

    assert source.plan()[1] == ["a", "b"]
    assert source.node_entries() == [None, None]


def test_a_nested_flow_node_runs_in_the_scope_of_the_item_holding_it(tmp_path):
    inner = _child(tmp_path, [_node("w")], output="w", name="inner.json")
    middle = _write(
        tmp_path / "middle.json",
        {
            "version": 2,
            "output": "G",
            "nodes": [
                {"id": "G", "needs": [], "flow": inner, "items": _items(("p", []), ("q", []))}
            ],
        },
    )
    source = _parent(tmp_path, {"id": "F", "needs": [], "flow": middle})

    _, agent_ids, _ = source.plan()

    assert agent_ids == ["a", "F/_/G/p/w", "F/_/G/q/w", "F/_/G", "F", "z"]
    entries = dict(zip(agent_ids, source.node_entries(), strict=True))
    assert entries["F/_/G/p/w"]["scope"] == "F/_/G/p"
    assert entries["F/_/G/p/w"]["identity"]["parent_scope"] == "F/_"
    assert entries["F/_/G"]["scope"] == "F/_"
    # F's only item reports on the nested controller, its output node.
    assert entries["F"]["controller"]["items"]["_"]["output"] == "F/_/G"
    root = tmp_path / "state"
    assert scope_workspace_path(root, "F/_/G/p") == (
        root / "scopes" / "F" / "_" / "scopes" / "G" / "p" / "workspace"
    )


def test_the_count_is_each_runs_expanded_nodes_plus_one_per_controller(tmp_path, project):
    child = _child(tmp_path)
    items = _items(("i0", []), ("i1", []), ("i2", []))
    source = _parent(tmp_path, {"id": "F", "needs": ["a"], "flow": child, "items": items})

    # 2 nodes + flow node F: 1 controller + 3 runs * 2 nodes = 9.
    check_graph(source, cwd=project, max_ops=9)
    with pytest.raises(FlowGraphError) as caught:
        check_graph(source, cwd=project, max_ops=8)

    assert caught.value.rule == "max-ops"
    assert (
        f"expands to 9 nodes (2 node(s) + flow node 'F': 1 controller + 3 run(s) * 2 node(s) "
        f"of {child!r}), more than --max-ops 8"
    ) in str(caught.value)


@pytest.mark.parametrize("bad", ["a/b", "..", ".", ".hidden"])
def test_a_child_node_id_that_is_not_one_safe_segment_is_refused_at_load(tmp_path, bad):
    child = _child(tmp_path, [_node(bad)], output=bad)

    with pytest.raises(FlowGraphError) as caught:
        _parent(tmp_path, {"id": "F", "needs": [], "flow": child})

    assert caught.value.rule == "unsafe-id"
    assert "child.json" in str(caught.value)


@pytest.mark.parametrize("bad", ["x/y", "..", ""])
def test_an_item_id_that_is_not_one_safe_segment_is_refused_at_load(tmp_path, bad):
    with pytest.raises(FlowGraphError) as caught:
        _parent(
            tmp_path,
            {"id": "F", "needs": [], "flow": _child(tmp_path), "items": _items((bad, []))},
        )

    assert caught.value.rule == "unsafe-id"


def test_two_scopes_with_the_same_local_id_get_two_owner_only_directories(tmp_path):
    root = tmp_path / "state"
    root.mkdir()

    x = make_scope_workspace(root, "F/x")
    y = make_scope_workspace(root, "F/y")

    assert Path(x["path"]) == scope_workspace_path(root, "F/x")
    assert Path(x["path"]) == root / "scopes" / "F" / "x" / "workspace"
    assert x["path"] != y["path"]
    for made in (root / "scopes", root / "scopes" / "F", Path(x["path"]).parent, Path(x["path"])):
        assert stat.S_IMODE(os.lstat(made).st_mode) == 0o700, made
    # A command's execution directories and an agent's output directory follow the same ids.
    commands = tmp_path / "commands"
    first = make_execution_dirs(commands, "F/x/w", 1)
    second = make_execution_dirs(commands, "F/y/w", 1)
    assert first["input"].parent == commands / "F" / "x" / "w" / "1"
    assert first["input"].parent != second["input"].parent
    run = RunDir(run_id="r", state_root=root, artifact_root=tmp_path / "artifacts")
    assert run.agent_artifact_dir("F/x/w") == tmp_path / "artifacts" / "F" / "x" / "w"
    assert run.agent_artifact_dir("F/x/w") != run.agent_artifact_dir("F/y/w")


@pytest.mark.parametrize("scope", ["F", "F/x/G", "F/../x", "F/.x", "F//x"])
def test_a_scope_that_is_not_pairs_of_safe_segments_names_no_directory(tmp_path, scope):
    with pytest.raises(ValueError):
        scope_workspace_path(tmp_path, scope)
    with pytest.raises(ValueError):
        make_scope_workspace(tmp_path, scope)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("node_id", ["F/../w", "F//w", "/w", "F/x/.hidden"])
def test_an_id_with_an_unsafe_segment_makes_no_directory(tmp_path, node_id):
    with pytest.raises(ValueError):
        make_private_dirs(tmp_path, node_id.split("/"))
    with pytest.raises(ValueError):
        RunDir(run_id="r", state_root=tmp_path, artifact_root=tmp_path).agent_artifact_dir(node_id)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("where", ["first", "middle", "last"])
@pytest.mark.parametrize("kind", ["link", "file"])
def test_a_segment_that_is_not_a_directory_is_refused_and_never_followed(tmp_path, where, kind):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    outside.mkdir()
    segments = ["F", "x", "w"]
    index = {"first": 0, "middle": 1, "last": 2}[where]
    parent = root.joinpath(*segments[:index])
    parent.mkdir(parents=True)
    if kind == "link":
        parent.joinpath(segments[index]).symlink_to(outside, target_is_directory=True)
    else:
        parent.joinpath(segments[index]).write_text("a file")

    with pytest.raises(NotADirectoryError):
        make_private_dirs(root, segments)

    assert list(outside.iterdir()) == []


def test_a_segment_swapped_for_a_link_after_it_is_made_is_refused(tmp_path, monkeypatch):
    """Each segment is opened from the directory above it after it is made, without following
    a link, so a link put in its place between the two is refused rather than followed."""
    from lionhub.orchestration.flow import command

    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    make = os.mkdir

    def make_then_swap(name, mode=0o777, *, dir_fd=None):
        make(name, mode, dir_fd=dir_fd)
        if name == "x":
            os.rmdir(name, dir_fd=dir_fd)
            os.symlink(outside, name, dir_fd=dir_fd)

    monkeypatch.setattr(command.os, "mkdir", make_then_swap)

    with pytest.raises(NotADirectoryError):
        command.open_private_dirs(root, ["F", "x", "w"])

    assert list(outside.iterdir()) == []


def test_the_directory_returned_open_is_the_last_segment_made_owner_only(tmp_path):
    from lionhub.orchestration.flow.command import open_private_dirs

    fd = open_private_dirs(tmp_path, ["F", "x", "w"])
    try:
        made = tmp_path / "F" / "x" / "w"
        assert os.fstat(fd).st_ino == os.lstat(made).st_ino
        for directory in (tmp_path / "F", tmp_path / "F" / "x", made):
            assert stat.S_IMODE(os.lstat(directory).st_mode) == 0o700, directory
    finally:
        os.close(fd)
    # A walk over directories already made opens them again.
    again = open_private_dirs(tmp_path, ["F", "x", "w"])
    os.close(again)


@pytest.mark.parametrize(
    ("code", "raised"),
    [
        (errno.ELOOP, NotADirectoryError),
        (errno.ENOTDIR, NotADirectoryError),
        (errno.EACCES, PermissionError),
    ],
)
def test_a_segment_that_cannot_be_opened_as_a_directory_reads_as_not_a_directory(
    tmp_path, monkeypatch, code, raised
):
    """A link opened without following it fails with ELOOP on some systems and ENOTDIR on
    others, and both read as NotADirectoryError; any other failure is raised as it came."""
    from lionhub.orchestration.flow import command

    real_open = os.open

    def refuse(path, flags, mode=0o777, *, dir_fd=None):
        if path == "x" and dir_fd is not None:
            raise OSError(code, os.strerror(code), path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(command.os, "open", refuse)

    with pytest.raises(OSError) as caught:
        command.open_private_dirs(tmp_path, ["F", "x", "w"])

    assert caught.type is raised


def test_no_descriptor_is_left_open_but_the_one_returned(tmp_path):
    """Each directory is closed once the one below it is open, and every one held is closed
    when a segment is refused."""
    from lionhub.orchestration.flow.command import open_private_dirs

    def open_descriptors() -> set[str]:
        return set(os.listdir("/dev/fd"))

    before = open_descriptors()
    os.close(open_private_dirs(tmp_path, ["F", "x", "w"]))
    assert open_descriptors() == before

    made = tmp_path / "F" / "x" / "w"
    made.rmdir()
    made.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(NotADirectoryError):
        open_private_dirs(tmp_path, ["F", "x", "w"])
    assert open_descriptors() == before
