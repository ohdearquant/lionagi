# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A command node's runner, without Seatbelt: what it starts, keeps and ends (H3, H9).

The policy itself is passed in by the flow; these arms pass none, so they run on any POSIX
host. The arms that run under the real policy carry the ``seatbelt`` marker.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lionagi.ln._proc import _PROCESS_GROUP_MARKER, raw_create_time
from lionhub.orchestration.flow import command as command_module
from lionhub.orchestration.flow.command import (
    END_GRACE_SECONDS,
    KEPT_STREAM_BYTES,
    PIPE_GRACE_SECONDS,
    approve_command,
    build_command_env,
    end_recorded_group,
    make_workspace,
    recorded_group_gone,
    run_command,
    run_command_node,
)
from lionhub.tools import _seatbelt

pytestmark = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX")

PY = sys.executable


def _env(tmp_path: Path, **entry_env: str) -> dict[str, str]:
    home = tmp_path / "home"
    tmp = tmp_path / "tmp"
    out = tmp_path / "out"
    for path in (home, tmp, out):
        path.mkdir(exist_ok=True)
    return build_command_env(
        entry_env,
        home=str(home),
        tmpdir=str(tmp),
        input_file=str(tmp_path / "input.json"),
        output_dir=str(out),
    )


async def _run(tmp_path: Path, argv: list[str], *, deadline: int = 30, **kwargs):
    return await run_command(
        argv,
        cwd=tmp_path,
        env=kwargs.pop("env", None) or _env(tmp_path),
        deadline_seconds=deadline,
        sandbox=None,
        **kwargs,
    )


def _text(result: dict, stream: str) -> str:
    return base64.b64decode(result[stream]).decode()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers signal 0; it has exited.
    import psutil

    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [0, 3])
async def test_an_exit_keeps_its_code_and_both_streams(tmp_path, code):
    result = await _run(
        tmp_path,
        [PY, "-c", f"import sys; print('out'); print('err', file=sys.stderr); sys.exit({code})"],
    )
    assert result["status"] == ("completed" if code == 0 else "failed")
    assert (result["exit_code"], result["signal"]) == (code, None)
    assert (_text(result, "stdout"), _text(result, "stderr")) == ("out\n", "err\n")
    assert (result["stdout_omitted"], result["stderr_omitted"]) == (0, 0)
    assert (result["stdout_cut"], result["stderr_cut"]) == (False, False)
    assert result["group_gone"] is True
    assert result["deadline_seconds"] == 30
    assert set(result) == {
        "status",
        "exit_code",
        "signal",
        "elapsed_seconds",
        "deadline_seconds",
        "stdout",
        "stderr",
        "stdout_omitted",
        "stderr_omitted",
        "stdout_cut",
        "stderr_cut",
        "group_gone",
    }


@pytest.mark.asyncio
async def test_output_past_the_cap_keeps_the_last_bytes_and_counts_the_rest(tmp_path):
    extra = 1000
    script = (
        "import sys; w = sys.stdout.buffer.write; "
        f"w(b'a' * {extra}); w(b'b' * {KEPT_STREAM_BYTES - 1}); w(b'z'); sys.stdout.flush()"
    )
    result = await _run(tmp_path, [PY, "-c", script])
    kept = base64.b64decode(result["stdout"])
    assert len(kept) == KEPT_STREAM_BYTES
    assert kept == b"b" * (KEPT_STREAM_BYTES - 1) + b"z"
    assert result["stdout_omitted"] == extra
    assert result["stdout_cut"] is False


@pytest.mark.asyncio
async def test_a_command_past_its_deadline_ends_timed_out(tmp_path):
    started = time.monotonic()
    result = await _run(tmp_path, [PY, "-c", "import time; time.sleep(30)"], deadline=1)
    assert result["status"] == "timed_out"
    assert result["signal"] == signal.SIGTERM
    assert result["exit_code"] is None
    assert result["group_gone"] is True
    assert time.monotonic() - started < 1 + END_GRACE_SECONDS + PIPE_GRACE_SECONDS + 3


@pytest.mark.asyncio
async def test_a_command_that_ignores_sigterm_is_killed(tmp_path):
    script = (
        "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(30)"
    )
    result = await _run(tmp_path, [PY, "-c", script], deadline=1)
    assert result["status"] == "timed_out"
    assert result["signal"] == signal.SIGKILL
    assert _text(result, "stdout") == "ready\n"
    assert result["group_gone"] is True


@pytest.mark.asyncio
async def test_arguments_reach_the_program_unchanged(tmp_path):
    arguments = ["$HOME", "`id`", "a; rm -rf /", "${PATH}", "'quoted'", '"double"']
    result = await _run(
        tmp_path, [PY, "-c", "import json, sys; print(json.dumps(sys.argv[1:]))", *arguments]
    )
    assert json.loads(_text(result, "stdout")) == arguments


@pytest.mark.asyncio
async def test_the_flows_environment_does_not_reach_the_command(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-flow-secret")
    monkeypatch.setenv("GIT_DIR", str(tmp_path))
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/nowhere.dylib")
    env = _env(tmp_path, EXTRA="from the approval")
    result = await _run(
        tmp_path,
        [PY, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        env=env,
    )
    seen = json.loads(_text(result, "stdout"))
    # Python and the OS may add a few variables of their own at start; none is the flow's.
    for name in ("ANTHROPIC_API_KEY", "GIT_DIR", "DYLD_INSERT_LIBRARIES"):
        assert name not in seen
    expected = {**env, _PROCESS_GROUP_MARKER: seen[_PROCESS_GROUP_MARKER]}
    assert {name: seen[name] for name in expected} == expected
    assert seen["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert seen["EXTRA"] == "from the approval"
    assert len(seen[_PROCESS_GROUP_MARKER]) >= 32


@pytest.mark.asyncio
async def test_the_approvals_path_finds_a_program_outside_usr_bin(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    program = tools / "flow-tool"
    program.write_text("#!/bin/sh\necho found-outside\n")
    program.chmod(0o755)
    env = _env(tmp_path, PATH=f"{tools}:/usr/bin:/bin", LANG="C")
    result = await _run(tmp_path, ["/bin/sh", "-c", "flow-tool; echo $LANG"], env=env)
    assert _text(result, "stdout") == "found-outside\nC\n"


@pytest.mark.asyncio
async def test_the_command_holds_only_its_input_and_two_pipes(tmp_path):
    # Descriptors this process holds while the command starts, one of them inheritable and
    # one standing for the run's lease file: none may reach the command.
    lease = os.open(tmp_path / "lease", os.O_CREAT | os.O_RDWR, 0o600)
    shared_read, shared_write = os.pipe()
    os.set_inheritable(shared_write, True)
    script = (
        "import json, os, stat\n"
        "held = []\n"
        "for fd in range(4096):\n"
        "    try:\n"
        "        info = os.fstat(fd)\n"
        "    except OSError:\n"
        "        continue\n"
        "    kind = 'chr' if stat.S_ISCHR(info.st_mode) else 'fifo' if stat.S_ISFIFO(info.st_mode) else 'other'\n"
        "    held.append([fd, kind, info.st_rdev if kind == 'chr' else None])\n"
        "print(json.dumps(held))\n"
    )
    try:
        result = await _run(tmp_path, [PY, "-I", "-S", "-c", script])
    finally:
        for fd in (lease, shared_read, shared_write):
            os.close(fd)
    held = json.loads(_text(result, "stdout"))
    assert [fd for fd, _, _ in held] == [0, 1, 2]
    assert held[0][1:] == ["chr", os.stat("/dev/null").st_rdev]
    assert [kind for _, kind, _ in held[1:]] == ["fifo", "fifo"]


@pytest.mark.asyncio
async def test_the_start_is_reported_with_the_group_before_the_deadline_runs(tmp_path):
    seen: list[dict] = []
    reported = tmp_path / "reported"

    async def on_started(group: dict) -> None:
        seen.append(dict(group))
        reported.write_text("")

    # The leader runs until the report is made, so its start time is read while it lives: a
    # leader that has exited and been collected before the read has no start time to report.
    script = f"import os, time\nwhile not os.path.exists({str(reported)!r}): time.sleep(0.01)\n"
    await _run(tmp_path, [PY, "-c", script], on_started=on_started)
    assert len(seen) == 1
    group = seen[0]
    assert group["pgid"] == group["pid"]
    assert isinstance(group["start_time"], float)


@pytest.mark.asyncio
async def test_a_leader_gone_before_its_start_is_read_is_reported_without_one(
    tmp_path, monkeypatch
):
    # The start time cannot be read once the leader has been collected, which the event
    # loop's child watcher may do before the runner reads it. The report says so, and the
    # command still runs to its result.
    monkeypatch.setattr(command_module, "observe_process_group_leader", lambda *a, **k: None)
    seen: list[dict] = []

    async def on_started(group: dict) -> None:
        seen.append(dict(group))

    result = await _run(tmp_path, [PY, "-c", "print('ran')"], on_started=on_started)
    assert [group["start_time"] for group in seen] == [None]
    assert seen[0]["pgid"] == seen[0]["pid"]
    assert result["status"] == "completed"
    assert _text(result, "stdout") == "ran\n"
    assert result["group_gone"] is True


@pytest.mark.asyncio
async def test_a_failed_start_record_ends_the_command_and_is_raised(tmp_path):
    seen: list[int] = []

    async def on_started(group: dict) -> None:
        seen.append(group["pid"])
        raise OSError("the checkpoint could not be written")

    with pytest.raises(OSError, match="could not be written"):
        await _run(tmp_path, [PY, "-c", "import time; time.sleep(30)"], on_started=on_started)
    assert seen and not _alive(seen[0])


@pytest.mark.asyncio
async def test_a_cancelled_command_is_ended_before_the_cancel_is_raised(tmp_path):
    started = asyncio.Event()
    pids: list[int] = []

    async def on_started(group: dict) -> None:
        pids.append(group["pid"])
        started.set()

    script = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
    task = asyncio.ensure_future(_run(tmp_path, [PY, "-c", script], on_started=on_started))
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _alive(pids[0])


@pytest.mark.asyncio
async def test_a_launch_failure_fails_the_node_with_its_reason(tmp_path):
    result = await _run(tmp_path, [str(tmp_path / "missing-program")])
    assert result["status"] == "failed"
    assert result["reason"] == "command.launch_failed"
    assert (result["exit_code"], result["signal"], result["group_gone"]) == (None, None, None)


@pytest.mark.asyncio
async def test_a_member_left_in_the_group_is_ended_after_the_leader_exits(tmp_path):
    pid_file = tmp_path / "member.pid"
    member = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(30)"
    script = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {member!r}, {str(pid_file)!r}], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"[time.sleep(0.05) for _ in range(200) if not __import__('os').path.exists({str(pid_file)!r})]"
    )
    result = await _run(tmp_path, [PY, "-c", script])
    assert result["status"] == "completed"
    assert result["group_gone"] is True
    assert not _alive(int(pid_file.read_text()))


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS hides a platform binary's environment")
async def test_a_platform_binary_left_in_the_group_is_ended_after_the_leader_exits(tmp_path):
    pid_file = tmp_path / "member.pid"
    # macOS discloses no environment for /bin/sleep, so once the shell has exited nothing
    # the command started can show the group is this launch's.
    script = f"/bin/sleep 30 >/dev/null 2>&1 & echo $! > {str(pid_file)!r}; exit 0"
    try:
        result = await _run(tmp_path, ["/bin/sh", "-c", script])
        alive = _alive(int(pid_file.read_text()))
    finally:
        if pid_file.exists():
            with __import__("contextlib").suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
    assert result["status"] == "completed"
    assert result["group_gone"] is True
    assert not alive


@pytest.mark.asyncio
async def test_a_process_that_left_the_group_with_a_pipe_holds_the_node_one_second(tmp_path):
    pid_file = tmp_path / "escaped.pid"
    escaped = (
        "import os, sys, time; os.setsid(); open(sys.argv[1], 'w').write(str(os.getpid())); "
        "time.sleep(30)"
    )
    script = (
        "import os, subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {escaped!r}, {str(pid_file)!r}]); "
        f"[time.sleep(0.05) for _ in range(200) if not os.path.exists({str(pid_file)!r})]; "
        "print('leader done', flush=True)"
    )
    started = time.monotonic()
    try:
        result = await _run(tmp_path, [PY, "-c", script])
        took = time.monotonic() - started
    finally:
        if pid_file.exists():
            with __import__("contextlib").suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
    assert result["status"] == "completed"
    assert _text(result, "stdout") == "leader done\n"
    assert (result["stdout_cut"], result["stderr_cut"]) == (True, True)
    # The escaped process is outside the group, so the group itself is empty.
    assert result["group_gone"] is True
    assert took < result["elapsed_seconds"] + PIPE_GRACE_SECONDS + 2


def _orphan(*argv: str) -> int:
    """Start *argv* as a session leader whose parent has already exited, as after a crash."""
    launcher = (
        "import subprocess, sys; "
        "p = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True); "
        "print(p.pid)"
    )
    done = subprocess.run(
        [PY, "-c", launcher, *argv], capture_output=True, text=True, check=True, timeout=30
    )
    return int(done.stdout)


def _wait_until(predicate, what: str, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting until {what}")
        time.sleep(0.05)


def _wait_gone(pid: int) -> None:
    import psutil

    _wait_until(lambda: not psutil.pid_exists(pid), f"process {pid} is gone")


def _kill(*pids: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue
        _wait_gone(pid)


# A leader that starts a member in its group, writes the member's pid to argv[1], and exits
# once argv[2] exists.
_LEADER_WITH_MEMBER = (
    "import os, subprocess, sys, time; "
    "m = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
    "open(sys.argv[1] + '.part', 'w').write(str(m.pid)); "
    "os.rename(sys.argv[1] + '.part', sys.argv[1]); "
    "[time.sleep(0.05) for _ in range(1200) if not os.path.exists(sys.argv[2])]"
)

_LEADER_ALONE = (
    "import os, sys, time; "
    "[time.sleep(0.05) for _ in range(1200) if not os.path.exists(sys.argv[1])]"
)


def _start_time(pid: int) -> float:
    import psutil

    return raw_create_time(psutil.Process(pid))


def _no_signals(monkeypatch) -> list[tuple[int, int]]:
    """Record every group signal other than the probe signal 0, and send none of them."""
    sent: list[tuple[int, int]] = []
    real = os.killpg

    def killpg(pgid: int, sig: int) -> None:
        if sig == 0:
            return real(pgid, sig)
        sent.append((pgid, sig))
        return None

    monkeypatch.setattr(os, "killpg", killpg)
    return sent


@pytest.mark.asyncio
async def test_a_resume_ends_a_recorded_group_whose_leader_still_runs(tmp_path, monkeypatch):
    leader = _orphan(PY, "-c", "import time; time.sleep(60)")
    try:
        group = {"pgid": leader, "pid": leader, "start_time": _start_time(leader)}
        sent: list[tuple[int, int]] = []
        real = os.killpg

        def killpg(pgid: int, sig: int) -> None:
            if sig != 0:
                sent.append((pgid, sig))
            real(pgid, sig)

        monkeypatch.setattr(os, "killpg", killpg)
        assert await end_recorded_group(group) is True
        assert sent[:1] == [(leader, signal.SIGTERM)]
        _wait_gone(leader)
    finally:
        monkeypatch.undo()
        _kill(leader)


@pytest.mark.asyncio
async def test_a_resume_with_the_leader_dead_and_the_group_empty_finds_the_group_gone(
    tmp_path, monkeypatch
):
    go = tmp_path / "go"
    leader = _orphan(PY, "-c", _LEADER_ALONE, str(go))
    try:
        group = {"pgid": leader, "pid": leader, "start_time": _start_time(leader)}
        go.touch()
        _wait_gone(leader)
        sent = _no_signals(monkeypatch)
        assert await end_recorded_group(group) is True
        assert recorded_group_gone(group) is True
        assert sent == []
    finally:
        monkeypatch.undo()
        _kill(leader)


@pytest.mark.asyncio
async def test_a_group_held_by_a_live_member_after_its_leader_died_is_not_signalled(
    tmp_path, monkeypatch
):
    member_file, go = tmp_path / "member.pid", tmp_path / "go"
    leader = _orphan(PY, "-c", _LEADER_WITH_MEMBER, str(member_file), str(go))
    member = None
    try:
        _wait_until(member_file.exists, "the member has started")
        member = int(member_file.read_text())
        group = {"pgid": leader, "pid": leader, "start_time": _start_time(leader)}
        go.touch()
        _wait_gone(leader)
        assert os.getpgid(member) == leader

        sent = _no_signals(monkeypatch)
        assert await end_recorded_group(group) is None
        assert recorded_group_gone(group) is None
        assert sent == []
        assert os.getpgid(member) == leader

        # The same record, read again once that process has ended: gone, still unsignalled.
        monkeypatch.undo()
        _kill(member)
        sent = _no_signals(monkeypatch)
        assert recorded_group_gone(group) is True
        assert await end_recorded_group(group) is True
        assert sent == []
    finally:
        monkeypatch.undo()
        _kill(leader, *([member] if member is not None else []))


@pytest.mark.asyncio
async def test_a_recorded_pid_now_held_by_another_process_is_not_signalled(tmp_path, monkeypatch):
    other = _orphan(PY, "-c", "import time; time.sleep(60)")
    try:
        # The recorded leader started earlier than the process that has its number now.
        group = {"pgid": other, "pid": other, "start_time": _start_time(other) - 1000}
        sent = _no_signals(monkeypatch)
        assert await end_recorded_group(group) is None
        assert recorded_group_gone(group) is None
        assert sent == []
        assert os.getpgid(other) == other
    finally:
        monkeypatch.undo()
        _kill(other)


def test_no_recorded_group_is_not_gone():
    for group in (None, {}, {"pgid": 1, "pid": 1, "start_time": 0.0}, {"pgid": "9"}):
        assert recorded_group_gone(group) is None


@pytest.mark.asyncio
async def test_a_command_runs_under_its_resolved_path_not_the_approved_name(tmp_path, monkeypatch):
    # A program that reads its name sees the path the approval resolved and checked, never the
    # name of the link that was approved (H11).
    monkeypatch.setattr(
        _seatbelt.SeatbeltPolicy, "for_command", classmethod(lambda cls, *a, **k: None)
    )
    program = tmp_path / "real-program"
    program.write_text('#!/bin/sh\necho "$0"\n')
    program.chmod(0o755)
    approved = tmp_path / "approved-name"
    approved.symlink_to(program)
    entry = {"argv": [str(approved)], "network": False, "max_deadline_seconds": None, "env": {}}
    monkeypatch.setattr(command_module, "read_flow_commands", lambda: [entry])
    result = await run_command_node(
        approve_command([str(approved)], 30, [entry]),
        node_id="c",
        execution=1,
        results={},
        workspace=make_workspace(tmp_path / "workspace"),
        output_dir=tmp_path / "output",
        executions_root=tmp_path / "executions",
        deny_read=[],
    )
    assert result["status"] == "completed"
    assert _text(result, "stdout") == f"{os.path.realpath(program)}\n"
