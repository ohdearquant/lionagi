# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Pass the actual forwarded command into the CLI, stopping at model dispatch."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from lionhub.orchestration.schedule.parsing import _merge_chain_action
from lionhub.orchestration.scheduler import subprocess, worker
from lionhub.serve.cli import orchestrate
from lionhub.serve.cli.main import main


def _command(monkeypatch, route, action, context):
    if route == "daemon":
        from lionhub.serve.daemon.services import launches

        launch = AsyncMock(return_value="inv-1")
        monkeypatch.setattr(launches.leg_host, "enabled", lambda: False)
        monkeypatch.setattr(launches, "resolve_li_executable", lambda: (["li"], None))
        monkeypatch.setattr(launches, "launch_detached_argv", launch)
        asyncio.run(launches.launch_run(launches.LaunchRequest(**action)))
        launch.assert_awaited_once()
        args, kwargs = launch.await_args
        kwargs["pins"].release()
        if action["action_kind"] == "play":
            prompt = action.get("action_prompt")
            assert kwargs["prompt"] == (action["action_playbook"] if prompt is None else prompt)
        return args[0], kwargs["tmp_path"]
    if route == "worker":
        launch = AsyncMock(return_value=(0, ""))
        monkeypatch.setattr(subprocess, "resolve_li_executable", lambda: (["li"], None))
        monkeypatch.setattr(subprocess, "spawn_and_wait", launch)
        kind, payload = action["action_kind"], dict(action)
        del payload["action_kind"]
        row = {"action_kind": kind, "action_args": payload}
        assert asyncio.run(worker.default_execute(row)) == (0, "")
        launch.assert_awaited_once()
        return launch.await_args.args[0], launch.await_args.kwargs["tmp_path"]
    assert route in ("schedule", "chain")
    return subprocess.build_argv(action, context, executable_prefix=["li"])


@pytest.fixture
def check(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    books = tmp_path / ".lionagi" / "playbooks"
    books.mkdir(parents=True, exist_ok=True)
    run = AsyncMock(return_value=("ok", "completed"))
    monkeypatch.setattr(orchestrate, "_run_flow", run)

    def invoke(route, action, spec, expected, **context):
        if action["action_kind"] == "flow_yaml":
            action["action_flow_yaml"] = json.dumps(spec)
        else:
            (books / "check_values.playbook.yaml").write_text(json.dumps(spec))
        argv, path = _command(monkeypatch, route, action, context)
        try:
            assert argv[0] == "li"
            code = main(argv[1:])
        finally:
            if path is not None:
                Path(path).unlink()
        if expected is None:
            assert code == 1
            run.assert_not_called()
        else:
            assert code == 0
            run.assert_awaited_once()
            assert run.await_args.kwargs["prompt"] == expected

    return invoke


@pytest.mark.parametrize("route", ["daemon", "schedule", "chain", "worker"])
@pytest.mark.parametrize(
    ("field", "supplied", "expected"),
    [
        (None, None, None),
        ({}, None, None),
        ({"default": "dry"}, None, "dry"),
        ({"default": "dry"}, "full", "full"),
        ({"type": "bool", "default": True}, False, "False"),
        ({"type": "int", "default": 2}, 0, "0"),
        ({"default": "fallback"}, "", ""),
        ({}, "{other}", "{other}"),
    ],
    ids=["undeclared", "unbound", "default", "override", "false", "zero", "empty", "literal"],
)
def test_forwarded_play_uses_the_effective_arguments(check, route, field, supplied, expected):
    values = {} if supplied is None else {"sample": supplied}
    fields = {} if field is None else {"sample": field}
    action = {"action_kind": "play", "action_playbook": "check_values"}
    if route in ("schedule", "chain"):
        target = {"kind": "playbook", "name": "check_values", "args": values}
        action["resolved_target"] = {"target": target}
        if route == "chain":
            action = _merge_chain_action(action, {"kind": "playbook"})
    else:
        action["action_playbook_args"] = values
    spec = {"prompt": "value={sample}", "args": fields, "strict_args": False}
    check(route, action, spec, None if expected is None else f"value={expected}")


@pytest.mark.parametrize("route", ["daemon", "schedule", "chain", "worker"])
@pytest.mark.parametrize("value", [None, "", "{other}"], ids=["missing", "empty", "literal"])
def test_forwarded_input_keeps_presence(check, route, value):
    action = {"action_kind": "play", "action_playbook": "check_values"}
    if route == "chain":
        action["action_prompt"] = "parent"
        action = _merge_chain_action(action, {"prompt": value})
    elif value is not None:
        action["action_prompt"] = value
    check(route, action, {"prompt": "value={input}"}, None if value is None else f"value={value}")


@pytest.mark.parametrize(
    ("value", "expected"),
    [("", "Report"), (" ", "Report\n\n "), ("details", "Report\n\ndetails")],
    ids=["empty", "space", "text"],
)
def test_scheduled_play_appends_only_nonempty_input_to_a_fixed_prompt(check, value, expected):
    action = {"action_kind": "play", "action_playbook": "check_values", "action_prompt": value}
    check("schedule", action, {"prompt": "Report"}, expected)


@pytest.mark.parametrize("value", ["", "{input} {{payload}}"], ids=["empty", "literal"])
def test_event_renders_once_and_matches_the_invocation(check, value):
    action = {
        "action_kind": "playbook",
        "action_playbook": "check_values",
        "action_prompt": "{{payload}}",
    }
    assert subprocess.render_action_prompt(action, {"payload": value}) == value
    check("schedule", action, {"prompt": "input={input}"}, f"input={value}", payload=value)


def test_a_child_play_checks_the_inherited_snapshot_against_its_own_file(check):
    target = {"kind": "playbook", "name": "parent", "args": {"old": "data"}}
    parent = {
        "action_kind": "play",
        "action_playbook": "parent",
        "resolved_target": {"target": target},
    }
    child = _merge_chain_action(parent, {"playbook": "check_values"})
    check("chain", child, {"prompt": "new"}, None)


@pytest.mark.parametrize("route", ["daemon", "schedule", "worker"])
@pytest.mark.parametrize(
    ("field", "expected"),
    [
        (None, None),
        ({}, None),
        ({"default": "dry"}, "dry"),
        ({"type": "bool", "default": False}, "False"),
        ({"type": "int", "default": 0}, "0"),
        ({"default": ""}, ""),
        ({"default": "{other}"}, "{other}"),
    ],
    ids=["undeclared", "unbound", "default", "false", "zero", "empty", "literal"],
)
def test_forwarded_file_uses_its_own_defaults(check, route, field, expected):
    fields = {} if field is None else {"sample": field}
    spec = {"prompt": "value={sample}", "args": fields, "strict_args": False}
    action = {"action_kind": "flow_yaml", "action_prompt": "ignored"}
    check(route, action, spec, None if expected is None else f"value={expected}")


@pytest.mark.parametrize("route", ["daemon", "schedule", "worker"])
def test_forwarded_file_cannot_use_the_stored_prompt_as_input(check, route):
    action = {"action_kind": "flow_yaml", "action_prompt": "ignored", "action_model": "sonnet"}
    check(route, action, {"prompt": "value={input}"}, None)


@pytest.mark.parametrize("name", ["check_values", ""], ids=["named", "empty-name"])
def test_an_extra_name_cannot_skip_strict_binding_or_shift_the_next_word(check, name):
    action = {"action_kind": "play", "action_extra_args": [name, "check_values"]}
    check("schedule", action, {"prompt": "value={missing}"}, None)


def test_quick_create_strings_follow_the_playbook_types(check):
    values = {"switch": "false", "retries": "0", "description": ""}
    target = {"kind": "playbook", "name": "check_values", "args": values}
    action = {
        "action_kind": "play",
        "action_playbook": "check_values",
        "resolved_target": {"target": target},
    }
    spec = {
        "prompt": "{switch}|{retries}|{description}",
        "args": {
            "switch": {"type": "bool", "default": True},
            "retries": {"type": "int", "default": 1},
            "description": {"default": "fallback"},
        },
    }
    check("schedule", action, spec, "False|0|")


@pytest.mark.parametrize(
    "values", [{"a-b": 1, "a_b": 2}, {"sample": "é" * 32768}], ids=["alias", "limit"]
)
def test_invalid_forwarded_map_stops_before_worker_spawn(monkeypatch, values):
    launch = AsyncMock(return_value=(0, ""))
    monkeypatch.setattr(subprocess, "resolve_li_executable", lambda: (["li"], None))
    monkeypatch.setattr(subprocess, "spawn_and_wait", launch)
    payload = {"action_playbook": "check_values", "action_playbook_args": values}
    code, detail = asyncio.run(
        worker.default_execute({"action_kind": "play", "action_args": payload})
    )
    assert code == 1
    assert "ValueError" in detail
    launch.assert_not_called()


@pytest.mark.parametrize("prompt", ["", "task"], ids=["empty", "text"])
def test_play_launch_refuses_two_inputs_before_argv(monkeypatch, prompt):
    from fastapi import HTTPException

    from lionhub.serve.daemon.services import launches

    monkeypatch.setattr(launches.leg_host, "enabled", lambda: False)
    monkeypatch.setattr(launches, "resolve_li_executable", lambda: pytest.fail("reached launch"))
    request = launches.LaunchRequest(
        action_kind="play",
        action_playbook="audit",
        action_prompt=prompt,
        action_playbook_args={"input": ""},
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(launches.launch_run(request))
    assert exc.value.status_code == 422
    assert exc.value.detail == "action_prompt conflicts with action_playbook_args.input"


@pytest.mark.parametrize("prompt", ["", "task"], ids=["empty", "text"])
def test_scheduled_play_refuses_two_inputs_before_launch(prompt):
    from lionhub.orchestration.schedule.action_validation import validate_launch_fields

    args = {"input": False}
    for source in (
        {"action_playbook_args": args},
        {"resolved_target": {"target": {"kind": "playbook", "args": args}}},
    ):
        row = {"action_kind": "play", "action_playbook": "audit", **source}
        assert validate_launch_fields({**row, "action_prompt": None}) == "play"
        with pytest.raises(
            ValueError, match=r"action_prompt conflicts with action_playbook_args\.input"
        ):
            validate_launch_fields({**row, "action_prompt": prompt})


def test_schedule_create_does_not_drop_playbook_args():
    from pydantic import ValidationError

    from lionhub.serve.daemon.services.schedules import CreateScheduleRequest

    with pytest.raises(ValidationError) as exc:
        CreateScheduleRequest.model_validate(
            {
                "name": "nightly",
                "trigger_type": "interval",
                "interval_sec": 600,
                "action_kind": "play",
                "action_playbook": "audit",
                "action_prompt": "",
                "action_playbook_args": {"input": "task"},
            }
        )
    assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [
        (("action_playbook_args",), "extra_forbidden")
    ]
