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


def _command(node_id: str, needs: list[str] | None = None) -> dict:
    return {
        "id": node_id,
        "needs": needs or [],
        "command": {"argv": ["/bin/true"], "deadline_seconds": 5},
    }


def _repaired(tmp_path: Path, attempts: int = 2, **flow_node) -> tuple[str, str, dict]:
    """A check file whose output is the command ``t``, a repair file of one agent node
    ``fix``, and a flow node ``F`` repairing with them."""
    check = _child(tmp_path, [_command("t")], output="t", name="check.json")
    repair = _child(tmp_path, [_node("fix")], output="fix", name="repair.json")
    node = {
        "id": "F",
        "needs": ["a"],
        "flow": check,
        "remediate": {"flow": repair, "max_attempts": attempts},
        **flow_node,
    }
    return check, repair, node


def _loop_nodes(item: str) -> list[str]:
    return [
        f"F/{item}/G0/t",
        f"F/{item}/select-R1",
        f"F/{item}/R1/fix",
        f"F/{item}/G1/t",
        f"F/{item}/select-R2",
        f"F/{item}/R2/fix",
        f"F/{item}/G2/t",
        f"F/{item}/loop",
    ]


def test_a_repaired_item_runs_its_check_selectors_repairs_and_loop_node_in_order(tmp_path):
    check, repair, node = _repaired(tmp_path, items=_items(("x", []), ("y", ["x"])))
    source = _parent(tmp_path, node)

    fields, agent_ids, deps = source.plan()

    assert agent_ids == ["a", *_loop_nodes("x"), *_loop_nodes("y"), "F", "z"]
    position = {qid: index for index, qid in enumerate(agent_ids)}

    def waits_for(qid: str) -> list[str]:
        return [agent_ids[j] for j in deps[position[qid]]]

    assert waits_for("F/x/G0/t") == ["a"]
    assert waits_for("F/x/select-R1") == ["F/x/G0/t"]
    assert waits_for("F/x/R1/fix") == ["F/x/select-R1"]
    assert waits_for("F/x/G1/t") == ["F/x/R1/fix"]
    assert waits_for("F/x/select-R2") == ["F/x/G1/t"]
    assert waits_for("F/x/G2/t") == ["F/x/R2/fix"]
    # The loop node waits for what the item waits for and for every node of the loop.
    assert waits_for("F/x/loop") == ["a", *_loop_nodes("x")[:-1]]
    # An item that needs a repaired item waits for its loop node.
    assert waits_for("F/y/G0/t") == ["a", "F/x/loop"]
    assert set(waits_for("F")) == {"a", *_loop_nodes("x"), *_loop_nodes("y")}
    assert fields[position["F/x/select-R1"]]["assignee"] == "select"
    assert fields[position["F/x/loop"]]["assignee"] == "loop"

    entries = dict(zip(agent_ids, source.node_entries(), strict=True))
    identity = {"parent_scope": "", "flow_node": "F", "item": "x"}
    # Every phase works in the item's one workspace.
    assert {entries[qid]["scope"] for qid in _loop_nodes("x")} == {"F/x"}
    assert entries["F/x/G1/t"] == {
        "identity": {**identity, "phase": "G1", "local_id": "t"},
        "scope": "F/x",
        "receives": {},
        "inputs": {"item": "x"},
        "verdict": {"reject_exit_codes": [1]},
    }
    assert entries["F/x/R2/fix"] == {
        "identity": {**identity, "phase": "R2", "local_id": "fix"},
        "scope": "F/x",
        "receives": {},
        "inputs": {"item": {"item": "x"}, "attempt": 2, "max_attempts": 2, "check": None},
        "repair": {"attempt": 2, "max_attempts": 2, "check": "F/x/G1/t"},
    }
    assert entries["F/x/select-R2"] == {
        "identity": {**identity, "phase": "R2", "local_id": None},
        "scope": "F/x",
        "receives": {},
        "inputs": None,
        "selector": {"check": "F/x/G1/t"},
    }
    assert entries["F/x/loop"]["identity"] == {**identity, "phase": None, "local_id": None}
    assert entries["F/x/loop"]["loop"] == {
        "max_attempts": 2,
        "reject_exit_codes": [1],
        "waits": ["a"],
        "phases": [
            {"phase": "G0", "nodes": ["F/x/G0/t"], "output": "F/x/G0/t"},
            {
                "phase": "R1",
                "nodes": ["F/x/R1/fix"],
                "output": "F/x/R1/fix",
                "attempt": 1,
                "selector": "F/x/select-R1",
            },
            {"phase": "G1", "nodes": ["F/x/G1/t"], "output": "F/x/G1/t", "attempt": 1},
            {
                "phase": "R2",
                "nodes": ["F/x/R2/fix"],
                "output": "F/x/R2/fix",
                "attempt": 2,
                "selector": "F/x/select-R2",
            },
            {"phase": "G2", "nodes": ["F/x/G2/t"], "output": "F/x/G2/t", "attempt": 2},
        ],
    }
    assert entries["F"]["controller"]["items"]["y"] == {
        "scope": "F/y",
        "needs": ["x"],
        "waits": ["a", "F/x/loop"],
        "nodes": _loop_nodes("y"),
        "output": "F/y/loop",
        "loop": "F/y/loop",
    }
    # The check and the repair file are both sources of the run.
    assert [s["path"] for s in source.record()["sources"]][1:] == [check, repair]


def test_no_selector_or_loop_node_can_share_an_id_with_a_node_of_a_file(tmp_path):
    check = _child(
        tmp_path, [_command("loop"), _command("t", ["loop"])], output="t", name="check.json"
    )
    repair = _child(tmp_path, [_node("select-R1")], output="select-R1", name="repair.json")
    node = {"id": "F", "needs": [], "flow": check, "remediate": {"flow": repair, "max_attempts": 1}}

    _, agent_ids, _ = _parent(tmp_path, node).plan()

    assert len(agent_ids) == len(set(agent_ids))
    assert {"F/_/G0/loop", "F/_/R1/select-R1", "F/_/select-R1", "F/_/loop"} <= set(agent_ids)


def test_a_flow_node_in_a_phase_gives_its_items_one_scope_per_phase(tmp_path):
    inner = _child(tmp_path, [_node("w")], output="w", name="inner.json")
    check = _child(
        tmp_path,
        [{"id": "N", "needs": [], "flow": inner, "items": _items(("p", []))}, _command("t", ["N"])],
        output="t",
        name="check.json",
    )
    repair = _child(tmp_path, [_node("fix")], output="fix", name="repair.json")
    node = {"id": "F", "needs": [], "flow": check, "remediate": {"flow": repair, "max_attempts": 1}}

    source = _parent(tmp_path, node)
    _, agent_ids, _ = source.plan()
    entries = dict(zip(agent_ids, source.node_entries(), strict=True))

    assert entries["F/_/G0/N/p/w"]["scope"] == "F/_/G0.N/p"
    assert entries["F/_/G1/N/p/w"]["scope"] == "F/_/G1.N/p"
    assert entries["F/_/G1/N"]["scope"] == "F/_"
    root = tmp_path / "state"
    assert scope_workspace_path(root, "F/_/G1.N/p") == (
        root / "scopes" / "F" / "_" / "scopes" / "G1.N" / "p" / "workspace"
    )


def test_a_repaired_run_counts_its_checks_repairs_selectors_and_loop_node(tmp_path, project):
    check, repair, node = _repaired(tmp_path, items=_items(("i0", []), ("i1", []), ("i2", [])))
    source = _parent(tmp_path, node)

    # 2 nodes + F: 1 controller + 3 runs * ((2 + 1) * 1 + 2 * 1 + 2 selectors + 1 loop) = 27.
    check_graph(source, cwd=project, max_ops=27)
    assert len(source.plan()[1]) == 27
    with pytest.raises(FlowGraphError) as caught:
        check_graph(source, cwd=project, max_ops=26)

    assert caught.value.rule == "max-ops"
    assert (
        f"expands to 27 nodes (2 node(s) + flow node 'F': 1 controller + 3 run(s) * ((2 + 1) * "
        f"1 node(s) of {check!r} + 2 * 1 node(s) of {repair!r} + 2 selector(s) + 1 loop node)), "
        "more than --max-ops 26"
    ) in str(caught.value)


def test_a_checked_file_whose_output_is_not_a_command_node_is_refused(tmp_path, project):
    check = _child(tmp_path, [_node("t")], output="t", name="check.json")
    repair = _child(tmp_path, [_node("fix")], output="fix", name="repair.json")
    node = {"id": "F", "needs": [], "flow": check, "remediate": {"flow": repair, "max_attempts": 1}}

    with pytest.raises(FlowGraphError) as caught:
        check_graph(_parent(tmp_path, node), cwd=project)

    assert caught.value.rule == "repair-check-output"
    assert f"node 'F' repairs {check!r}, whose output node 't' is an agent node" in str(
        caught.value
    )


def test_a_repair_file_is_read_under_the_rules_of_a_file_a_flow_node_runs(tmp_path):
    check = _child(tmp_path, [_command("t")], output="t", name="check.json")
    repair = _write(tmp_path / "repair.json", {"version": 2, "nodes": [_node("fix")]})
    node = {"id": "F", "needs": [], "flow": check, "remediate": {"flow": repair, "max_attempts": 1}}

    with pytest.raises(FlowGraphError) as caught:
        _parent(tmp_path, node)

    assert caught.value.rule == "child-output"
    assert f"node 'F' runs {repair!r}, which names no 'output'" in str(caught.value)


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
