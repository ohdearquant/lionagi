# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A CLI child's group keeps a member teardown can read after the CLI itself has exited.

macOS discloses no environment for a platform binary, so a group the CLI left holding only such
a descendant had no member proving it was this spawn's, nothing was signalled, and the
descendant outlived the call. The spawn now goes through a launcher that forks a sentinel into
the group (``lionagi.ln._proc.GroupLaunch``). These tests pin what that changes and what it
must leave as it was.
"""

from __future__ import annotations

import contextlib
import errno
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

from lionagi._provider_errors import _WorkerSpawnAdmissionError
from lionagi.ln import _group_launcher, _proc
from lionhub.providers import _cli_subprocess
from lionhub.providers._cli_subprocess import ndjson_from_cli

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


async def _run(cmd: list[str], **kwargs) -> list[dict]:
    return [obj async for obj in ndjson_from_cli(cmd, **kwargs)]


async def _launch(command: list[str], marker: str) -> tuple[_proc.GroupLaunch, subprocess.Popen]:
    launch = _proc.GroupLaunch(command)
    proc = subprocess.Popen(  # noqa: S603
        launch.argv,
        pass_fds=launch.pass_fds,
        start_new_session=True,
        env={**os.environ, _proc._PROCESS_GROUP_MARKER: marker},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    launch.started()
    assert await launch.exec_error() is None
    return launch, proc


def _end(launch: _proc.GroupLaunch, proc: subprocess.Popen) -> None:
    launch.close()
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(5)


def _members(pgid: int) -> list[int]:
    pids, complete = _proc.group_member_pids(pgid)
    assert complete, "the process table could not be read"
    return sorted(pids)


@darwin_only
@pytest.mark.parametrize("hook_raises", [False, True], ids=["clean-exit", "clean-exit-hook-raises"])
async def test_a_platform_binary_the_cli_leaves_in_its_group_is_ended(
    tmp_path: Path, hook_raises: bool
) -> None:
    pid_file = tmp_path / "survivor.pid"
    script = (
        f"/bin/sleep 30 </dev/null >/dev/null 2>&1 & echo $! > {shlex.quote(str(pid_file))}; "
        'echo \'{"type": "hello"}\'; echo a diagnostic >&2; exit 0'
    )

    def on_clean_exit(stderr: str, unread: str | None) -> None:
        if hook_raises:
            raise RuntimeError("the turn was empty")

    try:
        if hook_raises:
            with pytest.raises(RuntimeError, match="the turn was empty"):
                await _run(["/bin/sh", "-c", script], on_clean_exit=on_clean_exit)
        else:
            objs = await _run(["/bin/sh", "-c", script], on_clean_exit=on_clean_exit)
            assert objs == [{"type": "hello"}]
        ended = _gone_within(int(pid_file.read_text()), 5.0)
    finally:
        with contextlib.suppress(OSError, ValueError):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
    assert ended, "the descendant outlived the call"


async def test_the_sentinel_witnesses_only_its_own_spawn_after_the_command_exits() -> None:
    ours, ours_proc = await _launch(["/usr/bin/true"], "ours")
    other, other_proc = await _launch(
        [sys.executable, "-c", "import time; time.sleep(30)"], "other"
    )
    try:
        assert ours_proc.wait(5) == 0
        # Our command has exited and been reaped, as at teardown, and our group still has a
        # member that carries our marker.
        reaped = types.SimpleNamespace(pid=ours_proc.pid, returncode=0)
        assert _proc.capture_group_witnesses(
            reaped, expected_leader_created=time.time(), expected_marker="ours"
        )
        # The number teardown would signal now names another spawn's group, as a reused
        # number would. Nothing in that group carries our marker, so it is not ours.
        reused = types.SimpleNamespace(pid=other_proc.pid, returncode=0)
        witnesses = _proc.capture_group_witnesses(
            reused, expected_leader_created=time.time(), expected_marker="ours"
        )
        assert witnesses == ()
        assert _proc.signal_group_if_witnessed(other_proc.pid, witnesses, signal.SIGKILL) is False
        assert other_proc.poll() is None
        # The same read, given the other spawn's marker, does find its sentinel.
        assert _proc.capture_group_witnesses(
            reused, expected_leader_created=time.time(), expected_marker="other"
        )
    finally:
        _end(ours, ours_proc)
        _end(other, other_proc)


async def test_closing_the_lifeline_ends_the_sentinel() -> None:
    launch, proc = await _launch(["/usr/bin/true"], "lifeline")
    try:
        assert proc.wait(5) == 0
        sentinels = _members(proc.pid)
        assert len(sentinels) == 1
        launch.close()
        assert _gone_within(sentinels[0], 5.0), "the sentinel outlived its lifeline"
    finally:
        _end(launch, proc)


async def test_a_clean_run_whose_sentinel_cannot_be_read_releases_its_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_marker = _proc.process_marker

    def no_environment_for_the_sentinel(pid: int, marker_var: str) -> tuple[str, str | None]:
        # As where sys.executable is a platform binary: the sentinel discloses no environment,
        # so after the CLI exits no member of its group carries the marker.
        with contextlib.suppress(psutil.Error):
            if _group_launcher._SENTINEL in psutil.Process(pid).cmdline():
                return "found", None
        return read_marker(pid, marker_var)

    outcomes: list[object] = []
    finish = _cli_subprocess._finish_child_lease

    def record(lease, outcome, **kwargs) -> None:
        outcomes.append(outcome)
        finish(lease, outcome, **kwargs)

    monkeypatch.setattr(_proc, "process_marker", no_environment_for_the_sentinel)
    monkeypatch.setattr(_cli_subprocess, "_finish_child_lease", record)
    assert await _run(["/bin/sh", "-c", 'echo \'{"type": "hello"}\'']) == [{"type": "hello"}]
    # Confirmed empty is the outcome that releases the run's admission slots; any other keeps
    # them held until this process exits.
    assert outcomes == [_cli_subprocess._ChildGroupCleanup.CONFIRMED_EMPTY]


async def test_the_stream_ends_as_soon_as_the_cli_exits_cleanly() -> None:
    started = time.monotonic()
    assert await _run([sys.executable, "-c", "print('{\"n\": 1}')"]) == [{"n": 1}]
    # A sentinel holding the CLI's stdout would keep the stream open for the drain grace.
    assert time.monotonic() - started < 5.0


async def test_the_spawned_pid_is_the_clis_and_leads_its_group() -> None:
    spawned = []
    code = "import json, os; print(json.dumps({'pid': os.getpid(), 'pgid': os.getpgrp()}))"
    objs = await _run([sys.executable, "-c", code], on_spawn=spawned.append)
    assert objs == [{"pid": spawned[0].pid, "pgid": spawned[0].pid}]
    assert spawned[0].pgid == spawned[0].pid


@pytest.mark.parametrize(
    ("code", "status"),
    [("import sys; sys.exit(3)", "3"), ("import os; os.kill(os.getpid(), 9)", "-9")],
    ids=["exit-3", "killed-by-signal"],
)
async def test_the_clis_exit_status_passes_through(code: str, status: str) -> None:
    with pytest.raises(RuntimeError, match=rf"exited with code {status}\b"):
        await _run([sys.executable, "-c", code])


async def test_the_cli_holds_no_descriptor_past_its_standard_streams() -> None:
    code = (
        "import json, os\n"
        "held = []\n"
        "for fd in range(3, 256):\n"
        "    try:\n"
        "        os.fstat(fd)\n"
        "    except OSError:\n"
        "        continue\n"
        "    held.append(fd)\n"
        "print(json.dumps({'held': held}))\n"
    )
    assert await _run([sys.executable, "-c", code]) == [{"held": []}]


async def test_the_cli_has_no_child_it_did_not_start() -> None:
    # A CLI that waits for every child before it exits would otherwise wait on the sentinel,
    # which ends only once the CLI's group is torn down.
    code = (
        "import json, os\n"
        "try:\n"
        "    os.waitpid(-1, os.WNOHANG)\n"
        "    children = True\n"
        "except ChildProcessError:\n"
        "    children = False\n"
        "print(json.dumps({'children': children}))\n"
    )
    assert await _run([sys.executable, "-c", code]) == [{"children": False}]


async def test_a_program_that_is_not_there_is_refused_before_any_launch(tmp_path: Path) -> None:
    with pytest.raises(_WorkerSpawnAdmissionError):
        await _run([str(tmp_path / "missing")])


async def test_a_program_that_cannot_be_executed_raises_its_exec_error(tmp_path: Path) -> None:
    program = tmp_path / "not-a-program"
    program.write_bytes(b"\x00\x01 not an executable format\n")
    program.chmod(0o755)
    with pytest.raises(OSError) as raised:
        await _run([str(program)])
    assert (raised.value.errno, raised.value.filename) == (errno.ENOEXEC, str(program))


async def test_the_cli_starts_with_sigpipe_at_its_default() -> None:
    stderr: list[str] = []
    script = "/usr/bin/yes | /usr/bin/head -n 1 >/dev/null; echo '{\"done\": true}'"
    objs = await _run(
        ["/bin/sh", "-c", script], on_clean_exit=lambda text, _unread: stderr.append(text)
    )
    assert objs == [{"done": True}]
    # With SIGPIPE ignored, yes is told of the closed pipe by a failed write and says so.
    assert "Broken pipe" not in stderr[0]


@pytest.mark.parametrize("pgid", [1, 0, -1, True, 2.0, None])
async def test_the_wait_for_the_sentinel_never_probes_a_number_that_is_not_a_childs(
    monkeypatch, pgid
) -> None:
    probes: list[tuple] = []

    def killpg(*args):
        probes.append(args)
        raise ProcessLookupError

    monkeypatch.setattr(_proc.os, "killpg", killpg)
    await _cli_subprocess._wait_group_empty(pgid)
    assert probes == []
    # The same wait probes a child's group number.
    await _cli_subprocess._wait_group_empty(4_000_000)
    assert probes == [(4_000_000, 0)]
