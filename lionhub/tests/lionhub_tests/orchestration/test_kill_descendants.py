# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Stopping a run also stops the commands it started, wherever they run."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

import lionhub.orchestration.kill as kill_service
from lionagi.ln._proc import process_create_time

pytestmark = pytest.mark.skipif(os.name != "posix", reason="sessions and signals are POSIX")

# argv: ready file, "obey" or "ignore" for this process, the same for its child, the child's
# argv[0]. The child leads a session of its own, as a tool command of an agent CLI can.
_RUNNER = """
import json, os, signal, subprocess, sys, time

ready, own, child, name = sys.argv[1:]
if own == "ignore":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
code = (
    "import signal, sys, time\\n"
    + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n" if child == "ignore" else "")
    + "sys.stdout.write('up\\\\n'); sys.stdout.flush()\\ntime.sleep(60)\\n"
)
proc = subprocess.Popen(
    [name, "-c", code],
    executable=sys.executable,
    start_new_session=True,
    stdout=subprocess.PIPE,
)
proc.stdout.readline()
with open(ready + ".tmp", "w") as out:
    json.dump({"child": proc.pid}, out)
os.replace(ready + ".tmp", ready)
time.sleep(60)
"""


@pytest.fixture
def start_runner(tmp_path: Path):
    """Start a runner with one child in its own session; end both afterwards."""
    owned: list[tuple[int, float]] = []
    runners: list[subprocess.Popen] = []

    def start(*, own: str = "obey", child: str = "obey", name: str = sys.executable):
        ready = tmp_path / f"ready-{len(runners)}.json"
        runner = subprocess.Popen(  # noqa: S603 — this fixture owns both processes
            [sys.executable, "-c", _RUNNER, str(ready), own, child, name],
            stdout=subprocess.DEVNULL,
        )
        runners.append(runner)
        deadline = time.monotonic() + 20.0
        while not ready.exists():
            assert runner.poll() is None, "the runner exited before it started its child"
            assert time.monotonic() < deadline, "the runner did not become ready"
            time.sleep(0.01)
        child_pid = json.loads(ready.read_text())["child"]
        state, created = process_create_time(child_pid)
        assert state == "found"
        owned.append((child_pid, created))
        assert os.getpgid(child_pid) == child_pid != os.getpgid(runner.pid)
        return runner, (child_pid, created)

    yield start
    for runner in runners:
        if runner.poll() is None:
            runner.kill()
        runner.wait(timeout=5)
    for pid, created in owned:
        if process_create_time(pid) == ("found", created):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def _is_running(process: tuple[int, float]) -> bool:
    pid, created = process
    return process_create_time(pid) == ("found", created)


def _stop(descendants: list[tuple[int, float]]) -> float:
    """Stop them as a kill does; return how long it waited."""
    waited = 0.0
    for pause in kill_service._stopping_descendants(descendants, grace_seconds=0):
        waited += pause
        time.sleep(pause)
    return waited


@pytest.mark.parametrize("child", ["obey", "ignore"])
@pytest.mark.parametrize(("own", "outcome"), [("obey", "sigterm"), ("ignore", "sigkill")])
def test_a_command_in_its_own_session_ends_with_its_run(start_runner, own, outcome, child):
    runner, command = start_runner(own=own, child=child)

    assert kill_service._terminate_pid(runner.pid, grace_seconds=0.5) == outcome

    assert not _is_running(command)


@pytest.mark.parametrize("name", ["li", "/opt/venv/bin/li"])
def test_another_run_below_the_stopped_one_is_left_to_its_own_kill(start_runner, name):
    runner, nested = start_runner(name=name)
    assert psutil.Process(nested[0]).cmdline()[0] == name

    assert kill_service._terminate_pid(runner.pid, grace_seconds=0.5) == "sigterm"

    assert _is_running(nested)


def test_a_run_that_was_not_stopped_keeps_its_commands(start_runner, monkeypatch):
    runner, command = start_runner()
    monkeypatch.setattr(
        kill_service, "_finish_termination", lambda target, signals: "permission_denied"
    )
    monkeypatch.setattr(kill_service, "_process_exited", lambda pid: False)

    assert kill_service._terminate_pid(runner.pid, grace_seconds=0) == "permission_denied"

    assert _is_running(command)


def test_a_pid_that_names_another_process_is_never_signalled(start_runner, monkeypatch):
    _, (pid, created) = start_runner()
    sent: list[tuple[int, int]] = []
    with monkeypatch.context() as patched:
        patched.setattr(kill_service.os, "kill", lambda *args: sent.append(args))
        assert _stop([(pid, created - 60.0)]) == 0

    assert sent == []
    assert _is_running((pid, created))


def test_a_command_that_cannot_be_stopped_is_reported(start_runner, monkeypatch):
    _, command = start_runner()
    warnings: list[str] = []

    def refuse(pid, sig):
        raise PermissionError(1, "not permitted")

    with monkeypatch.context() as patched:
        patched.setattr(kill_service, "_DESCENDANT_GRACE_SECONDS", 0.1)
        patched.setattr(kill_service, "warn", warnings.append)
        patched.setattr(kill_service.os, "kill", refuse)
        assert _stop([command]) > 0

    assert len(warnings) == 1 and str(command[0]) in warnings[0]


def test_the_process_doing_the_kill_is_never_one_of_the_commands():
    """A run can be stopped by a command it started itself, which must finish its work."""
    parent = psutil.Process().parent()
    assert parent is not None
    assert os.getpid() in {child.pid for child in parent.children(recursive=True)}

    found = {pid for pid, _ in kill_service._snapshot_descendants(parent.pid)}

    assert os.getpid() not in found
