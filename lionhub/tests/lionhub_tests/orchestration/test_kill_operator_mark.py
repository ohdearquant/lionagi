# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""`li kill` marks a row as an operator's cancel before it signals the row's process."""

from __future__ import annotations

import signal

import pytest

import lionhub.orchestration.kill as kill_service
from lionhub.state.reasons import RunReasons

_MARK_KEY = "operator_cancel"


class _Store:
    """Records metadata merges beside the signals the test sends."""

    def __init__(self, events: list) -> None:
        self.events = events

    async def merge_session_node_metadata(self, session_id, patch):
        self.events.append(("session", session_id, patch))

    async def merge_invocation_node_metadata_if_running(self, invocation_id, patch):
        self.events.append(("invocation", invocation_id, patch))
        return True

    async def merge_invocation_node_metadata(self, invocation_id, patch):
        self.events.append(("invocation", invocation_id, patch))


def _attempt(entity_type, entity_id, *, process=True):
    target = kill_service._snapshot_cancel_target(
        entity_type, entity_id, {"id": entity_id, "node_metadata": {}}
    )
    result = kill_service.CancelTargetResult(entity_type, entity_id, "no_pid", 4242)
    termination = (
        kill_service._TerminationTarget(4242, "lionagi", entity_id, None) if process else None
    )
    return kill_service._CancelAttempt(target, result, process=termination)


def _patch_kill_one(monkeypatch, events, attempt, outcome):
    monkeypatch.setattr(kill_service, "_prepare_cancel_attempt", lambda target, **_: attempt)

    def terminate(pid, **_):
        events.append(("signal", pid))
        return outcome

    async def settle(db, settled, *, user_reason):
        return settled.result, None, None

    monkeypatch.setattr(kill_service, "_terminate_pid", terminate)
    monkeypatch.setattr(kill_service, "_settle_cancel_attempt", settle)


@pytest.mark.asyncio
@pytest.mark.parametrize("entity_type", ["session", "invocation"])
async def test_kill_marks_the_row_before_it_signals(monkeypatch, entity_type):
    events: list = []
    attempt = _attempt(entity_type, "run-1")
    _patch_kill_one(monkeypatch, events, attempt, "sigterm")

    await kill_service.kill_one(
        _Store(events), entity_type, "run-1", {"id": "run-1"}, user_reason="", grace_seconds=7.5
    )

    assert [event[0] for event in events] == [entity_type, "signal"]
    mark = events[0][2][_MARK_KEY]
    assert mark["reason_code"] == RunReasons.CANCELLED_MANUAL_KILL
    assert isinstance(mark["requested_at"], float)
    # The bound the scheduler reads starts from the kill's own grace period.
    assert mark["grace_seconds"] == 7.5


@pytest.mark.asyncio
@pytest.mark.parametrize("entity_type", ["session", "invocation"])
async def test_kill_withdraws_the_mark_when_the_signal_is_refused(monkeypatch, entity_type):
    events: list = []
    attempt = _attempt(entity_type, "run-1")
    _patch_kill_one(monkeypatch, events, attempt, "identity_mismatch")

    await kill_service.kill_one(
        _Store(events), entity_type, "run-1", {"id": "run-1"}, user_reason=""
    )

    assert [event[0] for event in events] == [entity_type, "signal", entity_type]
    assert events[-1][2] == {_MARK_KEY: None}


@pytest.mark.asyncio
async def test_kill_keeps_the_mark_when_sigterm_was_delivered_before_a_refusal(monkeypatch):
    events: list = []
    attempt = _attempt("session", "run-1")
    _patch_kill_one(monkeypatch, events, attempt, "identity_unverifiable_after_sigterm")

    await kill_service.kill_one(_Store(events), "session", "run-1", {"id": "run-1"}, user_reason="")

    assert [event[0] for event in events] == ["session", "signal"]


@pytest.mark.asyncio
async def test_kill_marks_nothing_without_a_process_to_signal(monkeypatch):
    events: list = []
    attempt = _attempt("session", "run-1", process=False)
    _patch_kill_one(monkeypatch, events, attempt, "sigterm")

    await kill_service.kill_one(_Store(events), "session", "run-1", {"id": "run-1"}, user_reason="")

    assert events == []


@pytest.mark.asyncio
async def test_cancel_targets_marks_every_row_before_any_signal(monkeypatch):
    events: list = []
    attempts = {
        "s1": _attempt("session", "s1"),
        "i1": _attempt("invocation", "i1"),
    }
    monkeypatch.setattr(
        kill_service, "_prepare_cancel_attempt", lambda target, **_: attempts[target.entity_id]
    )

    def begin(process, signals):
        events.append(("signal", process.expected_session_id))
        signals.append(signal.SIGTERM)

    monkeypatch.setattr(kill_service, "_begin_termination", begin)
    monkeypatch.setattr(
        kill_service, "_finish_terminations", lambda pending, **_: ["sigterm"] * len(pending)
    )

    async def settle(db, settled, *, user_reason):
        return settled.result, None, None

    monkeypatch.setattr(kill_service, "_settle_cancel_attempt", settle)

    results = await kill_service.cancel_targets(
        _Store(events),
        [("session", "s1", {"id": "s1"}), ("invocation", "i1", {"id": "i1"})],
        user_reason="",
        grace_seconds=0,
    )

    assert [event[:2] for event in events] == [
        ("session", "s1"),
        ("invocation", "i1"),
        ("signal", "s1"),
        ("signal", "i1"),
    ]
    assert [result.signal for result in results] == ["sigterm", "sigterm"]
