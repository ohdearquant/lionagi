# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A child whose caller gave up while it was being started is ended, and the loop still closes."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lionagi.ln import _proc

# Run in a process of its own: a loop that cannot close would take the test runner with it.
_ABANDON = """
import asyncio, subprocess, sys
from lionagi.ln._proc import communicate_in_process_group

pids = []

class Popen(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        pids.append(self.pid)

async def main():
    held = asyncio.Event()

    async def hold(*_):
        held.set()
        await asyncio.sleep(3600)

    asyncio.get_running_loop().connect_read_pipe = hold
    subprocess.Popen = Popen
    call = asyncio.ensure_future(
        communicate_in_process_group(["/usr/bin/touch", sys.argv[1]], b"", timeout=60)
    )
    await asyncio.wait_for(held.wait(), 30)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)

asyncio.run(main())
print(pids[-1])
"""


def _group_empty_within(pgid: int, seconds: float) -> bool:
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        pids, complete = _proc.group_member_pids(pgid)
        assert complete, "the process table could not be read"
        if not pids:
            return True
        time.sleep(0.02)
    return False


def test_a_start_abandoned_before_its_pipes_connect_lets_the_loop_close(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    # A loop that never closes ends here as TimeoutExpired.
    done = subprocess.run(
        [sys.executable, "-c", _ABANDON, str(ran)],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert done.returncode == 0, done.stderr
    assert _group_empty_within(int(done.stdout), 10.0), "the child's group outlived the call"
    assert not ran.exists(), "the command ran after its caller had gone"


async def test_a_start_cancelled_after_its_command_is_released_ends_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released = asyncio.Event()
    pids: list[int] = []
    report = _proc.GroupLaunch.exec_error
    observe = _proc.observe_process_group_leader

    async def never_returns(self: _proc.GroupLaunch) -> None:
        assert await report(self) is None
        released.set()
        await asyncio.sleep(3600)

    def record(pid: int, *, expected_marker: str) -> float | None:
        pids.append(pid)
        return observe(pid, expected_marker=expected_marker)

    monkeypatch.setattr(_proc.GroupLaunch, "exec_error", never_returns)
    monkeypatch.setattr(_proc, "observe_process_group_leader", record)
    env, marker = _proc.prepare_process_group_env()
    start = asyncio.ensure_future(
        _proc._spawn_in_group([sys.executable, "-c", "import time; time.sleep(30)"], env, marker)
    )
    await asyncio.wait_for(released.wait(), 30)
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start
    assert _group_empty_within(pids[0], 10.0), "the command outlived its cancelled start"
