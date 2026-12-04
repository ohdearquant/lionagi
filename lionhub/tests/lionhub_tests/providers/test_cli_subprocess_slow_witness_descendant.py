# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A late process-group witness still lets teardown end the entire group."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest

from lionhub.providers import _cli_subprocess as cs

_GRACE = 1.0

# Teardown sends SIGTERM to the group and then to the leader itself. The
# leader exits through os._exit: interpreter shutdown restores SIGTERM's
# default action, so a second SIGTERM landing during shutdown would end the
# leader by signal instead of with the status this test reads.
_LEADER = """
import os
import signal
import subprocess
import sys
from pathlib import Path

signal.signal(signal.SIGTERM, lambda *_: None)
descendant = subprocess.Popen([sys.executable, "-c", *sys.argv[1:]])
descendant.wait()
Path(sys.argv[3]).with_name("leader.reaped").write_text(str(descendant.returncode))
os._exit(0)
"""

_DESCENDANT = """
import os
import sys
import time
from pathlib import Path

ready, stop = map(Path, sys.argv[1:])
ready_tmp = ready.with_suffix(".tmp")
ready_tmp.write_text(str(os.getpid()))
ready_tmp.replace(ready)
deadline = time.monotonic() + 25
while not stop.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
"""


async def _read_descendant_pid(ready: Path) -> int:
    while not ready.exists():
        await asyncio.sleep(0.02)
    return int(ready.read_text())


def _is_running(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def _wait_stopped(process: psutil.Process) -> None:
    while _is_running(process):
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_witness_after_one_grace_still_ends_real_descendant(tmp_path, monkeypatch, caplog):
    scratch_home = tmp_path / "home"
    scratch_home.mkdir()
    ready = tmp_path / "descendant.pid"
    stop = tmp_path / "stop"
    reaped = tmp_path / "leader.reaped"
    env, marker = cs.prepare_process_group_env({"HOME": str(scratch_home), "TMPDIR": str(tmp_path)})
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _LEADER,
        _DESCENDANT,
        str(ready),
        str(stop),
        cwd=tmp_path,
        env=env,
        start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    descendant = None
    try:
        pid = await asyncio.wait_for(_read_descendant_pid(ready), timeout=5)
        descendant = psutil.Process(pid)
        assert _is_running(descendant)
        assert os.getpgid(pid) == proc.pid
        spawned = cs.observe_spawned(proc.pid, expected_marker=marker)
        assert spawned.create_time is not None

        capture = cs._witnesses_for_spawn

        def slow_capture(child, identity):
            time.sleep(1.25 * _GRACE)
            return capture(child, identity)

        monkeypatch.setattr(cs, "_witnesses_for_spawn", slow_capture)
        result = await cs._bounded_cli_cleanup(proc, spawned, grace=_GRACE)

        assert not _is_running(descendant), "a witnessed descendant survived cleanup"
        # The leader records that it reaped its descendant just before it exits.
        assert reaped.exists(), "the leader never reaped its descendant"
        # Its exit status reaches the test through asyncio's child watcher. When
        # something else in the same test process collects the status first,
        # asyncio logs "Unknown child process pid" and reports 255 instead of the
        # real status; only that case is excused.
        if proc.returncode != 0:
            assert proc.returncode == 255, proc.returncode
            assert f"Unknown child process pid {proc.pid}" in caplog.text
        assert result.outcome is cs._ChildGroupCleanup.CONFIRMED_EMPTY
        assert result.error is None
        assert result.cancellation is None
        lease = SimpleNamespace(slots=[SimpleNamespace(pool="fixture")], release=Mock())
        cs._finish_child_lease(lease, result.outcome, witnesses=result.witnesses)
        lease.release.assert_called_once_with()
    finally:
        # The fixture's own stop file also ends it on an implementation that
        # ends just the leader. No numeric PID/PGID is needed for this fallback.
        stop.touch()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=5)
            if descendant is not None:
                await asyncio.wait_for(_wait_stopped(descendant), timeout=5)
