"""Offline fixtures used by the provider cleanup tests."""

import asyncio
import types

import pytest


@pytest.fixture
def fake_observer_boundary(offline_cli_teardown, monkeypatch):
    """Exercise the CLI observer with a fake process, admission lease and cleanup."""
    import anyio

    from lionhub.providers import _cli_subprocess as cli

    class FakeProcess:
        pid = 42424242
        returncode = None
        stdout = None
        stderr = None
        stdin = None

        def kill(self):
            pytest.fail("fake process kill must not be called")

        def terminate(self):
            pytest.fail("fake process terminate must not be called")

    class FakeLease:
        slots = (types.SimpleNamespace(pool="fake"),)

        def __init__(self):
            self.released = 0
            self.marked = 0
            self.recorded = []

        def record_child(self, pid, create_time):
            self.recorded.append((pid, create_time))

        def release(self):
            self.released += 1

        def mark_cleanup_pending(self):
            self.marked += 1

    process = FakeProcess()
    lease = FakeLease()
    seen = {"spawned": 0, "cleanup_started": 0, "cleanup_completed": 0, "interrupted": None}

    async def fake_spawn(*_args, **_kwargs):
        seen["spawned"] += 1
        return process

    async def fake_admit(**_kwargs):
        return lease

    async def fake_secrets(env):
        return env, set()

    async def fake_end(child, *, spawned=None, **_kwargs):
        assert child is process
        assert spawned is not None and spawned.pid == process.pid
        seen["cleanup_started"] += 1
        try:
            await anyio.sleep(0)
        except BaseException as exc:
            seen["interrupted"] = type(exc).__name__
            raise
        seen["cleanup_completed"] += 1
        return cli._ChildGroupCleanup.CONFIRMED_EMPTY

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(cli, "refuse_nested_agent", lambda _engine: None)
    monkeypatch.setattr(cli, "fill_declared_secrets_and_names", fake_secrets)
    monkeypatch.setattr(cli, "prepare_process_group_env", lambda _env: ({}, "fake-marker"))
    monkeypatch.setattr(cli, "child_agent_depth", lambda: 0)
    monkeypatch.setattr(cli, "admit_subagent", fake_admit)
    monkeypatch.setattr(cli, "_require_cli_executable", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_get_cli_worker_recorder", lambda: None)
    monkeypatch.setattr(
        cli,
        "observe_spawned",
        lambda pid, **_kwargs: cli.SpawnedProcess(pid, pid, 1.0, "fake-marker"),
    )
    monkeypatch.setattr(cli, "end_child_group", fake_end)
    monkeypatch.setattr(cli, "_witnesses_for_spawn", lambda *_: ((process.pid, 1.0),))
    return process, lease, seen
