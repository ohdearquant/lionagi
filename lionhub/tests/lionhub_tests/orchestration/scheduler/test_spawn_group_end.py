# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""``spawn_and_wait(group_end=...)``: when a child's whole process group is known to be gone.

A caller that reads the files a child's processes wrote must not read them while a process
of the child can still rewrite them, so it needs the end of the group, not only of the child.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

import pytest

from lionhub.orchestration.scheduler import subprocess as subprocess_mod
from lionhub.orchestration.scheduler.subprocess import GroupEnd, spawn_and_wait

pytestmark = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _gone_within(pid: int, seconds: float) -> bool:
    for _ in range(int(seconds / 0.02)):
        if not _alive(pid):
            return True
        await asyncio.sleep(0.02)
    return not _alive(pid)


def _leaves_a_straggler(pid_file: Path, *, marked: bool) -> list[str]:
    """A child that starts a sleeper in its own process group, with its streams closed, and
    exits at once. An unmarked sleeper has the launch's marker removed from its environment."""
    env = (
        "os.environ"
        if marked
        else f"{{k: v for k, v in os.environ.items() if k != {subprocess_mod._PROCESS_GROUP_MARKER!r}}}"
    )
    script = (
        "import os, pathlib, subprocess, sys; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], "
        f"env={env}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))"
    )
    return [sys.executable, "-c", script]


async def test_a_child_that_leaves_nothing_behind_is_confirmed_gone() -> None:
    end = GroupEnd()
    code, _ = await spawn_and_wait([sys.executable, "-c", "print('done')"], "inv-g1", group_end=end)
    assert code == 0
    assert end == GroupEnd(spawned=True, gone=True)


async def test_a_marked_straggler_is_ended_before_the_group_is_called_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 0.5)
    pid_file = tmp_path / "straggler.pid"
    end = GroupEnd()
    try:
        code, _ = await spawn_and_wait(
            _leaves_a_straggler(pid_file, marked=True), "inv-g2", group_end=end
        )
        straggler = int(pid_file.read_text())
        assert code == 0
        assert end == GroupEnd(spawned=True, gone=True)
        assert not _alive(straggler)
    finally:
        if pid_file.exists() and _alive(int(pid_file.read_text())):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


async def test_without_group_end_a_normal_exit_leaves_the_group_as_it_is(tmp_path: Path) -> None:
    """The control for the test above: the straggler is ended because group_end asked."""
    pid_file = tmp_path / "straggler.pid"
    try:
        code, _ = await spawn_and_wait(_leaves_a_straggler(pid_file, marked=True), "inv-g3")
        assert code == 0
        assert _alive(int(pid_file.read_text()))
    finally:
        if pid_file.exists() and _alive(int(pid_file.read_text())):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


async def test_a_group_left_with_no_marked_member_is_not_signalled_or_called_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 0.2)
    pid_file = tmp_path / "straggler.pid"
    end = GroupEnd()
    try:
        await spawn_and_wait(_leaves_a_straggler(pid_file, marked=False), "inv-g4", group_end=end)
        assert end == GroupEnd(spawned=True, gone=False)
        assert _alive(int(pid_file.read_text()))
    finally:
        if pid_file.exists() and _alive(int(pid_file.read_text())):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


async def test_a_marked_member_brings_the_signal_to_the_whole_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The signal goes to the group: an unmarked member beside a marked one ends with it."""
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 0.5)
    marked_file = tmp_path / "marked.pid"
    unmarked_file = tmp_path / "unmarked.pid"
    script = (
        "import subprocess, sys; "
        f"subprocess.run({_leaves_a_straggler(marked_file, marked=True)!r}); "
        f"subprocess.run({_leaves_a_straggler(unmarked_file, marked=False)!r})"
    )
    end = GroupEnd()
    try:
        code, _ = await spawn_and_wait([sys.executable, "-c", script], "inv-g8", group_end=end)
        assert code == 0
        assert end == GroupEnd(spawned=True, gone=True)
        assert not _alive(int(marked_file.read_text()))
        assert not _alive(int(unmarked_file.read_text()))
    finally:
        for pid_file in (marked_file, unmarked_file):
            if pid_file.exists() and _alive(int(pid_file.read_text())):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)


async def test_a_deadline_still_reports_the_end_of_the_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 0.25)
    end = GroupEnd()
    with pytest.raises(subprocess_mod.SubprocessDeadlineExceededError):
        await spawn_and_wait(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            "inv-g5",
            deadline_seconds=0.25,
            group_end=end,
        )
    assert end == GroupEnd(spawned=True, gone=True)


async def test_a_cancelled_wait_still_reports_the_end_of_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 0.25)
    end = GroupEnd()
    task = asyncio.create_task(
        spawn_and_wait(
            [sys.executable, "-c", "import time; time.sleep(120)"], "inv-g6", group_end=end
        )
    )
    for _ in range(200):
        if end.spawned:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert end == GroupEnd(spawned=True, gone=True)


async def test_a_child_that_never_started_is_not_called_spawned(tmp_path: Path) -> None:
    end = GroupEnd()
    with pytest.raises(OSError):
        await spawn_and_wait([str(tmp_path / "no-such-program")], "inv-g7", group_end=end)
    assert end == GroupEnd(spawned=False, gone=False)
