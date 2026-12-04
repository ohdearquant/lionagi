# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for `--notify` scoped compatibility sugar: legacy
payload shape, entity-scoped filtering, no-shell safety, and failure
containment (nonzero exit / timeout must never propagate)."""

from __future__ import annotations

import json
import logging
import shlex
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from lionhub.orchestration.runs import RunDir
from lionhub.serve.cli.orchestrate._notify import (
    deliver_flow_notify_now,
    register_flow_notify_scope,
    unregister_flow_notify_scope,
)
from lionhub.state.lifecycle import notify_settings
from lionhub.state.lifecycle.callbacks import (
    EntityRef,
    RunTerminalEnvelope,
    TerminalCallbackRegistry,
)
from lionhub.state.lifecycle.notify_settings import ResolvedNotifyHandler, build_handler
from lionhub.state.reasons import RunReasons


def _capture_command(out_file: Path) -> str:
    """An argv command (no shell) that writes its stdin JSON to *out_file*."""
    return (
        f"{shlex.quote(sys.executable)} -c "
        '"import pathlib, sys, json; '
        "data = sys.stdin.read(); "
        'pathlib.Path(sys.argv[1]).write_text(data)" '
        f"{shlex.quote(str(out_file))}"
    )


def _envelope(*, kind: str = "invocation", eid: str = "inv-123", status: str = "completed"):
    return RunTerminalEnvelope(
        event_id="ev-1",
        entity=EntityRef(kind=kind, id=eid),
        previous_status="running",
        terminal_status=status,
        reason_code="run.completed.ok",
        occurred_at=2.0,
    )


async def test_registered_scope_fires_with_legacy_payload_shape(tmp_path: Path):
    out_file = tmp_path / "captured.json"
    registry = TerminalCallbackRegistry()

    name = register_flow_notify_scope(
        registry,
        override=_capture_command(out_file),
        entity_kind="invocation",
        entity_id="inv-123",
        invocation_id="inv-123",
        flow_kind="flow",
        playbook=None,
        save_dir="/tmp/saves",
        cwd="/repo",
        started_at=1.0,
    )
    assert name is not None

    await registry.emit(_envelope(status="completed"))

    payload = json.loads(out_file.read_text())
    assert payload == {
        "schema_version": 1,
        "run_id": None,
        "label": None,
        "sender": None,
        "output_dir": None,
        "correlation_id": None,
        "correlation": {
            "invocation_id": None,
            "session_id": None,
            "schedule_run_id": None,
            "run_id": None,
        },
        "invocation_id": "inv-123",
        "kind": "flow",
        "playbook": None,
        "status": "completed",
        "reason_code": "run.completed.ok",
        "save_dir": "/tmp/saves",
        "cwd": "/repo",
        "exit_class": "success",
        "started_at": 1.0,
        "ended_at": 2.0,
        "final_response": None,
        "final_response_path": None,
        "final_response_truncated": False,
    }

    unregister_flow_notify_scope(name, registry)
    assert name not in registry


@pytest.mark.parametrize("delivery", ["registered", "direct"])
@pytest.mark.parametrize("truncated", [False, True], ids=["short", "over-byte-limit"])
async def test_final_response_matches_in_every_notify_transport(
    monkeypatch, tmp_path: Path, delivery: str, truncated: bool
):
    run = RunDir(
        run_id="notify-response",
        state_root=tmp_path / "state",
        artifact_root=tmp_path / "artifacts",
    )
    run.ensure_state_dirs()
    artifact = run.state_root / "notify-final-response.txt"
    launch = []
    communicate = AsyncMock(return_value=(b"", b""))

    async def spawn(argv, env, _marker):
        snapshot = (artifact.read_bytes(), artifact.stat().st_mode) if artifact.exists() else None
        launch.append((argv, env["LIONAGI_NOTIFY_PAYLOAD"], snapshot))
        return SimpleNamespace(communicate=communicate, returncode=0), None

    monkeypatch.setattr(notify_settings, "_spawn_in_group", spawn)
    common = dict(
        override="capture-notify {status}",
        run=run,
        entity_kind="invocation",
        entity_id="inv-123",
        invocation_id="inv-123",
        flow_kind="flow",
        playbook=None,
        save_dir=str(run.artifact_root),
        cwd="/repo",
        started_at=1.0,
    )
    prefix = "Reviewed {status} {invocation_id} {payload}: "
    if truncated:
        # One byte of the two-byte character falls inside the cap.
        preview = prefix.ljust(4095, "x")
        expected = preview + "é and the rest"
    else:
        preview = expected = prefix + "é matters."

    if delivery == "registered":
        registry = TerminalCallbackRegistry()
        current = None
        name = register_flow_notify_scope(registry, **common, final_response=lambda: current)
        assert name is not None
        current = expected
        await registry.emit(_envelope())
    else:
        await deliver_flow_notify_now(
            **common,
            final_response=expected,
            terminal_status="completed",
            reason_code=RunReasons.COMPLETED_OK,
            occurred_at=2.0,
        )

    [(argv, env_payload, at_launch)] = launch
    legacy_payload = (
        b'{"invocation_id": "inv-123", "kind": "flow", "playbook": null, '
        b'"status": "completed", "reason_code": "run.completed.ok", "save_dir": %s, '
        b'"cwd": "/repo", "exit_class": "success", "started_at": 1.0, "ended_at": 2.0, '
        b'"final_response": %s, "final_response_truncated": %s, "final_response_path": %s, '
        b'"schema_version": 1, "run_id": "notify-response", "label": null, "sender": null, '
        b'"output_dir": %s, "correlation_id": null, "correlation": {"invocation_id": null, '
        b'"session_id": null, "schedule_run_id": null, "run_id": null}}'
    ) % (
        json.dumps(str(run.artifact_root)).encode(),
        json.dumps(preview).encode(),
        b"true" if truncated else b"false",
        json.dumps(str(artifact)).encode(),
        json.dumps(str(run.artifact_root)).encode(),
    )
    assert env_payload.encode() == legacy_payload
    communicate.assert_awaited_once_with(legacy_payload)
    payload = json.loads(env_payload)
    # Arguments are visible to other local users, so nothing of the payload is in argv.
    assert tuple(argv) == ("capture-notify", "completed")
    assert payload["final_response"] == preview
    assert payload["final_response_truncated"] is truncated
    assert payload["final_response_path"] == str(artifact)
    assert at_launch is not None
    full_bytes, mode = at_launch
    assert full_bytes == expected.encode()
    assert stat.S_IMODE(mode) == 0o600


async def test_unwritable_response_file_still_notifies_with_a_null_path(
    monkeypatch, tmp_path: Path
):
    run = RunDir(
        run_id="notify-response",
        state_root=tmp_path / "state",
        artifact_root=tmp_path / "artifacts",
    )
    run.ensure_state_dirs()
    (run.state_root / "notify-final-response.txt").mkdir()
    launch = []

    async def spawn(argv, env, _marker):
        launch.append(env["LIONAGI_NOTIFY_PAYLOAD"])
        communicate = AsyncMock(return_value=(b"", b""))
        return SimpleNamespace(communicate=communicate, returncode=0), None

    monkeypatch.setattr(notify_settings, "_spawn_in_group", spawn)
    await deliver_flow_notify_now(
        override="capture-notify",
        run=run,
        entity_kind="invocation",
        entity_id="inv-123",
        invocation_id="inv-123",
        flow_kind="flow",
        playbook=None,
        save_dir=str(run.artifact_root),
        cwd="/repo",
        started_at=1.0,
        final_response="the task failed: \ud800",
        terminal_status="completed",
        reason_code=RunReasons.COMPLETED_OK,
        occurred_at=2.0,
    )

    [env_payload] = launch
    payload = json.loads(env_payload)
    assert payload["final_response"] == "the task failed: ?"
    assert payload["final_response_truncated"] is False
    assert payload["final_response_path"] is None


async def test_payload_carries_reason_code_for_degraded_finalize(tmp_path: Path):
    """A `completed` run whose finalize step degraded must still notify
    `status="completed", exit_class="success"` (the primary work did
    complete) but distinguish itself from a clean run via `reason_code` --
    otherwise a --notify consumer can't tell the two apart."""
    degraded_out = tmp_path / "degraded.json"
    ok_out = tmp_path / "ok.json"
    registry = TerminalCallbackRegistry()

    name = register_flow_notify_scope(
        registry,
        override=_capture_command(degraded_out),
        entity_kind="invocation",
        entity_id="inv-degraded",
        invocation_id="inv-degraded",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd="/repo",
        started_at=1.0,
    )
    assert name is not None
    await registry.emit(
        RunTerminalEnvelope(
            event_id="ev-degraded",
            entity=EntityRef(kind="invocation", id="inv-degraded"),
            previous_status="running",
            terminal_status="completed",
            reason_code=RunReasons.COMPLETED_FINALIZE_ERROR,
            occurred_at=2.0,
        )
    )
    degraded_payload = json.loads(degraded_out.read_text())
    assert degraded_payload["reason_code"] == RunReasons.COMPLETED_FINALIZE_ERROR
    # The primary work did complete -- status/exit_class stay success.
    assert degraded_payload["status"] == "completed"
    assert degraded_payload["exit_class"] == "success"

    registry2 = TerminalCallbackRegistry()
    register_flow_notify_scope(
        registry2,
        override=_capture_command(ok_out),
        entity_kind="invocation",
        entity_id="inv-ok",
        invocation_id="inv-ok",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd="/repo",
        started_at=1.0,
    )
    await registry2.emit(_envelope(eid="inv-ok", status="completed"))
    ok_payload = json.loads(ok_out.read_text())
    assert ok_payload["reason_code"] == RunReasons.COMPLETED_OK

    assert degraded_payload["reason_code"] != ok_payload["reason_code"]


async def test_scope_only_fires_for_its_own_entity(tmp_path: Path):
    out_file = tmp_path / "captured.json"
    registry = TerminalCallbackRegistry()
    register_flow_notify_scope(
        registry,
        override=_capture_command(out_file),
        entity_kind="invocation",
        entity_id="inv-123",
        invocation_id="inv-123",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd="/repo",
        started_at=0.0,
    )

    # A different invocation's terminal event must not fire this scope.
    await registry.emit(_envelope(kind="invocation", eid="some-other-invocation"))
    assert not out_file.exists()

    # A session-kind envelope with a coincidentally equal id must not fire
    # either -- the scope filters on kind too.
    await registry.emit(_envelope(kind="session", eid="inv-123"))
    assert not out_file.exists()

    await registry.emit(_envelope(kind="invocation", eid="inv-123"))
    assert out_file.exists()


async def test_fires_with_null_invocation_id_for_session_scoped_run(tmp_path: Path):
    """An invocation-less run scopes to its session id; the legacy payload's
    own invocation_id field stays null."""
    out_file = tmp_path / "captured.json"
    registry = TerminalCallbackRegistry()
    register_flow_notify_scope(
        registry,
        override=_capture_command(out_file),
        entity_kind="session",
        entity_id="sess-1",
        invocation_id=None,
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd="/repo",
        started_at=0.0,
    )

    await registry.emit(_envelope(kind="session", eid="sess-1", status="completed"))

    payload = json.loads(out_file.read_text())
    assert payload["invocation_id"] is None
    assert payload["status"] == "completed"


async def test_invalid_override_registers_nothing(caplog):
    registry = TerminalCallbackRegistry()
    with caplog.at_level(logging.WARNING):
        name = register_flow_notify_scope(
            registry,
            override="",
            entity_kind="invocation",
            entity_id="inv-1",
            invocation_id="inv-1",
            flow_kind="flow",
            playbook=None,
            save_dir=None,
            cwd="/repo",
            started_at=0.0,
        )
    assert name is None
    assert len(registry._registrations) == 0


async def test_shell_feature_override_registers_nothing(caplog):
    registry = TerminalCallbackRegistry()
    with caplog.at_level(logging.WARNING):
        name = register_flow_notify_scope(
            registry,
            override="echo hi | grep x",
            entity_kind="invocation",
            entity_id="inv-1",
            invocation_id="inv-1",
            flow_kind="flow",
            playbook=None,
            save_dir=None,
            cwd="/repo",
            started_at=0.0,
        )
    assert name is None
    assert any("shell features" in r.message for r in caplog.records)


async def test_nonzero_exit_is_swallowed_and_logged(caplog):
    registry = TerminalCallbackRegistry()
    cmd = f'{shlex.quote(sys.executable)} -c "import sys; sys.exit(3)"'
    register_flow_notify_scope(
        registry,
        override=cmd,
        entity_kind="invocation",
        entity_id="inv-1",
        invocation_id="inv-1",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd="/repo",
        started_at=0.0,
    )
    with caplog.at_level(logging.WARNING):
        await registry.emit(_envelope(eid="inv-1"))  # must not raise
    assert any("exited 3" in r.message for r in caplog.records)


@pytest.mark.slow_timing
async def test_timeout_is_swallowed_and_logged(caplog, monkeypatch: pytest.MonkeyPatch):
    # The exec adapter's own internal timeout (patched short here) fires
    # before the registry's outer per-emit budget (left at the default 10s)
    # so this exercises the handler's own "timed out" diagnostic, not just
    # the registry's generic external cancellation.
    import lionhub.state.lifecycle.notify_settings as notify_settings_mod

    monkeypatch.setattr(notify_settings_mod, "HANDLER_BUDGET_SECONDS", 0.2)

    registry = TerminalCallbackRegistry()
    slow_cmd = f'{shlex.quote(sys.executable)} -c "import time; time.sleep(5)"'
    register_flow_notify_scope(
        registry,
        override=slow_cmd,
        entity_kind="invocation",
        entity_id="inv-1",
        invocation_id="inv-1",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd="/repo",
        started_at=0.0,
    )
    start = time.monotonic()
    with caplog.at_level(logging.WARNING):
        await registry.emit(_envelope(eid="inv-1"))
    elapsed = time.monotonic() - start
    assert elapsed < 5.0
    assert any("timed out" in r.message for r in caplog.records)


def _capture_env_and_argv_command(out_file: Path) -> str:
    """An argv command that writes both its argv (post-substitution) and
    the three legacy env vars to *out_file* as JSON, for asserting
    backward-compatible placeholder/env delivery."""
    return (
        f"{shlex.quote(sys.executable)} -c "
        '"import json, os, pathlib, sys; '
        "data = json.dumps({"
        "'argv': sys.argv[1:-1], "
        "'env': {k: os.environ.get(k) for k in "
        "('LIONAGI_NOTIFY_PAYLOAD', 'LIONAGI_NOTIFY_STATUS', 'LIONAGI_NOTIFY_INVOCATION_ID')}"
        "}); "
        'pathlib.Path(sys.argv[-1]).write_text(data)" '
        "{status} "
        f"{shlex.quote(str(out_file))}"
    )


async def test_notify_substitutes_status_into_an_argv_token(tmp_path: Path):
    out_file = tmp_path / "captured.json"
    registry = TerminalCallbackRegistry()
    register_flow_notify_scope(
        registry,
        override=_capture_env_and_argv_command(out_file),
        entity_kind="invocation",
        entity_id="inv-1",
        invocation_id="inv-42",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd="/repo",
        started_at=0.0,
    )
    await registry.emit(_envelope(eid="inv-1", status="failed"))

    captured = json.loads(out_file.read_text())
    # {status} was substituted directly into its argv token -- never re-parsed
    # by a shell, so this is exactly one argv element.
    assert captured["argv"] == ["failed"]


async def test_notify_sets_legacy_env_vars_on_child_process(tmp_path: Path):
    out_file = tmp_path / "captured.json"
    registry = TerminalCallbackRegistry()
    register_flow_notify_scope(
        registry,
        override=_capture_env_and_argv_command(out_file),
        entity_kind="invocation",
        entity_id="inv-1",
        invocation_id="inv-42",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd="/repo",
        started_at=0.0,
    )
    await registry.emit(_envelope(eid="inv-1", status="failed"))

    captured = json.loads(out_file.read_text())
    assert captured["env"]["LIONAGI_NOTIFY_STATUS"] == "failed"
    assert captured["env"]["LIONAGI_NOTIFY_INVOCATION_ID"] == "inv-42"
    payload = json.loads(captured["env"]["LIONAGI_NOTIFY_PAYLOAD"])
    assert payload["invocation_id"] == "inv-42"
    assert payload["status"] == "failed"


def _command_running_cwd(marker: Path) -> str:
    """A working directory whose name runs a command if a shell evaluates it."""
    return f"/work/$(touch {marker})"


@pytest.mark.parametrize("delivery", ["registered", "direct"])
async def test_a_payload_that_would_run_a_command_never_reaches_a_notifier_argument(
    tmp_path: Path, delivery: str
):
    """The payload carries the run's working directory, which the notify
    config does not control. Handed to `sh -c` as its script, a directory
    named `$(touch ...)` runs that command. The template is refused when it
    is resolved, the refusal is recorded, and nothing is launched."""
    marker = tmp_path / "MARKER_FROM_PAYLOAD"
    common = dict(
        override="/bin/sh -c {payload}",
        entity_kind="invocation",
        entity_id="inv-1",
        invocation_id="inv-1",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd=_command_running_cwd(marker),
        started_at=0.0,
    )

    if delivery == "registered":
        reasons: list[str] = []
        registry = TerminalCallbackRegistry()
        name = register_flow_notify_scope(registry, **common, on_rejection=reasons.append)
        await registry.emit(_envelope(eid="inv-1"))
        assert name is None
        assert reasons == ["on_terminal_placeholder_in_argv"]
    else:
        run = RunDir(
            run_id="notify-marker",
            state_root=tmp_path / "state",
            artifact_root=tmp_path / "artifacts",
        )
        run.ensure_state_dirs()
        await deliver_flow_notify_now(
            **common,
            run=run,
            terminal_status="completed",
            reason_code=RunReasons.COMPLETED_OK,
            occurred_at=2.0,
        )
        assert "on_terminal_placeholder_in_argv" in run.notify_outcome_path.read_text()

    assert not marker.exists()


async def test_the_same_payload_reaches_the_notifier_on_stdin_as_plain_data(tmp_path: Path):
    """The control for the refusal above: the value that would have run a
    command is still delivered, on stdin, where it stays data."""
    marker = tmp_path / "MARKER_FROM_PAYLOAD"
    out_file = tmp_path / "captured.json"
    registry = TerminalCallbackRegistry()
    name = register_flow_notify_scope(
        registry,
        override=_capture_command(out_file),
        entity_kind="invocation",
        entity_id="inv-1",
        invocation_id="inv-1",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd=_command_running_cwd(marker),
        started_at=0.0,
    )
    assert name is not None
    await registry.emit(_envelope(eid="inv-1"))

    assert json.loads(out_file.read_text())["cwd"] == _command_running_cwd(marker)
    assert not marker.exists()


async def test_notify_override_replaces_settings_handler_for_its_own_scope(tmp_path: Path):
    # The P1 fix: an already-registered unscoped settings-level handler must
    # NOT also fire for the entity `--notify` is scoped to -- the override
    # replaces it for that one entity, but leaves the settings handler
    # active for every other entity.
    settings_out = tmp_path / "settings.json"
    override_out = tmp_path / "override.json"
    registry = TerminalCallbackRegistry()
    registry.register(
        "notify.settings.on_terminal",
        build_handler(
            ResolvedNotifyHandler(argv=tuple(shlex.split(_capture_command(settings_out))))
        ),
    )
    register_flow_notify_scope(
        registry,
        override=_capture_command(override_out),
        entity_kind="invocation",
        entity_id="inv-scoped",
        invocation_id="inv-scoped",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd="/repo",
        started_at=0.0,
    )

    await registry.emit(_envelope(kind="invocation", eid="inv-scoped"))
    assert override_out.exists()
    assert not settings_out.exists()  # settings handler suppressed for this entity

    await registry.emit(_envelope(kind="invocation", eid="some-other-invocation"))
    assert settings_out.exists()  # unaffected for a different entity


async def test_no_shell_ever_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import asyncio

    def _fail(*a, **k):
        raise AssertionError("create_subprocess_shell must never be called")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", _fail)

    out_file = tmp_path / "captured.json"
    registry = TerminalCallbackRegistry()
    register_flow_notify_scope(
        registry,
        override=_capture_command(out_file),
        entity_kind="invocation",
        entity_id="inv-1",
        invocation_id="inv-1",
        flow_kind="flow",
        playbook=None,
        save_dir=None,
        cwd="/repo",
        started_at=0.0,
    )
    await registry.emit(_envelope(eid="inv-1"))
    assert out_file.exists()  # ran fine via create_subprocess_exec, never the shell


@pytest.mark.parametrize(
    ("override", "expected_reason"),
    [
        ("   ", "on_terminal_command_is_empty"),
        ("echo hi && rm -rf /", "on_terminal_command_requires_shell_features"),
        ('echo "unbalanced', "on_terminal_command_not_parseable"),
        ("notify-run --payload={payload}", "on_terminal_placeholder_in_argv"),
        ("notify-run {payload}", "on_terminal_placeholder_in_argv"),
        ("notify-run {invocation_id}", "on_terminal_placeholder_in_argv"),
    ],
)
def test_a_refused_override_reports_why_it_was_refused(override, expected_reason):
    """A caller that asked for a notifier and was refused must be able to find
    out, and asking is what separates this from the unconfigured case.

    Registration returns None either way, so the return value alone cannot tell
    a refusal from nothing having been configured. The callback is the only
    thing that carries the difference out.
    """
    reasons: list[str] = []

    name = register_flow_notify_scope(
        TerminalCallbackRegistry(),
        override=override,
        entity_kind="session",
        entity_id="s1",
        invocation_id=None,
        flow_kind="agent",
        playbook=None,
        save_dir=None,
        cwd=".",
        started_at=0.0,
        on_rejection=reasons.append,
    )

    assert name is None
    assert reasons == [expected_reason]


def test_a_refused_override_without_a_listener_still_does_not_raise():
    """The callback is optional. A caller with no run to record against passes
    nothing and must keep the old behavior: refuse quietly, never raise."""
    name = register_flow_notify_scope(
        TerminalCallbackRegistry(),
        override="   ",
        entity_kind="session",
        entity_id="s1",
        invocation_id=None,
        flow_kind="agent",
        playbook=None,
        save_dir=None,
        cwd=".",
        started_at=0.0,
    )
    assert name is None


def test_an_accepted_override_reports_no_refusal():
    """The negative case: a good override must not fire the refusal path.
    Without this, a callback that fired unconditionally would pass every test
    above while turning every successful run into a recorded failure."""
    reasons: list[str] = []

    name = register_flow_notify_scope(
        TerminalCallbackRegistry(),
        override=f"{shlex.quote(sys.executable)} -c pass",
        entity_kind="session",
        entity_id="s1",
        invocation_id=None,
        flow_kind="agent",
        playbook=None,
        save_dir=None,
        cwd=".",
        started_at=0.0,
        on_rejection=reasons.append,
    )

    assert name is not None
    assert reasons == []


def test_a_raising_rejection_callback_does_not_break_registration():
    """The refusal is already bad news; bookkeeping about it must not become a
    second, louder failure. A callback that raises is swallowed so the caller
    still gets the ordinary None rather than an exception out of registration."""

    def _boom(reason: str) -> None:
        raise RuntimeError("recorder exploded")

    name = register_flow_notify_scope(
        TerminalCallbackRegistry(),
        override="   ",
        entity_kind="session",
        entity_id="s1",
        invocation_id=None,
        flow_kind="agent",
        playbook=None,
        save_dir=None,
        cwd=".",
        started_at=0.0,
        on_rejection=_boom,
    )
    assert name is None
