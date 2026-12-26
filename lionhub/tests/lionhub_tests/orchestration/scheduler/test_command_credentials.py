# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A command run names the credentials its action does not list (ADR-0041 Amendment 21).

The command is a real program that writes down what it can see, so each test also shows that
nothing is removed: the report changes no environment.
"""

from __future__ import annotations

import json
import logging
import os
import stat

import pytest

pytest.importorskip("fastapi", reason="studio extra not installed")
pytest.importorskip("croniter", reason="studio extra not installed")

from lionagi._errors import ConfigurationError
from lionhub.orchestration.scheduler import command_credentials
from lionhub.orchestration.scheduler.command_credentials import credential_entries
from lionhub.orchestration.scheduler.engine import SchedulerEngine
from lionhub.orchestration.scheduler.worker import worker_tick
from lionhub.serve.cli import schedule as schedule_cli
from lionhub.serve.daemon.services import launches, schedules
from lionhub.serve.daemon.services.task_applications import TaskApplication, submit_task
from lionhub.state.db import StateDB
from lionhub.tools.command_env import unlisted_credential_names
from lionhub.tools.command_env_metadata import configured_command_env_names
from tests._scheduler_claims import fire_with_claim

ALLOWLIST_ENV = "LIONAGI_SCHEDULER_COMMAND_ALLOWLIST"
COMMAND = "credprobe"
VALUE = "made.up.value"
BOTH = ["GH_TOKEN", "OPENAI_API_KEY"]
LOGGER = "lionagi.studio.scheduler.command_credentials"


def _unlisted(*names: str) -> list[dict]:
    return [{"kind": "unlisted_credentials", "names": list(names)}]


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    """A daemon holding two credentials, and a command that writes what it sees of them."""
    for name in unlisted_credential_names(
        os.environ, declared_names=configured_command_env_names()
    ):
        monkeypatch.delenv(name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / COMMAND
    script.write_text(
        '#!/bin/sh\nprintf "%s %s" "${GH_TOKEN-absent}" "${OPENAI_API_KEY-absent}" > "$1"\n'
        'exit "${2-0}"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv(ALLOWLIST_ENV, COMMAND)
    for name in BOTH:
        monkeypatch.setenv(name, VALUE)
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(command_credentials, "_reported", {})
    return tmp_path


def _credential_refs(row: dict) -> list[dict]:
    refs = row["status_evidence_refs"]
    if isinstance(refs, str):
        refs = json.loads(refs)
    return [r for r in refs if r["kind"] in ("unlisted_credentials", "credentials_unchecked")]


async def _create(tmp_path, **fields) -> dict:
    async with StateDB() as db:
        await db.create_schedule(
            {
                "id": "nightly-id",
                "name": "nightly",
                "trigger_type": "interval",
                "interval_sec": 3600,
                "action_kind": "command",
                "action_command": COMMAND,
                "action_command_args": [str(tmp_path / "seen.txt")],
                "action_cwd": str(tmp_path),
                **fields,
            }
        )
    return await _stored()


async def _stored() -> dict:
    """The schedule as the scheduler has it, which reads it again at each tick."""
    async with StateDB() as db:
        return await db.get_schedule("nightly-id")


async def _fire(schedule: dict, run_id: str = "run-1") -> tuple[dict, dict]:
    await fire_with_claim(SchedulerEngine(), schedule, run_id, trigger_context={})
    return await _read(run_id)


async def _read(run_id: str) -> tuple[dict, dict]:
    async with StateDB() as db:
        run = await db.get_schedule_run(run_id)
        return run, await db.get_invocation(run["invocation_id"])


@pytest.mark.parametrize(
    ("listed", "entries"),
    [
        (None, _unlisted(*BOTH)),
        (["GH_TOKEN"], _unlisted("OPENAI_API_KEY")),
        (BOTH, []),
        # A listed name that is not set is no finding.
        ([*BOTH, "NOT_SET_TOKEN"], []),
        # Names compare exactly, so another case lists nothing.
        (["gh_token", "OPENAI_API_KEY"], _unlisted("GH_TOKEN")),
    ],
)
async def test_a_finished_run_names_what_it_received_unlisted(daemon, caplog, listed, entries):
    schedule = await _create(daemon, action_pass_env=listed)
    assert schedule["action_pass_env"] == listed
    run, invocation = await _fire(schedule)

    assert run["status"] == invocation["status"] == "completed"
    assert _credential_refs(run) == _credential_refs(invocation) == entries
    # The command still receives both.
    assert (daemon / "seen.txt").read_text() == f"{VALUE} {VALUE}"
    assert VALUE not in json.dumps([run, invocation], default=str) + caplog.text


async def test_a_failed_command_keeps_the_entry(daemon):
    schedule = await _create(daemon, action_command_args=[str(daemon / "seen.txt"), "3"])
    run, invocation = await _fire(schedule)
    assert (run["status"], run["exit_code"], invocation["status"]) == ("failed", 3, "failed")
    assert _credential_refs(run) == _credential_refs(invocation) == _unlisted(*BOTH)


async def test_a_run_that_fails_before_its_program_starts_has_the_entry(
    daemon, monkeypatch, caplog, capsys
):
    """No program received anything, and nothing the run shows says that one did."""
    schedule = await _create(daemon)
    monkeypatch.setenv(ALLOWLIST_ENV, "another-command")
    run, invocation = await _fire(schedule)
    assert run["status"] == invocation["status"] == "failed"
    assert run["dispatched_at"] is None
    assert not (daemon / "seen.txt").exists()
    assert _credential_refs(run) == _credential_refs(invocation) == _unlisted(*BOTH)
    schedule_cli._print_run_table([await schedules.get_schedule_run_route("run-1")])
    shown = capsys.readouterr().out
    assert "  credentials not listed in passEnv: GH_TOKEN, OPENAI_API_KEY\n" in shown
    assert "receive" not in shown
    said = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert len(said) == 1
    assert "A command that starts still receives them." in said[0]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ConfigurationError("settings.yaml could not be read"), "settings.yaml could not be read"),
        # Any other error's text could quote the settings file.
        (RuntimeError(f"near {VALUE}"), "RuntimeError"),
    ],
)
async def test_a_run_whose_credentials_cannot_be_checked_says_why_and_runs(
    daemon, monkeypatch, caplog, error, reason
):
    def refuse():
        raise error

    monkeypatch.setattr(command_credentials, "configured_command_env_names", refuse)
    await _create(daemon)
    expected = [{"kind": "credentials_unchecked", "reason": reason}]
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for run_id in ("run-1", "run-2"):
            run, invocation = await _fire(await _stored(), run_id)
            assert run["status"] == "completed"
            assert _credential_refs(run) == _credential_refs(invocation) == expected
    assert VALUE not in caplog.text
    # Both runs say it, and the log says it once.
    assert [r.getMessage() for r in caplog.records if r.name == LOGGER] == [
        f"Which credentials Schedule 'nightly' does not list could not be checked: {reason}"
    ]


@pytest.mark.parametrize(
    ("chained", "entries"),
    [({}, _unlisted(*BOTH)), ({"pass_env": ["GH_TOKEN"]}, _unlisted("OPENAI_API_KEY"))],
)
async def test_a_chained_command_has_its_own_list(daemon, chained, entries):
    schedule = await _create(
        daemon,
        action_pass_env=BOTH,
        on_success={"kind": "command", "on_success": None, "on_fail": None, **chained},
    )
    run, _ = await _fire(schedule)
    assert _credential_refs(run) == []
    async with StateDB() as db:
        children = await db.fetch_all(
            "SELECT id FROM schedule_runs WHERE chain_parent_id = ?", ("run-1",)
        )
    assert len(children) == 1
    child, invocation = await _read(children[0]["id"])
    assert child["status"] == "completed"
    assert _credential_refs(child) == _credential_refs(invocation) == entries


async def test_the_log_names_a_schedule_once_until_what_it_receives_changes(
    daemon, monkeypatch, caplog
):
    await _create(daemon, action_pass_env=["GH_TOKEN"])
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for number in range(3):
            await _fire(await _stored(), f"run-{number}")
        monkeypatch.setenv("NIGHTLY_API_KEY", VALUE)
        await _fire(await _stored(), "run-3")
    said = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    says = "Schedule 'nightly' does not list these credentials of the daemon's environment: "
    assert [line.split(". ")[0] for line in said] == [
        f"{says}OPENAI_API_KEY",
        f"{says}NIGHTLY_API_KEY, OPENAI_API_KEY",
    ]
    assert "passEnv" in said[0]
    assert "later release" in said[0]


@pytest.mark.parametrize(("exit_with", "status"), [("0", "completed"), ("3", "failed")])
async def test_a_queued_command_names_what_it_received_unlisted(daemon, exit_with, status):
    async with StateDB() as db:
        run_id = await submit_task(
            db,
            TaskApplication(
                action_kind="command",
                args={
                    "action_command": COMMAND,
                    "action_command_args": [str(daemon / "seen.txt"), exit_with],
                    "action_pass_env": ["GH_TOKEN"],
                },
                execution_target="host",
            ),
        )
        assert (await worker_tick(db, worker_id="w1"))["claimed"] == 1
        run = await db.get_schedule_run(run_id)
    assert run["status"] == status
    assert (daemon / "seen.txt").read_text() == f"{VALUE} {VALUE}"
    assert _credential_refs(run) == _unlisted("OPENAI_API_KEY")


@pytest.mark.parametrize(
    ("checked", "summary"),
    [
        (True, "The daemon's environment holds credentials the command does not list."),
        (False, "Which credentials the command does not list could not be checked."),
    ],
)
async def test_a_queued_command_runs_when_its_credentials_cannot_be_recorded(
    daemon, monkeypatch, caplog, checked, summary
):
    said = []

    async def refuse(*_args, reason_summary, **_kwargs):
        said.append(reason_summary)
        raise RuntimeError("store is busy")

    def unreadable():
        raise ConfigurationError("settings.yaml could not be read")

    if not checked:
        monkeypatch.setattr(command_credentials, "configured_command_env_names", unreadable)
    async with StateDB() as db:
        run_id = await submit_task(
            db,
            TaskApplication(
                action_kind="command",
                args={
                    "action_command": COMMAND,
                    "action_command_args": [str(daemon / "seen.txt")],
                },
                execution_target="host",
            ),
        )
        monkeypatch.setattr(db, "update_status", refuse)
        await worker_tick(db, worker_id="w1")
        run = await db.get_schedule_run(run_id)
    assert (run["status"], said) == ("completed", [summary])
    assert "its credentials could not be recorded" in caplog.text


async def test_a_launched_command_names_what_it_received_unlisted(daemon):
    response = await launches.launch(
        {
            "action_kind": "command",
            "action_command": COMMAND,
            "action_command_args": [str(daemon / "seen.txt")],
            "action_pass_env": ["OPENAI_API_KEY"],
        }
    )
    for task in list(launches._detached_tasks):
        await task
    async with StateDB() as db:
        invocation = await db.get_invocation(response["invocation_id"])
    assert invocation["status"] == "completed"
    assert (daemon / "seen.txt").read_text() == f"{VALUE} {VALUE}"
    assert _credential_refs(invocation) == _unlisted("GH_TOKEN")


def test_only_a_command_action_is_reported(daemon):
    assert credential_entries("Schedule 'x'", {"action_kind": "agent"}) == []
    assert credential_entries("Schedule 'x'", {"action_kind": "command"}) == _unlisted(*BOTH)


def test_the_log_remembers_a_bounded_number_of_actions(daemon, caplog, monkeypatch):
    monkeypatch.setattr(command_credentials, "_REPORTED_LIMIT", 3)
    command = {"action_kind": "command"}

    def logged(*labels):
        caplog.clear()
        for label in labels:
            assert credential_entries(label, command) == _unlisted(*BOTH)
        return [record.args[0] for record in caplog.records if record.name == LOGGER]

    assert logged("a", "b", "c", "a", "c") == ["a", "b", "c"]
    # A fourth takes the place of the one said longest ago, which is then said again.
    assert logged("d", "b", "c", "d") == ["d"]
    assert logged("a", "c") == ["a"]
    assert len(command_credentials._reported) == 3


def test_an_action_that_lists_everything_is_not_remembered(daemon, monkeypatch, caplog):
    listed = {"action_kind": "command", "action_pass_env": BOTH}
    assert credential_entries("Schedule 'x'", listed) == []
    assert command_credentials._reported == {}
    # What appears, goes and appears again is said each time it appears.
    for _ in range(2):
        monkeypatch.setenv("MADE_UP_API_KEY", VALUE)
        assert credential_entries("Schedule 'x'", listed) == _unlisted("MADE_UP_API_KEY")
        monkeypatch.delenv("MADE_UP_API_KEY")
        assert credential_entries("Schedule 'x'", listed) == []
    assert len([r for r in caplog.records if r.name == LOGGER]) == 2


def test_a_stored_list_that_is_not_names_lists_nothing(daemon):
    """A row edited by hand is read as far as it can be; the run is never stopped by it."""
    for stored in ("GH_TOKEN", {"GH_TOKEN": 1}, [None, 3]):
        action = {"action_kind": "command", "action_pass_env": stored}
        assert credential_entries("Schedule 'x'", action) == _unlisted(*BOTH)


def test_a_variable_no_command_receives_is_not_reported(daemon, monkeypatch):
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", VALUE)
    monkeypatch.setenv("LIONAGI_REMOTE_HOME", VALUE)
    assert credential_entries("Schedule 'x'", {"action_kind": "command"}) == _unlisted(*BOTH)
