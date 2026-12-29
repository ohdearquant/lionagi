# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for `li schedule export`: legacy-row conversion (happy path per
action kind, on_success/on_fail BLOCKED, unsupported action_kind BLOCKED,
malformed trigger BLOCKED, round-trip through validate+apply to a fresh DB),
default declaration/cli re-export (authored_spec round-trip incl. a quoted
notify "on" key, deterministic ordering), and the CLI surface (--output vs
stdout, never writes the database)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from lionhub.orchestration.schedule.declaration import (
    apply_schedule_set,
    build_plan,
    parse_schedule_set,
    resolve_schedule_set,
)
from lionhub.orchestration.schedule.export import (
    build_managed_export_document,
    convert_legacy_rows,
    dump_schedule_set_yaml,
)
from lionhub.state.db import StateDB

pytest.importorskip("fastapi", reason="studio extra not installed")

pytest.importorskip("croniter", reason="studio extra not installed")

from . import _test_support_schedule_export as _support
from ._test_support_schedule_export import (
    _legacy_row,
)

# Fixtures shared with the support module, bound here so they apply to this module only.
agent_profile = _support.agent_profile
temp_db_path = _support.temp_db_path


@pytest.mark.asyncio
async def test_legacy_agent_row_converts_ready(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(_legacy_row("a1", "demo/nightly", cwd=agent_profile))
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert [line.status for line in lines] == ["READY"]
    assert doc.metadata.project == "demo"
    assert "nightly" in doc.schedules
    member = doc.schedules["nightly"]
    assert member.target.kind == "agent"
    assert member.target.profile == "reviewer"
    assert member.target.prompt == "check things"


@pytest.mark.asyncio
async def test_legacy_cron_row_exports_the_zone_the_scheduler_recorded(
    temp_db_path, agent_profile, monkeypatch
):
    """The exporting process's zone is not the scheduler's; a row with no stored
    zone fires in the zone the scheduler recorded, and only that may be exported."""
    monkeypatch.setattr("lionhub.orchestration.schedule.timing.SCHEDULER_TZ", "America/New_York")
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row("z1", "demo/berlin", cwd=agent_profile, effective_timezone="Europe/Berlin")
        )
        await db.create_schedule(
            _legacy_row(
                "z2",
                "demo/stored",
                cwd=agent_profile,
                resolved_timezone="Asia/Tokyo",
                effective_timezone="Europe/Berlin",
            )
        )
        await db.create_schedule(
            _legacy_row("z3", "demo/unrecorded", cwd=agent_profile, effective_timezone=None)
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    status = {line.qualified_name: line for line in lines}
    assert status["demo/berlin"].status == "READY"
    assert status["demo/stored"].status == "READY"
    assert status["demo/unrecorded"].status == "BLOCKED"
    assert "no scheduler has recorded the zone it fires in" in status["demo/unrecorded"].message
    zones = {
        name: member.trigger.cron.timezone for doc in docs for name, member in doc.schedules.items()
    }
    assert zones == {"berlin": "Europe/Berlin", "stored": "Asia/Tokyo"}


@pytest.mark.asyncio
async def test_legacy_command_row_converts_ready(temp_db_path, agent_profile, monkeypatch):
    monkeypatch.setenv("LIONAGI_SCHEDULER_COMMAND_ALLOWLIST", "refresh-index")
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "c1",
                "demo/refresh",
                cwd=agent_profile,
                trigger_type="interval",
                cron_expr=None,
                interval_sec=900,
                action_kind="command",
                action_agent=None,
                action_prompt=None,
                action_command="refresh-index",
                action_command_args=["incremental"],
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert [line.status for line in lines] == ["READY"]
    member = doc.schedules["refresh"]
    assert member.target.kind == "command"
    assert member.target.executable == "refresh-index"
    assert member.target.args == ["incremental"]
    assert member.trigger.every == "900s"


@pytest.mark.asyncio
async def test_legacy_playbook_row_converts_ready(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "p1",
                "demo/audit",
                cwd=agent_profile,
                action_kind="play",
                action_agent=None,
                action_prompt=None,
                action_playbook="health-audit",
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert [line.status for line in lines] == ["READY"]
    member = doc.schedules["audit"]
    assert member.target.kind == "playbook"
    assert member.target.name == "health-audit"


@pytest.mark.asyncio
async def test_legacy_flow_yaml_row_converts_ready(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "f1",
                "demo/nightly-flow",
                cwd=agent_profile,
                trigger_type="interval",
                cron_expr=None,
                interval_sec=3600,
                action_kind="flow_yaml",
                action_agent=None,
                action_prompt=None,
                action_flow_yaml="workers: 2\n",
            )
        )
        rows = await db.list_schedules()
    flows_dir = agent_profile / "flows"
    docs, lines = convert_legacy_rows(rows, flows_dir=flows_dir, manifest_dir=agent_profile)
    doc = docs[0]
    assert [line.status for line in lines] == ["READY"]
    member = doc.schedules["nightly-flow"]
    assert member.target.kind == "flow"
    written = Path(member.target.file)
    assert written.is_file()
    assert written.read_text() == "workers: 2\n"


@pytest.mark.asyncio
async def test_legacy_row_with_on_success_is_blocked_and_omitted(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "b1",
                "demo/chained",
                cwd=agent_profile,
                on_success={"prompt": "notify done"},
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert len(lines) == 1
    assert lines[0].status == "BLOCKED"
    assert "dependency conversion required" in lines[0].message
    assert "demo/chained" not in doc.schedules


@pytest.mark.asyncio
async def test_legacy_row_with_on_fail_is_blocked_and_omitted(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row("b2", "demo/chained-fail", cwd=agent_profile, on_fail={"prompt": "alert"})
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert lines[0].status == "BLOCKED"
    assert "demo/chained-fail" not in doc.schedules


@pytest.mark.asyncio
async def test_legacy_unsupported_action_kind_is_blocked_and_omitted(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "u1",
                "demo/unsupported",
                cwd=agent_profile,
                action_kind="fanout",
                action_agent=None,
                action_prompt=None,
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert lines[0].status == "BLOCKED"
    assert "no v1 target equivalent" in lines[0].message
    assert doc.schedules == {}


@pytest.mark.asyncio
async def test_legacy_malformed_trigger_is_blocked_and_omitted(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row("m1", "demo/badcron", cwd=agent_profile, cron_expr="not a cron expr")
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert lines[0].status == "BLOCKED"
    assert "demo/badcron" not in doc.schedules


@pytest.mark.asyncio
async def test_legacy_export_round_trips_to_a_fresh_db(tmp_path, monkeypatch, agent_profile):
    source_db = tmp_path / "source.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", source_db)
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row("orig1", "demo/nightly", cwd=agent_profile, action_project="demo")
        )
        rows = await db.list_schedules()

    flows_dir = tmp_path / "export.flows"
    docs, lines = convert_legacy_rows(rows, flows_dir=flows_dir, manifest_dir=agent_profile)
    doc = docs[0]
    assert [line.status for line in lines] == ["READY"]

    output_path = tmp_path / "schedules.yaml"
    output_path.write_text(dump_schedule_set_yaml(doc))

    # `li schedule validate` re-parses + statically resolves without writing.
    reparsed = parse_schedule_set(output_path.read_text(), source=str(output_path))

    fresh_db = tmp_path / "fresh.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", fresh_db)
    async with StateDB() as db:
        result = await apply_schedule_set(db, reparsed, output_path.parent)
        assert result.created == 1
        applied = await db.get_schedule_by_name("demo/nightly")
    assert applied is not None
    resolved_target = applied["resolved_target"]["target"]
    assert resolved_target["kind"] == "agent"
    assert resolved_target["profile"] == "reviewer"
    assert resolved_target["prompt"] == "check things"
    assert resolved_target["model"] == "anthropic/claude-sonnet-5"


@pytest.mark.asyncio
async def test_legacy_export_apply_adopts_supported_rows_in_place(
    temp_db_path, tmp_path, monkeypatch, agent_profile
):
    monkeypatch.setenv("LIONAGI_SCHEDULER_COMMAND_ALLOWLIST", "refresh-index")
    monkeypatch.setattr("lionhub.orchestration.schedule.timing.SCHEDULER_TZ", "America/New_York")
    config = agent_profile / ".lionagi" / "config.toml"
    config.write_text('[project]\nname = "demo"\n')
    rows = [
        _legacy_row(
            "adopt-agent",
            "demo/agent",
            cwd=agent_profile,
            action_project=None,
            action_model=None,
        ),
        _legacy_row(
            "adopt-command",
            "demo/command",
            cwd=agent_profile,
            action_project=None,
            trigger_type="cron",
            cron_expr="15 3 * * *",
            action_kind="command",
            action_agent=None,
            action_prompt=None,
            action_command="refresh-index",
            action_command_args=["--safe"],
        ),
        _legacy_row(
            "adopt-playbook",
            "demo/playbook",
            cwd=agent_profile,
            action_project="demo",
            resolved_timezone="Europe/Berlin",
            action_kind="play",
            action_agent=None,
            action_prompt=None,
            action_playbook="health-audit",
            action_playbook_args={},
        ),
        _legacy_row(
            "adopt-playbook-empty",
            "demo/playbook-empty",
            cwd=agent_profile,
            action_project="demo",
            resolved_timezone="Europe/Berlin",
            action_kind="play",
            action_agent=None,
            action_prompt="",
            action_playbook="health-audit",
        ),
        _legacy_row(
            "adopt-flow",
            "demo/flow",
            cwd=agent_profile,
            action_project=None,
            action_model=None,
            action_kind="flow_yaml",
            action_agent=None,
            action_prompt=None,
            action_flow_yaml="workers: 2\n",
        ),
    ]

    async with StateDB() as db:
        for row in rows:
            await db.create_schedule(row)
            await db.create_schedule_run(
                {
                    "id": f"run-{row['id']}",
                    "schedule_id": row["id"],
                    "trigger_context": {},
                    "action_kind": row["action_kind"],
                    "action_args": [],
                    "status": "completed",
                    "chain_depth": 0,
                    "fired_at": 1_800_000_000.0,
                }
            )
        original_runs = {row["id"]: await db.list_schedule_runs(row["id"]) for row in rows}
        original_ids = {row["name"]: row["id"] for row in rows}
        legacy_rows = await db.list_schedules()
        documents, report = convert_legacy_rows(
            legacy_rows,
            flows_dir=agent_profile / "exported-flows",
            manifest_dir=agent_profile,
        )
        assert [line.status for line in report] == ["READY"] * len(rows)
        assert len(documents) == 1
        exported = dump_schedule_set_yaml(documents[0])
        members = yaml.safe_load(exported)["schedules"]
        assert members["playbook-empty"]["target"]["prompt"] == ""
        assert "prompt" not in members["playbook"]["target"]
        document = parse_schedule_set(exported)

        plan, _ = await build_plan(db, document, agent_profile, adopt=True)
        assert len(plan) == len(rows)
        assert {entry.action for entry in plan} == {"ADOPT"}
        result = await apply_schedule_set(db, document, agent_profile, adopt=True)
        assert result.adopted == len(rows)

        adopted_rows = await db.list_schedules()
        assert len(adopted_rows) == len(rows)
        owner_key = f"{document.metadata.project}/{document.metadata.name}"
        assert {row["owner_key"] for row in adopted_rows} == {owner_key}
        assert {row["id"] for row in adopted_rows} == set(original_ids.values())
        for row in rows:
            assert await db.list_schedule_runs(row["id"]) == original_runs[row["id"]]

        stored = await db.get_schedule_by_name("demo/playbook-empty")
        assert stored["action_prompt"] == ""
        second_plan, _ = await build_plan(db, document, agent_profile, adopt=True)
        assert len(second_plan) == len(rows)
        assert {entry.action for entry in second_plan} == {"UNCHANGED"}
        result = await apply_schedule_set(db, document, agent_profile, adopt=True)
        assert result.unchanged == len(rows)
        assert await db.get_schedule_by_name("demo/playbook-empty") == stored


@pytest.mark.asyncio
async def test_default_export_round_trips_notify_with_quoted_on_key(temp_db_path, agent_profile):
    authored_spec = {
        "description": None,
        "enabled": True,
        "trigger": {
            "cron": {"expression": "0 2 * * *", "timezone": "UTC"},
            "every": None,
            "at": None,
            "github": None,
        },
        "target": {"kind": "agent", "profile": "reviewer", "prompt": "check things", "model": None},
        "execution": {"cwd": str(agent_profile), "project": None},
        "policies": {
            "missedFire": "skip",
            "overlap": "skip",
            "maxRuns": None,
            "budget": None,
            "rateLimit": None,
        },
        "notify": {"on": ["completed", "failed"], "command": "notify-done"},
    }
    async with StateDB() as db:
        await db.create_schedule(
            {
                "id": "d1",
                "name": "demo/nightly",
                "trigger_type": "cron",
                "cron_expr": "0 2 * * *",
                "action_kind": "agent",
                "action_agent": "reviewer",
                "action_prompt": "check things",
                "action_project": "demo",
                "managed_by": "declaration",
                "authored_spec": authored_spec,
                "notify_on": ["completed", "failed"],
                "notify_command": "notify-done",
            }
        )
        rows = await db.list_schedules()

    docs, lines = build_managed_export_document(rows)
    doc = docs[0]
    assert [line.status for line in lines] == ["READY"]
    # The row's own project ("demo") matches the document's chosen project,
    # so it is keyed by its local name -- re-applying reconstructs
    # "demo/nightly" exactly (see _member_key).
    member = doc.schedules["nightly"]
    assert member.notify.on == ["completed", "failed"]

    yaml_text = dump_schedule_set_yaml(doc)
    assert '"on":' in yaml_text

    # Round-trips as the string "on", not the boolean True a bare key would
    # parse to under YAML 1.1.
    raw = yaml.safe_load(yaml_text)
    notify_block = raw["schedules"]["nightly"]["notify"]
    assert "on" in notify_block
    assert True not in notify_block
    assert notify_block["on"] == ["completed", "failed"]

    # And the document as a whole is still a valid ScheduleSet.
    reparsed = parse_schedule_set(yaml_text)
    assert reparsed.schedules["nightly"].notify.on == ["completed", "failed"]


@pytest.mark.asyncio
async def test_default_export_is_deterministically_name_sorted(temp_db_path, agent_profile):
    async with StateDB() as db:
        for schedule_id, name in (("z1", "demo/zzz-last"), ("a1", "demo/aaa-first")):
            await db.create_schedule(
                {
                    "id": schedule_id,
                    "name": name,
                    "trigger_type": "cron",
                    "cron_expr": "0 2 * * *",
                    "action_kind": "agent",
                    "action_agent": "reviewer",
                    "action_prompt": "check things",
                    "managed_by": "cli",
                    "authored_spec": {
                        "description": None,
                        "enabled": True,
                        "trigger": {"cron": {"expression": "0 2 * * *", "timezone": "UTC"}},
                        "target": {
                            "kind": "agent",
                            "profile": "reviewer",
                            "prompt": "check things",
                        },
                    },
                }
            )
        rows = await db.list_schedules()

    docs, lines = build_managed_export_document(rows)
    doc = docs[0]
    assert list(doc.schedules.keys()) == ["aaa-first", "zzz-last"]
    report_lines = [line.qualified_name for line in lines]
    assert report_lines == ["demo/aaa-first", "demo/zzz-last"]


@pytest.mark.asyncio
async def test_default_export_blocks_a_stored_playbook_member_that_apply_refuses(temp_db_path):
    """A row stored before the playbook name was checked exports BLOCKED, not READY."""
    async with StateDB() as db:
        for schedule_id, name, playbook in (
            ("p1", "demo/listing", "list"),
            ("p2", "demo/nightly", "nightly"),
        ):
            await db.create_schedule(
                {
                    "id": schedule_id,
                    "name": name,
                    "trigger_type": "cron",
                    "cron_expr": "0 2 * * *",
                    "action_kind": "play",
                    "action_playbook": playbook,
                    "managed_by": "cli",
                    "authored_spec": {
                        "description": None,
                        "enabled": True,
                        "trigger": {"cron": {"expression": "0 2 * * *", "timezone": "UTC"}},
                        "target": {"kind": "playbook", "name": playbook, "args": {}},
                    },
                }
            )
        rows = await db.list_schedules()

    docs, lines = build_managed_export_document(rows)

    by_name = {line.qualified_name: line for line in lines}
    assert by_name["demo/listing"].status == "BLOCKED"
    assert "names a `li play` subcommand" in by_name["demo/listing"].message
    assert by_name["demo/nightly"].status == "READY"
    assert [list(doc.schedules) for doc in docs] == [["nightly"]]


@pytest.mark.asyncio
async def test_legacy_mixed_project_export_round_trips_exact_qualified_names(
    tmp_path, monkeypatch, agent_profile
):
    source_db = tmp_path / "source.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", source_db)
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row("orig-a", "alpha/nightly", cwd=agent_profile, action_project="alpha")
        )
        await db.create_schedule(
            _legacy_row("orig-b", "beta/nightly", cwd=agent_profile, action_project="beta")
        )
        rows = await db.list_schedules()

    flows_dir = tmp_path / "export.flows"
    docs, lines = convert_legacy_rows(rows, flows_dir=flows_dir, manifest_dir=agent_profile)
    assert [line.status for line in lines] == ["READY", "READY"]

    # One document per project -- neither keys the other project's row under
    # its own project, which is what used to double-qualify on apply.
    assert len(docs) == 2
    docs_by_project = {doc.metadata.project: doc for doc in docs}
    assert set(docs_by_project) == {"alpha", "beta"}
    assert docs_by_project["alpha"].schedules.keys() == {"nightly"}
    assert docs_by_project["beta"].schedules.keys() == {"nightly"}

    fresh_db = tmp_path / "fresh.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", fresh_db)
    async with StateDB() as db:
        for doc in docs:
            output_path = tmp_path / f"schedules.{doc.metadata.project}.yaml"
            output_path.write_text(dump_schedule_set_yaml(doc))
            reparsed = parse_schedule_set(output_path.read_text(), source=str(output_path))
            result = await apply_schedule_set(db, reparsed, output_path.parent)
            assert result.created == 1

        alpha = await db.get_schedule_by_name("alpha/nightly")
        beta = await db.get_schedule_by_name("beta/nightly")
        # The double-qualification bug would have produced
        # "alpha/beta/nightly" (doc project "alpha" prepended a second
        # time onto the already-qualified "beta/nightly" member key).
        doubled = await db.get_schedule_by_name("alpha/beta/nightly")
    assert alpha is not None
    assert beta is not None
    assert doubled is None


@pytest.mark.asyncio
async def test_managed_mixed_project_export_round_trips_exact_qualified_names(
    tmp_path, monkeypatch, agent_profile
):
    def _managed_row(schedule_id: str, name: str, project: str) -> dict:
        return {
            "id": schedule_id,
            "name": name,
            "trigger_type": "cron",
            "cron_expr": "0 2 * * *",
            "action_kind": "agent",
            "action_agent": "reviewer",
            "action_prompt": "check things",
            "action_project": project,
            "managed_by": "cli",
            "authored_spec": {
                "description": None,
                "enabled": True,
                "trigger": {"cron": {"expression": "0 2 * * *", "timezone": "UTC"}},
                "target": {"kind": "agent", "profile": "reviewer", "prompt": "check things"},
            },
        }

    source_db = tmp_path / "source.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", source_db)
    async with StateDB() as db:
        await db.create_schedule(_managed_row("m-a", "alpha/svc", "alpha"))
        await db.create_schedule(_managed_row("m-b", "beta/svc", "beta"))
        rows = await db.list_schedules()

    docs, lines = build_managed_export_document(rows)
    assert [line.status for line in lines] == ["READY", "READY"]
    assert len(docs) == 2
    docs_by_project = {doc.metadata.project: doc for doc in docs}
    assert docs_by_project["alpha"].schedules.keys() == {"svc"}
    assert docs_by_project["beta"].schedules.keys() == {"svc"}

    fresh_db = tmp_path / "fresh.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", fresh_db)
    async with StateDB() as db:
        for doc in docs:
            output_path = tmp_path / f"schedules.{doc.metadata.project}.yaml"
            output_path.write_text(dump_schedule_set_yaml(doc))
            reparsed = parse_schedule_set(output_path.read_text(), source=str(output_path))
            result = await apply_schedule_set(db, reparsed, output_path.parent)
            assert result.created == 1

        alpha = await db.get_schedule_by_name("alpha/svc")
        beta = await db.get_schedule_by_name("beta/svc")
        doubled = await db.get_schedule_by_name("alpha/beta/svc")
    assert alpha is not None
    assert beta is not None
    assert doubled is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "project_line", "expected"),
    [
        (None, None, "demo"),
        (None, "project: null", None),
        (None, "project: ''", "demo"),
        ("global", None, None),
        ("global", "project: null", None),
        ("global", "project: ''", None),
    ],
    ids=["omitted", "null", "empty", "global-omitted", "global-null", "global-empty"],
)
async def test_a_managed_row_keeps_its_project_through_export_and_reapply(
    tmp_path, monkeypatch, agent_profile, scope, project_line, expected
):
    """The exported member carries the project the row runs with. The export writes a
    project-scoped document even for a global set, so an omitted or empty project
    written back as authored would re-apply under the export's project."""
    lines = [
        "apiVersion: lionagi.io/v1alpha1",
        "kind: ScheduleSet",
        "metadata:",
        "  name: automation",
        "  project: demo",
        *([f"  scope: {scope}"] if scope else []),
        "schedules:",
        "  nightly:",
        "    trigger:",
        "      cron:",
        '        expression: "0 2 * * *"',
        "        timezone: UTC",
        "    target:",
        "      kind: agent",
        "      profile: reviewer",
        "      prompt: check things",
        "    execution:",
        f"      cwd: {agent_profile}",
        *([f"      {project_line}"] if project_line else []),
    ]
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", tmp_path / "source.db")
    async with StateDB() as db:
        await apply_schedule_set(db, parse_schedule_set("\n".join(lines) + "\n"), agent_profile)
        rows = await db.list_schedules()
    (source,) = rows
    assert source["action_project"] == expected

    docs, report = build_managed_export_document(rows)
    assert [line.status for line in report] == ["READY"]
    (doc,) = docs
    reread = parse_schedule_set(dump_schedule_set_yaml(doc))

    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", tmp_path / "fresh.db")
    async with StateDB() as db:
        await apply_schedule_set(db, reread, agent_profile)
        (fresh,) = await db.list_schedules()
    assert fresh["action_project"] == expected
    assert fresh["resolved_digest"] == source["resolved_digest"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cwd_line", [None, "cwd: null", "cwd: work"])
async def test_a_managed_row_keeps_its_working_directory_when_reapplied_elsewhere(
    tmp_path, monkeypatch, agent_profile, cwd_line
):
    """An omitted or relative cwd resolves against the directory of the applied document,
    so the exported member carries the directory the row was declared to run in."""
    (agent_profile / "work").mkdir()
    execution = ["    execution:", f"      {cwd_line}"] if cwd_line else []
    lines = [
        "apiVersion: lionagi.io/v1alpha1",
        "kind: ScheduleSet",
        "metadata:",
        "  name: automation",
        "  project: demo",
        "schedules:",
        "  nightly:",
        "    trigger: {every: 6h}",
        "    target: {kind: command, executable: refresh-index}",
        *execution,
    ]
    monkeypatch.setenv("LIONAGI_SCHEDULER_COMMAND_ALLOWLIST", "refresh-index")
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", tmp_path / "source.db")
    async with StateDB() as db:
        await apply_schedule_set(db, parse_schedule_set("\n".join(lines) + "\n"), agent_profile)
        (source,) = await db.list_schedules()

    (doc,), (report,) = build_managed_export_document([source])
    assert report.status == "READY"
    reread = parse_schedule_set(dump_schedule_set_yaml(doc))

    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "work").mkdir(parents=True)
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", tmp_path / "fresh.db")
    async with StateDB() as db:
        await apply_schedule_set(db, reread, elsewhere)
        (fresh,) = await db.list_schedules()
    assert fresh["action_cwd"] == source["action_cwd"]
    assert fresh["resolved_digest"] == source["resolved_digest"]


@pytest.mark.asyncio
async def test_legacy_flow_yaml_with_action_model_is_blocked(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "fm1",
                "demo/model-flow",
                cwd=agent_profile,
                trigger_type="interval",
                cron_expr=None,
                interval_sec=3600,
                action_kind="flow_yaml",
                action_agent=None,
                action_prompt=None,
                action_flow_yaml="workers: 2\n",
                action_model="anthropic/claude-sonnet-5",
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert lines[0].status == "BLOCKED"
    assert "action_model" in lines[0].message
    assert "demo/model-flow" not in doc.schedules


@pytest.mark.asyncio
async def test_legacy_play_row_with_a_prompt_is_blocked(temp_db_path, agent_profile):
    """A playbook target cannot carry a non-empty launch prompt."""
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "pp1",
                "demo/audit",
                cwd=agent_profile,
                action_kind="play",
                action_agent=None,
                action_prompt="hello",
                action_playbook="health-audit",
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    assert lines[0].status == "BLOCKED"
    assert "action_prompt" in lines[0].message
    assert "hello" not in lines[0].message
    assert "audit" not in docs[0].schedules


@pytest.mark.asyncio
async def test_legacy_row_with_action_extra_args_is_blocked(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "ea1",
                "demo/extra-args",
                cwd=agent_profile,
                action_extra_args=["incremental"],
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert lines[0].status == "BLOCKED"
    assert "action_extra_args" in lines[0].message
    assert "demo/extra-args" not in doc.schedules


@pytest.mark.asyncio
async def test_legacy_github_poll_with_nondefault_interval_is_blocked(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "gp1",
                "demo/poll-custom",
                cwd=agent_profile,
                trigger_type="github_poll",
                cron_expr=None,
                github_repo="octo/repo",
                poll_interval_sec=900,
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert lines[0].status == "BLOCKED"
    assert "poll" in lines[0].message
    assert "demo/poll-custom" not in doc.schedules


@pytest.mark.asyncio
async def test_legacy_github_poll_at_default_interval_stays_ready(temp_db_path, agent_profile):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "gp2",
                "demo/poll-default",
                cwd=agent_profile,
                trigger_type="github_poll",
                cron_expr=None,
                github_repo="octo/repo",
                poll_interval_sec=300,
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    doc = docs[0]
    assert [line.status for line in lines] == ["READY"]
    assert doc.schedules["poll-default"].trigger.github.repo == "octo/repo"


@pytest.mark.asyncio
async def test_legacy_flow_sidecar_is_relative_and_yaml_has_no_host_prefix(
    temp_db_path, agent_profile
):
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "fp1",
                "demo/flow-port",
                cwd=agent_profile,
                trigger_type="interval",
                cron_expr=None,
                interval_sec=3600,
                action_kind="flow_yaml",
                action_agent=None,
                action_prompt=None,
                action_flow_yaml="workers: 2\n",
                action_cwd=None,
            )
        )
        rows = await db.list_schedules()
    flows_dir = agent_profile / "flows"
    docs, lines = convert_legacy_rows(rows, flows_dir=flows_dir, manifest_dir=agent_profile)
    doc = docs[0]
    member = doc.schedules["flow-port"]
    assert lines[0].status == "READY"
    # the sidecar reference must survive committing the document to a repo:
    # relative to the manifest dir, resolvable the same way a later apply
    # resolves it, and never leaking the exporting host's filesystem layout
    assert not Path(member.target.file).is_absolute()
    assert (agent_profile / member.target.file).is_file()
    yaml_text = dump_schedule_set_yaml(doc)
    assert str(agent_profile) not in yaml_text
    # the sidecar relationship is still disclosed on the report line
    assert lines[0].message is not None
    assert member.target.file in lines[0].message


@pytest.mark.asyncio
async def test_legacy_absolute_cwd_kept_verbatim_but_flagged_on_report_line(
    temp_db_path, agent_profile
):
    async with StateDB() as db:
        await db.create_schedule(_legacy_row("a1", "demo/nightly", cwd=agent_profile))
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    member = docs[0].schedules["nightly"]
    # cwd stays verbatim (a schedule's cwd is machine-local by design) ...
    assert member.execution.cwd == str(agent_profile)
    # ... but the export report must surface the absolute path it wrote
    assert lines[0].status == "READY"
    assert lines[0].message is not None
    assert "cwd" in lines[0].message
    assert str(agent_profile) in lines[0].message


@pytest.mark.asyncio
async def test_legacy_row_without_project_but_qualified_name_round_trips_exactly(
    temp_db_path, agent_profile
):
    """A row whose project column is empty but whose name is qualified must
    group under its name's prefix, so re-applying reproduces the name, and must
    still have no project once the written document is read back."""
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row("np1", "demo/nightly", cwd=agent_profile, action_project=None)
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    assert [line.status for line in lines] == ["READY"]
    assert len(docs) == 1
    doc = docs[0]
    assert doc.metadata.project == "demo"
    assert "nightly" in doc.schedules
    # doc project + local key reconstructs the original qualified name
    assert f"{doc.metadata.project}/nightly" == "demo/nightly"
    # The document writes `project: null`; read back, that is no project rather than
    # the document's, so re-applying leaves the row's project as it was.
    reread = parse_schedule_set(dump_schedule_set_yaml(doc))
    resolved = resolve_schedule_set(reread, agent_profile)["nightly"]
    assert resolved.qualified_name == "demo/nightly"
    assert resolved.db_fields["action_project"] is None


@pytest.mark.asyncio
async def test_legacy_bare_name_without_project_disclosed_in_report(temp_db_path, agent_profile):
    """A bare, unqualified name cannot round-trip untouched (a document always
    carries a project); the READY line must disclose the re-applied name."""
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row("np2", "nightly", cwd=agent_profile, action_project=None)
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    assert [line.status for line in lines] == ["READY"]
    assert lines[0].message is not None
    assert "legacy-export/nightly" in lines[0].message


@pytest.mark.asyncio
async def test_legacy_row_with_project_not_matching_bare_name_disclosed_in_report(
    temp_db_path, agent_profile
):
    """A row with a bare ``name`` but a stored ``action_project`` cannot
    round-trip untouched either: grouping keys it under its own project, so
    re-applying reconstructs ``"{action_project}/{name}"``, not the stored
    bare name. `_effective_project` returning the project unconditionally
    used to make the report claim this row was READY with no caveat."""
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row("mp1", "nightly", cwd=agent_profile, action_project="demo")
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    assert [line.status for line in lines] == ["READY"]
    assert lines[0].message is not None
    assert "demo/nightly" in lines[0].message
    doc = docs[0]
    assert doc.metadata.project == "demo"
    assert "nightly" in doc.schedules


@pytest.mark.asyncio
async def test_legacy_row_with_conflicting_project_preserves_qualified_name_on_apply(
    temp_db_path, agent_profile, tmp_path, monkeypatch
):
    """A conflicting execution project must not override name namespace.

    The export groups by the stored name's prefix and preserves its identity
    on apply, while retaining ``action_project`` as the execution project.
    """
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row("mp2", "foo/nightly", cwd=agent_profile, action_project="demo")
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    assert [line.status for line in lines] == ["READY"]
    doc = docs[0]
    assert doc.metadata.project == "foo"
    assert "nightly" in doc.schedules
    assert doc.schedules["nightly"].execution.project == "demo"
    assert "execution project 'demo' differs from name namespace 'foo'" in (lines[0].message or "")
    assert "re-applies as" not in (lines[0].message or "")

    fresh_db = tmp_path / "fresh.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", fresh_db)
    async with StateDB() as db:
        result = await apply_schedule_set(db, doc, agent_profile)
        exact = await db.get_schedule_by_name("foo/nightly")
        guessed = await db.get_schedule_by_name("demo/foo/nightly")
    assert result.created == 1
    assert exact is not None
    assert exact["action_project"] == "demo"
    assert guessed is None


@pytest.mark.asyncio
async def test_legacy_github_poll_interval_sec_fallback_is_blocked(temp_db_path, agent_profile):
    """With poll_interval_sec NULL the engine polls at interval_sec; exporting
    such a row must BLOCK, not silently re-apply at the 300s default."""
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "gf1",
                "demo/poll-fallback",
                cwd=agent_profile,
                trigger_type="github_poll",
                cron_expr=None,
                interval_sec=900,
                poll_interval_sec=None,
                github_repo="octo/repo",
                action_kind="agent",
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    assert [line.status for line in lines] == ["BLOCKED"]
    assert "900" in lines[0].message
    assert not docs[0].schedules


@pytest.mark.asyncio
async def test_legacy_github_poll_explicit_default_with_interval_sec_stays_ready(
    temp_db_path, agent_profile
):
    """An explicit poll_interval_sec at the default wins over interval_sec in
    the engine's fallback chain, so the row is exportable."""
    async with StateDB() as db:
        await db.create_schedule(
            _legacy_row(
                "gf2",
                "demo/poll-explicit",
                cwd=agent_profile,
                trigger_type="github_poll",
                cron_expr=None,
                interval_sec=900,
                poll_interval_sec=300,
                github_repo="octo/repo",
                action_kind="agent",
            )
        )
        rows = await db.list_schedules()
    docs, lines = convert_legacy_rows(
        rows, flows_dir=agent_profile / "flows", manifest_dir=agent_profile
    )
    assert [line.status for line in lines] == ["READY"]
