# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""What a resume does with a command node that did not end `completed` (ADR-0069 Amendment 6 H9).

A command found `started` and not ended is settled `uncertain`; `--retry-failed` reopens it,
and a `failed` or `timed_out` one, only when its recorded process group is confirmed gone.
Every resume looks at the recorded group again and never signals it unless the command was
found still `started` and its recorded leader still runs.
"""

from __future__ import annotations

import json
import os
import signal
from types import SimpleNamespace

import pytest

from lionhub.agent.casts.emission import TaskAssignment
from lionhub.orchestration.flow.checkpoint import CheckpointWriter, FlowResumeError
from lionhub.orchestration.flow.command import (
    approve_command,
    uncertain_result,
    valid_command_record,
)
from lionhub.serve.cli.orchestrate import flow as flow_module
from lionhub.serve.cli.orchestrate.flow import (
    _apply_checkpoint_precompletion,
    _DagState,
    _PlanResult,
    _settle_interrupted_commands,
)

from .test_command_runner import (
    _LEADER_ALONE,
    _LEADER_WITH_MEMBER,
    PY,
    _kill,
    _no_signals,
    _orphan,
    _start_time,
    _wait_gone,
    _wait_until,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX")


def _record(deadline: int = 30) -> dict:
    entry = {"argv": [PY], "network": False, "max_deadline_seconds": None, "env": {}}
    return approve_command([PY], deadline, [entry])


class _Node:
    def __init__(self) -> None:
        self.metadata: dict = {}
        self.execution = SimpleNamespace(status=None, response=None)


def _precomplete(ops: dict, *, retry_failed: bool, monkeypatch) -> tuple[dict, list[str]]:
    """Apply *ops* to a two-node plan, command ``c`` and agent ``d`` that needs it."""
    nodes = {"n-c": _Node(), "n-d": _Node()}
    env = SimpleNamespace(
        builder=SimpleNamespace(get_graph=lambda: SimpleNamespace(internal_nodes=nodes))
    )
    plan_result = _PlanResult(
        assignments=[
            TaskAssignment(task="", assignee="command"),
            TaskAssignment(task="use it", assignee="worker"),
        ],
        agent_ids=["c", "d"],
        dep_indices=[[], [0]],
        pool=[],
        budget_preambles={},
        node_commands=[_record(), None],
    )
    dag_state = _DagState(
        node_ids=["n-c", "n-d"],
        known_nodes={"n-c", "n-d"},
        deps_by_node={"n-d": ["n-c"]},
        reactive=False,
        spawn_roles=None,
        role_base={},
        worker_models=[],
    )
    warnings: list[str] = []
    monkeypatch.setattr(flow_module, "_warn", warnings.append)
    _apply_checkpoint_precompletion(
        env,
        plan_result,
        dag_state,
        ops,
        allow_degraded_context=False,
        retry_failed=retry_failed,
    )
    return nodes, warnings


def _started(group: dict | None) -> dict:
    entry = {"agent_id": "c", "status": "started", "response": None, "execution": 1}
    if group is not None:
        entry["group"] = group
    return entry


async def _settle(ops: dict) -> dict:
    return await _settle_interrupted_commands(ops, ["c", "d"], [_record(), None])


@pytest.mark.asyncio
async def test_leader_dead_and_group_empty_is_settled_gone_and_reopened(tmp_path, monkeypatch):
    go = tmp_path / "go"
    leader = _orphan(PY, "-c", _LEADER_ALONE, str(go))
    try:
        group = {"pgid": leader, "pid": leader, "start_time": _start_time(leader)}
        go.touch()
        _wait_gone(leader)
        sent = _no_signals(monkeypatch)
        ops = await _settle({"c": _started(group)})
        assert sent == []
        assert ops["c"]["status"] == "uncertain"
        assert ops["c"]["response"]["group_gone"] is True
        assert ops["c"]["response"]["reason"] == "command.interrupted"
        assert ops["c"]["group"] == group

        nodes, warnings = _precomplete(ops, retry_failed=True, monkeypatch=monkeypatch)
        assert nodes["n-c"].execution.status is None
        assert warnings == []
    finally:
        monkeypatch.undo()
        _kill(leader)


@pytest.mark.asyncio
async def test_a_group_held_by_a_live_non_leader_is_held_then_reopened_once_it_ends(
    tmp_path, monkeypatch
):
    member_file, go = tmp_path / "member.pid", tmp_path / "go"
    leader = _orphan(PY, "-c", _LEADER_WITH_MEMBER, str(member_file), str(go))
    member = None
    try:
        _wait_until(member_file.exists, "the member has started")
        member = int(member_file.read_text())
        group = {"pgid": leader, "pid": leader, "start_time": _start_time(leader)}
        go.touch()
        _wait_gone(leader)

        # Arm 2: the first resume signals nothing, records null, and does not reopen.
        sent = _no_signals(monkeypatch)
        ops = await _settle({"c": _started(group)})
        assert sent == []
        assert os.getpgid(member) == leader
        assert ops["c"]["status"] == "uncertain"
        assert ops["c"]["response"]["group_gone"] is None
        nodes, warnings = _precomplete(ops, retry_failed=True, monkeypatch=monkeypatch)
        assert nodes["n-c"].execution.status is not None
        assert nodes["n-c"].execution.response["status"] == "uncertain"
        assert len(warnings) == 1
        assert "'c'" in warnings[0] and f"group id {leader}" in warnings[0]
        assert "Wait for, or end, the processes holding" in warnings[0]

        # Arm 4: looking at the held group again, from the uncertain record, signals nothing.
        again = await _settle(ops)
        assert sent == []
        assert again["c"]["response"]["group_gone"] is None

        # Arm 3: the same checkpoint, resumed once that process has ended, reopens it.
        monkeypatch.undo()
        _kill(member)
        sent = _no_signals(monkeypatch)
        ops = await _settle(again)
        assert sent == []
        assert ops["c"]["status"] == "uncertain"
        assert ops["c"]["response"]["group_gone"] is True
        nodes, warnings = _precomplete(ops, retry_failed=True, monkeypatch=monkeypatch)
        assert nodes["n-c"].execution.status is None
        assert warnings == []
    finally:
        monkeypatch.undo()
        _kill(leader, *([member] if member is not None else []))


@pytest.mark.asyncio
async def test_an_uncertain_command_whose_leader_still_runs_is_looked_at_never_signalled(
    monkeypatch,
):
    # Only a command found still `started` has its group ended; once it is recorded
    # uncertain, a later resume only looks, even at a live leader with the recorded start time.
    leader = _orphan(PY, "-c", "import time; time.sleep(60)")
    try:
        group = {"pgid": leader, "pid": leader, "start_time": _start_time(leader)}
        entry = {**_started(group), "status": "uncertain", "response": uncertain_result(30, None)}
        sent = _no_signals(monkeypatch)
        ops = await _settle({"c": entry})
        assert sent == []
        assert ops["c"] == entry
        assert os.getpgid(leader) == leader
    finally:
        monkeypatch.undo()
        _kill(leader)


@pytest.mark.asyncio
async def test_a_started_command_whose_leader_still_runs_has_its_group_ended(monkeypatch):
    leader = _orphan(PY, "-c", "import time; time.sleep(60)")
    try:
        group = {"pgid": leader, "pid": leader, "start_time": _start_time(leader)}
        sent: list[tuple[int, int]] = []
        real = os.killpg

        def killpg(pgid: int, sig: int) -> None:
            if sig != 0:
                sent.append((pgid, sig))
            real(pgid, sig)

        monkeypatch.setattr(os, "killpg", killpg)
        ops = await _settle({"c": _started(group)})
        assert sent[:1] == [(leader, signal.SIGTERM)]
        assert ops["c"]["status"] == "uncertain"
        assert ops["c"]["response"]["group_gone"] is True
        _wait_gone(leader)
    finally:
        monkeypatch.undo()
        _kill(leader)


@pytest.mark.asyncio
async def test_a_started_command_with_no_recorded_group_is_held_and_names_a_fresh_run(
    monkeypatch,
):
    sent = _no_signals(monkeypatch)
    ops = await _settle({"c": _started(None)})
    assert sent == []
    assert ops["c"]["status"] == "uncertain"
    assert ops["c"]["response"]["group_gone"] is None
    nodes, warnings = _precomplete(ops, retry_failed=True, monkeypatch=monkeypatch)
    assert nodes["n-c"].execution.status is not None
    assert len(warnings) == 1
    assert "'c'" in warnings[0] and "no process group was recorded" in warnings[0]
    assert "fresh run" in warnings[0]


@pytest.mark.asyncio
async def test_settling_leaves_agent_nodes_and_ended_commands_alone(monkeypatch):
    sent = _no_signals(monkeypatch)
    ops = {
        "c": {"agent_id": "c", "status": "completed", "response": {"status": "completed"}},
        "d": {"agent_id": "d", "status": "started", "response": None, "execution": 1},
    }
    assert await _settle(ops) == ops
    assert sent == []


@pytest.mark.parametrize("status", ["failed", "timed_out"])
def test_a_failed_or_timed_out_command_is_reopened_by_retry_failed(status, monkeypatch):
    ops = {"c": {"agent_id": "c", "status": status, "response": {"status": status}}}
    nodes, warnings = _precomplete(ops, retry_failed=True, monkeypatch=monkeypatch)
    assert nodes["n-c"].execution.status is None
    assert warnings == []


@pytest.mark.parametrize("status", ["failed", "timed_out", "uncertain"])
def test_a_command_that_did_not_complete_refuses_a_resume_without_retry_failed(status, monkeypatch):
    ops = {"c": {"agent_id": "c", "status": status, "response": uncertain_result(30, True)}}
    with pytest.raises(FlowResumeError, match=rf"recorded \[c\] as {status}\. "):
        _precomplete(ops, retry_failed=False, monkeypatch=monkeypatch)


def test_the_resume_refusal_names_each_node_under_the_status_it_ended_with(monkeypatch):
    ops = {
        "c": {"agent_id": "c", "status": "timed_out", "response": {"status": "timed_out"}},
        "d": {"agent_id": "d", "status": "failed", "response": {"error": "boom"}},
    }
    refusal = r"recorded \[d\] as failed and \[c\] as timed_out\. "
    with pytest.raises(FlowResumeError, match=refusal):
        _precomplete(ops, retry_failed=False, monkeypatch=monkeypatch)


@pytest.mark.asyncio
async def test_record_group_keeps_the_entry_started_and_survives_the_end(tmp_path):
    path = tmp_path / "checkpoint.json"
    writer = CheckpointWriter(path, "s", "p", [], {})
    group = {"pgid": 41, "pid": 41, "start_time": 12.5}
    with pytest.raises(RuntimeError, match="not started"):
        await writer.record_group("c", group)
    assert await writer.started("c") == 1
    await writer.record_group("c", group)
    assert writer.ops["c"]["status"] == "started"
    assert writer.ops["c"]["group"] == group
    assert json.loads(path.read_text())["ops"]["c"]["group"] == group
    await writer.record("c", status="completed", response={"status": "completed"})
    assert writer.ops["c"]["group"] == group
    assert writer.ops["c"]["execution"] == 1
    with pytest.raises(RuntimeError, match="not started"):
        await writer.record_group("c", group)


def test_valid_command_record_takes_what_approval_gives_and_nothing_else():
    record = _record()
    assert record["entry"]["max_deadline_seconds"] is None
    assert valid_command_record(record)
    limited = {"argv": [PY], "network": True, "max_deadline_seconds": 60, "env": {"A": "b"}}
    assert valid_command_record(approve_command([PY], 60, [limited]))
    bad = [
        None,
        {**record, "extra": 1},
        {key: value for key, value in record.items() if key != "sha256"},
        {**record, "argv": [PY, "-c", "1"]},
        {**record, "entry": {**record["entry"], "network": "yes"}},
        {**record, "entry": {"argv": [PY]}},
        {**record, "deadline_seconds": 0},
        {**record, "deadline_seconds": True},
        {**record, "entry": {**record["entry"], "max_deadline_seconds": 10}},
        {**record, "executable": "python"},
        {**record, "sha256": record["sha256"].upper()},
        {**record, "sha256": record["sha256"][:-1]},
    ]
    for candidate in bad:
        assert not valid_command_record(candidate), candidate


def test_a_repair_command_a_copy_of_which_may_still_run_holds_its_loop_with_one_warning(
    monkeypatch,
):
    """H5, H9: --retry-failed leaves an `uncertain` repair as it ended, whatever its group
    shows, keeps what it recorded spawning, and says so once, for its loop."""
    ids = ["F/x/G0/t", "F/x/R1/fix", "F/x/loop"]
    nodes = {f"n-{i}": _Node() for i in range(3)}
    env = SimpleNamespace(
        builder=SimpleNamespace(get_graph=lambda: SimpleNamespace(internal_nodes=nodes))
    )
    loop = {
        "max_attempts": 1,
        "reject_exit_codes": [1],
        "waits": [],
        "phases": [
            {"phase": "G0", "nodes": [ids[0]], "output": ids[0]},
            {"phase": "R1", "nodes": [ids[1]], "output": ids[1], "attempt": 1},
        ],
    }
    plan_result = _PlanResult(
        assignments=[TaskAssignment(task="", assignee=role) for role in ("c", "c", "loop")],
        agent_ids=ids,
        dep_indices=[[], [0], [0, 1]],
        pool=[],
        budget_preambles={},
        node_commands=[_record(), _record(), None],
        node_entries=[None, None, {"scope": "F/x", "loop": loop}],
    )
    dag_state = _DagState(
        node_ids=list(nodes),
        known_nodes=set(nodes),
        deps_by_node={},
        reactive=False,
        spawn_roles=None,
        role_base={},
        worker_models=[],
    )
    held = {**uncertain_result(30, None), "group_gone": None}
    ops = {
        ids[0]: {"agent_id": ids[0], "status": "completed", "response": {"exit_code": 1}},
        ids[1]: {"agent_id": ids[1], "status": "uncertain", "response": held, "execution": 1},
    }
    warnings: list[str] = []
    monkeypatch.setattr(flow_module, "_warn", warnings.append)
    spawned = [{"node_id": "s-1", "parent_id": "n-1", "status": "completed"}]
    kept: list[list[dict]] = []
    monkeypatch.setattr(
        flow_module,
        "_reconstruct_spawned_nodes",
        lambda env, plan, dag, ops, records, **kwargs: kept.append(records),
    )

    _apply_checkpoint_precompletion(
        env,
        plan_result,
        dag_state,
        ops,
        allow_degraded_context=False,
        retry_failed=True,
        checkpoint_spawned=spawned,
    )

    assert nodes["n-1"].execution.response == held, "the repair was reopened"
    # A repair that is not run again keeps the spawns it recorded.
    assert kept == [spawned]
    assert warnings == [
        "--retry-failed does not reopen the repair loop of item 'F/x': a repair of it ended "
        "without completing. A loop that ended so is final and a repair that ended is never "
        "run again; start a fresh run to repair it again."
    ]
