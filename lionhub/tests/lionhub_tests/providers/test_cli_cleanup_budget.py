# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Bounded teardown with fake tasks, witnesses and signal actions only."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lionhub.providers import _cli_subprocess as cli


@pytest.fixture(autouse=True)
def fake_witnesses(offline_cli_teardown, monkeypatch):
    monkeypatch.setattr(cli, "_witnesses_for_spawn", lambda *_: ((4242, 1.0),))


@pytest.fixture
def ready_witnesses(monkeypatch):
    """Identities that are there at once, for a test whose subject is not the thread reading them.

    A busy machine can take longer to start that thread than the budget the test runs under.
    """

    def ready(_proc, _spawned):
        capture = asyncio.get_running_loop().create_future()
        capture.set_result(((4242, 1.0),))
        return capture

    monkeypatch.setattr(cli, "_capture_cli_cleanup_witnesses", ready)


@pytest.mark.asyncio
@pytest.mark.usefixtures("ready_witnesses")
async def test_cutoff_fences_late_group_signal_and_retains_worker(monkeypatch):
    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    actions, workers, gates = [], [], []
    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)

    async def group(_proc, *, spawned, witnesses, signal_gate, **_kwargs):
        workers.append(asyncio.current_task())
        assert spawned.pid == 4242
        assert witnesses == ((4242, 1.0),)
        gate = signal_gate
        gates.append(gate)
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        gate.run(lambda: actions.append("late"), skipped=None)
        return cli._ChildGroupCleanup.CONFIRMED_EMPTY

    def backstop(_proc, witnesses, *, signal_gate):
        assert witnesses == ((4242, 1.0),)
        assert gates == [signal_gate]
        signal_gate.run(lambda: actions.append("backstop"), skipped=None)

    monkeypatch.setattr(cli, "end_child_group", group)
    monkeypatch.setattr(cli, "_end_group_with_evidence", backstop)
    try:
        result = await cli._bounded_cli_cleanup(proc, spawned, grace=0.02)
        assert started.is_set()
        assert result.outcome is cli._ChildGroupCleanup.UNCONFIRMED
        await asyncio.wait_for(cancelled.wait(), 1)
        assert len(workers) == 1 and workers[0] in cli._RETAINED_CLI_TASKS
        release.set()
        await asyncio.wait_for(workers[0], 1)
        await asyncio.sleep(0)
        assert actions == ["backstop"]
        assert workers[0] not in cli._RETAINED_CLI_TASKS
    finally:
        release.set()
        await asyncio.gather(*workers, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("ready_witnesses")
async def test_second_direct_cancel_is_unconfirmed_and_fences_worker(monkeypatch):
    started, release, backstop = asyncio.Event(), asyncio.Event(), []
    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)
    owned = []
    retain = cli._retain_cli_task

    async def group(_proc, **_kwargs):
        started.set()
        await release.wait()
        return cli._ChildGroupCleanup.CONFIRMED_EMPTY

    monkeypatch.setattr(cli, "end_child_group", group)
    monkeypatch.setattr(cli, "_end_group_with_evidence", lambda *a, **k: backstop.append(True))
    monkeypatch.setattr(
        cli, "_retain_cli_task", lambda task, *a, **k: (owned.append(task), retain(task, *a, **k))
    )
    task = asyncio.create_task(cli._bounded_cli_cleanup(proc, spawned, grace=1))
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel("first")
        await asyncio.sleep(0)
        task.cancel("second")
        result = await asyncio.wait_for(task, 1)
        assert result.cancellation.args == ("first",)
        assert result.outcome is cli._ChildGroupCleanup.UNCONFIRMED
        assert backstop == [True] and len(owned) == 1
    finally:
        release.set()
        await asyncio.gather(task, *owned, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("ready_witnesses")
async def test_helpers_cancel_together_and_stuck_helpers_are_owned_once(monkeypatch):
    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)
    release = asyncio.Event()
    cancelled = [asyncio.Event() for _ in range(4)]
    started = [asyncio.Event() for _ in range(4)]
    owned = []
    observed = []
    retain = cli._retain_cli_task
    forget = cli._forget_cli_task

    async def group(_proc, **_kwargs):
        return cli._ChildGroupCleanup.CONFIRMED_EMPTY

    async def helper(index):
        started[index].set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled[index].set()
            await release.wait()
        raise RuntimeError("controlled late failure")

    def record(task, *args, **kwargs):
        owned.append(task)
        retain(task, *args, **kwargs)

    def consume(task):
        observed.append(task)
        forget(task)

    monkeypatch.setattr(cli, "end_child_group", group)
    monkeypatch.setattr(cli, "_retain_cli_task", record)
    monkeypatch.setattr(cli, "_forget_cli_task", consume)
    helpers = [asyncio.create_task(helper(i)) for i in range(4)]
    try:
        await asyncio.gather(*(event.wait() for event in started))
        result = await asyncio.wait_for(
            cli._bounded_cli_cleanup(
                proc, spawned, helpers=tuple((str(i), t) for i, t in enumerate(helpers)), grace=0.02
            ),
            1.5,
        )
        assert result.outcome is cli._ChildGroupCleanup.CONFIRMED_EMPTY
        assert all(event.is_set() for event in cancelled)
        assert set(owned) == set(helpers) and len(owned) == 4
        release.set()
        await asyncio.gather(*helpers, return_exceptions=True)
        await asyncio.sleep(0)
        assert sorted(map(id, observed)) == sorted(map(id, helpers))
        assert not any(t in cli._RETAINED_CLI_TASKS for t in helpers)
    finally:
        release.set()
        await asyncio.gather(*helpers, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("ready_witnesses")
@pytest.mark.parametrize("failure_type", [RuntimeError, asyncio.CancelledError])
async def test_task_factory_failure_uses_backstop_and_owns_helpers(
    monkeypatch, failure_type, reject_next_cli_task
):
    import inspect

    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)
    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    actions, gates, retained, observed = [], [], [], []
    failure = failure_type("factory failure")
    retain, forget = cli._retain_cli_task, cli._forget_cli_task

    async def group(_proc, **_kwargs):
        raise AssertionError("the unscheduled coroutine must never run")

    async def helper():
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        raise RuntimeError("controlled late helper failure")

    def backstop(_proc, witnesses, *, signal_gate):
        assert witnesses == ((4242, 1.0),)
        gates.append(signal_gate)
        signal_gate.run(lambda: actions.append("backstop"), skipped=None)

    def record(task, *args, **kwargs):
        retained.append(task)
        retain(task, *args, **kwargs)

    def consume(task):
        observed.append(task)
        forget(task)

    task = asyncio.create_task(helper())
    await started.wait()
    monkeypatch.setattr(cli, "end_child_group", group)
    monkeypatch.setattr(cli, "_end_group_with_evidence", backstop)
    monkeypatch.setattr(cli, "_retain_cli_task", record)
    monkeypatch.setattr(cli, "_forget_cli_task", consume)
    created = reject_next_cli_task(failure)
    try:
        result = await cli._bounded_cli_cleanup(proc, spawned, helpers=(("stdout", task),))
        assert result.outcome is cli._ChildGroupCleanup.UNCONFIRMED
        assert result.error is failure
        assert result.cancellation is (failure if failure_type is asyncio.CancelledError else None)
        assert len(created) == 1 and inspect.getcoroutinestate(created[0]) == inspect.CORO_CLOSED
        assert actions == ["backstop"] and len(gates) == 1
        gates[0].run(lambda: actions.append("late"), skipped=None)
        assert actions == ["backstop"]
        assert cancelled.is_set() and retained == [task] and task in cli._RETAINED_CLI_TASKS
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        assert observed == [task] and task not in cli._RETAINED_CLI_TASKS
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("ready_witnesses")
async def test_direct_cancellation_after_task_factory_failure_wins(
    monkeypatch, reject_next_cli_task
):
    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)
    helper_started, helper_cancelled, release, begin = (asyncio.Event() for _ in range(4))
    failure = RuntimeError("factory failure")
    signals = []

    async def group(_proc, **_kwargs):
        raise AssertionError("the unscheduled coroutine must never run")

    async def helper():
        helper_started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            helper_cancelled.set()
            await release.wait()

    async def supervise(task):
        await begin.wait()
        reject_next_cli_task(failure)
        return await cli._bounded_cli_cleanup(proc, spawned, helpers=(("stdout", task),))

    task = asyncio.create_task(helper())
    supervisor = asyncio.create_task(supervise(task))
    await helper_started.wait()

    monkeypatch.setattr(cli, "end_child_group", group)
    monkeypatch.setattr(cli, "_end_group_with_evidence", lambda *a, **k: signals.append("backstop"))
    try:
        begin.set()
        await asyncio.wait_for(helper_cancelled.wait(), 1)
        supervisor.cancel("direct during cleanup")
        await asyncio.sleep(0)
        release.set()
        result = await asyncio.wait_for(supervisor, 1)
        assert result.error is failure
        assert result.cancellation.args == ("direct during cleanup",)
        assert result.outcome is cli._ChildGroupCleanup.UNCONFIRMED
        assert signals == ["backstop"]
    finally:
        release.set()
        await asyncio.gather(supervisor, task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True], ids=["unconfirmed", "confirmed"])
async def test_frozen_witness_is_in_result_and_logs_once_without_marker(
    monkeypatch, caplog, confirmed
):
    import logging

    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0, "private-marker-must-not-appear")
    lease = SimpleNamespace(
        slots=[SimpleNamespace(pool="fake")], release=Mock(), mark_cleanup_pending=Mock()
    )
    expected = (
        cli._ChildGroupCleanup.CONFIRMED_EMPTY if confirmed else cli._ChildGroupCleanup.UNCONFIRMED
    )

    async def group(_proc, **_kwargs):
        return expected

    monkeypatch.setattr(cli, "end_child_group", group)
    with caplog.at_level(logging.DEBUG, logger=cli.log.name):
        result = await cli._bounded_cli_cleanup(proc, spawned)
        cli._finish_child_lease(lease, result.outcome, witnesses=result.witnesses)

    assert result.witnesses == ((4242, 1.0),)
    messages = [record.getMessage() for record in caplog.records if record.name == cli.log.name]
    starts = [message for message in messages if "CLI cleanup starting" in message]
    outcomes = [
        message
        for message in messages
        if "CLI cleanup finished" in message
        or "CLI child group cleanup remains unconfirmed" in message
    ]
    assert len(starts) == len(outcomes) == 1
    assert "((4242, 1.0),)" in starts[0] and "((4242, 1.0),)" in outcomes[0]
    assert "private-marker-must-not-appear" not in " ".join(messages)
    # A confirmed end frees the slots; an unconfirmed one keeps them, marked pending cleanup.
    assert lease.release.call_count == (1 if confirmed else 0)
    assert lease.mark_cleanup_pending.call_count == (0 if confirmed else 1)


@pytest.mark.asyncio
async def test_witness_capture_runs_off_the_event_loop(monkeypatch):
    loop_thread = threading.get_ident()
    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)
    seen = {}
    capturing, loop_ran = threading.Event(), threading.Event()

    def capture(_proc, _spawned):
        seen["thread"] = threading.get_ident()
        capturing.set()
        # stands in for a walk over a large process table: over only once the loop has run, which
        # it cannot while a capture holds it
        seen["loop_ran"] = loop_ran.wait(10.0)
        return ((4242, 1.0),)

    async def group(_proc, *, witnesses, **_kwargs):
        seen["witnesses"] = witnesses
        return cli._ChildGroupCleanup.CONFIRMED_EMPTY

    async def tick():
        while not capturing.is_set():
            await asyncio.sleep(0.005)
        loop_ran.set()

    monkeypatch.setattr(cli, "_witnesses_for_spawn", capture)
    monkeypatch.setattr(cli, "end_child_group", group)
    ticker = asyncio.create_task(tick())
    try:
        result = await cli._bounded_cli_cleanup(proc, spawned)
    finally:
        ticker.cancel()
    assert seen["loop_ran"], "the event loop did not run during the witness capture"
    assert seen["thread"] != loop_thread
    assert seen["witnesses"] == result.witnesses == ((4242, 1.0),)
    assert result.outcome is cli._ChildGroupCleanup.CONFIRMED_EMPTY


@pytest.mark.asyncio
async def test_witness_capture_past_its_budget_fails_closed(monkeypatch):
    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)
    release, walk_over = threading.Event(), threading.Event()
    seen = {}

    def capture(_proc, _spawned):
        release.wait(10)
        walk_over.set()
        return ((4242, 1.0),)

    async def group(_proc, *, witnesses, **_kwargs):
        seen["witnesses"] = witnesses
        return cli._ChildGroupCleanup.CONFIRMED_EMPTY

    monkeypatch.setattr(cli, "_witnesses_for_spawn", capture)
    monkeypatch.setattr(cli, "end_child_group", group)
    try:
        result = await cli._bounded_cli_cleanup(proc, spawned, grace=0.05)
        assert not walk_over.is_set(), "the cleanup waited for the walk"
    finally:
        release.set()
    assert result.witnesses == () and seen["witnesses"] == ()
    assert result.error is None and result.cancellation is None
    assert result.outcome is cli._ChildGroupCleanup.UNCONFIRMED


@pytest.mark.asyncio
async def test_witness_capture_is_independent_of_the_default_executor(monkeypatch):
    loop = asyncio.get_running_loop()
    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)
    occupied, release = asyncio.Event(), threading.Event()
    received = []

    def hold_default_worker():
        loop.call_soon_threadsafe(occupied.set)
        return release.wait(15)

    async def group(_proc, *, witnesses, **_kwargs):
        received.append(witnesses)
        return cli._ChildGroupCleanup.CONFIRMED_EMPTY

    monkeypatch.setattr(cli, "end_child_group", group)
    with ThreadPoolExecutor(max_workers=1) as default, monkeypatch.context() as patch:
        patch.setattr(loop, "_default_executor", default)
        blocker = loop.run_in_executor(None, hold_default_worker)
        try:
            await asyncio.wait_for(occupied.wait(), 5)
            result = await asyncio.wait_for(cli._bounded_cli_cleanup(proc, spawned, grace=1), 10)
            assert not blocker.done()
            assert received == [((4242, 1.0),)]
            assert result.witnesses == ((4242, 1.0),)
            assert result.outcome is cli._ChildGroupCleanup.CONFIRMED_EMPTY
        finally:
            release.set()
            assert await asyncio.wait_for(blocker, 5)


@pytest.mark.asyncio
async def test_missing_witness_deadline_keeps_lease_and_reserves_group_cleanup(monkeypatch, caplog):
    loop = asyncio.get_running_loop()
    # The cleanup budget adds grace to the start time and subtracts it again. A
    # whole-second start keeps that arithmetic exact, so the waits it computes
    # compare equal to multiples of grace.
    clock = float(int(loop.time()))
    grace = 1.0
    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)
    started = asyncio.Event()
    release = threading.Event()
    deadlines, captures, received, released = [], [], [], []
    lease = SimpleNamespace(
        slots=[SimpleNamespace(pool="fixture")],
        release=lambda: released.append(1),
        mark_cleanup_pending=Mock(),
    )

    def capture(_proc, _spawned):
        loop.call_soon_threadsafe(started.set)
        release.wait(10)
        return ((4242, 1.0),)

    async def group(_proc, *, witnesses, **_kwargs):
        received.append(witnesses)
        return cli._ChildGroupCleanup.CONFIRMED_EMPTY

    class _DeadlineWait:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def wait(self, tasks, *, timeout):
            nonlocal clock
            deadlines.append(timeout)
            if len(deadlines) == 1:
                captures.extend(tasks)
                await started.wait()
                clock += timeout
                return set(), tasks
            return await asyncio.wait(tasks)

    monkeypatch.setattr(cli, "_witnesses_for_spawn", capture)
    monkeypatch.setattr(cli, "end_child_group", group)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(loop, "time", lambda: clock)
            patch.setattr(cli, "asyncio", _DeadlineWait())
            result = await cli._bounded_cli_cleanup(proc, spawned, grace=grace)
        [capture_future] = captures
        assert not capture_future.done()
        assert received == [()]
        assert result.witnesses == ()
        assert cli._finish_bounded_lease(lease, result) is cli._ChildGroupCleanup.UNCONFIRMED
        assert not released
        lease.mark_cleanup_pending.assert_called_once_with()
        assert "CLI cleanup witness capture exceeded its budget" in caplog.text
        assert "its subagent slots stay held until this process exits" in caplog.text
        assert deadlines == [2 * grace, grace]
    finally:
        release.set()
        for capture_future in captures:
            await asyncio.wait_for(asyncio.shield(capture_future), 5)


@pytest.mark.asyncio
async def test_direct_cancel_during_capture_is_recorded_and_witnesses_are_kept(monkeypatch):
    loop = asyncio.get_running_loop()
    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)
    in_capture, release = asyncio.Event(), threading.Event()

    def capture(_proc, _spawned):
        loop.call_soon_threadsafe(in_capture.set)
        release.wait(10)
        return ((4242, 1.0),)

    async def group(_proc, *, witnesses, **_kwargs):
        assert witnesses == ((4242, 1.0),)
        return cli._ChildGroupCleanup.CONFIRMED_EMPTY

    monkeypatch.setattr(cli, "_witnesses_for_spawn", capture)
    monkeypatch.setattr(cli, "end_child_group", group)
    task = asyncio.create_task(cli._bounded_cli_cleanup(proc, spawned))
    try:
        await asyncio.wait_for(in_capture.wait(), 10)
        task.cancel("direct")
        await asyncio.sleep(0)
        release.set()
        result = await asyncio.wait_for(task, 10)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert result.error is None
    assert result.cancellation.args == ("direct",)
    assert result.witnesses == ((4242, 1.0),)
    assert result.outcome is cli._ChildGroupCleanup.CONFIRMED_EMPTY


@pytest.mark.asyncio
async def test_second_direct_cancel_during_capture_is_unconfirmed(monkeypatch):
    loop = asyncio.get_running_loop()
    proc = SimpleNamespace(pid=4242)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)
    in_capture, release = asyncio.Event(), threading.Event()
    backstop, owned = [], []
    retain = cli._retain_cli_task

    def capture(_proc, _spawned):
        loop.call_soon_threadsafe(in_capture.set)
        release.wait(10)
        return ((4242, 1.0),)

    async def group(_proc, **_kwargs):
        return cli._ChildGroupCleanup.CONFIRMED_EMPTY

    def record_backstop(_proc, witnesses, **_kwargs):
        backstop.append(witnesses)

    def record_retain(task, *args, **kwargs):
        owned.append(task)
        retain(task, *args, **kwargs)

    monkeypatch.setattr(cli, "_witnesses_for_spawn", capture)
    monkeypatch.setattr(cli, "end_child_group", group)
    monkeypatch.setattr(cli, "_end_group_with_evidence", record_backstop)
    monkeypatch.setattr(cli, "_retain_cli_task", record_retain)
    task = asyncio.create_task(cli._bounded_cli_cleanup(proc, spawned))
    try:
        await asyncio.wait_for(in_capture.wait(), 10)
        task.cancel("first")
        await asyncio.sleep(0)
        task.cancel("second")
        result = await asyncio.wait_for(task, 5)
    finally:
        release.set()
        await asyncio.gather(task, *owned, return_exceptions=True)
    assert result.cancellation.args == ("first",)
    assert result.witnesses == () and backstop == [()]
    assert result.outcome is cli._ChildGroupCleanup.UNCONFIRMED
