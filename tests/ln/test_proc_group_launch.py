# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""``communicate_in_process_group`` starts its child through the group launcher.

macOS discloses no environment for a platform binary, so a group the command left holding only
such a descendant had no member proving it was this call's once the command had exited, and the
descendant outlived the call's teardown. These tests pin what the launcher changes on this path
and what it must leave as it was.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import psutil
import pytest

from lionagi.ln import _proc
from lionagi.ln._proc import communicate_in_process_group

darwin_only = pytest.mark.skipif(
    sys.platform != "darwin", reason="macOS hides a platform binary's environment"
)


def _gone_within(pid: int, seconds: float) -> bool:
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.02)
    return False


def _group_empty_within(pgid: int, seconds: float) -> bool:
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        pids, complete = _proc.group_member_pids(pgid)
        assert complete, "the process table could not be read"
        if not pids:
            return True
        time.sleep(0.02)
    return False


@darwin_only
async def test_a_platform_binary_left_holding_the_output_is_ended_at_the_timeout(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "survivor.pid"
    # The command exits at once. The sleep it leaves keeps the output pipe open, so the
    # exchange runs into its timeout with the command gone and only the sleep in its group.
    script = f"/bin/sleep 30 & echo $! > {shlex.quote(str(pid_file))}; exit 0"
    try:
        with pytest.raises(asyncio.TimeoutError):
            await communicate_in_process_group(["/bin/sh", "-c", script], b"", timeout=1.0)
        ended = _gone_within(int(pid_file.read_text()), 5.0)
    finally:
        with contextlib.suppress(OSError, ValueError):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
    assert ended, "the descendant outlived the call"


async def test_teardown_signals_no_group_whose_number_now_names_another_spawn() -> None:
    ours_env, ours = _proc.prepare_process_group_env()
    other_env, other = _proc.prepare_process_group_env()
    mine, mine_created = await _proc._spawn_in_group(["/usr/bin/true"], ours_env, ours)
    theirs, _ = await _proc._spawn_in_group(
        [sys.executable, "-c", "import time; time.sleep(30)"], other_env, other
    )
    try:
        assert await mine.wait() == 0
        # Our command has exited and been collected, as at teardown. Our group is still
        # proven ours by its sentinel.
        assert _proc._spawn_witnesses(mine, mine_created, ours)
        # The number teardown would signal now names another spawn's group, as a reused
        # number would. Nothing there carries our marker, so it is not ours.
        reused = types.SimpleNamespace(pid=theirs.pid, returncode=0, kill=lambda: None)
        assert _proc._spawn_witnesses(reused, mine_created, ours) == ()
        await _proc._end_spawned_group(reused, mine_created, ours)
        await asyncio.sleep(0.2)
        assert theirs.returncode is None
        assert _proc.group_member_pids(theirs.pid)[0], "the other group lost its members"
    finally:
        _proc._close_group_launch(mine)
        _proc._close_group_launch(theirs)
        with contextlib.suppress(OSError):
            os.killpg(theirs.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(theirs.wait(), 5)


async def test_a_command_that_exits_at_once_waits_for_its_leader_to_be_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The launcher holds its exec until the exec report is asked for, which the spawner does only
    # after binding the leader. A bind that comes late, on a loaded host or beside a child watcher
    # that collects at once, still finds the launcher there, never a collected command.
    observe = _proc.observe_process_group_leader

    def late_observe(pid: int, *, expected_marker: str) -> float | None:
        time.sleep(0.5)  # long past the launcher's start and the whole of /usr/bin/true
        return observe(pid, expected_marker=expected_marker)

    monkeypatch.setattr(_proc, "observe_process_group_leader", late_observe)
    env, marker = _proc.prepare_process_group_env()
    proc, created = await _proc._spawn_in_group(["/usr/bin/true"], env, marker)
    try:
        assert created is not None
        assert _proc._spawn_witnesses(proc, created, marker)
        assert await asyncio.wait_for(proc.wait(), 10) == 0
    finally:
        _proc._close_group_launch(proc)


async def test_a_launch_closed_before_it_is_released_never_runs_its_command(
    tmp_path: Path,
) -> None:
    ran = tmp_path / "ran"
    launch = _proc.GroupLaunch(["/bin/sh", "-c", f"touch {shlex.quote(str(ran))}"])
    proc = await asyncio.create_subprocess_exec(
        *launch.argv, pass_fds=launch.pass_fds, start_new_session=True
    )
    launch.started()
    # Long past the launcher's start: a launcher that did not hold would have run it by now.
    await asyncio.sleep(1.0)
    assert not ran.exists()
    launch.close()
    # The launcher reports the cancelled exec and ends the group it leads, itself with it.
    assert await asyncio.wait_for(proc.wait(), 10) == -signal.SIGKILL
    assert not ran.exists()


def test_releasing_a_launcher_that_is_gone_does_not_end_this_process() -> None:
    # The li command restores SIGPIPE's default action, under which a write to a pipe nobody reads
    # ends the writer. Here the launcher is killed while it holds its exec, and then released.
    code = (
        "import os, signal, subprocess, sys, time\n"
        "from lionagi.ln._proc import GroupLaunch\n"
        "signal.signal(signal.SIGPIPE, signal.SIG_DFL)\n"
        "launch = GroupLaunch([sys.executable, '-c', 'pass'])\n"
        "proc = subprocess.Popen(launch.argv, pass_fds=launch.pass_fds, start_new_session=True)\n"
        "launch.started()\n"
        "time.sleep(0.5)\n"
        "os.killpg(proc.pid, signal.SIGKILL)\n"
        "proc.wait()\n"
        "time.sleep(0.5)\n"
        "print('released', launch.wait_exec_error(timeout=10))\n"
        "launch.close()\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env=env
    )
    assert (done.returncode, done.stdout.strip()) == (0, "released None"), done.stderr


async def test_a_command_collected_before_its_exec_is_reported_keeps_its_leader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A command that exits at once can be collected by the event loop while the launcher's exec
    # report is still being read. The leader must be bound by then, or teardown has no start
    # time to check the group against and the sentinel is never asked.
    report = _proc.GroupLaunch.exec_error

    async def late_report(self: _proc.GroupLaunch) -> OSError | None:
        error = await report(self)
        await asyncio.sleep(0.5)
        return error

    monkeypatch.setattr(_proc.GroupLaunch, "exec_error", late_report)
    env, marker = _proc.prepare_process_group_env()
    proc, created = await _proc._spawn_in_group(["/usr/bin/true"], env, marker)
    try:
        assert proc.returncode == 0, "the command was not collected before the spawn returned"
        assert created is not None
        assert _proc._spawn_witnesses(proc, created, marker)
    finally:
        _proc._close_group_launch(proc)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5)


async def test_the_sentinel_leaves_once_the_call_returns() -> None:
    code = "import os; print(os.getpgrp())"
    returncode, out, _ = await communicate_in_process_group(
        [sys.executable, "-c", code], b"", timeout=10
    )
    assert returncode == 0
    assert _group_empty_within(int(out), 5.0), "the sentinel outlived the call"


async def test_the_commands_input_output_and_exit_status_pass_through() -> None:
    code = (
        "import os, sys\n"
        "data = sys.stdin.read()\n"
        "print(data.upper(), os.getpid() == os.getpgrp())\n"
        "sys.stderr.write('said')\n"
        "sys.exit(3)\n"
    )
    returncode, out, err = await communicate_in_process_group(
        [sys.executable, "-c", code], b"abc", timeout=10
    )
    # The pid the call waited on is the command's, and it leads its own group.
    assert (returncode, out.decode().split(), err) == (3, ["ABC", "True"], b"said")


async def test_a_program_that_is_not_there_raises_the_error_the_spawn_did(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    with pytest.raises(FileNotFoundError) as raised:
        await communicate_in_process_group([str(missing)], b"", timeout=10)
    assert raised.value.filename == str(missing)
