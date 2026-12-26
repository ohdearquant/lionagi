# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A run's one deadline bounds the whole run, its automatic continuation included.

Only the agent reads the test clock. Each turn consumes its exact timeout before
raising TimeoutError. Setup and handoff can spend part of the same budget.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from lionhub.orchestration.spawn import AgentProfile, split_run_deadline

from .test_agent_resume_on_timeout import _make_branch_json, _wire_agent_stubs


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


class _Clock:
    """The agent module's `time`: `monotonic` reads `now`, every other name is the real module's."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name: str):
        return getattr(time, name)


def test_the_clock_replaces_monotonic_and_nothing_else():
    clock = _Clock(100.0)

    assert clock.monotonic() == 100.0
    assert clock.time is time.time
    assert clock.perf_counter is time.perf_counter
    assert time.monotonic() != 100.0


def _wire_slow_turns(
    monkeypatch,
    tmp_path: Path,
    profile: AgentProfile,
    *,
    spend_once: tuple[str, float] | None = None,
):
    import lionhub.serve.cli.agent as agent_mod

    # Patching time.monotonic itself would also change the event loop's clock.
    clock = _Clock()
    monkeypatch.setattr(agent_mod, "time", clock)

    def expire(index):
        timeout = turn_timeouts[index]
        assert timeout is not None and timeout > 0
        clock.now += timeout
        raise TimeoutError

    _, _, turn_timeouts = _wire_agent_stubs(
        monkeypatch, tmp_path, operate_side_effect=expire, profile=profile
    )

    if spend_once is not None:
        name, seconds = spend_once
        original = getattr(agent_mod, name)

        def spend(*args, **kwargs):
            monkeypatch.setattr(agent_mod, name, original)
            clock.now += seconds
            return original(*args, **kwargs)

        monkeypatch.setattr(agent_mod, name, spend)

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
    import lionhub.serve.cli.agent as agent_mod

    result = await agent_mod._run_agent(None, "hello", agent_name="builder", timeout=timeout)
    return result[3], agent_mod.time.monotonic()


def _deadlines(records: dict[str, list[dict]]) -> list[dict | None]:
    """The deadline each run's last record names, in the order the runs were made."""
    return [written[-1].get("deadline") for written in records.values() if written]


@pytest.mark.asyncio
async def test_a_profile_deadline_bounds_the_run_and_its_continuation(
    monkeypatch, tmp_path, caplog
):
    profile = AgentProfile(
        name="builder", model="claude_code/sonnet", timeout=2, resume_on_timeout=True
    )
    turn_timeouts, records = _wire_slow_turns(monkeypatch, tmp_path, profile)

    status, elapsed = await _timed_run(None)

    assert status == "timed_out"
    assert turn_timeouts == [1.0, 1.0]
    assert elapsed == 2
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

    status, elapsed = await _timed_run(2)

    assert status == "timed_out"
    assert turn_timeouts == [1.0, 1.0]
    assert elapsed == 2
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

    status, elapsed = await _timed_run(None)

    assert status == "timed_out"
    assert turn_timeouts == [1.5, 0.5]
    assert elapsed == 2
    expected = {"seconds": 2, "origin": "profile", "legs": [1.5, 0.5]}
    assert _deadlines(records) == [expected, expected]


@pytest.mark.asyncio
async def test_without_a_continuation_the_one_leg_has_the_whole_deadline(monkeypatch, tmp_path):
    profile = AgentProfile(name="builder", model="claude_code/sonnet", timeout=2)
    turn_timeouts, records = _wire_slow_turns(monkeypatch, tmp_path, profile)

    status, elapsed = await _timed_run(None)

    assert status == "timed_out"
    assert turn_timeouts == [2]
    assert elapsed == 2
    assert _deadlines(records) == [{"seconds": 2, "origin": "profile"}]


def _two_second_run_with_a_continuation() -> AgentProfile:
    return AgentProfile(
        name="builder", model="claude_code/sonnet", timeout=2, resume_on_timeout=True
    )


def _four_second_run_with_a_continuation() -> AgentProfile:
    return AgentProfile(
        name="builder", model="claude_code/sonnet", timeout=4, resume_on_timeout=True
    )


@pytest.mark.asyncio
async def test_the_first_legs_setup_is_spent_from_its_share(monkeypatch, tmp_path):
    turn_timeouts, _records = _wire_slow_turns(
        monkeypatch,
        tmp_path,
        _four_second_run_with_a_continuation(),
        spend_once=("build_deadline_preamble", 0.4),
    )

    status, elapsed = await _timed_run(None)

    assert status == "timed_out"
    assert turn_timeouts == [2.0 - 0.4, 2.0]
    assert elapsed == 4


@pytest.mark.asyncio
async def test_the_handoff_to_the_continuation_is_spent_from_its_window(monkeypatch, tmp_path):
    turn_timeouts, _records = _wire_slow_turns(
        monkeypatch,
        tmp_path,
        _four_second_run_with_a_continuation(),
        spend_once=("save_last_branch_pointer", 0.6),
    )

    status, elapsed = await _timed_run(None)

    assert status == "timed_out"
    assert turn_timeouts == [2.0, 2.0 - 0.6]
    assert elapsed == 4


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

    status, elapsed = await _timed_run(timeout)

    assert status == "completed"
    assert elapsed == 0
    assert [turn_timeout for _instruction, turn_timeout in turns] == [None]
    assert "[DEADLINE]" not in turns[0][0]
    assert _deadlines(records) == [None]


@pytest.mark.asyncio
async def test_a_continuation_whose_window_is_spent_ends_without_a_turn(monkeypatch, tmp_path):
    """A spent window never reaches the provider, which reads a timeout of zero as none."""
    turn_timeouts, records = _wire_slow_turns(
        monkeypatch,
        tmp_path,
        _two_second_run_with_a_continuation(),
        spend_once=("save_last_branch_pointer", 1.2),
    )

    status, elapsed = await _timed_run(None)

    assert status == "timed_out"
    assert turn_timeouts == [1.0]
    assert elapsed == 1.0 + 1.2
    expected = {"seconds": 2, "origin": "profile", "legs": [1.0, 1.0]}
    assert _deadlines(records) == [expected, expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
async def test_setup_that_spends_the_first_share_ends_the_run_with_nothing_to_continue(
    monkeypatch, tmp_path, caplog, resumed
):
    """No turn started, so no branch was saved for a continuation or for `-c` to pick up.

    A run that resumes a saved branch ends the same way: a continuation would go on from the
    earlier work and never see this run's prompt.
    """
    import lionhub.serve.cli.agent as agent_mod

    turn_timeouts, records = _wire_slow_turns(
        monkeypatch,
        tmp_path,
        _four_second_run_with_a_continuation(),
        spend_once=("build_deadline_preamble", 2.5),
    )
    pointers: list[tuple] = []
    monkeypatch.setattr(agent_mod, "save_last_branch_pointer", lambda *ids: pointers.append(ids))
    resume = None
    if resumed:
        resume, saved = _make_branch_json(tmp_path / "earlier")
        monkeypatch.setattr(agent_mod, "find_branch", lambda _id: (None, saved))

    result = await agent_mod._run_agent(None, "hello", agent_name="builder", resume=resume)

    assert result[3] == "timed_out"
    assert turn_timeouts == []
    assert _deadlines(records) == [{"seconds": 4, "origin": "profile", "legs": [2.0, 2.0]}]
    assert pointers == []
    assert "agent timed out after 2s, before its first turn started" in caplog.text
    assert "[auto-resume]" not in caplog.text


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
    import lionhub.serve.cli.agent as agent_mod

    first = agent_mod._RunDeadline.first_attempt(
        entered_at=100.0, seconds=2, origin="profile", arm_continuation=True
    )
    # The first second elapsed and the handoff took another five eighths of a second.
    entered_at = 101.625
    continuation = first.continuation(entered_at=entered_at)
    monkeypatch.setattr(agent_mod, "time", _Clock(entered_at))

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
    monkeypatch.setattr(agent_mod, "time", _Clock(150.0))
    assert deadline.time_left() == 190.0
    # A share spent to the instant is spent: the run loop reads a timeout of zero as none.
    monkeypatch.setattr(agent_mod, "time", _Clock(340.0))
    with pytest.raises(TimeoutError, match="deadline passed"):
        deadline.time_left()
