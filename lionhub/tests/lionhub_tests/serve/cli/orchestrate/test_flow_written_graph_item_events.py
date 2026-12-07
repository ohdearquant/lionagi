# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Item events and the manifest of a version 2 written graph (ADR-0069 Amendment 6 H8).

Every item of a flow node is listed pending in the run's ``child-flows.json`` from the start.
Once its flow node's controller has run, each item has one manifest row and one terminal event
per execution, a failed and a skipped item included, and a resume makes no new event for an
execution that has one. Without a notifier an event is recorded ``not_configured``, and with
a python adapter, which is never called for an item event, ``not_sent``; sending through an
exec adapter is in ``test_flow_written_graph_item_delivery``.
"""

from __future__ import annotations

import json
import logging
import os
import stat

import pytest

from lionhub.orchestration.flow.checkpoint import CHILD_FLOWS_FILENAME
from lionhub.orchestration.flow.graph import load_graph
from lionhub.serve.cli.orchestrate import flow as flow_module
from lionhub.serve.cli.orchestrate._item_notify import ItemSender
from lionhub.serve.cli.orchestrate.flow import FlowResumeError, _checkpoint_items
from lionhub.state.lifecycle.notify_settings import (
    SCHEMA_VERSION,
    ResolvedNotifyHandler,
    TerminalNoticeContext,
)

from .test_flow_written_graph import runtime as runtime  # noqa: F401 -- fixture
from .test_flow_written_graph_flow_nodes import (
    _NOT_CREATED,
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

_ITEMS = [{"id": "a", "needs": []}, {"id": "b", "needs": []}, {"id": "c", "needs": ["a"]}]


def _source(tmp_path):
    """F runs a one-node file over items a, b and c, c needing a."""
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    return _graph(tmp_path, {"id": "F", "needs": [], "flow": child, "items": _ITEMS})


def _manifest(env) -> dict:
    return json.loads((env.run.state_root / CHILD_FLOWS_FILENAME).read_text())


def _pending(item: str) -> dict:
    return {
        "scope": f"F/{item}",
        "item": item,
        "execution": 0,
        "status": "pending",
        "reason": None,
        "output": None,
        "failed": [],
        "artifacts": [],
        "artifacts_complete": True,
        "workspace": _NOT_CREATED,
    }


@pytest.mark.asyncio
async def test_every_item_a_failed_and_a_skipped_one_included_has_one_row_and_one_event(
    tmp_path, monkeypatch, runtime
):
    """L19: a fails, b completes, and c, which needs a, is skipped."""
    env, _, _ = _env(tmp_path, monkeypatch, fail="F/a/w")

    await _run(env, _source(tmp_path))

    checkpoint = _checkpoint(env.run.checkpoint_path)
    rows = checkpoint["items"]
    report = checkpoint["ops"]["F"]["response"]
    assert list(rows) == ["F/a", "F/b", "F/c"]
    for item, execution in (("a", 1), ("b", 1), ("c", 0)):
        assert rows[f"F/{item}"] == {
            "scope": f"F/{item}",
            "item": item,
            "execution": execution,
            **report[item],
        }
    assert [row["status"] for row in rows.values()] == ["failed", "completed", "skipped"]
    assert (rows["F/b"]["output"], rows["F/b"]["workspace"]) == ("F/b/w output", _RETAINED)
    # Listed pending at the start, then written by F's controller.
    assert checkpoint["manifest_revision"] == 2
    events = checkpoint["item_events"]
    assert [event["event_id"] for event in events] == [
        "item:run-test:F/a:1",
        "item:run-test:F/b:1",
        "item:run-test:F/c:0",
    ]
    ended = (
        ("a", "failed", "failed"),
        ("b", "completed", None),
        ("c", "skipped", "upstream_failed"),
    )
    for event, (item, status, reason) in zip(events, ended, strict=True):
        payload = event["payload"]
        assert (payload["status"], payload["reason_code"], payload["run_id"]) == (
            status,
            reason,
            "run-test",
        )
        assert payload["item"] == {
            "scope": f"F/{item}",
            "item": item,
            "execution": rows[f"F/{item}"]["execution"],
            "event_id": event["event_id"],
            "manifest_revision": 2,
        }
        assert (event["scope"], event["execution"]) == (f"F/{item}", payload["item"]["execution"])
        assert (event["manifest_revision"], event["delivery"]) == (2, {"state": "not_configured"})
    assert _manifest(env) == {"schema_version": 1, "revision": 2, "items": list(rows.values())}
    path = env.run.state_root / CHILD_FLOWS_FILENAME
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600
    assert sorted(
        p.name for p in env.run.state_root.iterdir() if CHILD_FLOWS_FILENAME in p.name
    ) == [CHILD_FLOWS_FILENAME], "a temporary manifest was left behind"


@pytest.mark.asyncio
async def test_every_item_is_listed_pending_before_any_of_its_nodes_runs(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    written: list[tuple[int, list[dict]]] = []
    write = flow_module.write_child_flows

    def recording(state_root, items, revision):
        written.append((revision, json.loads(json.dumps(list(items.values())))))
        write(state_root, items, revision)

    monkeypatch.setattr(flow_module, "write_child_flows", recording)

    await _run(env, _source(tmp_path))

    assert [revision for revision, _ in written] == [1, 2]
    assert written[0][1] == [_pending("a"), _pending("b"), _pending("c")]
    assert [row["status"] for row in written[1][1]] == ["completed"] * 3
    assert set(_statuses(_checkpoint(env.run.checkpoint_path)).values()) == {"completed"}


@pytest.mark.asyncio
async def test_a_manifest_write_that_fails_is_written_whole_by_the_next(
    tmp_path, monkeypatch, runtime, caplog
):
    env, _, _ = _env(tmp_path, monkeypatch)
    write = flow_module.write_child_flows
    calls: list[int] = []

    def first_fails(state_root, items, revision):
        calls.append(revision)
        if len(calls) == 1:
            raise OSError(28, "No space left on device")
        write(state_root, items, revision)

    monkeypatch.setattr(flow_module, "write_child_flows", first_fails)

    with caplog.at_level(logging.WARNING, logger="lionagi.cli.orchestrate.flow"):
        await _run(env, _source(tmp_path))

    assert calls == [1, 2]
    assert "child-flows.json write failed" in caplog.text
    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _manifest(env) == {
        "schema_version": 1,
        "revision": 2,
        "items": list(checkpoint["items"].values()),
    }


@pytest.mark.asyncio
async def test_a_resume_makes_an_event_only_for_an_items_new_execution(
    tmp_path, monkeypatch, runtime
):
    """L19: b finished before the resume and gets no second event; a and c run again."""
    source = _source(tmp_path)
    with monkeypatch.context() as first:
        env, _, _ = _env(tmp_path, first, fail="F/a/w")
        await _run(env, source)
    checkpoint = _checkpoint(env.run.checkpoint_path)

    resumed, seen, _ = _env(tmp_path, monkeypatch, workspace=env.command_workspace)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    resumed.scope_workspaces = dict(checkpoint["config"]["scope_workspaces"])
    written: list[list[dict]] = []
    write = flow_module.write_child_flows

    def recording(state_root, items, revision):
        written.append(json.loads(json.dumps(list(items.values()))))
        write(state_root, items, revision)

    monkeypatch.setattr(flow_module, "write_child_flows", recording)
    await _run(resumed, source, resume_checkpoint=checkpoint, retry_failed=True)

    assert "F/b/w" not in seen
    # The resume's manifest starts from the rows the checkpoint holds, none listed pending.
    assert written[0] == list(checkpoint["items"].values())
    after = _checkpoint(resumed.run.checkpoint_path)
    assert [event["event_id"] for event in after["item_events"]] == [
        "item:run-test:F/a:1",
        "item:run-test:F/b:1",
        "item:run-test:F/c:0",
        "item:run-test:F/a:2",
        "item:run-test:F/c:1",
    ]
    assert after["item_events"][:3] == checkpoint["item_events"]
    assert [event["manifest_revision"] for event in after["item_events"]] == [2, 2, 2, 4, 4]
    rows = after["items"]
    assert [(row["status"], row["execution"]) for row in rows.values()] == [
        ("completed", 2),
        ("completed", 1),
        ("completed", 1),
    ]
    assert _manifest(resumed) == {"schema_version": 1, "revision": 4, "items": list(rows.values())}


@pytest.mark.asyncio
async def test_with_a_python_adapter_each_event_is_recorded_not_sent_and_the_run_is_told_once(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    env.item_sender = ItemSender(ResolvedNotifyHandler(python_ref="adapters:notify"))
    warned: list[str] = []
    monkeypatch.setattr(flow_module, "_warn", warned.append)
    env.item_notice_context = TerminalNoticeContext(
        run_id="run-9",
        label="nightly",
        sender="sender-1",
        cwd="/work",
        output_dir="/out",
        correlation_id="corr-1",
    )

    await _run(env, _source(tmp_path))

    events = _checkpoint(env.run.checkpoint_path)["item_events"]
    assert [event["event_id"] for event in events] == [
        "item:run-9:F/a:1",
        "item:run-9:F/b:1",
        "item:run-9:F/c:1",
    ]
    assert len(warned) == 1 and "python adapter" in warned[0], warned
    for event in events:
        assert event["delivery"] == {
            "state": "not_sent",
            "reason": "item_delivery_needs_exec_adapter",
        }
        payload = event["payload"]
        facts = ("run_id", "label", "sender", "cwd", "output_dir", "correlation_id")
        assert tuple(payload[key] for key in facts) == (
            "run-9",
            "nightly",
            "sender-1",
            "/work",
            "/out",
            "corr-1",
        )
        assert payload["schema_version"] == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_a_graph_without_a_flow_node_has_no_item_record_and_no_manifest(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    source = load_graph(_write(tmp_path / "graph.json", {"version": 2, "nodes": [_node("a")]}))

    await _run(env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert _statuses(checkpoint) == {"a": "completed"}
    assert not {"items", "item_events", "manifest_revision"} & set(checkpoint)
    assert not (env.run.state_root / CHILD_FLOWS_FILENAME).exists()


_VALID = {
    "items": {"F/a": {"scope": "F/a", "status": "pending"}},
    "item_events": [{"event_id": "item:r:F/a:1"}],
    "manifest_revision": 3,
}


@pytest.mark.parametrize("checkpoint", [None, {"ops": {}}], ids=["none", "no-item-record"])
def test_a_checkpoint_without_an_item_record_seeds_nothing(checkpoint):
    assert _checkpoint_items(checkpoint) is None


def test_a_checkpoints_item_record_seeds_the_writer():
    assert _checkpoint_items({"ops": {}, **_VALID}) == _VALID


@pytest.mark.parametrize(
    "change",
    [
        {"items": None},
        {"items": []},
        {"items": {"F": {"scope": "F"}}},
        {"items": {"F/a": "pending"}},
        {"items": {"F/a": {"scope": "F/b"}}},
        {"item_events": None},
        {"item_events": {}},
        {"item_events": ["item:r:F/a:1"]},
        {"item_events": [{"event_id": 1}]},
        {"manifest_revision": None},
        {"manifest_revision": True},
        {"manifest_revision": -1},
    ],
    ids=[
        "no-rows",
        "rows-not-a-map",
        "key-names-no-scope",
        "row-not-a-map",
        "row-of-another-scope",
        "no-events",
        "events-not-a-list",
        "event-not-a-map",
        "event-without-an-id",
        "no-revision",
        "revision-not-an-integer",
        "revision-below-zero",
    ],
)
def test_an_item_record_of_another_shape_refuses_the_resume(change):
    record = {key: value for key, value in {**_VALID, **change}.items() if value is not None}

    with pytest.raises(FlowResumeError, match="invalid item record"):
        _checkpoint_items(record)
