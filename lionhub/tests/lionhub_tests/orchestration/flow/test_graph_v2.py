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
    check_graph_models,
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
    for workload in ("light", "heavy"):
        (agents / f"{workload}.md").write_text(
            f"---\nmodel: claude_code/sonnet\nworkload: {workload}\n---\nWork.\n"
        )
    for workload in ("light", "heavy"):
        (agents / f"codex-{workload}.md").write_text(
            f"---\nmodel: codex/gpt-5.4\nworkload: {workload}\n---\nWork.\n"
        )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    return root


def test_a_version_2_file_reads_its_nodes_settings_and_output(tmp_path, project):
    path = _write(
        tmp_path / "g.json",
        _v2(
            _node("b", ["a"], model="codex/gpt-5.4-high", workload="heavy"),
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
        {"model": "codex/gpt-5.4-high", "workload": "heavy"},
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
            "command-deadline",
            "node 'c' needs 'deadline_seconds' to be an integer from 1 to 3600",
        ),
        # network and max_deadline_seconds belong to a host's flow_commands entry (H3).
        (
            _v2(
                {
                    "id": "c",
                    "needs": [],
                    "command": {"argv": ["/bin/true"]},
                    "network": True,
                    "max_deadline_seconds": 60,
                }
            ),
            "schema",
            "node 'c' has key(s) a node does not take: max_deadline_seconds, network",
        ),
        (
            _v2({"id": "f", "needs": [], "flow": "/child.json", "seed": {}}),
            "seed",
            "needs 'seed' to be the absolute path of a directory",
        ),
        *(
            (
                _v2({"id": "f", "needs": [], "flow": "/child.json", "remediate": remediate}),
                rule,
                needle,
            )
            for remediate, rule, needle in (
                ("/repair.json", "remediate", "needs 'remediate' to be an object"),
                ({}, "remediate", "needs 'remediate.flow' to be the absolute path"),
                (
                    {"flow": "repair.json", "max_attempts": 1},
                    "remediate",
                    "needs 'remediate.flow' to be the absolute path",
                ),
                (
                    {"flow": "/repair.json", "max_attempts": 1, "tries": 2},
                    "remediate",
                    "'remediate' has key(s) it does not take: tries",
                ),
                *(
                    (
                        {"flow": "/repair.json", **attempts},
                        "repair-attempts",
                        "node 'f' needs 'remediate.max_attempts' to be a positive integer",
                    )
                    for attempts in (
                        {},
                        {"max_attempts": 0},
                        {"max_attempts": -1},
                        {"max_attempts": True},
                        {"max_attempts": 1.0},
                        {"max_attempts": "2"},
                    )
                ),
                *(
                    (
                        {"flow": "/repair.json", "max_attempts": 1, "reject_exit_codes": codes},
                        "repair-exit-codes",
                        "'remediate.reject_exit_codes' to be a non-empty list of integers from 1 "
                        "to 255",
                    )
                    for codes in ([], [0], [256], [1, "2"], [True], 1)
                ),
            )
        ),
        (_v2({"id": "a", "needs": [], "agent": "w"}), "schema", "node 'a' has no prompt"),
        (_v2(_node("a", model="")), "schema", "'model' to be a non-empty string when given"),
        (_v2(_node("a", effort=None)), "schema", "'effort' to be a non-empty string"),
        (_v2(_node("a", workload=3)), "schema", "'workload' to be a non-empty string"),
        # The sandbox is the profile's: a node naming one is refused by that key, whatever
        # the class it names, and before its other keys are read.
        *(
            (
                _v2(_node("a", **settings)),
                "confinement",
                "node 'a' sets 'confinement', which a node does not take",
            )
            for settings in (
                {"confinement": "heavy"},
                {"confinement": "light"},
                {"workload": "light", "confinement": "heavy"},
                {"confinement": "heavy", "color": "red"},
            )
        ),
        (
            _v2({"id": "c", "needs": [], "command": {"argv": ["true"]}, "confinement": "heavy"}),
            "confinement",
            "node 'c' sets 'confinement'",
        ),
    ],
)
def test_the_version_2_shape_is_refused_at_load(tmp_path, document, rule, needle):
    with pytest.raises(FlowGraphError) as caught:
        load_graph(_write(tmp_path / "g.json", document))
    assert caught.value.rule == rule
    assert needle in str(caught.value)


@pytest.mark.parametrize("confinement", ["heavy", "light"])
def test_a_version_1_file_refuses_confinement_by_name(tmp_path, confinement):
    with pytest.raises(FlowGraphError) as caught:
        load_graph(_write(tmp_path / "g.json", {"nodes": [_node("a", confinement=confinement)]}))
    assert caught.value.rule == "confinement"
    assert "node 'a' sets 'confinement', which a node does not take" in str(caught.value)
    assert "confined light when its agent profile's workload or the node's is light" in str(
        caught.value
    )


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
            _v2(_node("a", workload="medium")),
            "workload",
            "sets workload 'medium', which is not one of light, heavy",
        ),
        (
            _v2(_node("a", model="gemini/gemini-2.5-flash", workload="heavy")),
            "workload",
            "is served by 'gemini', which starts no agent process and takes no workload",
        ),
        # A node works in its scope's workspace and writes its output directory outside it,
        # so a worker that can write only its working directory is refused (H6). It is
        # confined light when its node or its profile says light, so a node that raises a
        # light profile's workload does not lift it.
        (
            _v2(_node("a", model="codex/gpt-5.4", workload="light")),
            "cwd-only-worker",
            "node 'a' names agent 'worker', whose worker ('codex/gpt-5.4' at workload light) "
            "can write only its working directory",
        ),
        (
            _v2(_node("a", agent="codex-heavy", workload="light")),
            "cwd-only-worker",
            "node 'a' names agent 'codex-heavy', whose worker ('codex/gpt-5.4' at workload "
            "light) can write only its working directory",
        ),
        *(
            (
                _v2(_node("a", agent="codex-light", **settings)),
                "cwd-only-worker",
                "node 'a' names agent 'codex-light', whose worker ('codex/gpt-5.4' at workload "
                "light) can write only its working directory",
            )
            for settings in ({}, {"workload": "light"})
        ),
        (
            _v2(_node("a", agent="codex-light", workload="heavy")),
            "cwd-only-worker",
            "node 'a' names agent 'codex-light', whose worker ('codex/gpt-5.4' confined "
            "light by its profile) can write only its working directory",
        ),
        (
            _v2(_node("a", agent="light", model="codex/gpt-5.4", workload="heavy")),
            "cwd-only-worker",
            "node 'a' names agent 'light', whose worker ('codex/gpt-5.4' confined light by "
            "its profile) can write only its working directory",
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
        _node("a", agent="api", model="codex/gpt-5.4", workload="heavy"),
        _node("a", workload="heavy"),
        _node("a", agent="heavy", workload="light"),
        _node("a", agent="light", workload="light"),
        _node("a", agent="light", effort="high"),
        # Without a model of the node's own, routing or a pack may outrank the profile's.
        _node("a", agent="api", effort="high"),
        _node("a", agent="api", workload="light"),
        # A node's workload is its admission class only, so it may raise a light profile's.
        _node("a", agent="light", workload="heavy"),
    ],
    ids=[
        "effort-in-the-model-name",
        "workload-on-an-agent-process",
        "profile-model",
        "lowering-a-heavy-profile",
        "light-on-a-light-profile",
        "no-workload-on-a-light-profile",
        "effort-beside-a-profile-api-model",
        "workload-beside-a-profile-api-model",
        "raising-a-light-profile",
    ],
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
        {
            "version": 2,
            "sources": [_ENTRY, {**_ENTRY, "path": "/c.json"}, {**_ENTRY, "path": "/c.json"}],
        },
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


@pytest.fixture
def availability(monkeypatch) -> tuple[list[dict], dict[str, str]]:
    """Each question asked of an account, answered by model name (``unknown`` by default)."""
    from lionhub.providers import model_availability

    calls: list[dict] = []
    answers: dict[str, str] = {}

    async def check(provider, model, *, env=None, profile=None, codex_request=None):
        calls.append(
            {
                "provider": provider,
                "model": model,
                "env": env,
                "profile": profile,
                "codex_request": codex_request,
            }
        )
        verdict = answers.get(model, "unknown")
        return model_availability.ModelAvailability(model, verdict, f"{verdict} for the test")

    monkeypatch.setattr(model_availability, "check_model_availability", check)
    return calls, answers


def _v2_source(tmp_path: Path, *nodes: dict):
    return load_graph(_write(tmp_path / "g.json", _v2(*nodes)))


_NOT_CHECKED = {
    "availability": "not_checked",
    "reason": "the node names no model; the run's worker routing, a pack or its profile chooses "
    "one when the worker is built",
}


def test_a_model_the_account_does_not_serve_is_refused(tmp_path, project, availability):
    _, answers = availability
    answers["gpt-5.4"] = "unavailable"
    source = _v2_source(tmp_path, _node("a"), _node("b", ["a"], model="codex/gpt-5.4"))
    check_graph(source, cwd=project)

    with pytest.raises(FlowGraphError) as caught:
        check_graph_models(source, cwd=project)
    assert caught.value.rule == "model-unavailable"
    assert str(caught.value) == (
        f"graph {source.path!r}: node 'b' uses model 'gpt-5.4', which this machine's own "
        "sign-in does not serve: unavailable for the test"
    )


def test_a_model_only_the_profile_names_is_not_asked_or_refused(tmp_path, project, availability):
    calls, answers = availability
    answers["sonnet"] = "unavailable"
    source = _v2_source(tmp_path, _node("a"))

    checked = check_graph_models(source, cwd=project)

    assert calls == []
    assert checked.availability == {"a": _NOT_CHECKED}


def test_each_other_answer_is_kept_for_the_run_and_an_api_model_is_not_asked(
    tmp_path, project, availability
):
    calls, answers = availability
    answers["sonnet"] = "available"
    source = _v2_source(
        tmp_path,
        _node("a", model="claude_code/sonnet"),
        _node("b", model="codex/gpt-5.4"),
        _node("c", agent="api", model="openai/gpt-4.1"),
    )

    checked = check_graph_models(source, cwd=project)

    assert checked.availability == {
        "a": {"model": "sonnet", "availability": "available", "reason": "available for the test"},
        "b": {"model": "gpt-5.4", "availability": "unknown", "reason": "unknown for the test"},
    }
    assert [(call["provider"], call["model"]) for call in calls] == [
        ("claude_code", "sonnet"),
        ("codex", "gpt-5.4"),
    ]
    assert source.availability == {}, "the loaded graph was changed in place"
    assert checked == source, "the answers are not part of what the graph is"


def test_one_model_on_one_account_is_asked_once(tmp_path, project, availability):
    calls, _ = availability
    sonnet = "claude_code/sonnet"
    source = _v2_source(
        tmp_path, _node("a", model=sonnet), _node("b", model=sonnet), _node("c", model=sonnet)
    )

    checked = check_graph_models(source, cwd=project)

    assert len(calls) == 1
    assert set(checked.availability) == {"a", "b", "c"}


def test_the_question_carries_the_nodes_workload_and_the_profiles_limits(
    tmp_path, project, availability
):
    calls, _ = availability
    source = _v2_source(
        tmp_path,
        _node("a", model="claude_code/sonnet", workload="light"),
        _node("b", model="claude_code/sonnet"),
    )

    check_graph_models(source, cwd=project)

    # A node's light confines the probe light as well, so no separate class is named.
    assert [call["profile"] for call in calls] == [
        {"deny_read": (), "workload": "light", "yolo": False, "bypass": False},
        {"deny_read": (), "workload": "heavy", "yolo": False, "bypass": False},
    ]
    assert [call["env"] for call in calls] == [None, None]


def test_an_account_profile_is_asked_on_that_account_and_named_in_the_refusal(
    tmp_path, project, availability
):
    calls, answers = availability
    answers["sonnet"] = "unavailable"
    (tmp_path / "home" / ".lionagi" / "agents" / "acct.md").write_text(
        "---\nmodel: claude_code/sonnet\naccount: work\nworkload: light\nyolo: true\n"
        "deny_read:\n  - /srv/secret\n---\nWork.\n"
    )
    source = _v2_source(tmp_path, _node("a", agent="acct", model="claude_code/sonnet"))

    with pytest.raises(FlowGraphError) as caught:
        check_graph_models(source, cwd=project)
    assert "node 'a' uses model 'sonnet', which account 'work' does not serve" in str(caught.value)
    (call,) = calls
    assert call["profile"] == {
        "account": "work",
        "deny_read": ("/srv/secret",),
        "workload": "light",
        "yolo": True,
        "bypass": False,
    }
    assert call["env"] is None, "a Claude Code account's token is read at submit"


def test_an_api_model_is_never_built_or_asked_and_a_node_without_a_model_is_not_checked(
    tmp_path, project, availability, monkeypatch
):
    from lionhub.orchestration import spawn

    calls, _ = availability
    built: list[str] = []
    real = spawn.build_imodel_from_spec

    def spy(spec, **kwargs):
        built.append(spec)
        model = real(spec, **kwargs)
        # A codex config profile the request names decides where the model is served.
        model.endpoint.config.kwargs["profile"] = "routed"
        return model

    monkeypatch.setattr(spawn, "build_imodel_from_spec", spy)
    (project / ".lionagi" / "agents" / "bare.md").write_text("---\nyolo: false\n---\nWork.\n")
    source = _v2_source(
        tmp_path,
        _node("a", agent="api"),
        _node("b", model="openai/gpt-4.1"),
        _node("c", agent="bare"),
        _node("d", model="codex/gpt-5.4"),
    )

    checked = check_graph_models(source, cwd=project)

    assert built == ["codex/gpt-5.4"]
    assert set(checked.availability) == {"a", "c", "d"}
    assert checked.availability["a"] == checked.availability["c"] == _NOT_CHECKED
    (call,) = calls
    assert call["codex_request"] == {"config_overrides": None, "profile": "routed", "oss": None}


def test_a_codex_home_profile_is_asked_in_that_home_and_named_in_the_refusal(
    tmp_path, project, availability
):
    calls, answers = availability
    answers["gpt-5.4"] = "unavailable"
    home = tmp_path / "codex-home"
    home.mkdir(mode=0o700)
    # A profile names a codex home only from the user's own profile directory.
    (tmp_path / "home" / ".lionagi" / "agents" / "homed.md").write_text(
        f"---\nmodel: codex/gpt-5.4\ncodex_home: {home}\n---\nWork.\n"
    )
    source = _v2_source(tmp_path, _node("a", agent="homed", model="codex/gpt-5.4"))

    with pytest.raises(FlowGraphError) as caught:
        check_graph_models(source, cwd=project)
    assert f"which the codex home {home} does not serve" in str(caught.value)
    (call,) = calls
    assert call["profile"]["codex_home"] == str(home)
    assert call["env"]["CODEX_HOME"] == str(home)


def test_an_account_that_cannot_be_asked_refuses_the_graph(tmp_path, project, monkeypatch):
    from lionagi._errors import ConfigurationError
    from lionhub.providers import model_availability

    async def check(*args, **kwargs):
        raise ConfigurationError("the agy path contains '='")

    monkeypatch.setattr(model_availability, "check_model_availability", check)
    source = _v2_source(tmp_path, _node("a", model="gemini-cli/gemini-2.5-flash"))

    with pytest.raises(FlowGraphError) as caught:
        check_graph_models(source, cwd=project)
    assert caught.value.rule == "model"
    assert "node 'a' uses model 'gemini-cli/gemini-2.5-flash', and its account cannot be" in str(
        caught.value
    )


def test_a_file_without_a_version_is_not_asked(tmp_path, project, availability):
    calls, answers = availability
    answers["sonnet"] = "unavailable"
    source = load_graph(_write(tmp_path / "g.json", {"nodes": [_node("a")]}))

    assert check_graph_models(source, cwd=project) is source
    assert calls == []
