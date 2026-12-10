# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""``GroupLaunch.wait_exec_error``: its bound, and the executable it reports on.

The synchronous wait read the status pipe until its end with no limit, so a launcher that
stalled before its exec held the caller for as long as it lived. An empty ``executable`` was
read as absent and the command's first word was exec'd in its place.
"""

from __future__ import annotations

import os
import subprocess
import time

import pytest

from lionagi.ln._proc import GroupLaunch

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the group launcher is POSIX only")


def test_the_exec_wait_gives_up_at_its_timeout() -> None:
    """A report that never comes ends the wait at the bound, with the status pipe closed."""
    launch = GroupLaunch(["/bin/echo", "x"])
    try:
        # Without started() this process keeps the write end open, as a launcher that stalls
        # before its exec does.
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            launch.wait_exec_error(timeout=0.2)
        elapsed = time.monotonic() - start
        assert 0.15 <= elapsed < 5.0
        assert "status" not in launch._fds
    finally:
        launch.close()


def test_a_report_written_inside_the_bound_is_read() -> None:
    launch = GroupLaunch(["/bin/echo", "x"])
    try:
        os.write(launch._fds["status_end"], b"2")
        launch.started()
        error = launch.wait_exec_error(timeout=5.0)
    finally:
        launch.close()
    assert isinstance(error, FileNotFoundError)
    assert (error.errno, error.filename) == (2, "/bin/echo")


def test_an_empty_executable_fails_as_subprocess_fails_it() -> None:
    """``executable=""`` is exec'd as given, never replaced by the command's first word."""
    with pytest.raises(OSError) as raised:
        subprocess.Popen(["/bin/echo", "x"], executable="", stdout=subprocess.DEVNULL)
    expected = raised.value

    launch = GroupLaunch(["/bin/echo", "x"], executable="")
    try:
        proc = subprocess.Popen(  # noqa: S603
            launch.argv,
            pass_fds=launch.pass_fds,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        launch.started()
        error = launch.wait_exec_error(timeout=30.0)
        out, _ = proc.communicate(timeout=30.0)
    finally:
        launch.close()

    assert out == b"", "the command's first word was exec'd in place of the empty executable"
    assert type(error) is type(expected)
    assert (error.errno, error.filename) == (expected.errno, expected.filename)
