# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A global ScheduleSet and a project-scoped ScheduleSet whose metadata carry the same
project and name share one owner value. Applying one of them refuses, with zero writes,
when that owner value holds a row of the other scope, instead of disabling it."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

pytest.importorskip("fastapi", reason="studio extra not installed")
pytest.importorskip("croniter", reason="studio extra not installed")

from lionhub.orchestration.schedule.declaration import (
    ScheduleSetError,
    apply_schedule_set,
    build_plan,
    parse_schedule_set,
)
from lionhub.state.db import StateDB

from . import _test_support_schedule_declaration as _support

temp_db_path = _support.temp_db_path


def _set(
    member: str,
    cwd: Path,
    *,
    scope_global: bool,
    name: str = "automation",
    project: str = "demo",
    every: str = "1h",
):
    scope = "\n  scope: global" if scope_global else ""
    return parse_schedule_set(
        f"""
apiVersion: lionagi.io/v1alpha1
kind: ScheduleSet
metadata:
  name: {name}
  project: {project}{scope}
schedules:
  {member}:
    trigger:
      every: {every}
    target:
      kind: command
      executable: refresh-index
    execution:
      cwd: {cwd}
"""
    )


def _disable(path: Path, name: str) -> None:
    """Leave *name* disabled, as an earlier apply that dropped its member left it."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE schedules SET enabled = 0 WHERE name = ?", (name,))
        conn.commit()


def _clear_declared_names(path: Path) -> None:
    """Leave every row as a release before the declared-name columns wrote it."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE schedules SET declared_project = NULL, declared_name = NULL")
        conn.commit()


@pytest.fixture(autouse=True)
def _allow_command(monkeypatch):
    monkeypatch.setenv("LIONAGI_SCHEDULER_COMMAND_ALLOWLIST", "refresh-index")


def _orders():
    return pytest.mark.parametrize(
        "global_first", [True, False], ids=["global-first", "project-first"]
    )


def _two_scopes(cwd: Path, global_first: bool):
    global_doc = _set("hourly", cwd, scope_global=True)
    project_doc = _set("nightly", cwd, scope_global=False)
    if global_first:
        return global_doc, project_doc, "global/hourly", "demo/nightly"
    return project_doc, global_doc, "demo/nightly", "global/hourly"


def _names_both_sets(detail: str | None) -> bool:
    return (
        detail is not None
        and "the global set 'demo/automation'" in detail
        and "the project-scoped set 'demo/automation'" in detail
    )


@pytest.mark.asyncio
@_orders()
async def test_a_set_refuses_a_row_of_the_other_scope_under_its_owner(
    temp_db_path, tmp_path, global_first
):
    first, second, first_row, second_row = _two_scopes(tmp_path, global_first)
    async with StateDB() as db:
        assert (await apply_schedule_set(db, first, tmp_path)).created == 1
        before = await db.get_schedule_by_name(first_row)

        plan, _ = await build_plan(db, second, tmp_path)
        with pytest.raises(ScheduleSetError):
            await apply_schedule_set(db, second, tmp_path)
        after = await db.get_schedule_by_name(first_row)
        written = await db.get_schedule_by_name(second_row)

    assert [(e.qualified_name, e.action) for e in plan] == [
        (second_row, "CREATE"),
        (first_row, "ERROR"),
    ]
    assert _names_both_sets(plan[1].detail)
    assert after == before
    assert written is None


@pytest.mark.asyncio
@_orders()
async def test_a_row_recording_no_declared_name_is_placed_by_its_prefix(
    temp_db_path, tmp_path, global_first
):
    first, second, first_row, _second_row = _two_scopes(tmp_path, global_first)
    async with StateDB() as db:
        await apply_schedule_set(db, first, tmp_path)
    _clear_declared_names(temp_db_path)

    async with StateDB() as db:
        before = await db.get_schedule_by_name(first_row)
        assert before["declared_name"] is None
        plan, _ = await build_plan(db, second, tmp_path)
        with pytest.raises(ScheduleSetError):
            await apply_schedule_set(db, second, tmp_path)
        after = await db.get_schedule_by_name(first_row)
        # The set that wrote the row reads the same prefix as its own scope.
        replan, _ = await build_plan(db, first, tmp_path)

    assert [(e.qualified_name, e.action) for e in plan if e.action != "CREATE"] == [
        (first_row, "ERROR")
    ]
    assert _names_both_sets(plan[-1].detail)
    assert after == before
    assert [(e.qualified_name, e.action) for e in replan] == [(first_row, "UPDATE")]


# Both scopes of a project named 'global' name their rows 'global/<member>', so a held
# row's scope cannot be read from its name.
_GLOBAL_PROJECT = [
    pytest.mark.parametrize("scope_global", [False, True], ids=["project-scoped", "global"]),
    pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "no-declared-name"]),
]


def _global_project(member: str, cwd: Path, scope_global: bool, every: str = "1h"):
    return _set(member, cwd, scope_global=scope_global, project="global", every=every)


@pytest.mark.asyncio
@_GLOBAL_PROJECT[0]
@_GLOBAL_PROJECT[1]
async def test_a_set_of_a_project_named_global_reapplies_and_updates_its_members(
    temp_db_path, tmp_path, recorded, scope_global
):
    doc = _global_project("nightly", tmp_path, scope_global)
    edited = _global_project("nightly", tmp_path, scope_global, every="2h")
    async with StateDB() as db:
        assert (await apply_schedule_set(db, doc, tmp_path)).created == 1
    if not recorded:
        _clear_declared_names(temp_db_path)

    async with StateDB() as db:
        replan, _ = await build_plan(db, doc, tmp_path)
        reapplied = await apply_schedule_set(db, doc, tmp_path)
        settled, _ = await build_plan(db, doc, tmp_path)
        changed = await apply_schedule_set(db, edited, tmp_path)
        row = await db.get_schedule_by_name("global/nightly")

    # A row written before member names were recorded is updated once to record its name.
    assert [(e.qualified_name, e.action) for e in replan] == [
        ("global/nightly", "UNCHANGED" if recorded else "UPDATE")
    ]
    assert reapplied.disabled == 0
    assert [(e.qualified_name, e.action) for e in settled] == [("global/nightly", "UNCHANGED")]
    assert [(e.qualified_name, e.action) for e in changed.plan] == [("global/nightly", "UPDATE")]
    assert changed.updated == 1
    assert row["enabled"]


@pytest.mark.asyncio
@_GLOBAL_PROJECT[0]
@_GLOBAL_PROJECT[1]
async def test_a_set_of_a_project_named_global_disables_no_member_by_omission(
    temp_db_path, tmp_path, recorded, scope_global
):
    async with StateDB() as db:
        await apply_schedule_set(db, _global_project("nightly", tmp_path, scope_global), tmp_path)
    if not recorded:
        _clear_declared_names(temp_db_path)

    dropped = _global_project("daily", tmp_path, scope_global)
    async with StateDB() as db:
        before = await db.get_schedule_by_name("global/nightly")
        plan, _ = await build_plan(db, dropped, tmp_path)
        with pytest.raises(ScheduleSetError):
            await apply_schedule_set(db, dropped, tmp_path)
        after = await db.get_schedule_by_name("global/nightly")
        written = await db.get_schedule_by_name("global/daily")

    assert [(e.qualified_name, e.action) for e in plan] == [
        ("global/daily", "CREATE"),
        ("global/nightly", "ERROR"),
    ]
    assert "could have been declared by either" in plan[1].detail
    assert "enabled: false" in plan[1].detail
    assert "rename the project" in plan[1].detail
    assert after == before
    assert after["enabled"]
    assert written is None


@pytest.mark.asyncio
@_GLOBAL_PROJECT[0]
@_GLOBAL_PROJECT[1]
async def test_a_set_of_a_project_named_global_applies_beside_a_member_already_disabled(
    temp_db_path, tmp_path, recorded, scope_global
):
    # An earlier release disabled the member the set left out; nothing is stopped now.
    async with StateDB() as db:
        await apply_schedule_set(db, _global_project("nightly", tmp_path, scope_global), tmp_path)
    _disable(temp_db_path, "global/nightly")
    if not recorded:
        _clear_declared_names(temp_db_path)

    async with StateDB() as db:
        result = await apply_schedule_set(
            db, _global_project("daily", tmp_path, scope_global), tmp_path
        )
        dropped = await db.get_schedule_by_name("global/nightly")
        written = await db.get_schedule_by_name("global/daily")

    assert "ERROR" not in [e.action for e in result.plan]
    assert result.created == 1
    assert not dropped["enabled"]
    assert written["enabled"]


@pytest.mark.asyncio
@_orders()
async def test_sets_of_the_two_scopes_with_their_own_names_both_apply(
    temp_db_path, tmp_path, global_first
):
    global_doc = _set("hourly", tmp_path, scope_global=True, name="automation-global")
    project_doc = _set("nightly", tmp_path, scope_global=False)
    order = [global_doc, project_doc] if global_first else [project_doc, global_doc]
    async with StateDB() as db:
        for doc in order:
            result = await apply_schedule_set(db, doc, tmp_path)
            assert (result.created, result.disabled) == (1, 0)
        replans = [(await build_plan(db, doc, tmp_path))[0] for doc in order]
        rows = [await db.get_schedule_by_name(n) for n in ("global/hourly", "demo/nightly")]

    assert [[(e.qualified_name, e.action) for e in plan] for plan in replans] == [
        [(doc_row, "UNCHANGED")]
        for doc_row in (
            ["global/hourly", "demo/nightly"] if global_first else ["demo/nightly", "global/hourly"]
        )
    ]
    assert all(row["enabled"] for row in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_global", [True, False], ids=["global", "project"])
async def test_a_member_dropped_from_a_set_is_still_disabled(temp_db_path, tmp_path, scope_global):
    prefix = "global" if scope_global else "demo"
    async with StateDB() as db:
        await apply_schedule_set(db, _set("hourly", tmp_path, scope_global=scope_global), tmp_path)
        result = await apply_schedule_set(
            db, _set("daily", tmp_path, scope_global=scope_global), tmp_path
        )
        dropped = await db.get_schedule_by_name(f"{prefix}/hourly")

    assert [(e.qualified_name, e.action) for e in result.plan] == [
        (f"{prefix}/daily", "CREATE"),
        (f"{prefix}/hourly", "DISABLE"),
    ]
    assert result.disabled == 1
    assert not dropped["enabled"]
