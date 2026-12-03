# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The caller's correlation value in every terminal notice shape.

Three producers send a terminal notice: the configured exec adapter, the
flow/play/agent `--notify` adapter, and the MCP terminal hook. Each carries the
caller's ``correlation_id`` (null when none was given) and the run's lifecycle
ids under ``correlation`` at schema version 1, so one reader handles all three.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from lionhub.orchestration.runs import RunDir
from lionhub.serve.cli.orchestrate._notify import (
    notice_context_for_run,
    register_flow_notify_scope,
    unregister_flow_notify_scope,
)
from lionhub.serve.mcp import _notify_hook, dispatch, jobs
from lionhub.serve.mcp.projection import build_parser_for, project
from lionhub.state.lifecycle import notify_settings
from lionhub.state.lifecycle.callbacks import (
    Correlation,
    EntityRef,
    RunTerminalEnvelope,
    TerminalCallbackRegistry,
)
from lionhub.state.lifecycle.notify_settings import TerminalNoticeContext

_CORRELATION_KEYS = {"invocation_id", "session_id", "schedule_run_id", "run_id"}

# Every key the `--notify` payload carried before the common fields joined it.
_LEGACY_KEYS = {
    "invocation_id",
    "kind",
    "playbook",
    "status",
    "reason_code",
    "save_dir",
    "cwd",
    "exit_class",
    "started_at",
    "ended_at",
    "final_response",
    "final_response_truncated",
    "final_response_path",
}


# The fields every producer sends, read from the same place in each notice.
_COMMON_KEYS = {
    "schema_version",
    "run_id",
    "status",
    "reason_code",
    "label",
    "sender",
    "cwd",
    "output_dir",
    "correlation_id",
    "correlation",
}


def read_notice(payload: dict[str, Any]) -> tuple[str | None, str | None, dict[str, Any]]:
    """One reader for every producer: run id, caller correlation, lifecycle ids."""
    assert _COMMON_KEYS <= set(payload)
    assert payload["schema_version"] == 1
    correlation = payload["correlation"]
    assert set(correlation) == _CORRELATION_KEYS
    return payload["run_id"], payload["correlation_id"], correlation


def _envelope(session_id: str, status: str = "completed") -> RunTerminalEnvelope:
    return RunTerminalEnvelope(
        event_id=f"ev-{session_id}",
        entity=EntityRef(kind="session", id=session_id),
        previous_status="running",
        terminal_status=status,
        reason_code="run.completed.ok",
        occurred_at=2.0,
        correlation=Correlation(session_id=session_id),
    )


def _run(tmp_path: Path, run_id: str) -> RunDir:
    run = RunDir(
        run_id=run_id,
        state_root=tmp_path / run_id / "state",
        artifact_root=tmp_path / run_id / "artifacts",
    )
    run.ensure_state_dirs()
    return run


@pytest.fixture
def legacy_payloads(monkeypatch) -> list[dict[str, Any]]:
    """Every payload a `--notify` adapter was launched with, in order."""
    seen: list[dict[str, Any]] = []

    async def spawn(argv, env, _marker):
        seen.append(json.loads(env["LIONAGI_NOTIFY_PAYLOAD"]))
        return SimpleNamespace(communicate=AsyncMock(return_value=(b"", b"")), returncode=0), None

    monkeypatch.setattr(notify_settings, "_spawn_in_group", spawn)
    return seen


async def _legacy_notice(
    tmp_path: Path, run_id: str, session_id: str, correlation_id: str | None
) -> None:
    run = _run(tmp_path, run_id)
    registry = TerminalCallbackRegistry()
    name = register_flow_notify_scope(
        registry,
        override="capture-notify {status}",
        entity_kind="session",
        entity_id=session_id,
        invocation_id=None,
        flow_kind="agent",
        playbook=None,
        save_dir=str(run.artifact_root),
        cwd="/repo",
        started_at=1.0,
        run=run,
        notice_context=notice_context_for_run(
            run, cwd="/repo", sender="agent:caller", correlation_id=correlation_id
        ),
    )
    assert name is not None
    try:
        await registry.emit(_envelope(session_id))
    finally:
        unregister_flow_notify_scope(name, registry)


async def test_two_cli_jobs_return_their_own_correlation_values(tmp_path, legacy_payloads):
    await _legacy_notice(tmp_path, "run-a", "sess-a", "caller-a")
    await _legacy_notice(tmp_path, "run-b", "sess-b", "caller-b")

    read = [read_notice(payload) for payload in legacy_payloads]
    assert [(run_id, value) for run_id, value, _ in read] == [
        ("run-a", "caller-a"),
        ("run-b", "caller-b"),
    ]
    assert [ids["session_id"] for _, _, ids in read] == ["sess-a", "sess-b"]
    assert all(payload["sender"] == "agent:caller" for payload in legacy_payloads)


def test_two_exec_adapter_notices_return_their_own_correlation_values():
    payloads = [
        TerminalNoticeContext(run_id=run_id, correlation_id=value).payload(_envelope(session))
        for run_id, value, session in (("run-a", "caller-a", "s-a"), ("run-b", "caller-b", "s-b"))
    ]

    assert [read_notice(payload)[:2] for payload in payloads] == [
        ("run-a", "caller-a"),
        ("run-b", "caller-b"),
    ]


async def test_the_legacy_notify_payload_keeps_every_field_and_reads_like_the_others(
    tmp_path, legacy_payloads
):
    """The common fields are added beside the legacy ones; none is renamed or lost."""
    await _legacy_notice(tmp_path, "run-legacy", "sess-legacy", None)

    (payload,) = legacy_payloads
    assert _LEGACY_KEYS <= set(payload)
    assert set(payload) - _LEGACY_KEYS == {
        "schema_version",
        "run_id",
        "label",
        "sender",
        "output_dir",
        "correlation_id",
        "correlation",
    }
    assert payload["output_dir"] == str(tmp_path / "run-legacy" / "artifacts")
    assert payload["kind"] == "agent"
    assert payload["status"] == "completed"
    assert payload["exit_class"] == "success"
    assert read_notice(payload) == (
        "run-legacy",
        None,
        {
            "invocation_id": None,
            "session_id": "sess-legacy",
            "schedule_run_id": None,
            "run_id": None,
        },
    )


def _mcp_notice(
    monkeypatch, tmp_path: Path, job: dict[str, Any], correlation: dict[str, Any] | None
) -> dict[str, Any]:
    sent: list[dict[str, Any]] = []

    def deliver(argv, payload, env=None, **_kwargs):
        sent.append(payload)
        return {"attempted": True, "ok": True, "exit_code": 0}

    monkeypatch.setattr(_notify_hook, "_deliver", deliver)
    monkeypatch.setattr(jobs, "_read_run_json_bounded", lambda _run_id: {})
    outcome = _notify_hook.deliver_terminal_notice(
        "run-mcp",
        {"kind": "flow", "cwd": str(tmp_path), **job},
        "completed",
        command=json.dumps(["notify-cmd", "{status}"]),
        correlation=correlation,
    )
    assert outcome["ok"] is True
    (payload,) = sent
    return payload


def test_cli_and_mcp_notices_are_read_by_one_reader(monkeypatch, tmp_path):
    cli = TerminalNoticeContext(run_id="run-cli", correlation_id="same-value").payload(
        _envelope("sess-cli")
    )
    mcp = _mcp_notice(
        monkeypatch,
        tmp_path,
        {"correlation_id": "same-value"},
        {"session_id": "sess-mcp", "invocation_id": None},
    )

    assert read_notice(cli)[1] == read_notice(mcp)[1] == "same-value"
    assert read_notice(mcp) == (
        "run-mcp",
        "same-value",
        {"invocation_id": None, "session_id": "sess-mcp", "schedule_run_id": None, "run_id": None},
    )


def test_an_mcp_notice_without_a_caller_value_reads_null(monkeypatch, tmp_path):
    payload = _mcp_notice(monkeypatch, tmp_path, {}, None)

    assert read_notice(payload) == (
        "run-mcp",
        None,
        dict.fromkeys(_CORRELATION_KEYS),
    )


def test_the_mcp_notice_keeps_only_bounded_string_lifecycle_ids(monkeypatch, tmp_path):
    payload = _mcp_notice(
        monkeypatch,
        tmp_path,
        {},
        {
            "session_id": "s" * (notify_settings.MAX_CORRELATION_ID_CHARS + 1),
            "run_id": 7,
            "invocation_id": "inv-1",
            "extra": "x",
        },
    )

    assert payload["correlation"] == {
        "invocation_id": "inv-1",
        "session_id": None,
        "schedule_run_id": None,
        "run_id": None,
    }


def test_the_hook_reads_lifecycle_ids_from_the_run_payload(monkeypatch):
    monkeypatch.setenv(
        "LIONAGI_NOTIFY_PAYLOAD",
        json.dumps({"correlation": {"session_id": "sess-env"}, "reason_code": "x"}),
    )
    assert _notify_hook._terminal_correlation_from_env() == {"session_id": "sess-env"}

    for raw in ("not json", json.dumps([1]), json.dumps({"correlation": "flat"})):
        monkeypatch.setenv("LIONAGI_NOTIFY_PAYLOAD", raw)
        assert _notify_hook._terminal_correlation_from_env() is None


def test_an_exec_adapter_notice_without_a_caller_value_reads_null():
    assert read_notice(TerminalNoticeContext().payload(_envelope("s")))[1] is None
    assert (
        notify_settings.build_terminal_notice_payload(status="completed")["correlation_id"] is None
    )


@pytest.mark.parametrize("path", ["agent", "orchestrate flow", "orchestrate fanout"])
def test_every_run_command_takes_the_same_flag_and_mcp_passes_it_through(path):
    action = build_parser_for(path)._option_string_actions["--correlation-id"]
    assert action.dest == "correlation_id"
    assert action.default is None

    schema = project(path).schema
    assert schema["properties"]["correlation_id"]["x-flag"] == "--correlation-id"
    assert dispatch.render_argv(schema, {"correlation_id": "caller-1"}) == [
        "--correlation-id=caller-1"
    ]


def test_li_play_hands_the_flag_to_the_flow_it_runs():
    from lionhub.serve.cli.main import _handle_play_shortcut

    argv = _handle_play_shortcut(["play", "some-playbook", "--correlation-id", "caller-1"])

    assert argv[:2] == ["o", "flow"]
    args = build_parser_for("orchestrate flow").parse_args(argv[2:])
    assert args.correlation_id == "caller-1"


@pytest.mark.parametrize("path", ["agent", "orchestrate flow", "orchestrate fanout"])
def test_the_flag_refuses_a_value_past_the_limit_and_names_it(path):
    limit = notify_settings.MAX_CORRELATION_ID_CHARS
    to_value = build_parser_for(path)._option_string_actions["--correlation-id"].type

    assert to_value("c" * limit) == "c" * limit
    with pytest.raises(argparse.ArgumentTypeError, match=f"at most {limit} characters"):
        to_value("c" * (limit + 1))
    assert project(path).schema["properties"]["correlation_id"]["maxLength"] == limit


@pytest.mark.parametrize("path", ["agent", "orchestrate flow", "orchestrate fanout"])
def test_the_flag_refuses_an_empty_value(path):
    to_value = build_parser_for(path)._option_string_actions["--correlation-id"].type

    with pytest.raises(argparse.ArgumentTypeError, match="must not be empty"):
        to_value("")
    assert to_value("c") == "c"
    assert project(path).schema["properties"]["correlation_id"]["minLength"] == 1


@pytest.mark.parametrize("path", ["agent", "orchestrate flow", "orchestrate fanout"])
def test_a_value_starting_with_a_dash_reaches_the_child_as_the_value(path):
    argv = dispatch.render_argv(project(path).schema, {"correlation_id": "-x"})

    assert argv == ["--correlation-id=-x"]
    args, _rest = build_parser_for(path).parse_known_args(argv)
    assert args.correlation_id == "-x"
    # Control: given as two tokens, the parser takes '-x' for an option of its own.
    with pytest.raises(SystemExit):
        build_parser_for(path).parse_known_args(["--correlation-id", "-x"])


_REFUSED_CHARACTERS = {
    "nul": "\x00",
    "newline": "\n",
    "escape": "\x1b",
    "zero-width-space": "\u200b",
    "line-separator": "\u2028",
    "paragraph-separator": "\u2029",
}


@pytest.mark.parametrize("ch", list(_REFUSED_CHARACTERS.values()), ids=list(_REFUSED_CHARACTERS))
def test_a_control_or_format_character_is_refused_at_every_entry_point(tmp_path, ch):
    value = f"caller{ch}1"
    rule = "takes no control, format or surrogate character"

    with pytest.raises(ValueError, match=rule):
        notify_settings.check_correlation_id(value)
    with pytest.raises(jobs.SubmitInputError, match=rule):
        jobs.submit("agent", [], prompt="hi", cwd=str(tmp_path), correlation_id=value)
    for path in ("agent", "orchestrate flow", "orchestrate fanout"):
        to_value = build_parser_for(path)._option_string_actions["--correlation-id"].type
        with pytest.raises(argparse.ArgumentTypeError, match=rule):
            to_value(value)


# A lone surrogate has no UTF-8 form. '\udcff' is what the byte 0xff becomes in a POSIX
# argument, so a command line can hand one to the parser.
_SURROGATES = {"lone-high-surrogate": "\ud800", "undecodable-argv-byte": "\udcff"}
_ENTRY_POINTS = ("library", "mcp submit", "agent", "orchestrate flow", "orchestrate fanout")


@pytest.mark.parametrize("ch", list(_SURROGATES.values()), ids=list(_SURROGATES))
@pytest.mark.parametrize("entry_point", _ENTRY_POINTS)
def test_a_lone_surrogate_is_refused_at_each_entry_point(tmp_path, entry_point, ch):
    value = f"caller{ch}1"
    rule = "takes no control, format or surrogate character"

    if entry_point == "library":
        with pytest.raises(ValueError, match=rule):
            notify_settings.check_correlation_id(value)
    elif entry_point == "mcp submit":
        with pytest.raises(jobs.SubmitInputError, match=rule):
            jobs.submit("agent", [], prompt="hi", cwd=str(tmp_path), correlation_id=value)
    else:
        to_value = build_parser_for(entry_point)._option_string_actions["--correlation-id"].type
        with pytest.raises(argparse.ArgumentTypeError, match=rule):
            to_value(value)


@pytest.mark.parametrize(
    "value",
    ["-x", "caller 1", "caf\u00e9-7", "\u4efb\u52a1-7", "a\u00a0b"],
    ids=["leading-dash", "space", "accented", "cjk", "no-break-space"],
)
def test_ordinary_text_is_kept_at_every_entry_point(value):
    assert notify_settings.check_correlation_id(value) == value
    for path in ("agent", "orchestrate flow", "orchestrate fanout"):
        to_value = build_parser_for(path)._option_string_actions["--correlation-id"].type
        assert to_value(value) == value


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("c" * (notify_settings.MAX_CORRELATION_ID_CHARS + 1), "the limit is 200"),
        (7, "must be a string"),
        ("", "must not be empty"),
    ],
    ids=["too-long", "not-a-string", "empty"],
)
def test_an_mcp_submit_refuses_a_value_the_flag_would_refuse(tmp_path, value, message):
    with pytest.raises(jobs.SubmitInputError, match=message):
        jobs.submit("agent", [], prompt="hi", cwd=str(tmp_path), correlation_id=value)


@pytest.mark.parametrize(
    "recorded",
    ["", "c" * (notify_settings.MAX_CORRELATION_ID_CHARS + 1), 7],
    ids=["empty", "too-long", "not-a-string"],
)
def test_the_mcp_notice_drops_a_job_record_value_that_fails_the_check(
    monkeypatch, tmp_path, caplog, recorded
):
    with caplog.at_level("WARNING", logger=_notify_hook.__name__):
        payload = _mcp_notice(monkeypatch, tmp_path, {"correlation_id": recorded}, None)

    assert read_notice(payload)[1] is None
    (record,) = [r for r in caplog.records if r.name == _notify_hook.__name__]
    assert record.levelname == "WARNING"
    assert "correlation_id" in record.getMessage()
    if isinstance(recorded, str) and recorded:
        assert recorded not in record.getMessage()


async def test_the_settings_notifier_for_a_cli_run_carries_the_callers_value(monkeypatch, tmp_path):
    """A plain CLI run with only `notify.on_terminal` set returns the caller's value."""
    stdin: list[dict[str, Any]] = []

    async def spawn(argv, env, _marker):
        async def communicate(data):
            stdin.append(json.loads(data))
            return b"", b""

        return SimpleNamespace(communicate=communicate, returncode=0), None

    monkeypatch.setattr(notify_settings, "_spawn_in_group", spawn)
    monkeypatch.setattr(
        notify_settings,
        "resolve_notify_config",
        lambda project_dir=None: notify_settings.NotifyConfigResolution(
            handler=notify_settings.ResolvedNotifyHandler(argv=("settings-notify",))
        ),
    )
    run = _run(tmp_path, "run-settings")
    registry = TerminalCallbackRegistry()
    name = notify_settings.register_run_notify_outcome_scope(
        run,
        entity_kind="session",
        entity_id="sess-settings",
        registry=registry,
        notice_context=notice_context_for_run(
            run, cwd="/repo", sender=None, correlation_id="caller-settings"
        ),
    )
    assert name is not None
    try:
        await registry.emit(_envelope("sess-settings"))
    finally:
        notify_settings.unregister_run_notify_outcome_scope(name, registry)

    (payload,) = stdin
    assert read_notice(payload)[:2] == ("run-settings", "caller-settings")
