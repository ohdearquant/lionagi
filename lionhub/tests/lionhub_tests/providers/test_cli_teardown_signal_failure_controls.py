# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A failed group signal still attempts direct-child cleanup."""

import signal
from types import SimpleNamespace

import pytest

from lionagi.ln import _proc
from lionhub.providers import _cli_subprocess as cli

pytestmark = pytest.mark.usefixtures("offline_cli_teardown")


@pytest.mark.asyncio
async def test_raising_group_signal_still_terminates_child_and_preserves_error(monkeypatch):
    actions = []
    failure = ValueError("private group identity detail")
    proc = SimpleNamespace(pid=4242, returncode=None)
    spawned = cli.SpawnedProcess(4242, 4242, 1.0)

    def terminate():
        actions.append("terminate")
        proc.returncode = 0

    def kill():
        actions.append("kill")
        proc.returncode = 0

    def group_signal(_pgid, _witnesses, _signal):
        actions.append("group")
        raise failure

    def witnessed_signal(pgid, witnesses, sig):
        assert pgid == proc.pid and witnesses == ((4242, 1.0),) and sig == signal.SIGKILL
        actions.append("backstop")
        return False

    async def exited(_proc):
        return None

    proc.terminate = terminate
    proc.kill = kill
    monkeypatch.setattr(cli, "_witnesses_for_spawn", lambda *_: ((4242, 1.0),))
    monkeypatch.setattr(cli, "signal_group_if_witnessed", witnessed_signal)
    monkeypatch.setattr(_proc, "_safe_pgid", lambda _proc: 4242)
    monkeypatch.setattr(_proc, "_signal_group_outcome", group_signal)
    monkeypatch.setattr(_proc, "_await_child_exit", exited)
    monkeypatch.setattr(_proc, "_group_has_members", lambda _pgid: False)
    result = await cli._bounded_cli_cleanup(proc, spawned, grace=0.02)
    assert result.outcome is cli._ChildGroupCleanup.UNCONFIRMED
    assert result.error is failure
    expected = ["group", "terminate"]
    if hasattr(signal, "SIGKILL"):
        expected.append("backstop")
    assert actions == [*expected, "kill"]
