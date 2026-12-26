# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Bounded fake-child cleanup for declared-secret lookups."""

from __future__ import annotations

import asyncio
import logging
import sys

import anyio
import pytest

from lionagi.service.accounts import _secret_resolution as secret_lookup

pytestmark = pytest.mark.asyncio

_SECRET = "secret-lookup-output-never-log-this"
_NAME = "LOOKUP_TOKEN"
# how long a case waits for the lookup to reach the point it acts at: a loaded machine may be slow to
# get there, and only what follows is under test
_REACHED = 10.0
_LOOKUP = secret_lookup.ResolvedSecretLookup(
    ("sensitive_lookup_program", "{name}", "private-argv-sentinel"), (_NAME,)
)


class _Pipe:
    def __init__(self, *, closed=False):
        self.closed = closed
        self.close_calls = 0

    def is_closing(self):
        return self.closed

    def close(self):
        self.close_calls += 1
        self.closed = True


class _Transport:
    def __init__(self, pipe):
        self.pipe = pipe

    def get_pipe_transport(self, fd):
        assert fd == 1
        return self.pipe


class _Reader:
    def __init__(self, proc, *, stall, overflow):
        self.proc = proc
        self.stall = stall
        self.overflow = overflow
        self.before_kill_reads = 0
        self.drain_started = asyncio.Event()
        self.drain_release = asyncio.Event()
        self.drain_finished = asyncio.Event()
        self.drain_tasks = []

    async def read(self, size):
        if not self.proc.killed.is_set():
            self.before_kill_reads += 1
            self.proc.active_started.set()
            if self.proc.initial_failure:
                raise OSError(_SECRET)
            if self.overflow:
                return _SECRET.encode()[:size]
            await asyncio.Event().wait()
            raise AssertionError("the initial read must be cancelled")

        self.proc.events.append("drain")
        self.drain_tasks.append(asyncio.current_task())
        self.drain_started.set()
        try:
            if self.proc.fail_on == "drain":
                await self.proc.wait_started.wait()
                if self.proc.hold_failure:
                    await self.proc.failure_release.wait()
                raise self.proc.failure
            if self.proc.fail_on == "drain-after-wait":
                await self.proc.wait_finished.wait()
                raise self.proc.failure
            if self.proc.rendezvous:
                await self.proc.wait_started.wait()
            if self.stall:
                await self.drain_release.wait()
            return b""
        finally:
            self.drain_finished.set()


class _Child:
    def __init__(
        self,
        *,
        stall_read,
        stall_wait,
        overflow=False,
        pipe_kind="open",
        rendezvous=False,
        fail_on=None,
        hold_failure=False,
        initial_failure=False,
    ):
        self.pid = None
        self.returncode = None
        self.killed = asyncio.Event()
        self.active_started = asyncio.Event()
        self.events = []
        self.stdout = _Reader(self, stall=stall_read, overflow=overflow)
        self.stall_wait = stall_wait
        self.rendezvous = rendezvous
        self.fail_on = fail_on
        self.initial_failure = initial_failure
        self.hold_failure = hold_failure
        self.failure_release = asyncio.Event()
        self.failure = OSError(_SECRET)
        self.wait_started = asyncio.Event()
        self.wait_release = asyncio.Event()
        self.wait_finished = asyncio.Event()
        self.wait_tasks = []
        self.pipe = _Pipe(closed=pipe_kind == "closed")
        if pipe_kind != "missing-transport":
            self._transport = _Transport(None if pipe_kind == "missing-pipe" else self.pipe)

    async def communicate(self):
        self.active_started.set()
        await asyncio.Event().wait()
        raise AssertionError("the initial communicate must be cancelled")

    async def wait(self):
        assert self.killed.is_set(), "the child must be killed before waiting for cleanup"
        self.events.append("wait")
        self.wait_tasks.append(asyncio.current_task())
        self.wait_started.set()
        try:
            if self.fail_on == "wait":
                await self.stdout.drain_started.wait()
                if self.hold_failure:
                    await self.failure_release.wait()
                raise self.failure
            if self.rendezvous:
                await self.stdout.drain_started.wait()
            if self.stall_wait:
                await self.wait_release.wait()
            return -9
        finally:
            self.wait_finished.set()


@pytest.fixture
def install_fake(monkeypatch):
    monkeypatch.setattr(secret_lookup, "_LOOKUP_TIMEOUT_SECONDS", 0.01)
    # The constant is absent on the old implementation, so these tests still
    # exercise its observable unbounded wait when run as a red baseline.
    monkeypatch.setattr(secret_lookup, "_REAP_TIMEOUT_SECONDS", 0.03, raising=False)
    monkeypatch.setattr(
        secret_lookup, "prepare_process_group_env", lambda env=None: ({"VISIBLE": "yes"}, "mark")
    )

    def install(proc):
        if proc.stdout.overflow or proc.initial_failure:
            # the read itself ends these: a loaded machine must not reach the deadline first
            monkeypatch.setattr(secret_lookup, "_LOOKUP_TIMEOUT_SECONDS", _REACHED)

        async def spawn(*args, **kwargs):
            # No leader start time, as when the child cannot be bound to the spawn.
            return proc, None

        async def terminate(child, **kwargs):
            assert child is proc
            assert kwargs["grace"] is None
            proc.events.append("kill")
            proc.killed.set()

        monkeypatch.setattr(secret_lookup, "_spawn_in_group", spawn)
        monkeypatch.setattr(secret_lookup, "aterminate_process_group", terminate)
        return proc

    return install


async def _lookup(path, proc):
    if path == "ordinary":
        return await secret_lookup._run_lookup(_LOOKUP, _NAME)
    return await secret_lookup.lookup_one_name(_LOOKUP, _NAME, env={"VISIBLE": "yes"}, max_bytes=4)


def _assert_finished(proc):
    assert proc.events[0] == "kill"
    assert proc.wait_tasks
    assert proc.stdout.drain_tasks
    assert all(task.done() for task in proc.wait_tasks)
    assert all(task.done() for task in proc.stdout.drain_tasks)
    assert proc.wait_finished.is_set()
    assert proc.stdout.drain_finished.is_set()


async def test_cleanup_reap_budget_is_two_seconds():
    assert secret_lookup._REAP_TIMEOUT_SECONDS == 2.0


@pytest.mark.parametrize(
    ("path", "overflow", "stall_read", "stall_wait", "failure"),
    [
        ("ordinary", False, False, True, None),
        ("ordinary", False, True, False, None),
        ("strict", False, False, True, "timeout"),
        ("strict", False, True, False, "timeout"),
        ("strict", True, False, True, "too_long"),
        ("strict", True, True, False, "too_long"),
        ("strict", True, True, True, "too_long"),
    ],
)
async def test_cleanup_bounds_wait_and_drain_and_closes_pipe(
    install_fake, monkeypatch, caplog, path, overflow, stall_read, stall_wait, failure
):
    proc = install_fake(_Child(stall_read=stall_read, stall_wait=stall_wait, overflow=overflow))
    caplog.set_level(logging.DEBUG, logger=secret_lookup.logger.name)
    reap_timeouts = []

    class _ReapWait:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def wait(self, tasks, *, timeout, return_when):
            if len(tasks) == 2 and return_when == asyncio.FIRST_EXCEPTION:
                # Give both reap tasks their full deadline even if the runner
                # pauses before one of them reaches its wait point.
                await proc.wait_started.wait()
                await proc.stdout.drain_started.wait()
                reap_timeouts.append(
                    (timeout, tasks == {*proc.wait_tasks, *proc.stdout.drain_tasks})
                )
            return await asyncio.wait(tasks, timeout=timeout, return_when=return_when)

    monkeypatch.setattr(secret_lookup, "asyncio", _ReapWait())
    lookup = asyncio.create_task(_lookup(path, proc))
    try:
        done, _ = await asyncio.wait({lookup}, timeout=10.0)
        assert lookup in done, "lookup did not settle after the reap deadline"
        result = lookup.result()
    finally:
        proc.wait_release.set()
        proc.stdout.drain_release.set()
        if not lookup.done():
            lookup.cancel()
            await asyncio.gather(lookup, return_exceptions=True)

    # The reap wait went through the gate once, over the two reap tasks, with the
    # configured reap timeout; the 10 s guard above does not bound the budget.
    assert reap_timeouts == [(secret_lookup._REAP_TIMEOUT_SECONDS, True)]
    if path == "ordinary":
        assert result is None
    else:
        assert result.value is None
        assert result.failure == failure
    _assert_finished(proc)
    assert proc.pipe.close_calls == 1
    reap_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage() == "secret lookup cleanup exceeded its reap timeout"
    ]
    assert reap_warnings == ["secret lookup cleanup exceeded its reap timeout"]
    assert _NAME not in reap_warnings[0]
    assert _LOOKUP.argv[0] not in reap_warnings[0]
    assert _LOOKUP.argv[2] not in reap_warnings[0]
    assert _SECRET not in caplog.text
    assert "VISIBLE" not in caplog.text


@pytest.mark.parametrize("pipe_kind", ["missing-transport", "missing-pipe", "closed"])
async def test_missing_or_closed_stdout_transport_is_safe(install_fake, caplog, pipe_kind):
    proc = install_fake(
        _Child(stall_read=True, stall_wait=False, overflow=True, pipe_kind=pipe_kind)
    )
    caplog.set_level(logging.DEBUG, logger=secret_lookup.logger.name)

    result = await asyncio.wait_for(_lookup("strict", proc), timeout=0.75)

    assert (result.value, result.failure) == (None, "too_long")
    _assert_finished(proc)
    assert proc.pipe.close_calls == 0
    assert any(record.levelno == logging.DEBUG for record in caplog.records)
    assert _SECRET not in caplog.text


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_cleanup_that_finishes_does_not_close_stdout(install_fake, path):
    proc = install_fake(_Child(stall_read=False, stall_wait=False, overflow=path == "strict"))

    result = await asyncio.wait_for(_lookup(path, proc), timeout=0.75)

    if path == "ordinary":
        assert result is None
    else:
        assert (result.value, result.failure) == (None, "too_long")
    _assert_finished(proc)
    assert proc.pipe.close_calls == 0


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_wait_and_drain_run_concurrently_without_cleanup_timeout(install_fake, caplog, path):
    proc = install_fake(
        _Child(
            stall_read=False,
            stall_wait=False,
            overflow=path == "strict",
            rendezvous=True,
        )
    )
    caplog.set_level(logging.WARNING, logger=secret_lookup.logger.name)

    result = await asyncio.wait_for(_lookup(path, proc), timeout=0.75)

    if path == "ordinary":
        assert result is None
        assert [record.getMessage() for record in caplog.records] == [
            "secret lookup sensitive_lookup_program for LOOKUP_TOKEN timed out"
        ]
    else:
        assert (result.value, result.failure) == (None, "too_long")
        assert not caplog.records
    _assert_finished(proc)
    assert proc.pipe.close_calls == 0


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_cancellation_during_lookup_kills_child_and_propagates(install_fake, path):
    proc = install_fake(_Child(stall_read=False, stall_wait=False))
    task = asyncio.create_task(_lookup(path, proc))
    await asyncio.wait_for(proc.active_started.wait(), timeout=_REACHED)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=0.75)
    _assert_finished(proc)
    assert proc.pipe.close_calls == 0


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_first_cancellation_survives_another_cancel_during_cleanup(
    install_fake, monkeypatch, path
):
    monkeypatch.setattr(secret_lookup, "_LOOKUP_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(secret_lookup, "_REAP_TIMEOUT_SECONDS", 0.2)
    proc = install_fake(_Child(stall_read=True, stall_wait=True))
    existing_tasks = asyncio.all_tasks()
    entered, returned = [], []
    real_await_cleanup = secret_lookup._await_cleanup

    async def capture_cleanup(operation):
        entered.append(sys.exc_info()[1])
        await real_await_cleanup(operation)

    async def capture_cancellation():
        try:
            await _lookup(path, proc)
        except asyncio.CancelledError as exc:
            returned.append(exc)
            raise

    monkeypatch.setattr(secret_lookup, "_await_cleanup", capture_cleanup)
    task = asyncio.create_task(capture_cancellation())
    await asyncio.wait_for(proc.active_started.wait(), timeout=_REACHED)
    task.cancel("first")
    await asyncio.wait_for(proc.killed.wait(), timeout=_REACHED)
    await asyncio.wait_for(proc.stdout.drain_started.wait(), timeout=_REACHED)
    await asyncio.wait_for(proc.wait_started.wait(), timeout=_REACHED)
    task.cancel("second")

    done, _ = await asyncio.wait({task}, timeout=1.5)
    assert task in done
    with pytest.raises(asyncio.CancelledError):
        task.result()

    # Python 3.10's wait_for may strip the first task.cancel() message before
    # lookup catches it; preserve the actual cancellation it received.
    assert len(entered) == len(returned) == 1
    assert isinstance(entered[0], asyncio.CancelledError)
    assert returned[0] is entered[0]
    _assert_finished(proc)
    assert proc.pipe.close_calls == 1
    assert not {
        pending
        for pending in asyncio.all_tasks()
        if pending not in existing_tasks and not pending.done()
    }


@pytest.mark.parametrize("path", ["ordinary", "strict"])
@pytest.mark.parametrize("fail_on", ["drain", "wait"])
async def test_active_cancellation_survives_cleanup_failure_without_leaking_tasks(
    install_fake, monkeypatch, caplog, path, fail_on
):
    monkeypatch.setattr(secret_lookup, "_REAP_TIMEOUT_SECONDS", 0.5)
    proc = install_fake(
        _Child(stall_read=fail_on == "wait", stall_wait=fail_on == "drain", fail_on=fail_on)
    )
    caplog.set_level(logging.DEBUG, logger=secret_lookup.logger.name)
    existing_tasks = asyncio.all_tasks()
    task = asyncio.create_task(_lookup(path, proc))
    await asyncio.wait_for(proc.active_started.wait(), timeout=10.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10.0)

    _assert_finished(proc)
    assert proc.pipe.close_calls == 1
    assert _SECRET not in caplog.text
    assert not {
        task for task in asyncio.all_tasks() if task not in existing_tasks and not task.done()
    }


@pytest.mark.parametrize("path", ["ordinary", "strict"])
@pytest.mark.parametrize("fail_on", ["drain", "wait"])
async def test_cancellation_during_cleanup_survives_later_cleanup_failure(
    install_fake, monkeypatch, caplog, path, fail_on
):
    monkeypatch.setattr(secret_lookup, "_REAP_TIMEOUT_SECONDS", 0.5)
    proc = install_fake(
        _Child(
            stall_read=fail_on == "wait",
            stall_wait=fail_on == "drain",
            overflow=path == "strict",
            fail_on=fail_on,
            hold_failure=True,
        )
    )
    caplog.set_level(logging.DEBUG, logger=secret_lookup.logger.name)
    # The first three waits bound events that follow within a few event-loop turns; the
    # last bounds the cancelled lookup, whose cleanup ends through the injected failure
    # rather than its reap budget. The bound is generous so that a stalled loop (a loaded
    # machine) does not become a TimeoutError, while a cleanup that never finishes still
    # fails once it expires. test_cleanup_bounds_wait_and_drain_and_closes_pipe checks the
    # reap budget itself.
    bound = 10.0
    existing_tasks = asyncio.all_tasks()
    task = asyncio.create_task(_lookup(path, proc))
    await asyncio.wait_for(proc.killed.wait(), timeout=bound)
    await asyncio.wait_for(proc.stdout.drain_started.wait(), timeout=bound)
    await asyncio.wait_for(proc.wait_started.wait(), timeout=bound)
    task.cancel()
    await asyncio.sleep(0)
    proc.failure_release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=bound)

    _assert_finished(proc)
    assert proc.pipe.close_calls == 1
    assert _SECRET not in caplog.text
    assert not {
        pending
        for pending in asyncio.all_tasks()
        if pending not in existing_tasks and not pending.done()
    }


@pytest.mark.parametrize(
    ("path", "outcome"),
    [
        ("ordinary", "timeout"),
        ("strict", "timeout"),
        ("strict", "too_long"),
        ("strict", "failed_to_run"),
    ],
)
@pytest.mark.parametrize("fail_on", ["drain", "wait"])
async def test_cleanup_failure_returns_lookup_outcome_and_finalizes_sibling(
    install_fake, monkeypatch, caplog, path, outcome, fail_on
):
    monkeypatch.setattr(secret_lookup, "_REAP_TIMEOUT_SECONDS", 0.5)
    proc = install_fake(
        _Child(
            stall_read=fail_on == "wait",
            stall_wait=fail_on == "drain",
            overflow=outcome == "too_long",
            fail_on=fail_on,
            initial_failure=outcome == "failed_to_run",
        )
    )
    caplog.set_level(logging.DEBUG, logger=secret_lookup.logger.name)
    existing_tasks = asyncio.all_tasks()

    result = await asyncio.wait_for(_lookup(path, proc), timeout=1.5)
    if path == "ordinary":
        assert result is None
    else:
        assert (result.value, result.failure) == (None, outcome)
    _assert_finished(proc)
    assert proc.pipe.close_calls == 1
    assert _SECRET not in caplog.text
    cleanup_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage() == "secret lookup cleanup failed"
    ]
    assert cleanup_warnings == ["secret lookup cleanup failed"]
    assert _NAME not in cleanup_warnings[0]
    assert _LOOKUP.argv[0] not in cleanup_warnings[0]
    assert _LOOKUP.argv[2] not in cleanup_warnings[0]
    assert not {
        task for task in asyncio.all_tasks() if task not in existing_tasks and not task.done()
    }


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_drain_failure_after_wait_finishes_closes_stdout(
    install_fake, monkeypatch, caplog, path
):
    monkeypatch.setattr(secret_lookup, "_REAP_TIMEOUT_SECONDS", 0.5)
    proc = install_fake(
        _Child(
            stall_read=False,
            stall_wait=False,
            overflow=path == "strict",
            fail_on="drain-after-wait",
        )
    )
    caplog.set_level(logging.DEBUG, logger=secret_lookup.logger.name)
    existing_tasks = asyncio.all_tasks()

    result = await asyncio.wait_for(_lookup(path, proc), timeout=1.5)
    if path == "ordinary":
        assert result is None
    else:
        assert (result.value, result.failure) == (None, "too_long")
    _assert_finished(proc)
    assert proc.pipe.close_calls == 1
    assert _SECRET not in caplog.text
    assert not {
        task for task in asyncio.all_tasks() if task not in existing_tasks and not task.done()
    }


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_cancellation_before_kill_finishes_cleanup_and_propagates(
    install_fake, monkeypatch, path
):
    proc = install_fake(_Child(stall_read=False, stall_wait=False))
    cleanup_name = "_terminate_draining"
    real_cleanup = getattr(secret_lookup, cleanup_name)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_cleanup(child, leader_created, group_marker):
        started.set()
        await release.wait()
        await real_cleanup(child, leader_created, group_marker)

    monkeypatch.setattr(secret_lookup, cleanup_name, delayed_cleanup)
    task = asyncio.create_task(_lookup(path, proc))
    await asyncio.wait_for(started.wait(), timeout=_REACHED)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=0.75)
    _assert_finished(proc)


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_direct_cancellation_during_cleanup_is_propagated_after_finalization(
    install_fake, path
):
    proc = install_fake(_Child(stall_read=True, stall_wait=True, overflow=path == "strict"))
    task = asyncio.create_task(_lookup(path, proc))
    await asyncio.wait_for(proc.killed.wait(), timeout=_REACHED)
    await asyncio.wait_for(proc.wait_started.wait(), timeout=_REACHED)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=0.75)
    _assert_finished(proc)
    assert proc.pipe.close_calls == 1


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_repeated_direct_cancellation_does_not_abandon_cleanup(
    install_fake, monkeypatch, path
):
    monkeypatch.setattr(secret_lookup, "_REAP_TIMEOUT_SECONDS", 0.15, raising=False)
    proc = install_fake(_Child(stall_read=True, stall_wait=True, overflow=path == "strict"))
    task = asyncio.create_task(_lookup(path, proc))
    await asyncio.wait_for(proc.killed.wait(), timeout=_REACHED)
    await asyncio.wait_for(proc.wait_started.wait(), timeout=_REACHED)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=0.75)
    _assert_finished(proc)
    assert proc.pipe.close_calls == 1


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_anyio_cancellation_during_cleanup_reaches_caller(install_fake, path):
    proc = install_fake(_Child(stall_read=True, stall_wait=True, overflow=path == "strict"))
    scopes = []
    cancellation_seen = []

    async def caller():
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            try:
                await _lookup(path, proc)
            except asyncio.CancelledError:
                cancellation_seen.append(True)
                raise

    task = asyncio.create_task(caller())
    await asyncio.wait_for(proc.killed.wait(), timeout=_REACHED)
    await asyncio.wait_for(proc.wait_started.wait(), timeout=_REACHED)
    scopes[0].cancel()
    await asyncio.wait_for(task, timeout=0.75)
    assert cancellation_seen == [True]
    _assert_finished(proc)
    assert proc.pipe.close_calls == 1


def _install_raising_terminate(monkeypatch, proc):
    """Make the group terminate fail after it has killed the child, as the real one can."""

    async def terminate(child, **kwargs):
        assert child is proc
        proc.events.append("kill")
        proc.killed.set()
        raise OSError(_SECRET)

    monkeypatch.setattr(secret_lookup, "aterminate_process_group", terminate)


async def test_run_failure_with_a_live_child_kills_and_reaps_it(install_fake, caplog):
    proc = install_fake(_Child(stall_read=False, stall_wait=False))

    async def broken_communicate():
        raise OSError(_SECRET)

    proc.communicate = broken_communicate
    caplog.set_level(logging.DEBUG, logger=secret_lookup.logger.name)
    existing_tasks = asyncio.all_tasks()

    result = await asyncio.wait_for(secret_lookup._run_lookup(_LOOKUP, _NAME), timeout=10.0)

    assert result is None
    assert proc.killed.is_set()
    _assert_finished(proc)
    assert proc.pipe.close_calls == 0
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == secret_lookup.logger.name and record.levelno >= logging.WARNING
    ]
    assert warnings == [
        "secret lookup sensitive_lookup_program for LOOKUP_TOKEN failed to run (OSError)"
    ]
    assert _SECRET not in caplog.text
    assert _LOOKUP.argv[2] not in caplog.text
    assert not {
        task for task in asyncio.all_tasks() if task not in existing_tasks and not task.done()
    }


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_terminate_failure_still_drains_waits_and_closes_stdout(
    install_fake, monkeypatch, caplog, path
):
    proc = install_fake(_Child(stall_read=False, stall_wait=False))
    _install_raising_terminate(monkeypatch, proc)
    caplog.set_level(logging.DEBUG, logger=secret_lookup.logger.name)
    existing_tasks = asyncio.all_tasks()

    result = await asyncio.wait_for(_lookup(path, proc), timeout=10.0)

    if path == "ordinary":
        assert result is None
    else:
        assert (result.value, result.failure) == (None, "timeout")
    _assert_finished(proc)
    assert proc.pipe.close_calls == 1
    cleanup_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage() == "secret lookup cleanup failed"
    ]
    assert cleanup_warnings == ["secret lookup cleanup failed"]
    assert _SECRET not in caplog.text
    assert _LOOKUP.argv[2] not in caplog.text
    assert not {
        task for task in asyncio.all_tasks() if task not in existing_tasks and not task.done()
    }


class _CleanupFailure(RuntimeError):
    """Stands for any error a cleanup can raise."""


def _warnings(caplog):
    return [
        record
        for record in caplog.records
        if record.name == secret_lookup.logger.name and record.levelno >= logging.WARNING
    ]


async def test_cleanup_failing_after_the_caller_was_cancelled_is_logged_by_type_only(caplog):
    started, release = asyncio.Event(), asyncio.Event()

    async def failing_cleanup():
        started.set()
        await release.wait()
        raise _CleanupFailure(_SECRET)

    caplog.set_level(logging.DEBUG, logger=secret_lookup.logger.name)
    caller = asyncio.ensure_future(secret_lookup._await_cleanup(failing_cleanup()))
    await asyncio.wait_for(started.wait(), timeout=5.0)
    caller.cancel()
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(caller, timeout=5.0)

    records = _warnings(caplog)
    assert len(records) == 1
    assert "_CleanupFailure" in records[0].getMessage()
    assert _SECRET not in records[0].getMessage()
    assert _SECRET not in caplog.text
    assert not records[0].exc_info


@pytest.mark.parametrize("path", ["ordinary", "strict"])
async def test_lookup_cancelled_during_a_failing_cleanup_logs_the_failure_once_by_type(
    install_fake, monkeypatch, caplog, path
):
    monkeypatch.setattr(secret_lookup, "_REAP_TIMEOUT_SECONDS", 0.5)
    proc = install_fake(
        _Child(
            stall_read=True,
            stall_wait=False,
            overflow=path == "strict",
            fail_on="wait",
            hold_failure=True,
        )
    )
    caplog.set_level(logging.DEBUG, logger=secret_lookup.logger.name)
    bound = 10.0
    task = asyncio.create_task(_lookup(path, proc))
    await asyncio.wait_for(proc.killed.wait(), timeout=bound)
    await asyncio.wait_for(proc.stdout.drain_started.wait(), timeout=bound)
    await asyncio.wait_for(proc.wait_started.wait(), timeout=bound)
    task.cancel()
    await asyncio.sleep(0)
    proc.failure_release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=bound)

    records = _warnings(caplog)
    assert [record.getMessage() for record in records] == [
        "secret lookup cleanup failed after cancellation (OSError)"
    ]
    assert not records[0].exc_info
    assert _SECRET not in caplog.text


@pytest.mark.parametrize("ignore_drain_failure", [False, True])
async def test_terminate_failure_is_raised_once_the_child_is_reaped(
    install_fake, monkeypatch, ignore_drain_failure
):
    proc = install_fake(_Child(stall_read=False, stall_wait=False))
    _install_raising_terminate(monkeypatch, proc)

    with pytest.raises(OSError) as raised:
        await asyncio.wait_for(
            secret_lookup._terminate_and_reap(
                proc, None, "mark", ignore_drain_failure=ignore_drain_failure
            ),
            timeout=10.0,
        )

    assert raised.value.args == (_SECRET,)
    _assert_finished(proc)
    assert proc.pipe.close_calls == 1
