# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A chat on a persisted Branch is a Run of its own; the session row keeps its run_id."""

from __future__ import annotations

import pytest
import pytest_asyncio


@pytest_asyncio.fixture(loop_scope="function")
async def store(monkeypatch, tmp_path):
    from lionhub.state import db as module

    monkeypatch.setattr(module, "DEFAULT_DB_PATH", tmp_path / "state.db")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LIONAGI_RUN_ID", raising=False)
    # A run allocated earlier in this process would otherwise become the session's run_id.
    from lionhub.orchestration import runs as _runs

    monkeypatch.setattr(_runs, "_ALLOCATED_RUN_ID", None)
    yield module
    await module.close_shared_db()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("run_id", [None, "cli-run"])
async def test_a_chat_leaves_the_session_run_id_as_it_was(store, run_id):
    from lionagi._runs.chat import ChatRuns
    from lionagi._runs.memory import InMemoryRunRepository
    from lionagi.testing import TestBranch as ScriptedBranch
    from lionhub.orchestration import runs as _runs

    created: list[str] = []

    class Recorded(InMemoryRunRepository):
        async def create(self, spec):
            record = await super().create(spec)
            created.append(record.run_id)
            return record

    branch = ScriptedBranch.from_text(["first", "second"])
    branch._chat_runs = ChatRuns(Recorded())
    ctx = await _runs.setup_agent_persist(branch, share_db=False, run_id=run_id)
    try:
        before = await ctx["db"].get_session(ctx["session_id"])
        assert before["run_id"] == run_id
        assert await branch.communicate("one") == "first"
        assert await branch.chat_and_record("two") == "second"
        after = await ctx["db"].get_session(ctx["session_id"])
    finally:
        await _runs.teardown_agent_persist(ctx)
        await branch.mdls.shutdown()
    assert len(created) == 2
    assert after["run_id"] == run_id
    assert after["run_id"] not in created
