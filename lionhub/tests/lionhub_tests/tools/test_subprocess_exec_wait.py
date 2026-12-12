# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A bash-tool command whose launch never reports its exec is ended, collected and closed.

The launcher is replaced by one that records its pid and sleeps, which is what a launcher that
stalls before its exec looks like from here.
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
from lionhub.tools import _subprocess as subprocess_mod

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


def test_a_launch_that_never_reports_its_exec_ends_inside_the_command_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    pid_file = _stalling_launcher(tmp_path, monkeypatch)
    result: dict = {}
    worker = threading.Thread(
        target=lambda: result.update(
            subprocess_mod._subprocess_sync(["/bin/echo", "x"], False, 2.0, None)
        ),
        daemon=True,
    )
    start = time.monotonic()
    worker.start()
    try:
        worker.join(timeout=20.0)
        assert not worker.is_alive(), "the wait for the exec report has no bound"
        assert time.monotonic() - start < 2.0 + 5.0
        assert result == {
            "stdout": "",
            "stderr": "Command timed out after 2.0s",
            "returncode": -1,
            "timed_out": True,
        }
        assert _gone(_launcher_pid(pid_file)), (
            "the stalled launcher was left running or uncollected"
        )
    finally:
        _kill_if_left(pid_file)


def test_an_interrupted_exec_wait_collects_the_launch_and_closes_its_pipes(
    tmp_path: Path, monkeypatch
) -> None:
    pid_file = _stalling_launcher(tmp_path, monkeypatch)
    spawned = []
    real_popen = subprocess_mod.subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    def interrupted(self, timeout=None):
        _launcher_pid(pid_file)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess_mod.subprocess, "Popen", recording_popen)
    monkeypatch.setattr(_proc.GroupLaunch, "wait_exec_error", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            subprocess_mod._subprocess_sync(["/bin/echo", "x"], False, 30.0, None)
        (proc,) = spawned
        assert proc.returncode is not None, "the launch was left uncollected"
        assert proc.stdout.closed and proc.stderr.closed
        assert _gone(_launcher_pid(pid_file))
    finally:
        _kill_if_left(pid_file)


def test_an_interrupt_while_the_group_leader_is_observed_ends_the_launch(
    tmp_path: Path, monkeypatch
) -> None:
    """The interval between the spawn and the exec wait is covered as the wait is."""
    pid_file = _stalling_launcher(tmp_path, monkeypatch)
    spawned = []
    real_popen = subprocess_mod.subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    def interrupted(pid, *, expected_marker):
        _launcher_pid(pid_file)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess_mod.subprocess, "Popen", recording_popen)
    monkeypatch.setattr(subprocess_mod, "observe_process_group_leader", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            subprocess_mod._subprocess_sync(["/bin/echo", "x"], False, 30.0, None)
        (proc,) = spawned
        assert proc.returncode is not None, "the launch was left uncollected"
        assert proc.stdout.closed and proc.stderr.closed
        assert _gone(_launcher_pid(pid_file))
    finally:
        _kill_if_left(pid_file)


def test_the_launch_is_closed_when_the_spawn_raises_a_base_exception(monkeypatch) -> None:
    launches = []

    class Recording(_proc.GroupLaunch):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            launches.append(self)

    def interrupted_popen(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess_mod, "GroupLaunch", Recording)
    monkeypatch.setattr(subprocess_mod.subprocess, "Popen", interrupted_popen)
    with pytest.raises(KeyboardInterrupt):
        subprocess_mod._subprocess_sync(["/bin/echo", "x"], False, 5.0, None)
    (launch,) = launches
    assert launch._fds == {}, "the lifeline was left open"


def test_a_pipe_held_outside_the_group_is_closed_and_the_launch_collected(
    tmp_path: Path, monkeypatch
) -> None:
    pid_file = _stalling_launcher(tmp_path, monkeypatch, hold_pipes=True)
    spawned = []
    real_popen = subprocess_mod.subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(subprocess_mod.subprocess, "Popen", recording_popen)
    try:
        result = subprocess_mod._subprocess_sync(["/bin/echo", "x"], False, 2.0, None)
        assert result["timed_out"] is True
        (proc,) = spawned
        assert proc.returncode is not None, "the launch was left uncollected"
        assert proc.stdout.closed and proc.stderr.closed
        holder = _launcher_pid(pid_file.with_name(pid_file.name + ".held"))
        assert not _gone(holder), "the control: the pipes were held past the grace"
    finally:
        _kill_if_left(pid_file)
