# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The in-memory Run repository mints IDs and leaves every status write to its lifecycle."""

import re

import anyio
import pytest

from lionagi._runs.lifecycle import RunLifecycle
from lionagi._runs.memory import InMemoryRunRepository
from lionagi._runs.records import RunCreate, RunTerminalOutcome, RunTransition
from lionagi._runs.repository import RunRepository, RunTransitionRefusedError

pytestmark = pytest.mark.anyio


def _end(run_id, status="completed"):
    acceptance = "accepted" if status == "completed" else "rejected"
    return RunTerminalOutcome(
        run_id=run_id, status=status, acceptance=acceptance, quality="full", reason_code=status
    )


class _CountingLifecycle(RunLifecycle):
    def __init__(self):
        super().__init__()
        self.calls: list[str] = []

    def initialize(self, **kwargs):
        self.calls.append("initialize")
        return super().initialize(**kwargs)

    def transition(self, command):
        self.calls.append("transition")
        return super().transition(command)

    def terminalize(self, outcome):
        self.calls.append("terminalize")
        return super().terminalize(outcome)


async def test_it_is_a_run_repository_that_claims_no_durability():
    repository: RunRepository = InMemoryRunRepository()
    assert repository.durable is False


async def test_create_mints_a_fresh_opaque_id_per_run():
    repository = InMemoryRunRepository()
    first = await repository.create(RunCreate(invocation_id="i1"))
    second = await repository.create(RunCreate(invocation_id="i1"))
    assert first.run_id != second.run_id
    assert all(re.fullmatch(r"[0-9a-f]{32}", r.run_id) for r in (first, second))
    assert (first.status, first.invocation_id) == ("preparing", "i1")
    assert await repository.get(first.run_id) is first
    assert await repository.get("unknown") is None


async def test_create_takes_a_run_create():
    with pytest.raises(TypeError, match="RunCreate"):
        await InMemoryRunRepository().create({"invocation_id": "i1"})  # type: ignore[arg-type]


async def test_each_call_reaches_the_lifecycle_once():
    lifecycle = _CountingLifecycle()
    repository = InMemoryRunRepository(lifecycle=lifecycle)
    record = await repository.create(RunCreate(invocation_id="i1"))
    await repository.transition(RunTransition(run_id=record.run_id, to_status="queued"))
    with pytest.raises(RunTransitionRefusedError):
        await repository.transition(RunTransition(run_id=record.run_id, to_status="paused"))
    await repository.finalize(_end(record.run_id))
    with pytest.raises(RunTransitionRefusedError):
        await repository.finalize(_end(record.run_id, "failed"))
    assert lifecycle.calls == [
        "initialize",
        "transition",
        "transition",
        "terminalize",
        "terminalize",
    ]


async def test_a_refused_command_reports_the_run_as_it_stands():
    repository = InMemoryRunRepository()
    record = await repository.create(RunCreate(invocation_id="i1"))
    with pytest.raises(RunTransitionRefusedError) as refused:
        await repository.transition(RunTransition(run_id=record.run_id, to_status="running"))
    assert refused.value.outcome.result == "rejected"
    assert refused.value.outcome.record is record
    assert refused.value.status_code == 409
    assert refused.value.details == {
        "run_id": record.run_id,
        "result": "rejected",
        "status": "preparing",
    }
    assert await repository.get(record.run_id) is record


async def test_racing_tasks_leave_exactly_one_terminal_outcome():
    repository = InMemoryRunRepository()
    record = await repository.create(RunCreate(invocation_id="i1"))
    statuses = [("completed", "failed", "cancelled", "timed_out")[i % 4] for i in range(20)]
    won, lost = [], []

    async def end(status):
        await anyio.sleep(0)
        try:
            won.append(await repository.finalize(_end(record.run_id, status)))
        except RunTransitionRefusedError as refused:
            lost.append(refused.outcome)

    async with anyio.create_task_group() as group:
        for status in statuses:
            group.start_soon(end, status)
    assert len(won) == 1
    assert len(lost) == len(statuses) - 1
    assert all(o.result == "conflict" and o.record is won[0] for o in lost)
    assert await repository.get(record.run_id) is won[0]
