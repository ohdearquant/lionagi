# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Attention vectors shared in behavior with Mission's boardReducer and runLabel cases."""

import pytest
from pydantic import TypeAdapter

from lionagi_studio.services._attention_projection import AttentionItem, project_attention

NOW = 86_400


def project(*, runs=(), invocations=(), schedules=(), gated_plays=(), dispositions=None):
    return project_attention(
        runs=runs,
        invocations=invocations,
        schedules=schedules,
        gated_plays=gated_plays,
        dispositions={} if dispositions is None else dispositions,
        now_sec=NOW,
    )


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"status": "FAILED", "started_at": 0}, "failed"),
        ({"status": "\ufeff ERROR\t", "ended_at": 0}, "failed"),
        ({"status": "failure", "ended_at": -0.1, "started_at": NOW}, None),
        ({"status": "failed", "ended_at": None, "started_at": NOW + 1}, "failed"),
        ({"status": "failed", "effective_health": "stale"}, None),
        ({"status": "failed", "ended_at": NOW, "status_reason_summary": "phantom_reaped"}, None),
        (
            {
                "status": "failed",
                "ended_at": NOW,
                "status_reason_summary": "phantom_reaped",
                "status_reason_code": "session.zombie.stale_locks",
            },
            "failed",
        ),
        ({"status": "NEEDS_REVIEW", "effective_health": "stale"}, "gated"),
        ({"status": " gated ", "effective_health": "stale"}, "stale"),
        ({"status": "blocked"}, None),
        ({"status": "executing", "effective_health": "unresponsive"}, "stuck"),
        ({"status": "unknown_legacy_value", "effective_health": "unresponsive"}, "stuck"),
        ({"status": "Pending", "effective_health": "unresponsive"}, None),
        ({"status": " TIMED_OUT ", "effective_health": "unresponsive"}, None),
        ({"status": "director-managed-complete", "effective_health": "unresponsive"}, None),
        ({"status": "completed", "effective_health": "zombie"}, "stale"),
        ({"effective_health": "orphaned"}, "stale"),
        ({"status": None, "effective_health": "stale"}, "stale"),
    ],
)
def test_run_eligibility_retains_raw_status(fields, expected):
    active, discharged = project(runs=[{"id": "session", "run_id": "cli-run", **fields}])
    assert discharged == []
    assert [(r["reason"], r["status"]) for r in active] == (
        [] if expected is None else [(expected, fields.get("status"))]
    )
    if active:
        assert (active[0]["id"], active[0]["href"]) == ("run:session", "/runs/session")


@pytest.mark.parametrize(
    ("name_fields", "expected"),
    [
        ({"name": "  stored · 17:21  ", "agent_name": "worker"}, "stored · 17:21"),
        ({"name": " ", "show_play_name": " play ", "playbook_name": "book"}, "play"),
        ({"show_play_name": None, "playbook_name": " book ", "agent_name": "worker"}, "book"),
        ({"agent_name": " worker ", "started_at": 0}, "worker · 00:00"),
        ({"agent_name": " worker ", "started_at": None}, "worker"),
        ({"agent_name": " "}, "abcdefghijkl"),
    ],
)
def test_projected_label_uses_browser_tiers_and_utc_machine_fallback(name_fields, expected):
    active, _ = project(runs=[{"id": "session-abcdefghijkl", "status": "gated", **name_fields}])
    assert active[0]["name"] == expected


@pytest.mark.parametrize(
    ("status", "dates", "expected"),
    [
        ("Failure", {"started_at": 0}, "failed"),
        ("ERROR", {"ended_at": -1, "started_at": NOW}, None),
        ("failed", {}, None),
        (" FAILED ", {"ended_at": NOW}, None),
        ("GATED", {}, "gated"),
        (" needs_review ", {}, None),
        ("blocked", {}, None),
        (None, {}, None),
    ],
)
def test_invocations_use_their_own_untrimmed_status_aliases(status, dates, expected):
    row = {"id": "i1", "skill": "review", "health": "zombie", "status": status, **dates}
    active, discharged = project(invocations=[row])
    assert discharged == []
    if expected is None:
        assert active == []
    else:
        assert active == [
            {
                "id": "inv:i1",
                "kind": "invocation",
                "name": "review",
                "reason": expected,
                "href": "/invocations/i1",
                "status": status,
                "started_at": dates.get("started_at"),
            }
        ]


def test_streak_gate_stuck_failed_stale_order_and_first_worst_identity():
    play = {
        "id": "play:t:p",
        "topic": "t",
        "play_name": "p",
        "session_id": "sid",
        "status": "running_complete",
        "feedback": "inspect",
        "started_at": 5,
    }
    schedule = {"id": "s1", "name": "nightly", "enabled": True, "consecutive_failures": 3}
    runs = [
        {"id": "z", "status": "needs_review", "name": "first", "started_at": 5},
        {"id": "a", "status": "gated", "started_at": 5},
        {"id": "z", "status": "needs_review", "name": "later input", "started_at": 5},
        {
            "id": "e",
            "status": "failed",
            "started_at": 8,
            "effective_health": "stale",
            "status_reason_summary": "  message  ",
        },
        {"id": "e", "status": "failed", "started_at": 7},
        {"id": "z", "status": "failed", "started_at": 9},
        {"id": "stuck", "status": "running", "effective_health": "unresponsive"},
        {"id": "stale", "status": "running", "effective_health": "zombie"},
    ]
    inv = {"id": "i", "skill": "review", "status": "gated", "started_at": 5}
    active, discharged = project(
        runs=runs,
        invocations=[inv],
        gated_plays=[play],
        schedules=[
            {**schedule, "id": "disabled", "enabled": False},
            {**schedule, "id": "below", "consecutive_failures": 2},
            schedule,
        ],
    )
    assert discharged == []
    assert [item["id"] for item in active] == [
        "sched:s1",
        "play:t:p",
        "run:z",
        "run:a",
        "inv:i",
        "run:stuck",
        "run:e",
        "run:stale",
    ]
    assert active[0] == {
        "id": "sched:s1",
        "kind": "schedule",
        "name": "nightly",
        "reason": "streak",
        "started_at": None,
        "href": "/schedules",
        "status": "failed",
        "streak_count": 3,
    }
    assert active[1] == {
        "id": "play:t:p",
        "kind": "play",
        "name": "t / p",
        "reason": "gated",
        "started_at": 5,
        "href": "/fleet?s=sid",
        "status": "running_complete",
        "session_id": "sid",
        "reason_summary": "inspect",
    }
    assert active[2]["name"] == "first"
    assert active[6]["reason_summary"] == "  message  "
    assert active[6]["started_at"] == 8


def test_null_omitted_and_empty_play_fields_keep_the_v1_board_fallback():
    play = {"topic": "t", "play_name": "p"}
    active, _ = project(
        gated_plays=[
            {**play, "id": "play:t:p"},
            {
                **play,
                "id": "play:t:q",
                "play_name": "q",
                "status": None,
                "live_state": "unavailable",
                "session_id": None,
                "feedback": None,
            },
            {**play, "id": "play:t:r", "play_name": "r", "status": "", "feedback": ""},
        ]
    )
    assert [item["reason"] for item in active] == ["gated"] * 3
    assert [item["status"] for item in active] == ["gated", "gated", ""]
    assert all(item["started_at"] is None and item["href"] == "/fleet" for item in active)
    assert all("reason_summary" not in item for item in active)
    assert "session_id" not in active[0] and active[1]["session_id"] is None
    assert TypeAdapter(list[AttentionItem]).validate_python(active) == active


def test_live_play_iso_date_stays_raw_and_keeps_legacy_recency_comparison():
    # The real show's _meta.json fixture uses this exact timestamp. Browser
    # subtraction yields NaN against another play, so that comparison ties.
    iso = "2024-01-01T00:00:00Z"
    play = {"id": "play:t:iso", "topic": "t", "play_name": "p", "started_at": iso}
    newer = {**play, "id": "play:t:epoch", "started_at": 1_900_000_000}
    rows, _ = project(gated_plays=[play, newer])
    assert [(r["id"], r["started_at"]) for r in rows] == [
        ("play:t:iso", iso),
        ("play:t:epoch", 1_900_000_000),
    ]
    assert TypeAdapter(list[AttentionItem]).validate_python(rows) == rows
    rows, _ = project(gated_plays=[newer, play])
    assert [r["id"] for r in rows] == ["play:t:epoch", "play:t:iso"]

    rows, _ = project(gated_plays=[{**play, "started_at": "3"}, {**newer, "started_at": "10"}])
    assert [r["started_at"] for r in rows] == ["10", "3"]


@pytest.mark.parametrize(
    ("state", "gated_active", "failure_active"),
    [
        ("acknowledged", False, True),
        ("resolved", True, False),
        ("expected", True, False),
        ("snoozed", True, False),
    ],
)
def test_disposition_join_uses_item_id_and_does_not_refilter_expiry_or_source_status(
    state,
    gated_active,
    failure_active,
):
    gate = {"id": "gate", "status": "needs_review", "status_reason_summary": "not a failure"}
    failure = {"id": "failed", "status": "failed", "ended_at": NOW, "status_reason_summary": None}
    rows = {
        "run:" + row["id"]: {
            "state": state,
            "source_status": "old_status",
            "revision": 3,
            "expires_at": 0,
        }
        for row in (gate, failure)
    }
    active, discharged = project(
        runs=[gate, failure, {"id": "later", "status": "failed", "ended_at": NOW}],
        dispositions=rows,
    )
    active_ids = [r["id"] for r in active]
    assert ("run:gate" in active_ids) is gated_active
    assert ("run:failed" in active_ids) is failure_active
    assert len(discharged) == 1
    assert "disposition" not in active[-1] and active[-1]["id"] == "run:later"
    assert all("reason_summary" not in item for item in [*active, *discharged])
    for item in [*active, *discharged]:
        if item["id"] in rows:
            assert item["disposition"] == rows[item["id"]]
