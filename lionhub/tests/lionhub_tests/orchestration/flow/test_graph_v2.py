# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A version 2 written graph: its shape, its agent node checks and the run's copy of it."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from lionhub.orchestration.flow.graph import (
    GRAPH_COPY_FILENAME,
    GRAPH_SOURCES_DIRNAME,
    FlowGraphError,
    check_graph,
    load_graph,
    load_graph_record,
    write_graph_copy,
)


def _node(node_id: str, needs: list[str] | None = None, agent: str = "worker", **extra) -> dict:
    return {"id": node_id, "agent": agent, "prompt": f"do {node_id}", "needs": needs or [], **extra}


def _v2(*nodes: dict, **top) -> dict:
    return {"version": 2, "nodes": list(nodes), **top}


def _write(path: Path, document) -> str:
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    return str(path)


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    """A project whose profiles cover each group 6 refusal, with no real ``~/.lionagi``."""
    home = tmp_path / "home"
    global_agents = home / ".lionagi" / "agents"
    global_agents.mkdir(parents=True)
    docs = tmp_path / "docs"
    docs.mkdir()
    (global_agents / "rooted.md").write_text(f"---\nread_roots:\n  - {docs}\n---\nRead.\n")
    (global_agents / "reader.md").write_text("---\nread_only: true\n---\nRead.\n")
    root = tmp_path / "project"
    agents = root / ".lionagi" / "agents"
    agents.mkdir(parents=True)
    (agents / "worker.md").write_text("---\nmodel: claude_code/sonnet\n---\nWork.\n")
    (agents / "api.md").write_text("---\nmodel: gemini/gemini-2.5-flash\n---\nWork.\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    return root


def test_a_version_2_file_reads_its_nodes_settings_and_output(tmp_path, project):
    path = _write(
        tmp_path / "g.json",
        _v2(
            _node("b", ["a"], model="codex/gpt-5.4-high", workload="light"),
            _node("a", effort="LOW"),
            output="b",
        ),
    )
    source = load_graph(path)
    check_graph(source, cwd=project)

    assert (source.version, source.output) == (2, "b")
    fields, agent_ids, dep_indices = source.plan()
    assert agent_ids == ["a", "b"]
    assert dep_indices == [[], [0]]
    # The settings ride beside the plan, never inside an assignment's fields.
    assert fields[1] == {"task": "do b", "assignee": "worker", "exit_criteria": None}
    assert source.node_settings() == [
        {"effort": "LOW"},
        {"model": "codex/gpt-5.4-high", "workload": "light"},
    ]


def test_a_file_without_a_version_reads_as_before(tmp_path, project):
    source = load_graph(_write(tmp_path / "g.json", {"nodes": [_node("a")]}))
    check_graph(source, cwd=project)
    assert (source.version, source.output) == (None, None)
    assert source.record() == {
        "sha256": source.sha256,
        "path": source.path,
        "resolved": source.path,
    }
    assert source.node_settings() == [{}]


@pytest.mark.parametrize(
    ("document", "rule", "needle"),
    [
        ({"version": 1, "nodes": [_node("a")]}, "version", "declares version 1"),
        ({"version": "2", "nodes": [_node("a")]}, "version", "declares version '2'"),
        ({"version": 2.0, "nodes": [_node("a")]}, "version", "declares version 2.0"),
        ({"version": True, "nodes": [_node("a")]}, "version", "declares version True"),
        (_v2(_node("a"), name="g"), "schema", "a version 2 graph does not take: name"),
        ({"version": 2}, "schema", "has no 'nodes' list"),
        ({"version": 2, "nodes": {}}, "schema", "'nodes' must be a list"),
        (_v2("a"), "schema", "node at position 0 is not an object"),
        (_v2(_node("a"), output=""), "output", "'output' must be the id of one node"),
        (_v2(_node("a"), output=["a"]), "output", "'output' must be the id of one node"),
        (
            _v2({"id": "a", "needs": [], "prompt": "p"}),
            "kind",
            "node 'a' must hold exactly one of 'agent', 'command' or 'flow', and holds none",
        ),
        (
            _v2(_node("a", command={"argv": ["/bin/true"]})),
            "kind",
            "and holds 'agent' and 'command'",
        ),
        (
            _v2(_node("a", inputs={})),
            "other-kind-key",
            "node 'a' is an agent node and holds 'inputs', which belongs to a flow node",
        ),
        (
            _v2({"id": "c", "needs": [], "command": {}, "prompt": "p"}),
            "other-kind-key",
            "node 'c' is a command node and holds 'prompt', which belongs to an agent node",
        ),
        (_v2(_node("a", color="red")), "schema", "has key(s) a node does not take: color"),
        (
            _v2({"id": "c", "needs": [], "command": {"argv": ["/bin/true"]}}),
            "not-built",
            "node 'c' is a command node, which this release does not run",
        ),
        (
            _v2({"id": "f", "needs": [], "flow": "/child.json", "items": []}),
            "not-built",
            "node 'f' is a flow node, which this release does not run",
        ),
        (_v2({"id": "a", "needs": [], "agent": "w"}), "schema", "node 'a' has no prompt"),
        (_v2(_node("a", model="")), "schema", "'model' to be a non-empty string when given"),
        (_v2(_node("a", effort=None)), "schema", "'effort' to be a non-empty string"),
        (_v2(_node("a", workload=3)), "schema", "'workload' to be a non-empty string"),
    ],
)
def test_the_version_2_shape_is_refused_at_load(tmp_path, document, rule, needle):
    with pytest.raises(FlowGraphError) as caught:
        load_graph(_write(tmp_path / "g.json", document))
    assert caught.value.rule == rule
    assert needle in str(caught.value)


def test_a_version_1_file_still_refuses_settings_as_unknown_keys(tmp_path):
    with pytest.raises(FlowGraphError) as caught:
        load_graph(_write(tmp_path / "g.json", {"nodes": [_node("a", model="m")]}))
    assert caught.value.rule == "schema"
    assert "node 'a' has key(s) a node does not take: model" in str(caught.value)


@pytest.mark.parametrize(
    ("document", "rule", "needle"),
    [
        (_v2(_node("a"), output="z"), "output", "'output' is 'z', which names no node"),
        (_v2(_node("a", agent="nobody")), "unknown-agent", "'nobody', which resolves to no"),
        (
            _v2(_node("a", agent="rooted")),
            "contained-profile",
            "node 'a' names agent 'rooted', whose profile declares read_roots",
        ),
        (
            _v2(_node("a", agent="reader")),
            "contained-profile",
            "node 'a' names agent 'reader', whose profile declares read_only",
        ),
        (_v2(_node("a", model="gemini/gemini-2.5-flash-high")), "model", "sets model"),
        (
            _v2(_node("a", effort="enormous")),
            "effort",
            "sets effort 'enormous', which is not one of",
        ),
        (
            _v2(_node("a", model="gemini/gemini-2.5-flash", effort="high")),
            "effort",
            "is served by 'gemini', which takes no effort",
        ),
        (
            _v2(_node("a", agent="api", effort="high")),
            "effort",
            "model 'gemini/gemini-2.5-flash' is served by 'gemini'",
        ),
        (
            _v2(_node("a", workload="medium")),
            "workload",
            "sets workload 'medium', which is not one of light, heavy",
        ),
        (
            _v2(_node("a", agent="api", workload="light")),
            "workload",
            "is served by 'gemini', which starts no agent process and takes no workload",
        ),
        (
            _v2(_node("a", model="gemini/gemini-2.5-flash", workload="heavy")),
            "workload",
            "model 'gemini/gemini-2.5-flash' is served by 'gemini'",
        ),
        (
            _v2(_node("a"), _node("a")),
            "repeated-id",
            "'a' is repeated",
        ),
        (_v2(_node("a", ["a"])), "self-need", "'a' needs itself"),
    ],
)
def test_each_version_2_rule_refuses_and_names_the_node(tmp_path, project, document, rule, needle):
    source = load_graph(_write(tmp_path / "g.json", document))
    with pytest.raises(FlowGraphError) as caught:
        check_graph(source, cwd=project)
    assert caught.value.rule == rule
    assert needle in str(caught.value)


def test_a_node_model_on_another_provider_lets_its_effort_through(tmp_path, project):
    # The node's own model, not its profile's, decides which provider its effort goes to.
    source = load_graph(
        _write(
            tmp_path / "g.json", _v2(_node("a", agent="api", model="codex/gpt-5.4", effort="high"))
        )
    )
    check_graph(source, cwd=project)


@pytest.mark.parametrize(
    "node",
    [
        _node("a", agent="api", model="gemini-cli/gemini-2.5-flash", effort="high"),
        _node("a", agent="api", model="codex/gpt-5.4", workload="light"),
        _node("a", workload="heavy"),
    ],
    ids=["effort-in-the-model-name", "workload-on-an-agent-process", "profile-model"],
)
def test_a_setting_its_provider_takes_is_let_through(tmp_path, project, node):
    check_graph(load_graph(_write(tmp_path / "g.json", _v2(node))), cwd=project)


def test_a_contained_profile_is_not_refused_in_a_file_without_a_version(tmp_path, project):
    # Amendment 4 files keep refusing it when the worker is built, as before.
    source = load_graph(_write(tmp_path / "g.json", {"nodes": [_node("a", agent="reader")]}))
    check_graph(source, cwd=project)


def test_the_version_2_copy_is_kept_under_its_sha256_owner_only(tmp_path):
    source = load_graph(_write(tmp_path / "g.json", _v2(_node("a"))))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    copy = write_graph_copy(run_dir, source)

    assert copy == run_dir / GRAPH_SOURCES_DIRNAME / f"{source.sha256}.json"
    assert copy.read_bytes() == source.data
    assert stat.S_IMODE(os.stat(copy).st_mode) == 0o600
    assert not (run_dir / GRAPH_COPY_FILENAME).exists()
    assert source.record() == {
        "version": 2,
        "sources": [{"sha256": source.sha256, "path": source.path, "resolved": source.path}],
    }
    assert write_graph_copy(run_dir, source) == copy
    copy.write_text("{}")
    with pytest.raises(FlowGraphError) as caught:
        write_graph_copy(run_dir, source)
    assert caught.value.rule == "copy"


def test_a_sources_directory_that_is_a_link_is_refused(tmp_path):
    source = load_graph(_write(tmp_path / "g.json", _v2(_node("a"))))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (run_dir / GRAPH_SOURCES_DIRNAME).symlink_to(elsewhere)
    with pytest.raises(FlowGraphError) as caught:
        write_graph_copy(run_dir, source)
    assert caught.value.rule == "copy"
    assert list(elsewhere.iterdir()) == []
    with pytest.raises(FlowGraphError) as caught:
        load_graph_record(source.record(), run_dir)
    assert caught.value.rule == "copy"


def test_an_edited_copy_refuses_the_resume_and_an_edited_original_changes_nothing(tmp_path):
    original = tmp_path / "g.json"
    source = load_graph(_write(original, _v2(_node("a"), output="a")))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    copy = write_graph_copy(run_dir, source)

    original.write_text(json.dumps(_v2(_node("z"))))  # the original edited after submit
    resumed = load_graph_record(source.record(), run_dir)
    assert [node.id for node in resumed.nodes] == ["a"]
    assert (resumed.version, resumed.output, resumed.sha256) == (2, "a", source.sha256)
    assert resumed.record() == source.record()

    copy.write_text(json.dumps(_v2(_node("b"), output="b")))  # the copy edited after submit
    with pytest.raises(FlowGraphError) as caught:
        load_graph_record(source.record(), run_dir)
    assert caught.value.rule == "digest"

    copy.unlink()
    with pytest.raises(FlowGraphError) as caught:
        load_graph_record(source.record(), run_dir)
    assert caught.value.rule == "copy"


def test_a_version_1_copy_named_by_a_version_2_record_is_refused(tmp_path):
    # The bytes match the record's sha256, but a version 2 record names a version 2 graph.
    source = load_graph(_write(tmp_path / "g.json", {"nodes": [_node("a")]}))
    run_dir = tmp_path / "run"
    (run_dir / GRAPH_SOURCES_DIRNAME).mkdir(parents=True)
    (run_dir / GRAPH_SOURCES_DIRNAME / f"{source.sha256}.json").write_bytes(source.data)
    record = {"version": 2, "sources": [source.record()]}
    with pytest.raises(FlowGraphError) as caught:
        load_graph_record(record, run_dir)
    assert caught.value.rule == "record"


_ENTRY = {"sha256": "0" * 64, "path": "/g.json", "resolved": "/g.json"}


@pytest.mark.parametrize(
    "record",
    [
        {"version": 2},
        {"version": 2, "sources": []},
        {"version": 2, "sources": [_ENTRY, _ENTRY]},
        {"version": 2, "sources": _ENTRY},
        {"version": 1, "sources": [_ENTRY]},
        {"version": True, "sources": [_ENTRY]},
        {"version": 2, "sources": [_ENTRY], "extra": 1},
        {"version": 2, "sources": [{**_ENTRY, "path": "g.json"}]},
        {"version": 2, "sources": [{**_ENTRY, "sha256": "XYZ"}]},
    ],
)
def test_a_malformed_version_2_record_is_refused(tmp_path, record):
    with pytest.raises(FlowGraphError) as caught:
        load_graph_record(record, tmp_path)
    assert caught.value.rule == "record"
