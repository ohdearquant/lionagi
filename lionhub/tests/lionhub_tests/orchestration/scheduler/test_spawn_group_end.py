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


async def test_a_straggler_without_the_marker_is_ended_with_the_launch_sentinel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch's sentinel keeps a marked member in the group after the child exits."""
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 0.5)
    pid_file = tmp_path / "straggler.pid"
    end = GroupEnd()
    try:
        code, _ = await spawn_and_wait(
            _leaves_a_straggler(pid_file, marked=False), "inv-g4", group_end=end
        )
        straggler = int(pid_file.read_text())
        assert code == 0
        assert end == GroupEnd(spawned=True, gone=True)
        assert await _gone_within(straggler, 2.0)
    finally:
        if pid_file.exists() and _alive(int(pid_file.read_text())):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS hides a platform binary's environment")
async def test_a_platform_binary_left_in_the_group_is_ended_after_the_leader_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No environment can be read from /bin/sleep, so only the sentinel witnesses its group."""
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 0.5)
    pid_file = tmp_path / "straggler.pid"
    script = (
        "import pathlib, subprocess; "
        "child = subprocess.Popen(['/bin/sleep', '120'], stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))"
    )
    end = GroupEnd()
    try:
        code, _ = await spawn_and_wait([sys.executable, "-c", script], "inv-g9", group_end=end)
        straggler = int(pid_file.read_text())
        assert code == 0
        assert end == GroupEnd(spawned=True, gone=True)
        assert await _gone_within(straggler, 2.0)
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


def _ignores_sigterm(pid_file: Path) -> str:
    """Code for a process that ignores SIGTERM, then names itself in *pid_file*, then sleeps."""
    return (
        "import os, pathlib, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"part = pathlib.Path({str(pid_file) + '.part'!r})\n"
        "part.write_text(str(os.getpid()))\n"
        f"os.replace(part, {str(pid_file)!r})\n"
        "time.sleep(120)\n"
    )


def _kill_if_alive(pid_file: Path) -> None:
    if not pid_file.exists():
        return
    pid = int(pid_file.read_text())
    if _alive(pid):
        os.kill(pid, signal.SIGKILL)


async def _wait_for_file(path: Path) -> None:
    for _ in range(1000):
        if path.exists():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{path} was never written")


async def test_a_cancel_during_the_group_end_after_a_normal_exit_still_ends_the_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child exits on its own and leaves a member that ignores SIGTERM. A cancel landing
    after the group's SIGTERM, in the grace wait, still gets the SIGKILL sent."""
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 1.0)
    signalled = asyncio.Event()
    real_signal = subprocess_mod.signal_group_if_witnessed

    def _watched_signal(*args, **kwargs):
        signalled.set()
        return real_signal(*args, **kwargs)

    monkeypatch.setattr(subprocess_mod, "signal_group_if_witnessed", _watched_signal)
    pid_file = tmp_path / "straggler.pid"
    script = (
        "import pathlib, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {_ignores_sigterm(pid_file)!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"while not pathlib.Path({str(pid_file)!r}).exists():\n"
        "    time.sleep(0.01)\n"
    )
    end = GroupEnd()
    task = asyncio.create_task(
        spawn_and_wait([sys.executable, "-c", script], "inv-g9", group_end=end)
    )
    try:
        await asyncio.wait_for(signalled.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        assert end == GroupEnd(spawned=True, gone=True)
        assert not _alive(int(pid_file.read_text()))
    finally:
        _kill_if_alive(pid_file)


async def test_a_cancel_during_the_end_after_a_deadline_still_ends_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deadline ends a child that ignores SIGTERM. A cancel landing in the grace wait after
    its SIGTERM still gets the SIGKILL sent, and is what the caller sees."""
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 1.0)
    terminating = asyncio.Event()
    real_terminate = subprocess_mod.aterminate_process_group

    async def _watched_terminate(*args, **kwargs):
        terminating.set()
        await real_terminate(*args, **kwargs)

    monkeypatch.setattr(subprocess_mod, "aterminate_process_group", _watched_terminate)
    pid_file = tmp_path / "child.pid"
    end = GroupEnd()
    task = asyncio.create_task(
        spawn_and_wait(
            [sys.executable, "-c", _ignores_sigterm(pid_file)],
            "inv-g10",
            deadline_seconds=3.0,
            group_end=end,
        )
    )
    try:
        await asyncio.wait_for(terminating.wait(), timeout=10)
        assert pid_file.exists(), "the deadline came before the child ignored SIGTERM"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        assert end == GroupEnd(spawned=True, gone=True)
        assert not _alive(int(pid_file.read_text()))
    finally:
        _kill_if_alive(pid_file)


async def test_a_second_cancel_during_the_end_still_ends_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel ends a child that ignores SIGTERM. A second cancel landing in the grace wait
    after its SIGTERM still gets the SIGKILL sent."""
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 1.0)
    terminating = asyncio.Event()
    real_terminate = subprocess_mod.aterminate_process_group

    async def _watched_terminate(*args, **kwargs):
        terminating.set()
        await real_terminate(*args, **kwargs)

    monkeypatch.setattr(subprocess_mod, "aterminate_process_group", _watched_terminate)
    pid_file = tmp_path / "child.pid"
    end = GroupEnd()
    task = asyncio.create_task(
        spawn_and_wait([sys.executable, "-c", _ignores_sigterm(pid_file)], "inv-g11", group_end=end)
    )
    try:
        await asyncio.wait_for(_wait_for_file(pid_file), timeout=15)
        task.cancel()
        await asyncio.wait_for(terminating.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        assert end == GroupEnd(spawned=True, gone=True)
        assert not _alive(int(pid_file.read_text()))
    finally:
        _kill_if_alive(pid_file)


async def test_a_failure_to_end_the_child_after_a_cancel_still_ends_the_task_cancelled(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Ending the child fails after a cancel. The failure is logged and the caller still sees
    its cancel, so a timeout or a task group reads a cancelled task, not a failed one."""
    monkeypatch.setattr(subprocess_mod, "_PROCESS_TERMINATION_GRACE_SECONDS", 0.25)
    real_terminate = subprocess_mod.aterminate_process_group

    async def _terminate_then_fail(*args, **kwargs):
        await real_terminate(*args, **kwargs)
        raise RuntimeError("ending the child failed")

    monkeypatch.setattr(subprocess_mod, "aterminate_process_group", _terminate_then_fail)
    end = GroupEnd()
    task = asyncio.create_task(
        spawn_and_wait(
            [sys.executable, "-c", "import time; time.sleep(120)"], "inv-g12", group_end=end
        )
    )
    for _ in range(200):
        if end.spawned:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    task.cancel()
    with caplog.at_level("ERROR", logger=subprocess_mod._log.name):
        await asyncio.wait({task}, timeout=10)
    assert task.done()
    assert task.cancelled()
    assert any(
        record.exc_info is not None and isinstance(record.exc_info[1], RuntimeError)
        for record in caplog.records
    )


async def test_a_child_that_never_started_is_not_called_spawned(tmp_path: Path) -> None:
    end = GroupEnd()
    with pytest.raises(OSError):
        await spawn_and_wait([str(tmp_path / "no-such-program")], "inv-g7", group_end=end)
    assert end == GroupEnd(spawned=False, gone=False)
