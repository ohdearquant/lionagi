# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li schedule export --check-live`: a managed row whose live columns differ from its spec."""

from __future__ import annotations

import asyncio

import pytest

from lionhub.orchestration.schedule.declaration import apply_schedule_set, parse_schedule_set
from lionhub.orchestration.schedule.export import build_managed_export_document, format_report
from lionhub.state.db import StateDB

pytest.importorskip("fastapi", reason="studio extra not installed")
pytest.importorskip("croniter", reason="studio extra not installed")

from . import _test_support_schedule_export as _support

agent_profile = _support.agent_profile
temp_db_path = _support.temp_db_path

_SET = """\
apiVersion: lionagi.io/v1alpha1
kind: ScheduleSet
metadata:
  name: demo
  project: demo
schedules:
  agent:
    trigger:
      cron: {expression: "0 2 * * *", timezone: UTC}
    target: {kind: agent, profile: reviewer, prompt: check things}
    policies:
      budget: {usd: 2.5}
    notify:
      "on": [failed]
      command: "notify-send failed"
  command:
    trigger: {every: 6h}
    target: {kind: command, executable: refresh-index, args: [nightly]}
  flow:
    trigger: {every: 1h}
    target: {kind: flow, file: flow.yaml}
  once:
    trigger: {at: "2099-01-01T00:00:00+00:00"}
    target: {kind: agent, profile: reviewer, prompt: check once}
  play:
    trigger:
      github: {repo: acme/widgets}
    target:
      kind: playbook
      name: health-audit
      args: {depth: 2}
"""


@pytest.fixture
def applied(temp_db_path, agent_profile, monkeypatch):
    """One applied member of every target kind and trigger kind."""
    monkeypatch.setenv("LIONAGI_SCHEDULER_COMMAND_ALLOWLIST", "refresh-index")
    (agent_profile / "flow.yaml").write_text("workers: 2\n")

    async def _apply():
        async with StateDB() as db:
            await apply_schedule_set(db, parse_schedule_set(_SET), agent_profile)

    asyncio.run(_apply())
    return agent_profile


def _check(change: dict | None = None, *, member: str = "agent", check_live: bool = True):
    """Write *change* to one row, then report every row by its local name."""

    async def _run():
        async with StateDB() as db:
            if change:
                [row] = [r for r in await db.list_schedules() if r["name"] == f"demo/{member}"]
                await db.update_schedule(row["id"], **change)
            return await db.list_schedules()

    rows = asyncio.run(_run())
    docs, lines = build_managed_export_document(rows, check_live=check_live)
    return docs, {line.qualified_name.removeprefix("demo/"): line for line in lines}, lines


def test_rows_as_applied_are_ready(applied):
    _, by_name, lines = _check()
    assert {name: line.status for name, line in by_name.items()} == dict.fromkeys(
        ("agent", "command", "flow", "once", "play"), "READY"
    )
    assert format_report(lines).endswith("5 ready, 0 blocked\n")


@pytest.mark.parametrize(
    ("member", "change"),
    [
        ("agent", {"action_prompt": "PLANTED"}),
        ("agent", {"action_model": "anthropic/PLANTED"}),
        ("agent", {"action_cwd": "/PLANTED"}),
        ("agent", {"action_project": "PLANTED"}),
        ("agent", {"cron_expr": "0 3 * * *"}),
        ("agent", {"resolved_timezone": "Asia/Tokyo"}),
        ("agent", {"budget_usd": 90.0}),
        ("agent", {"notify_command": "PLANTED"}),
        ("agent", {"enabled": 0}),
        ("command", {"action_command": "PLANTED"}),
        ("command", {"action_command_args": ["PLANTED"]}),
        ("command", {"interval_sec": 60}),
        ("flow", {"action_flow_yaml": "workers: 9\n"}),
        ("once", {"next_fire_at": 4000000000.0}),
        ("play", {"action_playbook": "PLANTED"}),
        ("play", {"github_repo": "acme/PLANTED"}),
        # Columns a spec cannot declare, so any value a launch reads is a difference.
        ("agent", {"on_success": {"prompt": "PLANTED"}}),
        ("play", {"poll_interval_sec": 45}),
    ],
    ids=lambda value: next(iter(value)) if isinstance(value, dict) else value,
)
def test_a_changed_column_is_reported_by_name_only(applied, member, change):
    docs, by_name, lines = _check(change, member=member)
    [column] = change
    line = by_name.pop(member)
    assert line.status == "DRIFTED"
    assert line.message.split(";")[0] == f"live columns differ from the stored spec: {column}"
    assert {other.status for other in by_name.values()} == {"READY"}
    report = format_report(lines)
    assert report.endswith("4 ready, 0 blocked, 1 drifted\n")
    if column != "action_project":
        # The project is also named by the note on a project that is not the name's own.
        assert "PLANTED" not in report
    # The row is still exported, and the document says what the spec says.
    [doc] = docs
    assert member in doc.schedules
    if column != "action_project":
        assert "PLANTED" not in str(doc.schedules[member])


def test_a_changed_stored_resolution_is_reported(applied):
    async def _stored():
        async with StateDB() as db:
            [row] = [r for r in await db.list_schedules() if r["name"] == "demo/play"]
            return row["resolved_target"]

    # A playbook's arguments are read from the stored resolution at launch.
    stored = asyncio.run(_stored())
    stored["target"]["args"] = {"depth": 9}
    _, by_name, _ = _check({"resolved_target": stored}, member="play")
    assert by_name["play"].status == "DRIFTED"
    assert by_name["play"].message.split(";")[0].endswith(": resolved_target")


def test_a_column_no_launch_of_the_row_reads_is_not_a_difference(applied):
    _, by_name, _ = _check({"cron_expr": "0 3 * * *"}, member="command")
    assert by_name["command"].status == "READY"


def test_a_changed_source_file_is_not_a_difference(applied):
    """The check compares the row with what was stored, not with the files read then."""
    (applied / "flow.yaml").write_text("workers: 9\n")
    (applied / ".lionagi" / "agents" / "reviewer.md").unlink()
    _, by_name, _ = _check()
    assert {line.status for line in by_name.values()} == {"READY"}


_AFTER_THE_INSTANT = 4070908860.0  # 2099-01-01T00:01:00Z


@pytest.mark.parametrize(
    ("change", "now", "columns"),
    [
        # Fired: the engine clears the instant and disables the row.
        ({"enabled": 0, "last_fired_at": 4070908800.0}, _AFTER_THE_INSTANT, None),
        # Skipped under the default missed-fire policy.
        ({}, _AFTER_THE_INSTANT, None),
        # Cleared before its instant: it never fired, and now it never will.
        ({}, None, "next_fire_at"),
        # The same, on a row that still says when it fired for an earlier instant.
        ({"last_fired_at": 1000.0}, None, "next_fire_at"),
        # Its instant passed, and the policy it would now run under still owes a run.
        (
            {"missed_fire_policy": "run_once"},
            _AFTER_THE_INSTANT,
            "missed_fire_policy, next_fire_at",
        ),
        (
            {"missed_fire_policy": "run_once", "last_fired_at": 1000.0},
            _AFTER_THE_INSTANT,
            "missed_fire_policy, next_fire_at",
        ),
        # Under that policy, a run at the instant is the one it owed.
        (
            {"missed_fire_policy": "run_once", "enabled": 0, "last_fired_at": 4070908800.0},
            _AFTER_THE_INSTANT,
            "missed_fire_policy",
        ),
    ],
    ids=[
        "fired",
        "skipped",
        "cleared-early",
        "cleared-early-fired-before",
        "owed",
        "owed-fired-before",
        "paid",
    ],
)
def test_only_a_finished_one_shot_may_have_no_instant(applied, monkeypatch, change, now, columns):
    if now is not None:
        monkeypatch.setattr("time.time", lambda: now)
    _, by_name, _ = _check({"next_fire_at": None, **change}, member="once")
    line = by_name["once"]
    if columns is None:
        assert line.status == "READY"
    else:
        assert line.status == "DRIFTED"
        assert line.message.split(";")[0] == f"live columns differ from the stored spec: {columns}"


@pytest.mark.parametrize("stored", [None, {}, {"trigger": {}, "target": {}, "execution": {}}])
def test_a_row_with_no_usable_stored_resolution_is_unchecked(applied, stored):
    _, by_name, lines = _check({"resolved_target": stored})
    assert by_name["agent"].status == "UNCHECKED"
    assert "no usable resolution" in by_name["agent"].message
    assert format_report(lines).endswith("4 ready, 0 blocked, 1 unchecked\n")


def test_without_the_flag_a_changed_row_still_reads_ready(applied):
    _, by_name, _ = _check({"action_prompt": "PLANTED"}, check_live=False)
    assert by_name["agent"].status == "READY"
