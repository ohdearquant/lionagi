# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for run lifecycle signal emission and ReAct double-wrap fix."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from lionagi.session.branch import Branch
from lionagi.session.session import Session
from lionagi.session.signal import RunEnd, RunFailed, RunStart

# R1 — Branch.ReAct() emits exactly ONE RunStart (no double-wrap)


async def test_react_emits_exactly_one_run_start():
    """Branch.ReAct() must emit a single RunStart regardless of extension count."""
    s = Session()
    starts = []
    ends = []
    s.observe(RunStart, lambda sig, _: starts.append(sig))
    s.observe(RunEnd, lambda sig, _: ends.append(sig))

    from lionagi.operations.ReAct.utils import Analysis, ReActAnalysis

    call_count = 0

    async def mock_operate(*args, **kw):
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            return ReActAnalysis(analysis="thinking", extension_needed=False)
        return Analysis(answer="done")

    with patch(
        "lionagi.operations.operate.operate.operate",
        new=AsyncMock(side_effect=mock_operate),
    ):
        await s.default_branch.ReAct(
            instruct={"instruction": "solve it"},
            extension_allowed=False,
        )

    assert len(starts) == 1, f"expected 1 RunStart, got {len(starts)}: double-wrap present"
    assert len(ends) == 1, f"expected 1 RunEnd, got {len(ends)}"


async def test_react_emits_run_failed_on_exception():
    """Branch.ReAct() must emit RunFailed when the inner call raises."""
    s = Session()
    failures = []
    ends = []
    s.observe(RunFailed, lambda sig, _: failures.append(sig.data))
    s.observe(RunEnd, lambda sig, _: ends.append(sig))

    async def boom_operate(*args, **kw):
        raise ValueError("react-failed")

    with patch(
        "lionagi.operations.operate.operate.operate",
        new=AsyncMock(side_effect=boom_operate),
    ):
        with pytest.raises(ValueError, match="react-failed"):
            await s.default_branch.ReAct(
                instruct={"instruction": "fail"},
                extension_allowed=False,
            )

    assert len(failures) == 1
    assert isinstance(failures[0], ValueError)
    assert len(ends) == 0, "RunEnd must not fire when ReAct raises"


async def test_react_no_signals_without_observer():
    """Branch.ReAct() must not raise when there is no session observer."""
    branch = Branch()
    assert branch._observer is None

    from lionagi.operations.ReAct.utils import Analysis, ReActAnalysis

    call_count = 0

    async def mock_operate(*args, **kw):
        nonlocal call_count
        call_count += 1
        if call_count < 2:
            return ReActAnalysis(analysis="ok", extension_needed=False)
        return Analysis(answer="result")

    with patch(
        "lionagi.operations.operate.operate.operate",
        new=AsyncMock(side_effect=mock_operate),
    ):
        result = await branch.ReAct(
            instruct={"instruction": "standalone"},
            extension_allowed=False,
        )
    assert result == "result"


# CLI-backed ReAct emits exactly one RunStart total


async def test_react_run_start_observer_exception_does_not_abort_react():
    """A raising RunStart observer must not abort Branch.ReAct()."""
    s = Session()
    boom_raised = False

    def boom_on_run_start(sig, _ctx):
        nonlocal boom_raised
        if isinstance(sig, RunStart):
            boom_raised = True
            raise RuntimeError("ReAct RunStart observer boom")

    s.observe(RunStart, boom_on_run_start)

    from lionagi.operations.ReAct.utils import Analysis

    async def mock_operate(*args, **kw):
        return Analysis(answer="despite observer boom")

    with patch(
        "lionagi.operations.operate.operate.operate",
        new=AsyncMock(side_effect=mock_operate),
    ):
        # Must NOT raise
        result = await s.default_branch.ReAct(
            instruct={"instruction": "test"},
            extension_allowed=False,
        )

    assert boom_raised, "RunStart boom observer was never invoked on ReAct"
    assert result is not None, "ReAct must return a result despite RunStart observer boom"
