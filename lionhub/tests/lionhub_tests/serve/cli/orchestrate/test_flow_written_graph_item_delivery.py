# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Sending a version 2 written graph's item events (ADR-0069 Amendment 6 H8).

Each new item event is sent through the run's own exec adapter without holding its flow node,
and the run waits for those sends, up to ``ITEM_DELIVERY_WAIT_SECONDS``, before its own
terminal notice. A delivery that fails is recorded and changes no item's or run's status. A
resume sends every event an earlier run did not deliver before any node runs, and an item a
cancellation cut is written ``cancelled`` with its event under that execution's own number,
sent before the item runs again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from types import SimpleNamespace

import pytest

from lionagi.session.branch import Branch
from lionhub.orchestration.flow.checkpoint import CHILD_FLOWS_FILENAME, CheckpointWriter
from lionhub.serve.cli.orchestrate import flow as flow_module
from lionhub.serve.cli.orchestrate._item_notify import ItemSender
from lionhub.state.lifecycle.notify_settings import ResolvedNotifyHandler

from .test_flow_written_graph import runtime as runtime  # noqa: F401 -- fixture
from .test_flow_written_graph_flow_nodes import (
    _checkpoint,
    _env,
    _file,
    _graph,
    _node,
    _run,
    _statuses,
)
from .test_flow_written_graph_item_events import _source
from .test_item_notify import adapter, calls
from .test_item_notify import pauses as pauses  # noqa: F401 -- fixture

_LOGGER = "lionagi.cli.orchestrate.flow"
_DELIVERED = {"state": "delivered", "attempts": 1}
_FAILED = {"state": "failed", "attempts": 3, "reason": "exec_adapter_nonzero_exit", "exit_code": 7}
_IDS = ["item:run-test:F/a:1", "item:run-test:F/b:1", "item:run-test:F/c:0"]


class _Recorder:
    """A notifier that sends: it keeps each event id it is handed with the nodes that had
    run by then, and answers *delivery*; a *blocked* one never answers."""

    sends = True

    def __init__(self, seen: dict, delivery: dict | None = None, blocked: bool = False):
        self.seen = seen
        self.delivery = delivery or _DELIVERED
        self.blocked = blocked
        self.sent: list[tuple[str, list[str]]] = []
        self.ended: list[str] = []

    async def send(self, event: dict) -> dict:
        self.sent.append((event["event_id"], list(self.seen)))
        if self.blocked:
            try:
                await asyncio.Event().wait()
            finally:
                self.ended.append(event["event_id"])
        return dict(self.delivery)

    @property
    def ids(self) -> list[str]:
        return [event_id for event_id, _ in self.sent]


def _deliveries(checkpoint: dict) -> list[dict]:
    return [event["delivery"] for event in checkpoint["item_events"]]


def _resumed(tmp_path, monkeypatch, env, checkpoint: dict, name: str, *, fail=None):
    """An env resuming *env*'s run from *checkpoint*, writing its own checkpoint *name*."""
    resumed, seen, _ = _env(tmp_path, monkeypatch, fail=fail, workspace=env.command_workspace)
    resumed.run.checkpoint_path = tmp_path / name
    resumed.scope_workspaces = dict(checkpoint["config"]["scope_workspaces"])
    return resumed, seen


@pytest.mark.asyncio
async def test_each_item_event_goes_to_the_runs_exec_adapter_and_is_recorded_delivered(
    tmp_path, monkeypatch, runtime, pauses
):
    env, _, _ = _env(tmp_path, monkeypatch, fail="F/a/w")
    argv, log = adapter(tmp_path)
    env.item_sender = ItemSender(
        ResolvedNotifyHandler(argv=argv), legacy=True, invocation_id="inv-1"
    )

    await _run(env, _source(tmp_path))

    checkpoint = _checkpoint(env.run.checkpoint_path)
    events = {event["event_id"]: event for event in checkpoint["item_events"]}
    assert list(events) == _IDS
    sent = calls(log)
    assert sorted(call["env"]["LIONAGI_NOTIFY_EVENT_ID"] for call in sent) == _IDS
    for call in sent:
        event = events[call["env"]["LIONAGI_NOTIFY_EVENT_ID"]]
        assert json.loads(call["stdin"]) == event["payload"]
        assert call["argv"] == [event["payload"]["status"]]
        assert call["env"]["LIONAGI_NOTIFY_INVOCATION_ID"] == "inv-1"
    assert _deliveries(checkpoint) == [_DELIVERED] * 3
    assert pauses == []
    rows = checkpoint["items"].values()
    assert [row["status"] for row in rows] == ["failed", "completed", "skipped"]


@pytest.mark.asyncio
async def test_a_failed_delivery_is_recorded_and_changes_no_item_or_node_status(
    tmp_path, monkeypatch, runtime
):
    runs: dict[str, dict] = {}
    for name, sender in (("plain", None), ("failing", _Recorder({}, delivery=_FAILED))):
        where = tmp_path / name
        where.mkdir()
        env, _, _ = _env(where, monkeypatch, fail="F/a/w")
        env.item_sender = sender
        await _run(env, _source(where))
        runs[name] = _checkpoint(env.run.checkpoint_path)

    plain, failing = runs["plain"], runs["failing"]
    assert _deliveries(failing) == [_FAILED] * 3
    assert _deliveries(plain) == [{"state": "not_configured"}] * 3
    assert _statuses(failing) == _statuses(plain)
    assert failing["items"] == plain["items"]


@pytest.mark.asyncio
async def test_a_resume_sends_every_event_not_delivered_before_any_node_runs(
    tmp_path, monkeypatch, runtime
):
    source = _source(tmp_path)
    with monkeypatch.context() as first:
        env, _, _ = _env(tmp_path, first, fail="F/a/w")
        await _run(env, source)
    checkpoint = _checkpoint(env.run.checkpoint_path)
    # b was delivered, and c was recorded by a build that sent no item event.
    checkpoint["item_events"][1]["delivery"] = dict(_DELIVERED)
    checkpoint["item_events"][2]["delivery"] = {
        "state": "not_sent",
        "reason": "item_delivery_not_built",
    }
    resumed, seen = _resumed(tmp_path, monkeypatch, env, checkpoint, "resumed.json")
    recorder = _Recorder(seen)
    resumed.item_sender = recorder

    await _run(resumed, source, resume_checkpoint=checkpoint, retry_failed=True)

    assert recorder.sent[:2] == [("item:run-test:F/a:1", []), ("item:run-test:F/c:0", [])]
    assert recorder.ids[2:] == ["item:run-test:F/a:2", "item:run-test:F/c:1"]
    after = _checkpoint(resumed.run.checkpoint_path)
    assert [event["event_id"] for event in after["item_events"]] == [
        *_IDS,
        "item:run-test:F/a:2",
        "item:run-test:F/c:1",
    ]
    assert _deliveries(after) == [_DELIVERED] * 5


@pytest.mark.asyncio
async def test_a_resume_without_a_notifier_changes_no_delivery_record(
    tmp_path, monkeypatch, runtime
):
    source = _source(tmp_path)
    with monkeypatch.context() as first:
        env, _, _ = _env(tmp_path, first, fail="F/a/w")
        env.item_sender = _Recorder({}, delivery=_FAILED)
        await _run(env, source)
    checkpoint = _checkpoint(env.run.checkpoint_path)
    resumed, _ = _resumed(tmp_path, monkeypatch, env, checkpoint, "resumed.json")

    await _run(resumed, source, resume_checkpoint=checkpoint, retry_failed=True)

    after = _checkpoint(resumed.run.checkpoint_path)
    assert after["item_events"][:3] == checkpoint["item_events"]
    assert _deliveries(after)[3:] == [{"state": "not_configured"}] * 2


@pytest.mark.asyncio
async def test_a_send_still_running_after_the_wait_is_ended_and_its_record_stays_pending(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    recorder = _Recorder({}, blocked=True)
    env.item_sender = recorder
    monkeypatch.setattr(flow_module, "ITEM_DELIVERY_WAIT_SECONDS", 0.2)

    began = time.monotonic()
    await _run(env, _source(tmp_path))

    assert time.monotonic() - began < 20
    assert sorted(recorder.ended) == sorted(recorder.ids) == _IDS[:2] + ["item:run-test:F/c:1"]
    assert _deliveries(_checkpoint(env.run.checkpoint_path)) == [{"state": "pending"}] * 3


@pytest.mark.asyncio
async def test_an_adapter_still_running_after_the_wait_is_ended_with_its_process(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _env(tmp_path, monkeypatch)
    argv, _ = adapter(tmp_path, fail=-1)
    env.item_sender = ItemSender(ResolvedNotifyHandler(argv=argv))
    monkeypatch.setattr(flow_module, "ITEM_DELIVERY_WAIT_SECONDS", 2.0)

    began = time.monotonic()
    await _run(env, _source(tmp_path))

    assert time.monotonic() - began < 20
    # One adapter process per event, all started together, and none outlives the wait.
    pids = sorted(int(path.name.split("-")[1]) for path in tmp_path.glob("pid-*"))
    assert len(pids) == 3, pids
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert _deliveries(_checkpoint(env.run.checkpoint_path)) == [{"state": "pending"}] * 3


@pytest.mark.asyncio
async def test_a_delivery_that_cannot_be_recorded_is_logged_and_the_run_goes_on(
    tmp_path, monkeypatch, runtime, caplog
):
    env, _, _ = _env(tmp_path, monkeypatch)
    env.item_sender = _Recorder({})

    async def cannot_record(self, event_id, delivery):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(CheckpointWriter, "record_delivery", cannot_record)

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        await _run(env, _source(tmp_path))

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert caplog.text.count("delivery not recorded") == 3
    assert _deliveries(checkpoint) == [{"state": "pending"}] * 3
    assert set(_statuses(checkpoint).values()) == {"completed"}


def _b_then_a(tmp_path):
    """F over items b and a, a needing b."""
    child = _file(tmp_path, "child.json", [_node("w")], output="w")
    items = [{"id": "a", "needs": ["b"]}, {"id": "b", "needs": []}]
    return _graph(tmp_path, {"id": "F", "needs": [], "flow": child, "items": items})


async def _cancel_at_b(monkeypatch, env, source) -> None:
    """Run *source* and cancel the run while b's node runs."""
    running = asyncio.Event()
    answer = Branch.operate

    async def operate(self, **kwargs):
        if self.name == "F/b/w":
            running.set()
            await asyncio.Event().wait()
        return await answer(self, **kwargs)

    monkeypatch.setattr(Branch, "operate", operate)
    run = asyncio.ensure_future(_run(env, source))
    await asyncio.wait_for(running.wait(), 30)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run


@pytest.mark.asyncio
async def test_a_cancelled_item_keeps_its_execution_and_its_event_goes_out_before_it_runs_again(
    tmp_path, monkeypatch, runtime
):
    source = _b_then_a(tmp_path)
    with monkeypatch.context() as first:
        env, _, _ = _env(tmp_path, first)
        recorder = _Recorder({})
        env.item_sender = recorder
        await _cancel_at_b(first, env, source)

    checkpoint = _checkpoint(env.run.checkpoint_path)
    assert checkpoint["ops"]["F/b/w"]["status"] == "started"
    rows = checkpoint["items"]
    assert (rows["F/b"]["status"], rows["F/b"]["execution"]) == ("cancelled", 1)
    # a never started, so the cancellation left it as it was.
    assert (rows["F/a"]["status"], rows["F/a"]["execution"]) == ("pending", 0)
    [event] = checkpoint["item_events"]
    assert event["event_id"] == "item:run-test:F/b:1"
    assert (event["payload"]["status"], event["delivery"]) == ("cancelled", {"state": "pending"})
    # Nothing is sent while the run is cancelled.
    assert recorder.sent == []
    manifest = json.loads((env.run.state_root / CHILD_FLOWS_FILENAME).read_text())
    assert manifest["items"] == list(rows.values())

    resumed, seen = _resumed(tmp_path, monkeypatch, env, checkpoint, "resumed.json")
    again = _Recorder(seen)
    resumed.item_sender = again
    await _run(resumed, source, resume_checkpoint=checkpoint)

    assert again.sent[0] == ("item:run-test:F/b:1", [])
    assert again.ids == ["item:run-test:F/b:1", "item:run-test:F/a:1", "item:run-test:F/b:2"]
    after = _checkpoint(resumed.run.checkpoint_path)
    assert [(row["status"], row["execution"]) for row in after["items"].values()] == [
        ("completed", 1),
        ("completed", 2),
    ]
    assert _deliveries(after) == [_DELIVERED] * 3


@pytest.mark.asyncio
async def test_cancelled_items_that_cannot_be_written_are_logged_and_the_cancellation_kept(
    tmp_path, monkeypatch, runtime, caplog
):
    env, _, _ = _env(tmp_path, monkeypatch)

    async def cannot_write(env, writer):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(flow_module, "_record_cancelled_items", cannot_write)

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        await _cancel_at_b(monkeypatch, env, _b_then_a(tmp_path))

    assert "the items a cancellation cut were not recorded" in caplog.text
    assert _checkpoint(env.run.checkpoint_path)["items"]["F/b"]["status"] == "pending"


@pytest.mark.asyncio
async def test_a_run_cut_short_without_a_checkpoint_writes_no_item(caplog):
    # An item that would fail to be read if it were looked at: only the writer's absence
    # keeps it from being written.
    env = SimpleNamespace(
        item_sends=set(),
        command_checkpoint=None,
        flow_items={"F/a": "a"},
        scope_nodes={"F/a": ["F/a/w"]},
    )

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        await flow_module._cut_item_delivery(env, cancelled=True)

    assert caplog.records == []


@pytest.mark.asyncio
async def test_an_item_whose_node_runs_again_gets_a_new_execution_each_time(
    tmp_path, monkeypatch, runtime
):
    """x fails, then y, needing x, fails twice: each run of the item is its own execution,
    though the third leaves its nodes' latest execution where the second did."""
    child = _file(tmp_path, "child.json", [_node("x"), _node("y", ["x"])], output="y")
    source = _graph(
        tmp_path, {"id": "F", "needs": [], "flow": child, "items": [{"id": "i", "needs": []}]}
    )
    with monkeypatch.context() as first:
        env, _, _ = _env(tmp_path, first, fail="F/i/x")
        await _run(env, source)
    checkpoint = _checkpoint(env.run.checkpoint_path)
    # The flow command hands each resume the item workspaces the run made; this helper's
    # checkpoint config does not carry them on, so they are kept from the first run here.
    workspaces = dict(checkpoint["config"]["scope_workspaces"])
    for name in ("second.json", "third.json"):
        with monkeypatch.context() as again:
            resumed, _, _ = _env(tmp_path, again, fail="F/i/y", workspace=env.command_workspace)
            resumed.run.checkpoint_path = tmp_path / name
            resumed.scope_workspaces = dict(workspaces)
            await _run(resumed, source, resume_checkpoint=checkpoint, retry_failed=True)
        checkpoint = _checkpoint(resumed.run.checkpoint_path)

    events = checkpoint["item_events"]
    assert [event["event_id"] for event in events] == [
        "item:run-test:F/i:1",
        "item:run-test:F/i:2",
        "item:run-test:F/i:3",
    ]
    assert [event["node_executions"] for event in events] == [
        {"F/i/x": 1},
        {"F/i/x": 2, "F/i/y": 1},
        {"F/i/x": 2, "F/i/y": 2},
    ]
    assert checkpoint["items"]["F/i"]["execution"] == 3


@pytest.mark.parametrize(
    ("prior", "execution"),
    [
        (None, 2),
        ({"execution": 1}, 2),
        ({"execution": 4, "node_executions": {"F/a/w": 2}}, 4),
        ({"execution": 4, "node_executions": {"F/a/w": 1}}, 5),
        ({"execution": 0, "node_executions": {"F/a/w": 1}}, 2),
    ],
    ids=[
        "no-event",
        "event-without-node-executions",
        "nodes-unchanged",
        "node-run-again",
        "nodes-ahead",
    ],
)
def test_an_items_execution_follows_its_latest_event_and_its_nodes(prior, execution):
    events = [{"scope": "F/b", "execution": 9, "node_executions": {}}]
    if prior is not None:
        events.append({"scope": "F/a", **prior})
    writer = SimpleNamespace(
        ops={"F/a/w": {"execution": 2}, "F/a/v": {"status": "pending"}}, item_events=events
    )

    assert flow_module._item_execution(writer, "F/a", ["F/a/w", "F/a/v"]) == (
        execution,
        {"F/a/w": 2},
    )
