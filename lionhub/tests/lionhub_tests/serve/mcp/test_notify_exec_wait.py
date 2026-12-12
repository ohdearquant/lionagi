# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A terminal-notice delivery whose launch never reports its exec stays inside its timeout.

The delivery timeout is budgeted to fit inside the hook's own deadline, so the wait for the
exec report is taken out of it, and a launch that is given up on is ended, collected and closed.
"""

from __future__ import annotations

import contextlib
import os
import signal
import threading
import time
from pathlib import Path

import pytest

from lionagi.ln import _proc
from lionhub.serve.mcp import _notify_hook

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the group launcher is POSIX only")


# A process in a session of its own, so ending the launcher's group leaves it running with the
# launcher's output pipes open.
_HOLD_PIPES = (
    "if os.fork() == 0:\n"
    "    os.setsid()\n"
    "    with open(path + '.held.part', 'w') as f:\n"
    "        f.write(str(os.getpid()))\n"
    "    os.replace(path + '.held.part', path + '.held')\n"
    "    time.sleep(60)\n"
    "    os._exit(0)\n"
)


def _stalling_launcher(tmp_path: Path, monkeypatch, *, hold_pipes: bool = False) -> Path:
    pid_file = tmp_path / "launcher.pid"
    script = tmp_path / "stalling_launcher.py"
    script.write_text(
        "import os, time\n"
        f"path = {str(pid_file)!r}\n"
        + (_HOLD_PIPES if hold_pipes else "")
        + "with open(path + '.part', 'w') as f:\n"
        "    f.write(str(os.getpid()))\n"
        "os.replace(path + '.part', path)\n"
        "time.sleep(60)\n"
    )
    monkeypatch.setattr(_proc, "_GROUP_LAUNCHER", str(script))
    return pid_file


def _launcher_pid(pid_file: Path, seconds: float = 10.0) -> int:
    stop = time.monotonic() + seconds
    while not pid_file.exists() and time.monotonic() < stop:
        time.sleep(0.01)
    return int(pid_file.read_text())


def _gone(pid: int) -> bool:
    """Whether *pid* is neither running nor waiting to be collected."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _kill_if_left(pid_file: Path) -> None:
    for path in (pid_file, pid_file.with_name(pid_file.name + ".held")):
        with contextlib.suppress(OSError, ValueError):
            os.kill(int(path.read_text()), signal.SIGKILL)


def test_a_launch_that_never_reports_its_exec_is_a_failed_delivery_inside_the_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    pid_file = _stalling_launcher(tmp_path, monkeypatch)
    outcome: dict = {}
    worker = threading.Thread(
        target=lambda: outcome.update(
            _notify_hook._deliver(["/bin/echo", "x"], {}, program="echo", timeout=2.0)
        ),
        daemon=True,
    )
    start = time.monotonic()
    worker.start()
    try:
        worker.join(timeout=20.0)
        assert not worker.is_alive(), "the wait for the exec report has no bound"
        assert time.monotonic() - start < 2.0 + 5.0
        # Nothing was exec'd, so nothing was sent: a failure, not an unconfirmed delivery.
        assert outcome == {
            "attempted": True,
            "ok": False,
            "exit_code": None,
            "error": "TimeoutError",
            "failure_class": "timeout",
            "command": "echo",
        }
        assert _gone(_launcher_pid(pid_file)), (
            "the stalled launcher was left running or uncollected"
        )
    finally:
        _kill_if_left(pid_file)


def test_an_interrupted_exec_wait_collects_the_delivery_and_closes_its_pipes(
    tmp_path: Path, monkeypatch
) -> None:
    pid_file = _stalling_launcher(tmp_path, monkeypatch)
    spawned = []
    real_popen = _notify_hook.subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    def interrupted(self, timeout=None):
        _launcher_pid(pid_file)
        raise KeyboardInterrupt

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", recording_popen)
    monkeypatch.setattr(_proc.GroupLaunch, "wait_exec_error", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            _notify_hook._deliver(["/bin/echo", "x"], {}, timeout=30.0)
        (proc,) = spawned
        assert proc.returncode is not None, "the delivery was left uncollected"
        assert proc.stdin.closed and proc.stdout.closed and proc.stderr.closed
        assert _gone(_launcher_pid(pid_file))
    finally:
        _kill_if_left(pid_file)


def test_an_interrupt_while_the_group_leader_is_observed_ends_the_delivery(
    tmp_path: Path, monkeypatch
) -> None:
    """The interval between the spawn and the exec wait is covered as the wait is."""
    pid_file = _stalling_launcher(tmp_path, monkeypatch)
    spawned = []
    real_popen = _notify_hook.subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    def interrupted(pid, *, expected_marker):
        _launcher_pid(pid_file)
        raise KeyboardInterrupt

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", recording_popen)
    monkeypatch.setattr(_notify_hook, "observe_process_group_leader", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            _notify_hook._deliver(["/bin/echo", "x"], {}, timeout=30.0)
        (proc,) = spawned
        assert proc.returncode is not None, "the delivery was left uncollected"
        assert proc.stdin.closed and proc.stdout.closed and proc.stderr.closed
        assert _gone(_launcher_pid(pid_file))
    finally:
        _kill_if_left(pid_file)


def test_the_launch_is_closed_when_the_spawn_raises_outside_the_caught_classes(
    monkeypatch,
) -> None:
    """An argv with a NUL byte makes the spawn raise ValueError, which is not a delivery failure."""
    launches = []

    class Recording(_proc.GroupLaunch):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            launches.append(self)

    monkeypatch.setattr(_notify_hook, "GroupLaunch", Recording)
    with pytest.raises(ValueError):
        _notify_hook._deliver(["/bin/echo", "a\x00b"], {})
    (launch,) = launches
    assert launch._fds == {}, "the lifeline was left open"


def test_a_pipe_held_outside_the_group_is_closed_and_the_delivery_collected(
    tmp_path: Path, monkeypatch
) -> None:
    pid_file = _stalling_launcher(tmp_path, monkeypatch, hold_pipes=True)
    spawned = []
    real_popen = _notify_hook.subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", recording_popen)
    try:
        outcome = _notify_hook._deliver(["/bin/echo", "x"], {}, program="echo", timeout=2.0)
        assert outcome["error"] == "TimeoutError"
        (proc,) = spawned
        assert proc.returncode is not None, "the delivery was left uncollected"
        assert proc.stdin.closed and proc.stdout.closed and proc.stderr.closed
        holder = _launcher_pid(pid_file.with_name(pid_file.name + ".held"))
        assert not _gone(holder), "the control: the pipes were held past the reap"
    finally:
        _kill_if_left(pid_file)
