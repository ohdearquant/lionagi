# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A hook that times out after it has exited, leaving a descendant holding its output.

The hook's own process has been collected by then, so only a member of its group that
carries the spawn marker proves the group is still this hook's.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import types
from pathlib import Path

import pytest

import lionhub.hooks.external as external
from lionagi.ln import _proc
from lionhub.hooks.external import _HookTimeoutError, _run_hook_process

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


def _hook_leaving(program: list[str], pid_file: Path) -> list[str]:
    """A hook that starts *program* holding the hook's stdout, records its pid and exits."""
    script = (
        "import pathlib, subprocess, sys; "
        f"child = subprocess.Popen({program!r}, stdin=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL); "
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))"
    )
    return [sys.executable, "-c", script, str(pid_file)]


def _kill(pid_file: Path) -> None:
    with contextlib.suppress(OSError, ValueError):
        os.kill(int(pid_file.read_text()), signal.SIGKILL)


async def test_a_marked_descendant_left_by_a_hook_is_ended_at_its_timeout(tmp_path: Path) -> None:
    pid_file = tmp_path / "descendant.pid"
    argv = _hook_leaving([sys.executable, "-c", "import time; time.sleep(120)"], pid_file)
    try:
        with pytest.raises(_HookTimeoutError):
            await _run_hook_process(argv, None, str(tmp_path), b"{}", 1.0)
        assert await _gone_within(int(pid_file.read_text()), 2.0)
    finally:
        _kill(pid_file)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS hides a platform binary's environment")
async def test_a_platform_binary_left_by_a_hook_is_ended_at_its_timeout(tmp_path: Path) -> None:
    """No environment can be read from /bin/sleep, so only the sentinel witnesses its group."""
    pid_file = tmp_path / "descendant.pid"
    argv = _hook_leaving(["/bin/sleep", "120"], pid_file)
    try:
        with pytest.raises(_HookTimeoutError):
            await _run_hook_process(argv, None, str(tmp_path), b"{}", 1.0)
        assert await _gone_within(int(pid_file.read_text()), 2.0)
    finally:
        _kill(pid_file)


async def test_a_hook_cancelled_while_it_runs_has_its_group_ended(tmp_path: Path) -> None:
    pid_file = tmp_path / "descendant.pid"
    argv = _hook_leaving([sys.executable, "-c", "import time; time.sleep(120)"], pid_file)
    task = asyncio.ensure_future(_run_hook_process(argv, None, str(tmp_path), b"{}", 60.0))
    try:
        for _ in range(500):
            if pid_file.exists() and pid_file.read_text():
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await _gone_within(int(pid_file.read_text()), 2.0)
    finally:
        _kill(pid_file)


async def test_a_hook_timeout_signals_no_group_whose_number_now_names_another_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook's marker is what teardown asks for, so another spawn's group is not its."""
    other_env, other = _proc.prepare_process_group_env()
    theirs, _ = await _proc._spawn_in_group(
        [sys.executable, "-c", "import time; time.sleep(30)"], other_env, other
    )
    capture = external.capture_group_witnesses
    captured = []

    def witnesses_for_a_reused_number(proc, **kwargs):
        # As if the number teardown reads now named the other spawn's group.
        reused = types.SimpleNamespace(pid=theirs.pid, returncode=0, kill=lambda: None)
        captured.append(capture(reused, **kwargs))
        return captured[-1]

    monkeypatch.setattr(external, "capture_group_witnesses", witnesses_for_a_reused_number)
    pid_file = tmp_path / "descendant.pid"
    argv = _hook_leaving([sys.executable, "-c", "import time; time.sleep(120)"], pid_file)
    try:
        with pytest.raises(_HookTimeoutError):
            await _run_hook_process(argv, None, str(tmp_path), b"{}", 1.0)
        assert captured == [()]
        assert theirs.returncode is None and _alive(theirs.pid)
    finally:
        _kill(pid_file)
        with contextlib.suppress(ProcessLookupError):
            theirs.kill()
        _proc._close_group_launch(theirs)
        await theirs.wait()
