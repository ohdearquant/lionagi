# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A CLI whose caller gave up while it was being started is ended, and the loop still closes."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from lionagi.ln import _proc

# Run in a process of its own: a loop that cannot close would take the test runner with it.
_ABANDON = """
import asyncio, subprocess, sys
from lionhub.providers._cli_subprocess import ndjson_from_cli

pids = []

class Popen(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        pids.append(self.pid)

async def drain():
    async for _ in ndjson_from_cli(["/usr/bin/touch", sys.argv[1]]):
        pass

async def main():
    held = asyncio.Event()

    async def hold(*_):
        held.set()
        await asyncio.sleep(3600)

    asyncio.get_running_loop().connect_read_pipe = hold
    subprocess.Popen = Popen
    call = asyncio.ensure_future(drain())
    await asyncio.wait_for(held.wait(), 30)
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)

asyncio.run(main())
print(pids[-1])
"""


def test_a_cli_abandoned_before_its_pipes_connect_lets_the_loop_close(tmp_path: Path) -> None:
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
    pgid = int(done.stdout)
    stop = time.monotonic() + 10.0
    while (members := _proc.group_member_pids(pgid)) != ([], True):
        assert members[1], "the process table could not be read"
        assert time.monotonic() < stop, "the CLI's group outlived the call"
        time.sleep(0.02)
    assert not ran.exists(), "the CLI ran after its caller had gone"
