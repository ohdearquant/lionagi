# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The in-memory Run lifecycle follows ADR-0123 D2 under any order of commands."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    invariant,
    rule,
    run_state_machine_as_test,
)

from lionagi._errors import ExistsError, NotFoundError
from lionagi._runs.lifecycle import RunLifecycle
from lionagi._runs.records import RunTerminalOutcome, RunTransition

T0 = datetime(2026, 1, 1, tzinfo=UTC)
TERMINAL = ("completed", "failed", "cancelled", "timed_out")
NONTERMINAL = ("preparing", "queued", "running", "paused")
# Written out from the ADR-0123 D2 diagram, apart from the table under test.
ADR_EDGES = {
    "preparing": {"queued", *TERMINAL},
    "queued": {"running", *TERMINAL},
    "running": {"paused", *TERMINAL},
    "paused": {"running", *TERMINAL},
}


class _Clock:
    def __init__(self, start=T0):
        self.now = start

    def __call__(self):
        return self.now


def _end(run_id, status="completed"):
    acceptance = "accepted" if status == "completed" else "rejected"
    return RunTerminalOutcome(
        run_id=run_id, status=status, acceptance=acceptance, quality="full", reason_code=status
    )


def _expected_result(status, to_status, expected_status):
    if status in TERMINAL or (expected_status is not None and status != expected_status):
        return "conflict"
    return "applied" if to_status in ADR_EDGES[status] else "rejected"


def test_a_new_run_starts_preparing_at_version_one():
    clock = _Clock()
    record = RunLifecycle(clock=clock).initialize(run_id="r1", invocation_id="i1")
    assert (record.status, record.version, record.created_at) == ("preparing", 1, T0)
    assert record.started_at is record.ended_at is record.outcome is None


def test_a_run_id_is_held_once():
    lifecycle = RunLifecycle()
    lifecycle.initialize(run_id="r1", invocation_id="i1")
    with pytest.raises(ExistsError):
        lifecycle.initialize(run_id="r1", invocation_id="i2")
    assert lifecycle.get("r1").invocation_id == "i1"


def test_an_unknown_run_is_not_found():
    lifecycle = RunLifecycle()
    with pytest.raises(NotFoundError):
        lifecycle.transition(RunTransition(run_id="nope", to_status="queued"))
    with pytest.raises(NotFoundError):
        lifecycle.terminalize(_end("nope"))
    assert lifecycle.get("nope") is None


def test_a_run_moves_along_the_table_and_ends_once():
    clock = _Clock()
    lifecycle = RunLifecycle(clock=clock)
    lifecycle.initialize(run_id="r1", invocation_id="i1")
    started = T0 + timedelta(seconds=2)
    for seconds, status in ((1, "queued"), (2, "running"), (3, "paused"), (4, "running")):
        clock.now = T0 + timedelta(seconds=seconds)
        outcome = lifecycle.transition(RunTransition(run_id="r1", to_status=status))
        assert outcome.result == "applied"
        assert outcome.record.started_at == (started if seconds >= 2 else None)
    clock.now = T0 + timedelta(seconds=9)
    outcome = lifecycle.terminalize(_end("r1"))
    record = outcome.record
    assert (outcome.result, outcome.previous_status, record.status) == (
        "applied",
        "running",
        "completed",
    )
    assert record.ended_at == record.terminalized_at == clock.now
    assert record.started_at == started
    assert record.version == 6
    assert lifecycle.get("r1") is record


def test_a_run_may_end_while_preparing():
    # A compilation failure ends the Run that was created for the chat.
    lifecycle = RunLifecycle()
    lifecycle.initialize(run_id="r1", invocation_id="i1")
    record = lifecycle.terminalize(_end("r1", "failed")).record
    assert record.status == "failed"
    assert record.started_at is None


@pytest.mark.parametrize(
    ("steps", "to_status"), [((), "running"), ((), "paused"), (("queued",), "paused")]
)
def test_a_move_with_no_edge_is_rejected_and_changes_nothing(steps, to_status):
    lifecycle = RunLifecycle()
    lifecycle.initialize(run_id="r1", invocation_id="i1")
    for step in steps:
        lifecycle.transition(RunTransition(run_id="r1", to_status=step))
    before = lifecycle.get("r1")
    outcome = lifecycle.transition(RunTransition(run_id="r1", to_status=to_status))
    assert outcome.result == "rejected"
    assert outcome.record is before is lifecycle.get("r1")


def test_a_stale_expected_status_is_a_conflict():
    lifecycle = RunLifecycle()
    lifecycle.initialize(run_id="r1", invocation_id="i1")
    lifecycle.transition(RunTransition(run_id="r1", to_status="queued"))
    before = lifecycle.get("r1")
    outcome = lifecycle.transition(
        RunTransition(run_id="r1", to_status="queued", expected_status="preparing")
    )
    assert (outcome.result, outcome.current_status) == ("conflict", "queued")
    assert lifecycle.get("r1") is before


def test_an_ended_run_never_moves_again():
    lifecycle = RunLifecycle()
    lifecycle.initialize(run_id="r1", invocation_id="i1")
    winner = lifecycle.terminalize(_end("r1", "cancelled")).record
    for command in (
        lambda: lifecycle.terminalize(_end("r1", "completed")),
        lambda: lifecycle.transition(RunTransition(run_id="r1", to_status="running")),
    ):
        outcome = command()
        assert (outcome.result, outcome.current_status) == ("conflict", "cancelled")
        assert outcome.record is winner
    assert lifecycle.get("r1") is winner


def test_a_clock_that_steps_back_cannot_reverse_time():
    clock = _Clock(T0 + timedelta(hours=1))
    lifecycle = RunLifecycle(clock=clock)
    lifecycle.initialize(run_id="r1", invocation_id="i1")
    clock.now = T0
    lifecycle.transition(RunTransition(run_id="r1", to_status="queued"))
    record = lifecycle.transition(RunTransition(run_id="r1", to_status="running")).record
    assert record.started_at == record.created_at == T0 + timedelta(hours=1)
    clock.now = T0 - timedelta(days=1)
    record = lifecycle.terminalize(_end("r1")).record
    assert record.ended_at == record.started_at


def test_a_clock_across_a_dst_rollback_cannot_reverse_time():
    # 2026-11-01 01:00-02:00 happens twice in New York. 01:15 on its second pass (fold=1,
    # 06:15 UTC) is later than 01:45 on its first pass (fold=0, 05:45 UTC), though its wall
    # clock is earlier.
    zone = ZoneInfo("America/New_York")
    second_pass = datetime(2026, 11, 1, 1, 15, fold=1, tzinfo=zone)
    first_pass = datetime(2026, 11, 1, 1, 45, fold=0, tzinfo=zone)
    # A time in the repeated hour never compares equal to one in another zone (PEP 495), so
    # the expected values are written as UTC instants.
    instant = second_pass.astimezone(UTC)
    assert instant > first_pass.astimezone(UTC)
    clock = _Clock(second_pass)
    lifecycle = RunLifecycle(clock=clock)
    created = lifecycle.initialize(run_id="r1", invocation_id="i1")
    clock.now = first_pass
    lifecycle.transition(RunTransition(run_id="r1", to_status="queued"))
    record = lifecycle.transition(RunTransition(run_id="r1", to_status="running")).record
    assert created.created_at == instant
    assert created.created_at.utcoffset() == timedelta(0)
    assert record.started_at == record.created_at == instant
    record = lifecycle.terminalize(_end("r1")).record
    assert record.ended_at == instant


def test_a_naive_clock_is_refused_before_anything_is_written():
    lifecycle = RunLifecycle(clock=lambda: datetime(2026, 1, 1))
    with pytest.raises(TypeError, match="timezone-aware"):
        lifecycle.initialize(run_id="r1", invocation_id="i1")
    assert lifecycle.get("r1") is None


def test_commands_are_typed():
    lifecycle = RunLifecycle()
    lifecycle.initialize(run_id="r1", invocation_id="i1")
    with pytest.raises(TypeError, match="RunTransition"):
        lifecycle.transition(_end("r1"))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="RunTerminalOutcome"):
        lifecycle.terminalize(RunTransition(run_id="r1", to_status="queued"))  # type: ignore[arg-type]


def test_racing_threads_leave_exactly_one_terminal_outcome():
    lifecycle = RunLifecycle()
    lifecycle.initialize(run_id="r1", invocation_id="i1")
    statuses = [TERMINAL[i % len(TERMINAL)] for i in range(32)]
    barrier = threading.Barrier(len(statuses))

    def end(status):
        barrier.wait()
        return lifecycle.terminalize(_end("r1", status))

    with ThreadPoolExecutor(max_workers=len(statuses)) as pool:
        outcomes = list(pool.map(end, statuses))
    applied = [o for o in outcomes if o.result == "applied"]
    assert len(applied) == 1
    winner = applied[0].record
    assert all(o.result == "conflict" and o.record is winner for o in outcomes if o not in applied)
    assert lifecycle.get("r1") is winner
    assert winner.version == 2


class RunLifecycleMachine(RuleBasedStateMachine):
    """Random commands, a clock that wanders both ways, and a model of each Run's status."""

    runs = Bundle("runs")

    def __init__(self):
        super().__init__()
        self.clock = _Clock()
        self.lifecycle = RunLifecycle(clock=self.clock)
        self.status: dict[str, str] = {}
        self.ended = {}
        self.versions: dict[str, int] = {}

    @rule(target=runs, invocation_id=st.text(min_size=1, max_size=8))
    def create(self, invocation_id):
        run_id = f"r{len(self.status)}"
        self.lifecycle.initialize(run_id=run_id, invocation_id=invocation_id)
        self.status[run_id] = "preparing"
        self.versions[run_id] = 1
        return run_id

    @rule(seconds=st.integers(min_value=-3600, max_value=3600))
    def move_clock(self, seconds):
        self.clock.now += timedelta(seconds=seconds)

    @rule(
        run_id=runs,
        to_status=st.sampled_from(NONTERMINAL),
        expected_status=st.none() | st.sampled_from(NONTERMINAL + TERMINAL),
    )
    def transition(self, run_id, to_status, expected_status):
        before = self.lifecycle.get(run_id)
        outcome = self.lifecycle.transition(
            RunTransition(run_id=run_id, to_status=to_status, expected_status=expected_status)
        )
        self._check(run_id, before, outcome, to_status, expected_status)

    @rule(run_id=runs, status=st.sampled_from(TERMINAL))
    def finalize(self, run_id, status):
        before = self.lifecycle.get(run_id)
        outcome = self.lifecycle.terminalize(_end(run_id, status))
        self._check(run_id, before, outcome, status, None)
        if outcome.result == "applied":
            self.ended[run_id] = outcome.record

    def _check(self, run_id, before, outcome, to_status, expected_status):
        assert outcome.result == _expected_result(self.status[run_id], to_status, expected_status)
        assert outcome.previous_status == self.status[run_id]
        if outcome.result == "applied":
            self.status[run_id] = to_status
            self.versions[run_id] += 1
        else:
            assert outcome.record is before
        assert outcome.current_status == self.status[run_id]

    @invariant()
    def every_record_holds_d2(self):
        for run_id, status in self.status.items():
            record = self.lifecycle.get(run_id)
            assert record.status == status
            assert record.version == self.versions[run_id]
            # Rebuilding the record runs every invariant check again.
            assert record.with_updates() == record
            if run_id in self.ended:
                assert record is self.ended[run_id]


def test_random_command_sequences_keep_every_run_consistent():
    run_state_machine_as_test(
        RunLifecycleMachine,
        settings=settings(max_examples=60, stateful_step_count=40, deadline=None),
    )
