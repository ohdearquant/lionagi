# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A declared or quick-created schedule row records the project and member name it
was resolved from, the schedule listing serves both and filters on the project, and
a store written before those columns existed gains them and backfills them."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

pytest.importorskip("fastapi", reason="studio extra not installed")
pytest.importorskip("croniter", reason="studio extra not installed")

from lionhub.orchestration.schedule.declaration import (
    ScheduleMember,
    ScheduleSetError,
    apply_schedule_set,
    build_plan,
    create_quick_schedule,
    parse_schedule_set,
)
from lionhub.serve.cli.schedule import _fmt_plan_line
from lionhub.serve.daemon.services.schedules import create_schedule, list_schedules_route
from lionhub.state.db import StateDB

from . import _test_support_schedule_declaration as _support
from ._test_support_schedule_declaration import _agent_manifest

# Fixtures shared with the support module, bound here so they apply to this module only.
agent_profile = _support.agent_profile
temp_db_path = _support.temp_db_path

DECLARED_NAME_COLUMNS = ("declared_project", "declared_name")


def _manifest_for(project: str, member: str, cwd: Path) -> str:
    return _agent_manifest(member, cwd=cwd).replace("project: demo", f"project: {project}")


def _schedule_columns(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        return {row[1] for row in conn.execute("PRAGMA table_info(schedules)")}


def _drop_declared_name_columns(path: Path) -> None:
    """Leave the store as the release before these columns wrote it."""
    with closing(sqlite3.connect(path)) as conn:
        for column in DECLARED_NAME_COLUMNS:
            conn.execute(f"ALTER TABLE schedules DROP COLUMN {column}")
        conn.commit()
    assert not set(DECLARED_NAME_COLUMNS) & _schedule_columns(path)


async def _list(project: str | None = None) -> list[dict]:
    body = await list_schedules_route(
        enabled=None, trigger_type=None, project=project, include_recent_runs=False
    )
    return body["schedules"]


async def _create_over_http(name: str, project: str) -> dict:
    return await create_schedule(
        {
            "name": name,
            "trigger_type": "cron",
            "cron_expr": "0 3 * * *",
            "action_kind": "command",
            "action_command": "refresh-index",
            "project": project,
        }
    )


@pytest.mark.asyncio
async def test_rows_of_two_projects_with_one_member_name_record_each_part(
    temp_db_path, agent_profile
):
    async with StateDB() as db:
        for project in ("demo", "other"):
            doc = parse_schedule_set(_manifest_for(project, "nightly", agent_profile))
            assert (await apply_schedule_set(db, doc, agent_profile)).created == 1
        demo = await db.get_schedule_by_name("demo/nightly")
        other = await db.get_schedule_by_name("other/nightly")
    assert (demo["declared_project"], demo["declared_name"]) == ("demo", "nightly")
    assert (other["declared_project"], other["declared_name"]) == ("other", "nightly")

    listed = {row["name"]: row for row in await _list()}
    assert {
        name: (row["declared_project"], row["declared_name"]) for name, row in listed.items()
    } == {
        "demo/nightly": ("demo", "nightly"),
        "other/nightly": ("other", "nightly"),
    }


@pytest.mark.asyncio
async def test_a_global_set_records_its_metadata_project_beside_the_global_row_name(
    temp_db_path, tmp_path, monkeypatch
):
    monkeypatch.setenv("LIONAGI_SCHEDULER_COMMAND_ALLOWLIST", "refresh-index")
    doc = parse_schedule_set(
        f"""
apiVersion: lionagi.io/v1alpha1
kind: ScheduleSet
metadata:
  name: automation
  project: demo
  scope: global
schedules:
  hourly:
    trigger:
      every: 1h
    target:
      kind: command
      executable: refresh-index
    execution:
      cwd: {tmp_path}
"""
    )
    async with StateDB() as db:
        await apply_schedule_set(db, doc, tmp_path)
        row = await db.get_schedule_by_name("global/hourly")
    assert (row["declared_project"], row["declared_name"]) == ("demo", "hourly")


@pytest.mark.asyncio
async def test_a_quick_create_records_its_project_or_none(temp_db_path, tmp_path, monkeypatch):
    monkeypatch.setenv("LIONAGI_SCHEDULER_COMMAND_ALLOWLIST", "refresh-index")
    member = ScheduleMember.model_validate(
        {"trigger": {"every": "1h"}, "target": {"kind": "command", "executable": "refresh-index"}}
    )
    async with StateDB() as db:
        await create_quick_schedule(db, "refresh", member, cwd=tmp_path, project="demo")
        await create_quick_schedule(db, "refresh", member, cwd=tmp_path, project=None)
        with_project = await db.get_schedule_by_name("demo/refresh")
        without = await db.get_schedule_by_name("refresh")
    assert (with_project["declared_project"], with_project["declared_name"]) == ("demo", "refresh")
    assert (without["declared_project"], without["declared_name"]) == (None, "refresh")


@pytest.mark.asyncio
async def test_the_project_filter_lists_declared_and_http_rows_of_that_project(
    temp_db_path, agent_profile, monkeypatch
):
    monkeypatch.setenv("LIONAGI_SCHEDULER_COMMAND_ALLOWLIST", "refresh-index")
    async with StateDB() as db:
        doc = parse_schedule_set(_manifest_for("demo", "nightly", agent_profile))
        await apply_schedule_set(db, doc, agent_profile)
    await _create_over_http("made-over-http", "demo")
    await _create_over_http("made-elsewhere", "elsewhere")

    listed = {row["name"]: row for row in await _list(project="demo")}
    assert set(listed) == {"demo/nightly", "made-over-http"}
    # The HTTP row names its project and has no declared name; the declared row is
    # the other way round, which is why the filter reads both columns.
    assert listed["made-over-http"]["project"] == "demo"
    assert listed["made-over-http"]["declared_project"] is None
    assert listed["demo/nightly"]["project"] is None
    assert listed["demo/nightly"]["declared_project"] == "demo"


@pytest.mark.asyncio
async def test_a_store_without_the_columns_gains_them_on_a_writable_open_and_lists(
    temp_db_path, agent_profile
):
    async with StateDB() as db:
        doc = parse_schedule_set(_manifest_for("demo", "nightly", agent_profile))
        await apply_schedule_set(db, doc, agent_profile)
    _drop_declared_name_columns(temp_db_path)

    async with StateDB() as db:
        assert await db.get_schedule_by_name("demo/nightly") is not None
    assert set(DECLARED_NAME_COLUMNS) <= _schedule_columns(temp_db_path)

    listed = await _list()
    assert [row["name"] for row in listed] == ["demo/nightly"]
    # Not written yet: the next apply writes them (the backfill below).
    assert listed[0]["declared_project"] is None
    assert listed[0]["declared_name"] is None


@pytest.mark.asyncio
async def test_the_listing_on_a_store_without_the_columns_still_lists(
    temp_db_path, agent_profile, monkeypatch
):
    monkeypatch.setenv("LIONAGI_SCHEDULER_COMMAND_ALLOWLIST", "refresh-index")
    async with StateDB() as db:
        doc = parse_schedule_set(_manifest_for("demo", "nightly", agent_profile))
        await apply_schedule_set(db, doc, agent_profile)
    await _create_over_http("made-over-http", "demo")
    _drop_declared_name_columns(temp_db_path)

    # The listing opens the store read-only, so it reads the store as it stands.
    listed = {row["name"]: row for row in await _list()}
    assert set(listed) == {"demo/nightly", "made-over-http"}
    for row in listed.values():
        assert not set(DECLARED_NAME_COLUMNS) & set(row)
    # Without declared_project the filter matches on project alone.
    assert [row["name"] for row in await _list(project="demo")] == ["made-over-http"]
    assert not set(DECLARED_NAME_COLUMNS) & _schedule_columns(temp_db_path)


@pytest.mark.asyncio
async def test_the_backfill_is_a_planned_update_that_keeps_id_enablement_and_runs(
    temp_db_path, agent_profile
):
    doc = parse_schedule_set(_manifest_for("demo", "nightly", agent_profile))
    async with StateDB() as db:
        await apply_schedule_set(db, doc, agent_profile)
        before = await db.get_schedule_by_name("demo/nightly")
        await db.create_schedule_run(
            {
                "id": "run1",
                "schedule_id": before["id"],
                "trigger_context": {},
                "action_kind": "agent",
                "action_args": [],
                "status": "completed",
                "chain_depth": 0,
                "fired_at": time.time(),
            }
        )
    _drop_declared_name_columns(temp_db_path)

    async with StateDB() as db:
        plan, _resolved = await build_plan(db, doc, agent_profile)
        assert [(e.qualified_name, e.action, e.detail) for e in plan] == [
            ("demo/nightly", "UPDATE", "records its declared name")
        ]
        assert _fmt_plan_line(plan[0], "demo/automation") == (
            "UPDATE     demo/nightly  records its declared name"
        )
        # The dry run wrote nothing.
        assert (await db.get_schedule_by_name("demo/nightly"))["declared_name"] is None

        result = await apply_schedule_set(db, doc, agent_profile)
        assert result.updated == 1
        after = await db.get_schedule_by_name("demo/nightly")
        assert after["id"] == before["id"]
        assert after["enabled"] == before["enabled"] == 1
        assert await db.count_schedule_runs(before["id"], chain_depth=0) == 1
        assert (after["declared_project"], after["declared_name"]) == ("demo", "nightly")

        replan, _resolved = await build_plan(db, doc, agent_profile)
        assert [(e.qualified_name, e.action) for e in replan] == [("demo/nightly", "UNCHANGED")]


@pytest.mark.asyncio
async def test_a_changed_member_plans_a_plain_update(temp_db_path, agent_profile):
    """The detail names the backfill only; an edited member's update carries none."""
    async with StateDB() as db:
        await apply_schedule_set(
            db, parse_schedule_set(_manifest_for("demo", "nightly", agent_profile)), agent_profile
        )
        edited = parse_schedule_set(
            _manifest_for("demo", "nightly", agent_profile).replace("0 2 * * *", "0 4 * * *")
        )
        plan, _resolved = await build_plan(db, edited, agent_profile)
    assert [(e.qualified_name, e.action, e.detail) for e in plan] == [
        ("demo/nightly", "UPDATE", None)
    ]


# A row name joins the project (or 'global') and the member name with '/', so the pairs
# below join to one name: ('a/b', 'c') and ('a', 'b/c') both to 'a/b/c'.
_JOINED_REFUSAL = (
    "a/b/c is stored for the schedule declared as project 'a/b', name 'c'; this member is "
    "project 'a', name 'b/c', which joins to the same name. Rename the member or the "
    "project so the two names differ"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("adopt", [False, True])
async def test_a_member_whose_pair_joins_to_another_rows_name_is_refused_before_any_write(
    temp_db_path, agent_profile, adopt
):
    first = parse_schedule_set(_manifest_for("a/b", "c", agent_profile))
    second = parse_schedule_set(_manifest_for("a", "b/c", agent_profile))
    async with StateDB() as db:
        await apply_schedule_set(db, first, agent_profile)
        before = await db.get_schedule_by_name("a/b/c")

        plan, _resolved = await build_plan(db, second, agent_profile, adopt=adopt)
        assert [(e.qualified_name, e.action, e.detail) for e in plan] == [
            ("a/b/c", "ERROR", _JOINED_REFUSAL)
        ]
        with pytest.raises(ScheduleSetError):
            await apply_schedule_set(db, second, agent_profile, adopt=adopt)
        assert await db.get_schedule_by_name("a/b/c") == before


@pytest.mark.asyncio
async def test_adopt_does_not_take_a_quick_create_row_declared_from_another_pair(
    temp_db_path, agent_profile
):
    quick = parse_schedule_set(_manifest_for("a/b", "c", agent_profile)).schedules["c"]
    # The member runs under the quick-create's project, so it declares the row's
    # behaviour exactly and adoption would otherwise take the row.
    second = parse_schedule_set(
        _manifest_for("a", "b/c", agent_profile).replace(
            f"      cwd: {agent_profile}\n", f"      cwd: {agent_profile}\n      project: a/b\n"
        )
    )
    async with StateDB() as db:
        await create_quick_schedule(db, "c", quick, cwd=agent_profile, project="a/b")
        before = await db.get_schedule_by_name("a/b/c")

        plan, _resolved = await build_plan(db, second, agent_profile, adopt=True)
        assert [(e.qualified_name, e.action, e.detail) for e in plan] == [
            ("a/b/c", "ERROR", _JOINED_REFUSAL)
        ]
        with pytest.raises(ScheduleSetError):
            await apply_schedule_set(db, second, agent_profile, adopt=True)
        assert await db.get_schedule_by_name("a/b/c") == before


@pytest.mark.asyncio
async def test_a_quick_create_over_a_row_of_another_pair_names_both_pairs(
    temp_db_path, agent_profile
):
    doc = parse_schedule_set(_manifest_for("a", "b/c", agent_profile))
    async with StateDB() as db:
        await apply_schedule_set(db, doc, agent_profile)
        with pytest.raises(ScheduleSetError) as caught:
            await create_quick_schedule(
                db, "c", doc.schedules["b/c"], cwd=agent_profile, project="a/b"
            )
    ((_name, message),) = caught.value.errors
    assert "declared as project 'a', name 'b/c'" in message
    assert "this member is project 'a/b', name 'c'" in message


@pytest.mark.asyncio
async def test_a_project_named_global_does_not_take_a_global_set_row(temp_db_path, agent_profile):
    manifest = _agent_manifest("nightly", cwd=agent_profile)
    global_set = parse_schedule_set(
        manifest.replace("  project: demo\n", "  project: demo\n  scope: global\n")
    )
    project_set = parse_schedule_set(manifest.replace("  project: demo\n", "  project: global\n"))
    async with StateDB() as db:
        await apply_schedule_set(db, global_set, agent_profile)
        plan, _resolved = await build_plan(db, project_set, agent_profile, adopt=True)
    assert [(e.qualified_name, e.action) for e in plan] == [("global/nightly", "ERROR")]
    assert "declared as project 'demo', name 'nightly'" in plan[0].detail
    assert "this member is project 'global', name 'nightly'" in plan[0].detail


@pytest.mark.asyncio
async def test_a_row_recording_no_declared_name_keeps_the_ownership_refusal(
    temp_db_path, agent_profile
):
    async with StateDB() as db:
        await apply_schedule_set(
            db, parse_schedule_set(_manifest_for("a/b", "c", agent_profile)), agent_profile
        )
    with closing(sqlite3.connect(temp_db_path)) as conn:
        conn.execute("UPDATE schedules SET declared_project = NULL, declared_name = NULL")
        conn.commit()

    second = parse_schedule_set(_manifest_for("a", "b/c", agent_profile))
    async with StateDB() as db:
        plan, _resolved = await build_plan(db, second, agent_profile)
    assert [(e.qualified_name, e.action, e.detail) for e in plan] == [
        (
            "a/b/c",
            "ERROR",
            "a/b/c is already owned by a/b/automation, not by a/automation; "
            "another set's row cannot be adopted",
        )
    ]
