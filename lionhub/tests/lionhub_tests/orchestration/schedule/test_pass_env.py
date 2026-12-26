# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The credentials a command action lists: where a list is accepted, what a plan prints of it,
and what a run's readers show (ADR-0041 Amendment 21)."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

pytest.importorskip("fastapi", reason="studio extra not installed")
pytest.importorskip("croniter", reason="studio extra not installed")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from lionhub.orchestration.schedule.declaration import (
    ScheduleSetError,
    apply_schedule_set,
    build_plan,
    parse_schedule_set,
    resolve_schedule_set,
)
from lionhub.orchestration.schedule.export import convert_legacy_rows, dump_schedule_set_yaml
from lionhub.orchestration.schedule.parsing import (
    _validate_chain_action_node,
    add_schedule_subparser,
)
from lionhub.orchestration.schedule.validation import normalize_pass_env
from lionhub.serve.cli import machine_schedule, status
from lionhub.serve.cli import schedule as schedule_cli
from lionhub.serve.daemon.services import launches, schedules, task_applications
from lionhub.state.db import StateDB

from . import _test_support_schedule_declaration as _support

# Fixtures shared with the support module, bound here so they apply to this module only.
agent_profile = _support.agent_profile
temp_db_path = _support.temp_db_path

# What a caller pastes by mistake: a value where a name belongs.
PASTED = "made.up=value"


@pytest.fixture(autouse=True)
def _allowed_command(monkeypatch):
    monkeypatch.setenv("LIONAGI_SCHEDULER_COMMAND_ALLOWLIST", "refresh-index")


def _manifest(cwd: Path, pass_env: str = "") -> str:
    text = _support._command_manifest("        - nightly", cwd)
    return text.replace("      args:\n", f"{pass_env}      args:\n")


def _doc(cwd: Path, *names: str):
    listed = f"      passEnv: [{', '.join(names)}]\n" if names else ""
    return parse_schedule_set(_manifest(cwd, listed))


async def _plan_line(db: StateDB, doc, cwd: Path) -> str:
    (entry,), _ = await build_plan(db, doc, cwd)
    return schedule_cli._fmt_plan_line(entry, "demo")


def _data(**fields) -> dict:
    return {
        "name": "over-http",
        "trigger_type": "interval",
        "interval_sec": 60,
        "action_kind": "command",
        "action_command": "refresh-index",
        **fields,
    }


# What is accepted


@pytest.mark.parametrize("empty", [None, []])
def test_no_names_is_no_list(empty):
    assert normalize_pass_env(empty, "passEnv", action_kind="agent") is None


def test_a_name_is_kept_once_in_the_order_written():
    names = ["GH_TOKEN", "A_KEY", "GH_TOKEN"]
    assert normalize_pass_env(names, "passEnv", action_kind="command") == ["GH_TOKEN", "A_KEY"]


REFUSED = [
    (PASTED, "must be a list"),
    ({PASTED: 1}, "must be a list"),
    (["GH_TOKEN", PASTED], r"\[1\] must be the name of one environment variable"),
    ([3], r"\[0\] must be the name"),
    ([""], r"\[0\] must be the name"),
    (["LIONAGI_STUDIO_AUTH_TOKEN"], r"\[0\] names a state-store or Studio variable"),
    (["LIONAGI_REMOTE_HOME"], r"\[0\] names a state-store or Studio variable"),
    (["LIONAGI_STATE_DB_URL"], r"\[0\] names a state-store or Studio variable"),
]


@pytest.mark.parametrize(("names", "message"), REFUSED)
def test_every_way_in_refuses_a_bad_list_without_quoting_it(
    temp_db_path, agent_profile, names, message
):
    def over_http():
        asyncio.run(schedules.create_schedule(_data(action_pass_env=names)))

    def patched():
        async def update():
            await _store_one()
            await schedules.update_schedule("stored", {"action_pass_env": names})

        asyncio.run(update())

    def launched():
        asyncio.run(launches.launch(_data(action_pass_env=names)))

    def queued():
        task_applications._validate(
            task_applications.TaskApplication(
                action_kind="command", args={"action_pass_env": names}, execution_target="host"
            )
        )

    def declared():
        doc = _doc(agent_profile, "GH_TOKEN")
        doc.schedules["m"].target.passEnv = names
        resolve_schedule_set(doc, agent_profile)

    for way_in in (over_http, patched, launched, queued, declared):
        with pytest.raises((ValueError, ScheduleSetError), match=message) as refusal:
            way_in()
        assert PASTED not in str(refusal.value), way_in.__name__

    chained = _validate_chain_action_node(
        {"kind": "command", "pass_env": names}, "on_fail", "on_fail", 1, 3, "command"
    )
    assert chained is not None and chained.startswith("on_fail.pass_env")
    assert PASTED not in chained


@pytest.mark.parametrize(("names", "message"), REFUSED)
def test_a_request_with_a_bad_list_is_refused_without_quoting_it(temp_db_path, names, message):
    """The type check of the request's own model would quote what was written."""
    app = FastAPI()
    app.post("/launches")(launches.launch_run)
    app.post("/schedules")(schedules.create_schedule_route)
    app.patch("/schedules/{schedule_id}")(schedules.update_schedule_route)
    asyncio.run(_store_one())
    launch = {k: v for k, v in _data().items() if k.startswith("action_")}
    client = TestClient(app)
    for answer in (
        client.post("/launches", json={**launch, "action_pass_env": names}),
        client.post("/schedules", json=_data(action_pass_env=names)),
        client.patch("/schedules/stored", json={"action_pass_env": names}),
    ):
        assert answer.status_code in (400, 422)
        assert re.search(message, answer.json()["detail"])
        assert PASTED not in answer.text


async def _store_one() -> None:
    async with StateDB() as db:
        await db.create_schedule({"id": "stored", **_data()})


@pytest.mark.parametrize("quick", [True, False])
def test_the_command_line_refuses_a_bad_name_without_quoting_it(
    temp_db_path, agent_profile, monkeypatch, capsys, quick
):
    monkeypatch.setattr(schedule_cli, "_api", lambda *_a, **_k: pytest.fail("it was sent"))
    listed = ["--action-pass-env", PASTED]
    if quick:
        argv = ["refresh", "--every", "15m", *listed, "--", "refresh-index"]
        assert schedule_cli.run_schedule_quick_create("command", argv) == 1
    else:
        argv = ["schedule", "create", "refresh", "--trigger-type", "interval", "--interval", "60"]
        argv += ["--action-kind", "command", "--action-command", "refresh-index", *listed]
        parser = argparse.ArgumentParser()
        add_schedule_subparser(parser.add_subparsers(dest="command"))
        assert schedule_cli.run_schedule(parser.parse_args(argv)) == 1
    said = capsys.readouterr()
    assert "[0] must be the name of one environment variable" in said.err
    assert PASTED not in said.out + said.err

    async def stored() -> list:
        async with StateDB() as db:
            return await db.list_schedules()

    assert asyncio.run(stored()) == []


def test_a_document_that_quotes_a_value_is_refused_without_printing_it(agent_profile):
    """The document's own type check would quote what was written."""
    text = _manifest(agent_profile, f"      passEnv: '{PASTED}'\n")
    with pytest.raises(ScheduleSetError, match="passEnv must be a list") as refusal:
        resolve_schedule_set(parse_schedule_set(text), agent_profile)
    assert PASTED not in str(refusal.value)


async def test_only_a_command_action_takes_a_list(temp_db_path, agent_profile):
    message = "action_pass_env applies only to a command action"
    agent = {"action_kind": "agent", "action_agent": "reviewer", "action_prompt": "go"}
    with pytest.raises(ValueError, match=message):
        await schedules.create_schedule(_data(**agent, action_pass_env=["GH_TOKEN"]))
    with pytest.raises(ValueError, match=message):
        await launches.launch({**agent, "action_pass_env": ["GH_TOKEN"]})
    assert (
        _validate_chain_action_node(
            {"kind": "agent", "pass_env": ["GH_TOKEN"]}, "on_fail", "on_fail", 1, 3, "command"
        )
        == "on_fail.pass_env applies only to a command action"
    )

    made = await schedules.create_schedule(_data(action_pass_env=["GH_TOKEN", "GH_TOKEN"]))
    async with StateDB() as db:
        assert (await db.get_schedule(made["id"]))["action_pass_env"] == ["GH_TOKEN"]
    # A stored list does not follow the schedule into another kind of action.
    with pytest.raises(ValueError, match=message):
        await schedules.update_schedule(made["id"], agent)
    assert await schedules.update_schedule(made["id"], {**agent, "action_pass_env": []})
    async with StateDB() as db:
        assert (await db.get_schedule(made["id"]))["action_pass_env"] is None


# What a plan prints


async def test_a_plan_prints_the_names_a_change_adds_and_removes(temp_db_path, agent_profile):
    async with StateDB() as db:
        first = _doc(agent_profile, "GH_TOKEN")
        assert (await _plan_line(db, first, agent_profile)).endswith("  passEnv +GH_TOKEN")
        assert await db.list_schedules() == []  # a plan writes nothing
        await apply_schedule_set(db, first, agent_profile)
        (row,) = await db.list_schedules()
        assert row["action_pass_env"] == ["GH_TOKEN"]
        assert "passEnv" not in await _plan_line(db, first, agent_profile)

        second = _doc(agent_profile, "B_KEY", "A_KEY")
        line = await _plan_line(db, second, agent_profile)
        assert line.startswith("UPDATE")
        assert line.endswith("  passEnv +A_KEY +B_KEY -GH_TOKEN")
        (entry,), _ = await build_plan(db, second, agent_profile)
        assert entry.pass_env_change == (["A_KEY", "B_KEY"], ["GH_TOKEN"])
        await apply_schedule_set(db, second, agent_profile)

        # Dropping the key clears the stored list.
        assert (await _plan_line(db, _doc(agent_profile), agent_profile)).endswith(
            "  passEnv -A_KEY -B_KEY"
        )
        await apply_schedule_set(db, _doc(agent_profile), agent_profile)
        (row,) = await db.list_schedules()
        assert row["action_pass_env"] is None


async def test_a_set_that_lists_nothing_resolves_as_it_did_before(temp_db_path, agent_profile):
    """The digest covers the resolved target, so a new key there would replan every command."""
    (member,) = resolve_schedule_set(_doc(agent_profile), agent_profile).values()
    assert member.resolved["target"] == {
        "kind": "command",
        "executable": "refresh-index",
        "args": ["nightly"],
    }
    assert "passEnv" not in member.authored["target"]
    async with StateDB() as db:
        await apply_schedule_set(db, _doc(agent_profile), agent_profile)
        (entry,), _ = await build_plan(db, _doc(agent_profile), agent_profile)
    assert (entry.action, entry.pass_env_change) == ("UNCHANGED", None)


@pytest.mark.parametrize(
    ("stored", "action"),
    [(["A_KEY", "B_KEY", "A_KEY"], "ADOPT"), (["A_KEY"], "ERROR"), (None, "ERROR")],
)
async def test_a_row_is_adopted_when_it_lists_the_same_names(
    temp_db_path, agent_profile, stored, action
):
    doc = _doc(agent_profile, "B_KEY", "A_KEY")
    (member,) = resolve_schedule_set(doc, agent_profile).values()
    row = {**member.db_fields, "id": "legacy", "name": member.qualified_name}
    async with StateDB() as db:
        await db.create_schedule({**row, "action_pass_env": stored})
        (entry,), _ = await build_plan(db, doc, agent_profile, adopt=True)
    assert entry.action == action, entry.detail
    assert action == "ADOPT" or "action_pass_env" in entry.detail


async def test_an_exported_row_keeps_its_list(temp_db_path, agent_profile):
    legacy = {
        "id": "legacy",
        **_data(name="demo/refresh", action_cwd=str(agent_profile)),
        "action_pass_env": ["GH_TOKEN"],
        "enabled": 1,
    }
    chained = {"on_success": {"kind": "command", "command": "refresh-index"}}
    async with StateDB() as db:
        await db.create_schedule(legacy)
        await db.create_schedule({**legacy, "id": "chain", "name": "demo/then", **chained})
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    assert [line.status for line in lines] == ["READY", "BLOCKED"]
    # A row that is not converted reports its list among what a new declaration can reuse.
    assert "'action_pass_env': ['GH_TOKEN']" in str(lines[1])
    again = parse_schedule_set(dump_schedule_set_yaml(docs[0]))
    assert again.schedules["refresh"].target.passEnv == ["GH_TOKEN"]


async def test_an_older_store_gains_the_column_under_the_same_version(temp_db_path):
    def read(sql: str):
        with closing(sqlite3.connect(temp_db_path)) as conn:
            return conn.execute(sql).fetchall()

    async with StateDB() as db:
        await db.create_schedule({"id": "kept", **_data()})
    version = read("PRAGMA user_version")
    with closing(sqlite3.connect(temp_db_path)) as conn:
        conn.execute("ALTER TABLE schedules DROP COLUMN action_pass_env")
        conn.commit()
    assert "action_pass_env" not in {row[1] for row in read("PRAGMA table_info(schedules)")}

    async with StateDB() as db:
        assert (await db.get_schedule("kept"))["action_pass_env"] is None
    assert read("PRAGMA user_version") == version


# What a run's readers show


@pytest.mark.parametrize(
    ("entry", "served", "printed", "evidence"),
    [
        (
            {"kind": "unlisted_credentials", "names": ["GH_TOKEN", "NPM_TOKEN"]},
            {"unlisted_credentials": ["GH_TOKEN", "NPM_TOKEN"]},
            "  credentials not listed in passEnv: GH_TOKEN, NPM_TOKEN",
            "    unlisted_credentials: GH_TOKEN, NPM_TOKEN",
        ),
        (
            {"kind": "credentials_unchecked", "reason": "settings.yaml could not be read"},
            {"credentials_unchecked": "settings.yaml could not be read"},
            "  credentials not checked: settings.yaml could not be read",
            "    credentials_unchecked: settings.yaml could not be read",
        ),
    ],
)
async def test_the_run_readers_show_the_entry(
    temp_db_path, capsys, entry, served, printed, evidence
):
    async with StateDB() as db:
        await db.create_schedule({"id": "nightly", **_data()})
        await db.create_invocation(
            {
                "id": "inv",
                "skill": "scheduled:nightly",
                "started_at": 1.0,
                "status_evidence_refs": [entry],
            }
        )
        for run_id in ("with", "without"):
            await db.create_schedule_run(
                {
                    "id": run_id,
                    "schedule_id": "nightly",
                    "trigger_context": {},
                    "action_kind": "command",
                    "action_args": [],
                    "status": "running",
                    "fired_at": 1.0,
                }
            )
        schedule_ref = {"kind": "schedule", "id": "nightly"}
        for _ in range(2):  # named twice, held once
            await db.update_status(
                "schedule_run",
                "with",
                new_status="running",
                reason_code="run.started.ok",
                evidence_refs=[schedule_ref, entry],
                source="system",
            )
        # Neither later write names the entry, and both keep it.
        for entity, entity_id in (("schedule_run", "with"), ("invocation", "inv")):
            await db.update_status(
                entity,
                entity_id,
                new_status="completed",
                reason_code="run.completed.ok",
                evidence_refs=[schedule_ref],
                source="executor",
            )
        run = await db.get_schedule_run("with")
        invocation = await db.get_invocation("inv")
        shown = await status._build_view(
            db, command="agent", entity_type="invocation", row=invocation
        )
    held = run["status_evidence_refs"]
    assert (json.loads(held) if isinstance(held, str) else held) == [schedule_ref, entry]
    assert invocation["status_evidence_refs"] == [schedule_ref, entry]
    assert evidence in status._render_human(shown).splitlines()

    listed = await schedules.list_schedule_runs_route("nightly", status=None, limit=20, offset=0)
    views = {view["id"]: view for view in listed["runs"]}
    keys = {"unlisted_credentials", "credentials_unchecked", "status_evidence_refs"}
    assert {k: v for k, v in views["with"].items() if k in keys} == served
    assert not keys & set(views["without"])
    detail = await schedules.get_schedule_run_route("with")
    assert {k: v for k, v in detail.items() if k in keys} == served

    schedule_cli._print_run_table([views["with"], views["without"]])
    lines = capsys.readouterr().out.splitlines()
    assert lines.count(printed) == 1


def test_the_command_line_takes_one_name_per_flag(temp_db_path, agent_profile, capsys):
    argv = ["refresh", "--every", "15m", "--action-pass-env", "GH_TOKEN"]
    tail = ["--action-pass-env", "A_KEY", "--", "refresh-index", "full"]
    assert schedule_cli.run_schedule_quick_create("command", argv + tail) == 0

    async def stored() -> dict:
        async with StateDB() as db:
            return await db.get_schedule_by_name("refresh")

    assert asyncio.run(stored())["action_pass_env"] == ["GH_TOKEN", "A_KEY"]


@pytest.mark.parametrize(
    ("listed", "change"),
    [("      passEnv: [GH_TOKEN]\n", {"gained": ["GH_TOKEN"], "lost": []}), ("", None)],
)
def test_a_plan_read_by_a_program_names_the_change(
    temp_db_path, agent_profile, capsys, listed, change
):
    path = agent_profile / "schedules.yaml"
    path.write_text(_manifest(agent_profile, listed))
    argv = ["apply", str(path), "--dry-run"]
    (machine_row,) = machine_schedule.dispatch_schedule(argv)["plan"]

    parser = argparse.ArgumentParser()
    add_schedule_subparser(parser.add_subparsers(dest="command"))
    assert schedule_cli.run_schedule(parser.parse_args(["schedule", *argv, "--json"])) == 0
    (json_row,) = json.loads(capsys.readouterr().out)["plan"]
    assert machine_row.get("pass_env_change") == json_row.get("pass_env_change") == change
