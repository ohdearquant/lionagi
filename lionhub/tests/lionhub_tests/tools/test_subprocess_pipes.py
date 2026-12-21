# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A bash-tool command's output pipes are closed when the call returns.

Left open, each call hands two readers to the garbage collector, which reports them as
unclosed files during whatever code happens to run when it collects.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from lionhub.tools import _subprocess as subprocess_mod

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the group launcher is POSIX only")


@pytest.fixture
def spawned(monkeypatch) -> list[subprocess.Popen]:
    procs: list[subprocess.Popen] = []

    class _Recorded(subprocess.Popen):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            procs.append(self)

    monkeypatch.setattr(subprocess_mod.subprocess, "Popen", _Recorded)
    return procs


def test_a_command_that_exits_leaves_both_pipes_closed(spawned) -> None:
    result = subprocess_mod._subprocess_sync(["/bin/echo", "hi"], False, 10.0, None)

    assert result["returncode"] == 0 and result["stdout"] == "hi\n"
    (proc,) = spawned
    assert proc.stdout.closed and proc.stderr.closed


def test_a_command_ended_at_its_timeout_leaves_both_pipes_closed(spawned) -> None:
    result = subprocess_mod._subprocess_sync(["/bin/sleep", "30"], False, 0.3, None)

    assert result.get("timed_out") is True
    (proc,) = spawned
    # Nothing outside the group held the pipes, so both drains reached their end in the grace.
    assert proc.stdout.closed and proc.stderr.closed


def test_a_pipe_held_past_the_call_closes_when_its_drain_reaches_the_end(spawned) -> None:
    # The command leaves a process in a session of its own holding both pipes for 4 s, past the
    # timeout and the cleanup grace, so the call returns while both drains are still reading.
    holder = (
        "import subprocess, time; "
        "subprocess.Popen(['/bin/sleep', '4'], start_new_session=True); "
        "time.sleep(30)"
    )
    result = subprocess_mod._subprocess_sync([sys.executable, "-c", holder], False, 1.5, None)

    assert result.get("timed_out") is True
    (proc,) = spawned
    assert not proc.stdout.closed and not proc.stderr.closed
    # The holder exits, each drain reaches the end, and closes its pipe.
    ends = time.monotonic() + 15
    while not (proc.stdout.closed and proc.stderr.closed) and time.monotonic() < ends:
        time.sleep(0.05)
    assert proc.stdout.closed and proc.stderr.closed
