# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A run's one deadline bounds the whole run, its automatic continuation included.

The turns here are a stand-in that holds its own ``timeout`` with ``fail_after`` and
sleeps past it, so each leg ends exactly where the deadline it was given ends and
the wall time measures how the deadline was divided.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from lionhub.orchestration.spawn import AgentProfile, split_run_deadline

from .test_agent_resume_on_timeout import _wire_agent_stubs

# How far past its deadline a run may end in these tests: the stand-in turn is
# cancelled at its deadline, and this covers the bookkeeping after the cancel.
_TOLERANCE_SECONDS = 1.0


@pytest.mark.parametrize(
    ("total", "leg", "window"),
    [
        (3600, 3240, 360),
        (1000, 900, 100),
        (300, 240, 60),
        # Under two minutes the 60-second floor would pass half, so half applies.
        (100, 50, 50),
        (2, 1, 1),
    ],
)
def test_the_continuation_gets_a_tenth_at_least_a_minute_and_at_most_half(total, leg, window):
    assert split_run_deadline(total) == (leg, window)


@pytest.mark.parametrize(
    ("timeout", "text"),
    [
        (3240.0, "timed out after 3240s"),
        (1.5, "timed out after 1.5s"),
        (60, "timed out after 60s"),
        # A provider's own timeout with no deadline set names no seconds.
        (None, "timed out"),
    ],
)
def test_a_timeout_names_its_deadline_without_a_trailing_fraction(timeout, text):
    from lionhub.serve.cli.agent import _timed_out_after

    assert _timed_out_after(timeout) == text


def _wire_slow_turns(monkeypatch, tmp_path: Path, profile: AgentProfile):
    """Every turn outlives its deadline; returns each turn's timeout and each run's records."""
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch
    from lionagi.ln.concurrency import fail_after

    _wire_agent_stubs(
        monkeypatch, tmp_path, operate_side_effect=lambda _i: "unused", profile=profile
    )
    turn_timeouts: list[float | None] = []

    async def slow_operate(self, instruction=None, **kw):
        snapshot_dir = kw.get("snapshot_dir")
        if snapshot_dir is not None:
            Path(snapshot_dir).mkdir(parents=True, exist_ok=True)
            (Path(snapshot_dir) / f"{self.id}.json").write_text(json.dumps(self.to_dict()))
        turn_timeouts.append(kw.get("timeout"))
        with fail_after(kw.get("timeout")):
            await asyncio.sleep(60)

    monkeypatch.setattr(Branch, "operate", slow_operate)

    records: dict[str, list[dict]] = {}
    allocate = agent_mod.allocate_run

    def allocate_and_record():
        run = allocate()
        records[run.run_id] = []
        run.write_manifest = lambda manifest, rid=run.run_id: records[rid].append(dict(manifest))
        return run

    monkeypatch.setattr(agent_mod, "allocate_run", allocate_and_record)
    return turn_timeouts, records


async def _timed_run(timeout: int | None) -> tuple[str, float]:
    from lionhub.serve.cli.agent import _run_agent

    started = time.monotonic()
    result = await _run_agent(None, "hello", agent_name="builder", timeout=timeout)
    return result[3], time.monotonic() - started


def _deadlines(records: dict[str, list[dict]]) -> list[dict | None]:
    """The deadline each run's last record names, in the order the runs were made."""
    return [written[-1].get("deadline") for written in records.values() if written]


def _assert_shares(turn_timeouts: list[float | None], shares: list[float]) -> None:
    """Every turn gets a positive timeout bounded by its share."""
    assert len(turn_timeouts) == len(shares), turn_timeouts
    for index, (got, share) in enumerate(zip(turn_timeouts, shares, strict=True)):
        # The handoff can spend most of the continuation window on a busy runner.
        floor = share - 0.5 if index == 0 else 0.0
        assert got is not None and floor < got <= share, (turn_timeouts, shares)


def _slow_once(monkeypatch, name: str, seconds: float) -> None:
    """Make the agent module's *name* take *seconds* longer the first time it is called."""
    import lionhub.serve.cli.agent as agent_mod

    original = getattr(agent_mod, name)
    calls: list[int] = []

    def slow(*args, **kwargs):
        if not calls:
            time.sleep(seconds)
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(agent_mod, name, slow)


@pytest.mark.asyncio
async def test_a_profile_deadline_bounds_the_run_and_its_continuation(
    monkeypatch, tmp_path, caplog
):
    profile = AgentProfile(
        name="builder", model="claude_code/sonnet", timeout=2, resume_on_timeout=True
    )
    turn_timeouts, records = _wire_slow_turns(monkeypatch, tmp_path, profile)

    status, wall = await _timed_run(None)

    assert status == "timed_out"
    _assert_shares(turn_timeouts, [1.0, 1.0])
    assert wall <= 2 + _TOLERANCE_SECONDS, wall
    expected = {"seconds": 2, "origin": "profile", "legs": [1.0, 1.0]}
    assert _deadlines(records) == [expected, expected]
    assert "agent timed out after 1s\n" in caplog.text
    assert "timed out after 1s; resuming once" in caplog.text
    assert "for the last 1s of the run's deadline" in caplog.text


@pytest.mark.asyncio
async def test_a_timeout_the_caller_gives_takes_the_same_rule(monkeypatch, tmp_path):
    profile = AgentProfile(
        name="builder", model="claude_code/sonnet", timeout=999, resume_on_timeout=True
    )
    turn_timeouts, records = _wire_slow_turns(monkeypatch, tmp_path, profile)

    status, wall = await _timed_run(2)

    assert status == "timed_out"
    _assert_shares(turn_timeouts, [1.0, 1.0])
    assert wall <= 2 + _TOLERANCE_SECONDS, wall
    expected = {"seconds": 2, "origin": "explicit", "legs": [1.0, 1.0]}
    assert _deadlines(records) == [expected, expected]


@pytest.mark.asyncio
async def test_the_continuation_runs_on_its_window_not_on_the_first_legs_share(
    monkeypatch, tmp_path
):
    """An uneven split, so the window and the first leg's share are different numbers."""
    import lionhub.serve.cli.agent as agent_mod

    profile = AgentProfile(
        name="builder", model="claude_code/sonnet", timeout=2, resume_on_timeout=True
    )
    turn_timeouts, records = _wire_slow_turns(monkeypatch, tmp_path, profile)
    monkeypatch.setattr(agent_mod, "split_run_deadline", lambda total: (total * 0.75, total * 0.25))

    status, wall = await _timed_run(None)

    assert status == "timed_out"
    _assert_shares(turn_timeouts, [1.5, 0.5])
    assert wall <= 2 + _TOLERANCE_SECONDS, wall
    expected = {"seconds": 2, "origin": "profile", "legs": [1.5, 0.5]}
    assert _deadlines(records) == [expected, expected]


@pytest.mark.asyncio
async def test_without_a_continuation_the_one_leg_has_the_whole_deadline(monkeypatch, tmp_path):
    profile = AgentProfile(name="builder", model="claude_code/sonnet", timeout=2)
    turn_timeouts, records = _wire_slow_turns(monkeypatch, tmp_path, profile)

    status, wall = await _timed_run(None)

    assert status == "timed_out"
    _assert_shares(turn_timeouts, [2])
    assert wall <= 2 + _TOLERANCE_SECONDS, wall
    assert _deadlines(records) == [{"seconds": 2, "origin": "profile"}]


def _two_second_run_with_a_continuation() -> AgentProfile:
    return AgentProfile(
        name="builder", model="claude_code/sonnet", timeout=2, resume_on_timeout=True
    )


def _four_second_run_with_a_continuation() -> AgentProfile:
    """Two seconds a leg, so what a slowed step leaves of one still covers a loaded runner."""
    return AgentProfile(
        name="builder", model="claude_code/sonnet", timeout=4, resume_on_timeout=True
    )


@pytest.mark.asyncio
async def test_the_first_legs_setup_is_spent_from_its_share(monkeypatch, tmp_path):
    turn_timeouts, _records = _wire_slow_turns(
        monkeypatch, tmp_path, _four_second_run_with_a_continuation()
    )
    # Called while the first leg is set up, before its turn starts.
    _slow_once(monkeypatch, "build_deadline_preamble", 0.4)

    status, wall = await _timed_run(None)

    assert status == "timed_out"
    assert len(turn_timeouts) == 2, turn_timeouts
    assert turn_timeouts[0] <= 2.0 - 0.4, turn_timeouts
    assert wall <= 4 + _TOLERANCE_SECONDS, wall


@pytest.mark.asyncio
async def test_the_handoff_to_the_continuation_is_spent_from_its_window(monkeypatch, tmp_path):
    turn_timeouts, _records = _wire_slow_turns(
        monkeypatch, tmp_path, _four_second_run_with_a_continuation()
    )
    # Called after the first leg times out and before the continuation starts.
    _slow_once(monkeypatch, "save_last_branch_pointer", 0.6)

    status, wall = await _timed_run(None)

    assert status == "timed_out"
    assert len(turn_timeouts) == 2, turn_timeouts
    assert turn_timeouts[1] <= 2.0 - 0.6, turn_timeouts
    assert wall <= 4 + _TOLERANCE_SECONDS, wall


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0, -5])
async def test_a_timeout_of_zero_or_below_sets_no_deadline(monkeypatch, tmp_path, timeout):
    """The run loop reads such a timeout as none, so the run has no deadline at all.

    It still outranks the profile's own timeout, as any timeout the caller gives does.
    """
    from lionagi import Branch

    _turn_timeouts, records = _wire_slow_turns(
        monkeypatch, tmp_path, _two_second_run_with_a_continuation()
    )
    turns: list[tuple[str, float | None]] = []

    async def quick_operate(self, instruction=None, **kw):
        snapshot_dir = kw.get("snapshot_dir")
        if snapshot_dir is not None:
            Path(snapshot_dir).mkdir(parents=True, exist_ok=True)
            (Path(snapshot_dir) / f"{self.id}.json").write_text(json.dumps(self.to_dict()))
        turns.append((str(instruction), kw.get("timeout")))
        return "done"

    monkeypatch.setattr(Branch, "operate", quick_operate)

    status, _wall = await _timed_run(timeout)

    assert status == "completed"
    assert [turn_timeout for _instruction, turn_timeout in turns] == [None]
    assert "[DEADLINE]" not in turns[0][0]
    assert _deadlines(records) == [None]


@pytest.mark.asyncio
async def test_a_continuation_whose_window_is_spent_ends_without_a_turn(monkeypatch, tmp_path):
    """A spent window never reaches the provider, which reads a timeout of zero as none."""
    turn_timeouts, records = _wire_slow_turns(
        monkeypatch, tmp_path, _two_second_run_with_a_continuation()
    )
    _slow_once(monkeypatch, "save_last_branch_pointer", 1.2)

    status, _wall = await _timed_run(None)

    assert status == "timed_out"
    _assert_shares(turn_timeouts, [1.0])
    expected = {"seconds": 2, "origin": "profile", "legs": [1.0, 1.0]}
    assert _deadlines(records) == [expected, expected]


# ---- the deadline one attempt is held to ---------------------------------------------------


def test_a_first_attempt_with_a_continuation_armed_ends_where_the_window_begins():
    from lionhub.serve.cli.agent import _RunDeadline

    deadline = _RunDeadline.first_attempt(
        entered_at=100.0, seconds=300, origin="profile", arm_continuation=True
    )

    assert deadline.record == {"seconds": 300, "origin": "profile", "legs": [240, 60]}
    assert deadline.run_ends_at == 400.0
    assert (deadline.attempt_seconds, deadline.continuation_window) == (240, 60)
    assert deadline.attempt_ends_at == 340.0


def test_without_a_continuation_the_attempt_has_the_whole_deadline():
    from lionhub.serve.cli.agent import _RunDeadline

    deadline = _RunDeadline.first_attempt(
        entered_at=100.0, seconds=300, origin="explicit", arm_continuation=False
    )

    assert deadline.record == {"seconds": 300, "origin": "explicit"}
    assert (deadline.attempt_seconds, deadline.continuation_window) == (300, None)
    assert deadline.run_ends_at == deadline.attempt_ends_at == 400.0


@pytest.mark.parametrize(
    ("entered_at", "ends_at"),
    [
        # Entered where the window begins: the whole window.
        (340.0, 400.0),
        # A slow handoff is spent from the window: the run's end still holds.
        (350.0, 400.0),
        # Entered early: the window, counted from entry.
        (330.0, 390.0),
    ],
)
def test_the_continuation_runs_on_the_window_and_never_past_the_runs_end(entered_at, ends_at):
    from lionhub.serve.cli.agent import _RunDeadline

    first = _RunDeadline.first_attempt(
        entered_at=100.0, seconds=300, origin="profile", arm_continuation=True
    )

    continuation = first.continuation(entered_at=entered_at)

    assert continuation.record == first.record
    assert continuation.run_ends_at == 400.0
    assert (continuation.attempt_seconds, continuation.continuation_window) == (60, None)
    assert continuation.attempt_ends_at == ends_at


def test_a_slow_handoff_leaves_only_the_unspent_window_at_continuation_start(monkeypatch):
    from types import SimpleNamespace

    import lionhub.serve.cli.agent as agent_mod

    first = agent_mod._RunDeadline.first_attempt(
        entered_at=100.0, seconds=2, origin="profile", arm_continuation=True
    )
    # The first second elapsed and the handoff took another five eighths of a second.
    entered_at = 101.625
    continuation = first.continuation(entered_at=entered_at)
    monkeypatch.setattr(agent_mod, "time", SimpleNamespace(monotonic=lambda: entered_at))

    assert continuation.time_left() == 0.375


def test_a_deadline_with_no_window_arms_no_continuation():
    from lionhub.serve.cli.agent import _RunDeadline

    deadline = _RunDeadline.first_attempt(
        entered_at=100.0, seconds=300, origin="profile", arm_continuation=False
    )

    with pytest.raises(ValueError, match="no continuation"):
        deadline.continuation(entered_at=200.0)


def test_the_time_left_counts_down_to_the_attempts_end_and_refuses_a_spent_share(monkeypatch):
    import lionhub.serve.cli.agent as agent_mod

    deadline = agent_mod._RunDeadline.first_attempt(
        entered_at=100.0, seconds=300, origin="profile", arm_continuation=True
    )
    monkeypatch.setattr(agent_mod.time, "monotonic", lambda: 150.0)
    assert deadline.time_left() == 190.0
    # A share spent to the instant is spent: the run loop reads a timeout of zero as none.
    monkeypatch.setattr(agent_mod.time, "monotonic", lambda: 340.0)
    with pytest.raises(TimeoutError, match="deadline passed"):
        deadline.time_left()
