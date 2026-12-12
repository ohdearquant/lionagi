# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A process the bash tool's command leaves running in the background on purpose.

The command is started through the group launcher, whose sentinel leaves the group when the
call is over and signals nothing as it goes.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import time
from pathlib import Path

import pytest

from lionagi.ln import _proc
from lionhub.tools._subprocess import _subprocess_sync

pytestmark = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")


def _members(pgid: int) -> set[int]:
    members, _ = _proc.live_group_members(pgid, marker_var=_proc._PROCESS_GROUP_MARKER)
    return {pid for pid, *_ in members}


def test_a_background_process_left_on_purpose_keeps_running_and_the_sentinel_leaves(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "background.pid"
    command = f"/bin/sleep 60 >/dev/null 2>&1 & echo $! > {shlex.quote(str(pid_file))}"
    result = _subprocess_sync(command, True, 30, str(tmp_path))
    pid = int(pid_file.read_text())
    try:
        assert result["returncode"] == 0
        assert "timed_out" not in result
        pgid = os.getpgid(pid)
        deadline = time.monotonic() + 5
        while _members(pgid) != {pid} and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _members(pgid) == {pid}
    finally:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
