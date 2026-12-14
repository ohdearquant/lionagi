# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Ending a child signals it by pid and never collects its exit status.

The status belongs to whoever waits for the child: the ``Popen`` itself, or the event
loop's child watcher for an asyncio process. ``Popen.send_signal`` polls first, and a
poll that finds the child exited reaps it, so a watcher that looks afterwards finds no
status and reports 255 for a child that exited 0.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress

import psutil
import pytest

from lionagi.ln import _proc
from lionagi.ln._proc import aterminate_process_group, terminate_process_group

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and zombies")

_SLEEPER = "import time; time.sleep(60)"


def _await_exit_unreaped(pid: int, timeout: float = 10.0) -> None:
    """Wait until the child has exited while its status is still uncollected."""
    child = psutil.Process(pid)
    deadline = time.monotonic() + timeout
    while child.status() != psutil.STATUS_ZOMBIE:
        assert time.monotonic() < deadline, "the child did not exit"
        time.sleep(0.01)


def _unreaped(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.mark.parametrize("grace", [None, 1.0])
def test_ending_an_exited_popen_leaves_its_status_to_its_owner(grace):
    proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(7)"], start_new_session=True)
    try:
        _await_exit_unreaped(proc.pid)
        terminate_process_group(proc, grace=grace)
        assert _unreaped(proc.pid), "ending the child collected its exit status"
    finally:
        code = proc.wait(timeout=5)
    assert code == 7


@pytest.mark.parametrize(("grace", "expected"), [(None, -signal.SIGKILL), (5.0, -signal.SIGTERM)])
@pytest.mark.asyncio
async def test_ending_an_asyncio_child_signals_it_without_polling_it(monkeypatch, grace, expected):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _SLEEPER, start_new_session=True
    )
    polled = []
    real_poll = subprocess.Popen.poll

    def _poll(self):
        polled.append(self.pid)
        return real_poll(self)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess.Popen, "poll", _poll)
            await aterminate_process_group(proc, grace=grace)
            assert polled == []
        # A cleanup signal must never supply the exit status under test.
        assert await asyncio.wait_for(proc.wait(), timeout=10.0) == expected
    finally:
        if proc.returncode is None:
            # The watcher can reap the child before the loop sets returncode.
            with suppress(ProcessLookupError):
                os.kill(proc.pid, signal.SIGKILL)
            await asyncio.wait_for(proc.wait(), timeout=10.0)


@pytest.mark.asyncio
async def test_ending_an_exited_asyncio_child_reports_its_own_exit_code():
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "raise SystemExit(0)", start_new_session=True
    )
    await asyncio.wait_for(proc.wait(), timeout=10.0)
    await aterminate_process_group(proc, grace=None)
    assert proc.returncode == 0


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, pid, sig):
        self.calls.append((pid, sig))


@pytest.mark.parametrize(
    ("identity", "signalled"),
    [
        pytest.param("same", True, id="the-child-still-at-its-pid"),
        pytest.param("other", False, id="another-process-at-its-pid"),
        pytest.param("gone", False, id="no-process-at-its-pid"),
        pytest.param("unknown", True, id="an-identity-that-could-not-be-read"),
    ],
)
def test_a_witnessed_child_is_signalled_only_while_its_pid_still_names_it(
    monkeypatch, identity, signalled
):
    proc = subprocess.Popen([sys.executable, "-c", _SLEEPER], start_new_session=True)
    created = 1000.0
    answers = {
        "same": ("found", created),
        "other": ("found", created + 5.0),
        "gone": ("gone", None),
        "unknown": ("unknown", None),
    }
    asked = []
    kills = _Recorder()
    try:
        monkeypatch.setattr(_proc, "signal_group_if_witnessed", lambda *a, **k: False)
        monkeypatch.setattr(
            _proc, "process_create_time", lambda pid: asked.append(pid) or answers[identity]
        )
        monkeypatch.setattr(_proc.os, "kill", kills)
        terminate_process_group(proc, grace=None, group_witnesses=((proc.pid, created),))
    finally:
        monkeypatch.undo()
        proc.kill()
        proc.wait(timeout=5)
    assert asked == [proc.pid]
    assert kills.calls == ([(proc.pid, signal.SIGKILL)] if signalled else [])


@pytest.mark.parametrize(("grace", "expected"), [(None, -signal.SIGKILL), (1.0, -signal.SIGTERM)])
def test_a_witnessed_child_outside_its_own_group_is_still_reached(grace, expected):
    # Started without a session of its own, the child stays in this process's group, so
    # no group of its pid exists and only the direct signal can end it.
    proc = subprocess.Popen([sys.executable, "-c", _SLEEPER])
    try:
        assert os.getpgid(proc.pid) != proc.pid
        state, created = _proc.process_create_time(proc.pid)
        assert state == "found"
        terminate_process_group(proc, grace=grace, group_witnesses=((proc.pid, created),))
        code = proc.wait(timeout=10)
    finally:
        if proc.returncode is None:
            proc.kill()
            proc.wait(timeout=5)
    assert code == expected


@pytest.mark.parametrize(("grace", "expected"), [(None, -signal.SIGKILL), (5.0, -signal.SIGTERM)])
@pytest.mark.asyncio
async def test_a_witnessed_asyncio_child_outside_its_own_group_is_still_reached(grace, expected):
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", _SLEEPER)
    try:
        assert os.getpgid(proc.pid) != proc.pid
        state, created = _proc.process_create_time(proc.pid)
        assert state == "found"
        await aterminate_process_group(proc, grace=grace, group_witnesses=((proc.pid, created),))
        code = await asyncio.wait_for(proc.wait(), timeout=10.0)
    finally:
        if proc.returncode is None:
            os.kill(proc.pid, signal.SIGKILL)
            await proc.wait()
    assert code == expected


def test_a_child_without_a_witness_is_signalled_while_it_has_no_return_code(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", _SLEEPER], start_new_session=True)
    asked = []
    kills = _Recorder()
    try:
        monkeypatch.setattr(_proc, "signal_group_if_witnessed", lambda *a, **k: False)
        monkeypatch.setattr(
            _proc, "process_create_time", lambda pid: asked.append(pid) or ("gone", None)
        )
        monkeypatch.setattr(_proc.os, "kill", kills)
        terminate_process_group(proc, grace=1.0, group_witnesses=((proc.pid + 1, 1000.0),))
        proc.returncode = 0
        terminate_process_group(proc, grace=1.0)
    finally:
        monkeypatch.undo()
        proc.returncode = None
        proc.kill()
        proc.wait(timeout=5)
    assert asked == []
    assert kills.calls == [(proc.pid, signal.SIGTERM)]
