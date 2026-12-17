# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Run records refuse every state ADR-0123 D2 rules out."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from lionagi._runs.records import (
    RUN_EDGES,
    TERMINAL_RUN_STATUSES,
    RunCreate,
    RunRecord,
    RunTerminalOutcome,
    RunTransition,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
TERMINAL = ("completed", "failed", "cancelled", "timed_out")


def _outcome(**overrides):
    values = dict(
        run_id="r1", status="completed", acceptance="accepted", quality="full", reason_code="ok"
    )
    values.update(overrides)
    return RunTerminalOutcome(**values)


def _record(**overrides):
    values = dict(run_id="r1", invocation_id="i1", status="preparing", created_at=T0, version=1)
    values.update(overrides)
    return RunRecord(**values)


def test_the_lifecycle_table_is_the_adr_diagram():
    # preparing -> queued -> running <-> paused; every nonterminal status may end; a
    # terminal status has no way out.
    assert dict(RUN_EDGES) == {
        "preparing": {"queued", *TERMINAL},
        "queued": {"running", *TERMINAL},
        "running": {"paused", *TERMINAL},
        "paused": {"running", *TERMINAL},
        **{status: set() for status in TERMINAL},
    }
    assert TERMINAL_RUN_STATUSES == set(TERMINAL)


def test_the_lifecycle_table_cannot_be_edited():
    with pytest.raises(TypeError):
        RUN_EDGES["completed"] = frozenset({"running"})  # type: ignore[index]


@pytest.mark.parametrize("value", ["", None, 3])
def test_a_run_create_needs_an_invocation_id(value):
    with pytest.raises(TypeError, match="invocation_id"):
        RunCreate(invocation_id=value)


def test_a_run_create_left_unset_is_refused():
    with pytest.raises(TypeError, match="invocation_id"):
        RunCreate()


def test_an_unknown_field_is_refused():
    with pytest.raises(ValueError, match="Invalid parameter"):
        RunCreate(invocation_id="i1", run_id="chosen-by-the-caller")


@pytest.mark.parametrize("status", [*TERMINAL, "skipped", "degraded"])
def test_a_transition_cannot_target_a_terminal_or_unknown_status(status):
    with pytest.raises(ValueError, match="to_status"):
        RunTransition(run_id="r1", to_status=status)


def test_a_transition_names_a_known_expected_status():
    with pytest.raises(ValueError, match="expected_status"):
        RunTransition(run_id="r1", to_status="queued", expected_status="done")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "running"),
        ("status", "degraded"),
        ("acceptance", "maybe"),
        ("quality", "good"),
    ],
)
def test_a_terminal_outcome_takes_only_the_closed_values(field, value):
    with pytest.raises(ValueError, match=field):
        _outcome(**{field: value})


def test_a_terminal_outcome_needs_a_reason_code():
    with pytest.raises(TypeError, match="reason_code"):
        _outcome(reason_code="")


def test_evidence_refs_are_a_tuple_of_strings():
    assert _outcome(evidence_refs=("log:1",)).evidence_refs == ("log:1",)
    with pytest.raises(TypeError, match="evidence_refs must be a tuple"):
        _outcome(evidence_refs=["log:1"])
    with pytest.raises(TypeError, match=r"evidence_refs\[0\]"):
        _outcome(evidence_refs=("",))


def test_a_nonterminal_record_has_no_end():
    with pytest.raises(ValueError, match="ended_at must be None"):
        _record(status="running", started_at=T0, ended_at=T0)


def test_a_terminal_record_has_its_end_and_outcome():
    with pytest.raises(ValueError, match="ended_at must be set"):
        _record(status="completed", outcome=_outcome(), terminalized_at=T0)
    with pytest.raises(ValueError, match="outcome must be set"):
        _record(status="completed", ended_at=T0, terminalized_at=T0)
    record = _record(status="completed", ended_at=T0, terminalized_at=T0, outcome=_outcome())
    assert record.outcome.status == "completed"


def test_the_outcome_names_this_run_and_its_status():
    with pytest.raises(ValueError, match="name this Run"):
        _record(
            status="failed", ended_at=T0, terminalized_at=T0, outcome=_outcome(status="cancelled")
        )
    with pytest.raises(ValueError, match="name this Run"):
        _record(status="completed", ended_at=T0, terminalized_at=T0, outcome=_outcome(run_id="r2"))


def test_time_never_goes_backwards():
    earlier = T0 - timedelta(seconds=1)
    with pytest.raises(ValueError, match="must not go backwards"):
        _record(status="running", started_at=earlier)
    with pytest.raises(ValueError, match="must not go backwards"):
        _record(
            status="failed",
            started_at=T0 + timedelta(seconds=5),
            ended_at=T0 + timedelta(seconds=1),
            terminalized_at=T0 + timedelta(seconds=1),
            outcome=_outcome(status="failed", acceptance="rejected"),
        )


def test_time_order_is_read_in_utc_across_a_dst_rollback():
    # 2026-11-01 01:00-02:00 happens twice in New York. 01:15 on its second pass (fold=1,
    # 06:15 UTC) is later than 01:45 on its first pass (fold=0, 05:45 UTC), though its wall
    # clock is earlier.
    zone = ZoneInfo("America/New_York")
    second_pass = datetime(2026, 11, 1, 1, 15, fold=1, tzinfo=zone)
    first_pass = datetime(2026, 11, 1, 1, 45, fold=0, tzinfo=zone)
    with pytest.raises(ValueError, match="must not go backwards"):
        _record(status="running", created_at=second_pass, started_at=first_pass)
    record = _record(status="running", created_at=first_pass, started_at=second_pass)
    assert record.started_at == second_pass


def test_a_naive_time_is_refused():
    with pytest.raises(TypeError, match="created_at"):
        _record(created_at=datetime(2026, 1, 1))


@pytest.mark.parametrize("version", [0, -1, 1.0, True])
def test_version_is_a_positive_int(version):
    with pytest.raises(TypeError, match="version"):
        _record(version=version)


def test_records_are_immutable_values():
    record = _record()
    with pytest.raises(FrozenInstanceError):
        record.status = "queued"  # type: ignore[misc]
    assert record == _record()
    assert hash(record) == hash(_record())
    assert record != _record(version=2)
