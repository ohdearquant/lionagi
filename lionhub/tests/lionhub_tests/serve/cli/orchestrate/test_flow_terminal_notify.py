# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""_run_flow's terminal-notify wiring: `--notify` registers
scoped compatibility sugar over the terminal-callback registry rather than
firing a direct call, and the registered handler fires from the same guarded
lifecycle transition that persists the run's own terminal status -- so a
hook failure can never affect the run's own returned output/status."""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import yaml

from lionagi import Branch, Session
from lionhub.serve.cli.orchestrate._orchestration import OrchestrationEnv
from lionhub.serve.cli.orchestrate.flow import _run_flow
from lionhub.state.db import StateDB
from lionhub.state.reasons import RunReasons
from tests._state_path_fixtures import temp_db_path as temp_db_path

# Fixtures


async def _make_invocation(db_path: Path, invocation_id: str) -> None:
    """A real 'running' invocation row so the finally block's
    update_status('invocation', ...) is a genuine guarded transition (and
    therefore actually pushes a terminal envelope through the registry)."""
    db = StateDB(str(db_path))
    await db.open()
    try:
        await db.create_invocation(
            {"id": invocation_id, "skill": "flow", "started_at": time.time(), "status": "running"}
        )
    finally:
        await db.close()


def _make_env(tmp_path: Path) -> OrchestrationEnv:
    orc_branch = Branch(name="orchestrator")
    session = Session(default_branch=orc_branch)
    run = SimpleNamespace(
        run_id="run-test-1",
        artifact_root=tmp_path / "artifacts",
        write_manifest=lambda data: None,
    )
    return OrchestrationEnv(
        run=run,
        session=session,
        orc_branch=orc_branch,
        builder=MagicMock(),
        orc_profile=None,
        orc_profile_name=None,
        default_model_spec="claude",
        bare=False,
        effort=None,
        theme=None,
        yolo=False,
        bypass=False,
        verbose=False,
        fast=False,
        cwd=None,
    )


def _capture_command(out_file: Path) -> str:
    return (
        f"{shlex.quote(sys.executable)} -c "
        '"import pathlib, sys; '
        "data = sys.stdin.read(); "
        'pathlib.Path(sys.argv[1]).write_text(data)" '
        f"{shlex.quote(str(out_file))}"
    )


def _write_project_settings(project_dir: Path, on_terminal) -> None:
    lionagi_dir = project_dir / ".lionagi"
    lionagi_dir.mkdir(parents=True, exist_ok=True)
    (lionagi_dir / "settings.yaml").write_text(yaml.dump({"notify": {"on_terminal": on_terminal}}))


# Tests


async def test_run_flow_notify_fires_with_correct_legacy_payload(
    temp_db_path: Path, tmp_path: Path
):
    """`--notify` must receive the run's own invocation_id/kind/playbook/
    status/save_dir/cwd/exit_class/timestamps, sourced from the real
    guarded invocation-status transition -- not recomputed or guessed."""
    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)
    save_dir = str(tmp_path / "saves")
    cwd = str(tmp_path / "repo")
    out_file = tmp_path / "captured.json"

    with (
        patch(
            "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
            AsyncMock(return_value=env),
        ),
        patch(
            "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
            AsyncMock(return_value="ok result"),
        ),
    ):
        result, terminal_status = await _run_flow(
            "claude",
            "do the thing",
            with_synthesis=False,
            save_dir=save_dir,
            cwd=cwd,
            invocation_id=invocation_id,
            playbook_name=None,
            notify=_capture_command(out_file),
        )

    assert result == "ok result"
    assert terminal_status == "completed"
    payload = json.loads(out_file.read_text())
    assert payload["invocation_id"] == invocation_id
    assert payload["kind"] == "flow"
    assert payload["playbook"] is None
    assert payload["status"] == "completed"
    assert payload["save_dir"] == save_dir
    assert payload["cwd"] == cwd
    assert payload["exit_class"] == "success"
    assert payload["started_at"] <= payload["ended_at"]
    assert payload["final_response"] is None
    assert payload["final_response_path"] is None
    assert payload["final_response_truncated"] is False


async def test_run_flow_reports_kind_play_with_playbook_name(temp_db_path: Path, tmp_path: Path):
    env = _make_env(tmp_path)
    await env.orc_branch.msgs.a_add_message(assistant_response="planner reply")
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)
    out_file = tmp_path / "captured.json"

    with (
        patch(
            "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
            AsyncMock(return_value=env),
        ),
        patch(
            "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
            AsyncMock(return_value="ok"),
        ),
    ):
        await _run_flow(
            "claude",
            "do the thing",
            with_synthesis=False,
            invocation_id=invocation_id,
            playbook_name="ship",
            notify=_capture_command(out_file),
        )

    payload = json.loads(out_file.read_text())
    assert payload["kind"] == "play"
    assert payload["playbook"] == "ship"
    assert payload["final_response"] is None
    assert payload["final_response_path"] is None
    assert payload["final_response_truncated"] is False


async def test_run_flow_fires_real_hook_with_settings_configured_command(
    temp_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A configured executable receives the flow's own run facts and envelope."""
    monkeypatch.setenv("HOME", str(tmp_path / "isolated_home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "isolated_home" / ".lionagi"))
    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)
    out_file = tmp_path / "captured.jsonl"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _write_project_settings(
        repo_dir,
        {
            "enabled": True,
            "adapter": {
                "kind": "exec",
                "argv": [
                    sys.executable,
                    "-c",
                    "import sys\n"
                    "with open(sys.argv[1], 'a', encoding='utf-8') as output:\n"
                    "    output.write(sys.stdin.read() + '\\n')\n",
                    str(out_file),
                ],
            },
        },
    )

    from lionhub.state.lifecycle.notify_settings import register_settings_terminal_callback

    installed = register_settings_terminal_callback(project_dir=str(repo_dir))
    assert installed is True
    try:
        with (
            patch(
                "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
                AsyncMock(return_value=env),
            ),
            patch(
                "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
                AsyncMock(return_value="ok"),
            ),
        ):
            result, terminal_status = await _run_flow(
                "claude",
                "do the thing",
                cwd=str(repo_dir),
                invocation_id=invocation_id,
                notify_sender="release coordinator",
            )
    finally:
        from lionhub.state.lifecycle.callbacks import DEFAULT_TERMINAL_CALLBACKS

        DEFAULT_TERMINAL_CALLBACKS.unregister("notify.settings.on_terminal")

    assert result == "ok"
    assert terminal_status == "completed"
    payloads = [json.loads(line) for line in out_file.read_text().splitlines()]
    assert [payload["entity"] for payload in payloads] == [
        {"kind": "session", "id": str(env.session.id)},
        {"kind": "invocation", "id": invocation_id},
    ]
    expected_notice = {
        "schema_version": 1,
        "run_id": "run-test-1",
        "status": "completed",
        "reason_code": RunReasons.COMPLETED_OK,
        "label": None,
        "sender": "release coordinator",
        "cwd": str(repo_dir),
        "output_dir": str(tmp_path / "artifacts"),
    }
    for payload in payloads:
        assert payload["schema"] == "lionagi.run-terminal"
        assert payload["terminal_status"] == "completed"
        assert {field: payload[field] for field in expected_notice} == expected_notice


async def test_run_flow_notify_flag_overrides_settings_handler_for_this_run_only(
    temp_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The P1 fix, end to end: when a process-wide settings handler is
    already bootstrapped, `--notify` on one run must replace it for that
    run's own invocation entity only -- not fire both for the SAME
    invocation event. A tracked run's teardown also independently finalizes
    its own session entity (a session-shutdown terminal transition unrelated
    to `--notify`'s scope), which the unscoped settings handler legitimately
    still receives -- that is a different entity, not a double-fire of the
    invocation event the override targets."""
    monkeypatch.setenv("HOME", str(tmp_path / "isolated_home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "isolated_home" / ".lionagi"))
    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)
    settings_out = tmp_path / "settings.json"
    override_out = tmp_path / "override.json"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _write_project_settings(
        repo_dir,
        {
            "enabled": True,
            "adapter": {"kind": "exec", "argv": shlex.split(_capture_command(settings_out))},
        },
    )

    from lionhub.state.lifecycle.notify_settings import register_settings_terminal_callback

    installed = register_settings_terminal_callback(project_dir=str(repo_dir))
    assert installed is True
    try:
        with (
            patch(
                "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
                AsyncMock(return_value=env),
            ),
            patch(
                "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
                AsyncMock(return_value="ok"),
            ),
        ):
            result, terminal_status = await _run_flow(
                "claude",
                "do the thing",
                cwd=str(repo_dir),
                invocation_id=invocation_id,
                notify=_capture_command(override_out),
            )
    finally:
        from lionhub.state.lifecycle.callbacks import DEFAULT_TERMINAL_CALLBACKS

        DEFAULT_TERMINAL_CALLBACKS.unregister("notify.settings.on_terminal")

    assert result == "ok"
    assert terminal_status == "completed"
    assert override_out.exists()  # --notify's legacy adapter fired
    override_payload = json.loads(override_out.read_text())
    assert override_payload["invocation_id"] == invocation_id

    # The settings handler still fires for the run's separate session-level
    # terminal transition (a different entity `--notify` never scoped to),
    # but it must never receive the invocation's own event -- that one was
    # replaced by the override for this run's scope.
    if settings_out.exists():
        settings_payload = json.loads(settings_out.read_text())
        assert settings_payload["entity"]["kind"] != "invocation"


async def test_run_flow_swallows_failing_hook_and_keeps_real_terminal_status(
    temp_db_path: Path, tmp_path: Path
):
    """A hook that exits nonzero must not change the run's own returned
    output/terminal_status, and must not raise out of _run_flow."""
    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)
    failing_cmd = f'{shlex.quote(sys.executable)} -c "import sys; sys.exit(1)"'

    with (
        patch(
            "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
            AsyncMock(return_value=env),
        ),
        patch(
            "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
            AsyncMock(return_value="ok result"),
        ),
    ):
        result, terminal_status = await _run_flow(
            "claude",
            "do the thing",
            invocation_id=invocation_id,
            notify=failing_cmd,
        )

    assert result == "ok result"
    assert terminal_status == "completed"


async def test_run_flow_swallows_hook_timeout(
    temp_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import lionhub.state.lifecycle.notify_settings as notify_settings_mod

    monkeypatch.setattr(notify_settings_mod, "HANDLER_BUDGET_SECONDS", 0.2)

    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)
    slow_cmd = f'{shlex.quote(sys.executable)} -c "import time; time.sleep(5)"'

    with (
        patch(
            "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
            AsyncMock(return_value=env),
        ),
        patch(
            "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
            AsyncMock(return_value="ok result"),
        ),
    ):
        result, terminal_status = await _run_flow(
            "claude",
            "do the thing",
            invocation_id=invocation_id,
            notify=slow_cmd,
        )

    assert result == "ok result"
    assert terminal_status == "completed"


async def test_run_flow_no_hook_configured_is_a_noop(
    temp_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "isolated_home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "isolated_home" / ".lionagi"))
    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)

    with (
        patch(
            "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
            AsyncMock(return_value=env),
        ),
        patch(
            "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
            AsyncMock(return_value="ok result"),
        ),
        patch("asyncio.create_subprocess_exec") as spawn,
        patch("asyncio.create_subprocess_shell") as spawn_shell,
    ):
        result, terminal_status = await _run_flow(
            "claude",
            "do the thing",
            invocation_id=invocation_id,
        )

    assert result == "ok result"
    assert terminal_status == "completed"
    spawn.assert_not_called()
    spawn_shell.assert_not_called()


async def test_run_flow_notify_still_fires_when_invocation_finalize_raises(
    temp_db_path: Path, tmp_path: Path
):
    """Regression: when `_resolve_invocation_terminal_flow` (or the
    subsequent `update_status('invocation', ...)` write) raises, the guarded
    lifecycle transition never commits and so never pushes a terminal
    envelope through the registry for this invocation's entity -- but the
    `--notify` hook explicitly scoped to that entity must still fire,
    reporting the flow's own already-computed terminal status, not be
    silently dropped."""
    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)
    out_file = tmp_path / "captured.json"

    with (
        patch(
            "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
            AsyncMock(return_value=env),
        ),
        patch(
            "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
            AsyncMock(return_value="ok result"),
        ),
        patch(
            "lionhub.serve.cli.orchestrate.flow._resolve_invocation_terminal_flow",
            AsyncMock(side_effect=RuntimeError("db hiccup during invocation finalize")),
        ),
    ):
        result, terminal_status = await _run_flow(
            "claude",
            "do the thing",
            invocation_id=invocation_id,
            notify=_capture_command(out_file),
        )

    # The run's own outcome must be unaffected by the finalize failure.
    assert result == "ok result"
    assert terminal_status == "completed"

    assert out_file.exists(), "notify hook never fired despite invocation finalize raising"
    payload = json.loads(out_file.read_text())
    assert payload["invocation_id"] == invocation_id
    assert payload["status"] == "completed"


async def test_run_flow_invocation_finalize_never_calls_update_invocation(
    temp_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """ended_at must ride the same atomic update_status() write as the
    terminal status in the finally block's invocation finalizer, not a
    separate update_invocation(ended_at=...) call that could independently
    fail after a winning status transition and leave the row terminal with
    ended_at unset."""
    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)

    async def _boom(*_a, **_k):
        raise RuntimeError("update_invocation must not be called by this finalizer")

    monkeypatch.setattr(StateDB, "update_invocation", _boom)

    with (
        patch(
            "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
            AsyncMock(return_value=env),
        ),
        patch(
            "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
            AsyncMock(return_value="ok result"),
        ),
    ):
        result, terminal_status = await _run_flow(
            "claude",
            "do the thing",
            invocation_id=invocation_id,
        )

    assert result == "ok result"
    assert terminal_status == "completed"

    db = StateDB(str(temp_db_path))
    await db.open()
    try:
        row = await db.get_invocation(invocation_id)
    finally:
        await db.close()
    assert row["status"] == "completed"
    assert row["ended_at"] is not None


async def test_fallback_terminal_envelope_has_last_known_previous_status(
    temp_db_path: Path, tmp_path: Path
):
    """A failed finalize still emits a transition-shaped envelope, not an initial row."""
    from lionhub.state.lifecycle.callbacks import DEFAULT_TERMINAL_CALLBACKS

    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)
    emitted = []
    callback_name = f"test.fallback.{invocation_id}"
    DEFAULT_TERMINAL_CALLBACKS.register(
        callback_name,
        emitted.append,
        kinds=["invocation"],
        ids=[invocation_id],
    )

    try:
        with (
            patch(
                "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
                AsyncMock(return_value=env),
            ),
            patch(
                "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
                AsyncMock(return_value="ok result"),
            ),
            patch(
                "lionhub.serve.cli.orchestrate.flow._resolve_invocation_terminal_flow",
                AsyncMock(side_effect=RuntimeError("finalize failed")),
            ),
        ):
            await _run_flow("claude", "do the thing", invocation_id=invocation_id)
    finally:
        DEFAULT_TERMINAL_CALLBACKS.unregister(callback_name)

    assert len(emitted) == 1
    assert emitted[0].previous_status == "running"
    assert emitted[0].previous_status is not None


async def test_fallback_envelope_keeps_resolved_status_when_only_the_write_fails(
    temp_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The fallback envelope must distinguish "resolution never ran" from
    "resolution ran and only the write failed".

    `_resolve_invocation_terminal_flow` can downgrade a flow whose own
    execution finished clean to `completed_empty` (no child produced
    evidence). When resolution succeeds and only the subsequent status write
    raises, the resolved status/reason are known-good and must be what the
    envelope reports -- reporting the flow's own coarser `completed` instead
    would tell a `--notify` consumer the run succeeded on exactly the path
    where its outcome was already known to be empty.
    """
    from lionhub.state.lifecycle.callbacks import DEFAULT_TERMINAL_CALLBACKS
    from lionhub.state.reasons import RunReasons

    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)
    emitted = []
    callback_name = f"test.resolved.{invocation_id}"
    DEFAULT_TERMINAL_CALLBACKS.register(
        callback_name,
        emitted.append,
        kinds=["invocation"],
        ids=[invocation_id],
    )

    real_update_status = StateDB.update_status

    async def _fail_only_the_invocation_write(self, entity_type, entity_id, **kwargs):
        if entity_type == "invocation":
            raise RuntimeError("status write failed after resolution already succeeded")
        return await real_update_status(self, entity_type, entity_id, **kwargs)

    monkeypatch.setattr(StateDB, "update_status", _fail_only_the_invocation_write)

    try:
        with (
            patch(
                "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
                AsyncMock(return_value=env),
            ),
            patch(
                "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
                AsyncMock(return_value="ok result"),
            ),
            patch(
                "lionhub.serve.cli.orchestrate.flow._resolve_invocation_terminal_flow",
                AsyncMock(
                    return_value=(
                        "completed_empty",
                        RunReasons.COMPLETED_EMPTY_NO_EVIDENCE,
                        "Flow exited clean but produced no evidence.",
                        [],
                        {"child_statuses": ["completed_empty"]},
                    )
                ),
            ),
        ):
            result, terminal_status = await _run_flow(
                "claude", "do the thing", invocation_id=invocation_id
            )
    finally:
        DEFAULT_TERMINAL_CALLBACKS.unregister(callback_name)

    assert result == "ok result"
    assert terminal_status == "completed"

    assert len(emitted) == 1
    assert emitted[0].terminal_status == "completed_empty", (
        "fallback envelope discarded the already-resolved invocation status"
    )
    assert emitted[0].reason_code == RunReasons.COMPLETED_EMPTY_NO_EVIDENCE


async def test_fallback_envelope_reports_an_interrupted_flow_as_sigint_not_user_abort(
    temp_db_path: Path, tmp_path: Path
):
    """An interrupted flow is a SIGINT cancellation, and the fallback
    envelope must say so.

    `aborted` is the flow's terminal status for an interrupt; its cause is
    the SIGINT reason that a normal invocation finalization of the very same
    run records. Emitting a distinct user-abort reason here would make the
    cause a consumer sees depend on whether finalization happened to fail,
    for a run that was interrupted identically either way."""
    from lionhub.state.lifecycle.callbacks import DEFAULT_TERMINAL_CALLBACKS
    from lionhub.state.reasons import RunReasons

    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)
    emitted = []
    callback_name = f"test.sigint.{invocation_id}"
    DEFAULT_TERMINAL_CALLBACKS.register(
        callback_name,
        emitted.append,
        kinds=["invocation"],
        ids=[invocation_id],
    )

    try:
        with (
            patch(
                "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
                AsyncMock(return_value=env),
            ),
            patch(
                "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
                AsyncMock(side_effect=KeyboardInterrupt()),
            ),
            patch(
                "lionhub.serve.cli.orchestrate.flow._resolve_invocation_terminal_flow",
                AsyncMock(side_effect=RuntimeError("db hiccup during invocation finalize")),
            ),
            pytest.raises(KeyboardInterrupt),
        ):
            await _run_flow("claude", "do the thing", invocation_id=invocation_id)
    finally:
        DEFAULT_TERMINAL_CALLBACKS.unregister(callback_name)

    assert len(emitted) == 1
    assert emitted[0].terminal_status == "aborted"
    assert emitted[0].reason_code == RunReasons.CANCELLED_SIGINT, (
        "an interrupted flow was reported with a cause other than the SIGINT "
        "one a normal finalization of the same run records"
    )


async def test_run_flow_fires_hook_without_invocation_id(temp_db_path: Path, tmp_path: Path):
    """A `--notify` run with no --invocation scopes to the session id
    instead, and the payload's own invocation_id field stays null; no
    invocation-status DB write is attempted."""
    env = _make_env(tmp_path)
    out_file = tmp_path / "captured.json"

    with (
        patch(
            "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
            AsyncMock(return_value=env),
        ),
        patch(
            "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
            AsyncMock(return_value="ok result"),
        ),
    ):
        result, terminal_status = await _run_flow(
            "claude",
            "do the thing",
            invocation_id=None,
            notify=_capture_command(out_file),
        )

    assert result == "ok result"
    assert terminal_status == "completed"
    payload = json.loads(out_file.read_text())
    assert payload["invocation_id"] is None
    assert payload["status"] == "completed"
    assert payload["kind"] == "flow"


async def test_the_settings_notifier_of_a_cli_flow_carries_the_callers_value(
    temp_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """With only `notify.on_terminal` configured, the flow command's own wiring
    hands the caller's value to the settings notifier."""
    monkeypatch.setenv("HOME", str(tmp_path / "isolated_home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "isolated_home" / ".lionagi"))
    env = _make_env(tmp_path)
    out_file = tmp_path / "captured.jsonl"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _write_project_settings(
        repo_dir,
        {
            "enabled": True,
            "adapter": {
                "kind": "exec",
                "argv": [
                    sys.executable,
                    "-c",
                    "import sys\n"
                    "with open(sys.argv[1], 'a', encoding='utf-8') as output:\n"
                    "    output.write(sys.stdin.read() + '\\n')\n",
                    str(out_file),
                ],
            },
        },
    )

    from lionhub.state.lifecycle.callbacks import DEFAULT_TERMINAL_CALLBACKS
    from lionhub.state.lifecycle.notify_settings import register_settings_terminal_callback

    assert register_settings_terminal_callback(project_dir=str(repo_dir)) is True
    try:
        with (
            patch(
                "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
                AsyncMock(return_value=env),
            ),
            patch(
                "lionhub.serve.cli.orchestrate.flow._run_flow_inner",
                AsyncMock(return_value="ok"),
            ),
        ):
            await _run_flow(
                "claude", "do the thing", cwd=str(repo_dir), correlation_id="caller-settings"
            )
    finally:
        DEFAULT_TERMINAL_CALLBACKS.unregister("notify.settings.on_terminal")

    payloads = [json.loads(line) for line in out_file.read_text().splitlines()]
    assert payloads
    assert [payload["correlation_id"] for payload in payloads] == ["caller-settings"] * len(
        payloads
    )


def _checkpoint_from(config: dict) -> dict:
    return {
        "version": 3,
        "session_id": "prior-session",
        "prompt": "do the thing",
        "plan": [],
        "flow_context": {},
        "ops": {},
        "spawned": [],
        "config": config,
    }


async def _checkpointed_config(tmp_path: Path, **flags) -> dict:
    """The checkpoint config a first run of the flow hands off for writing."""
    inner = AsyncMock(return_value="ok")
    with (
        patch(
            "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
            AsyncMock(return_value=_make_env(tmp_path)),
        ),
        patch("lionhub.serve.cli.orchestrate.flow._run_flow_inner", inner),
    ):
        await _run_flow("claude", "do the thing", no_mcp_config=True, **flags)
    return dict(inner.call_args.kwargs["checkpoint_config"])


async def _resumed_notice(tmp_path: Path, checkpoint: dict, name: str, **flags) -> dict:
    """Resume the checkpoint through the real `_run_flow` and read its `--notify` payload."""
    from lionhub.serve.cli.orchestrate import flow as flow_module

    out_file = tmp_path / f"{name}.json"
    with (
        patch.object(
            flow_module,
            "resolve_checkpoint_target",
            AsyncMock(return_value=(SimpleNamespace(run_id="earlier-run"), checkpoint)),
        ),
        patch.object(
            flow_module, "setup_orchestration", AsyncMock(return_value=_make_env(tmp_path))
        ),
        patch.object(flow_module, "_run_flow_inner", AsyncMock(return_value="ok")),
    ):
        _result, terminal_status = await flow_module._resume_flow(
            "run-test-1", notify=_capture_command(out_file), **flags
        )
    assert terminal_status == "completed"
    return json.loads(out_file.read_text())


async def test_a_resumed_flow_keeps_the_correlation_id_it_started_with(
    temp_db_path: Path, tmp_path: Path
):
    config = await _checkpointed_config(tmp_path, correlation_id="caller-7")
    assert config["correlation_id"] == "caller-7"

    notice = await _resumed_notice(tmp_path, _checkpoint_from(config), "kept")

    assert notice["correlation_id"] == "caller-7"


async def test_a_correlation_id_passed_on_resume_replaces_the_checkpointed_one(
    temp_db_path: Path, tmp_path: Path
):
    config = await _checkpointed_config(tmp_path, correlation_id="caller-7")

    notice = await _resumed_notice(
        tmp_path, _checkpoint_from(config), "replaced", correlation_id="caller-8"
    )

    assert notice["correlation_id"] == "caller-8"


async def test_a_resumed_flow_without_a_correlation_id_still_sends_null(
    temp_db_path: Path, tmp_path: Path
):
    config = await _checkpointed_config(tmp_path)
    assert config["correlation_id"] is None

    notice = await _resumed_notice(tmp_path, _checkpoint_from(config), "absent")

    assert notice["correlation_id"] is None


@pytest.mark.parametrize("recorded", ["", "c" * 201, 7], ids=["empty", "too-long", "not-a-string"])
async def test_a_resume_refuses_a_checkpointed_correlation_id_the_flag_would_refuse(
    tmp_path: Path, recorded
):
    from lionhub.orchestration.flow.checkpoint import FlowResumeError
    from lionhub.serve.cli.orchestrate import flow as flow_module

    checkpoint = _checkpoint_from({"no_mcp_config": True, "correlation_id": recorded})
    resumed = AsyncMock(return_value=("ok", "completed"))
    with (
        patch.object(
            flow_module,
            "resolve_checkpoint_target",
            AsyncMock(return_value=(SimpleNamespace(), checkpoint)),
        ),
        patch.object(flow_module, "_run_flow", resumed),
    ):
        with pytest.raises(FlowResumeError, match="--correlation-id"):
            await flow_module._resume_flow("run-test-1")
        await flow_module._resume_flow("run-test-1", correlation_id="caller-9")

    resumed.assert_awaited_once()
    assert resumed.call_args.kwargs["correlation_id"] == "caller-9"


async def test_flow_finalize_after_kill_keeps_the_kill_outcome(
    temp_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """A kill records the invocation's outcome first; the flow's later
    finalize must not replace that reason or its end time.

    Both writes land on ``cancelled``, so the flow's is a same-status write:
    with the guard removed it takes that write, appending a second cancelled
    ``status_transitions`` row and reporting nothing. The guard refuses it
    before the write, so the history keeps the kill's one row and the refusal
    is logged. The stored reason and end time stand either way.
    """
    monkeypatch.setattr(
        "lionagi.ln._proc.current_pid_markers",
        lambda: {"pid": 1234, "process_identity_mode": "local"},
    )
    env = _make_env(tmp_path)
    invocation_id = str(uuid4())
    await _make_invocation(temp_db_path, invocation_id)

    db = StateDB(str(temp_db_path))
    await db.open()
    try:
        await db.update_status(
            "invocation",
            invocation_id,
            new_status="cancelled",
            reason_code=RunReasons.CANCELLED_MANUAL_KILL,
            reason_summary="Manually cancelled via `li kill`.",
            source="admin",
            actor="user",
            expected_statuses={"running"},
            extra_fields={"ended_at": 200.0},
        )
    finally:
        await db.close()

    async def cancelled(*_a, **_k):
        raise asyncio.CancelledError

    with (
        patch(
            "lionhub.serve.cli.orchestrate.flow.setup_orchestration",
            AsyncMock(return_value=env),
        ),
        patch("lionhub.serve.cli.orchestrate.flow._run_flow_inner", cancelled),
        caplog.at_level(logging.INFO, logger="lionagi.cli.orchestrate.flow"),
        pytest.raises(asyncio.CancelledError),
    ):
        await _run_flow("claude", "do the thing", invocation_id=invocation_id)

    db = StateDB(str(temp_db_path))
    await db.open()
    try:
        row = await db.get_invocation(invocation_id)
        transitions = await db.fetch_all(
            "SELECT status FROM status_transitions WHERE entity_id = ? "
            "AND previous_status IS NOT NULL",
            (invocation_id,),
        )
    finally:
        await db.close()
    assert row["status"] == "cancelled"
    assert row["status_reason_code"] == RunReasons.CANCELLED_MANUAL_KILL
    assert row["status_reason_summary"] == "Manually cancelled via `li kill`."
    assert row["ended_at"] == 200.0
    # The refused write is reported, not silently dropped.
    assert f"Refused terminal write for invocation {invocation_id}" in caplog.text
    # Only the kill's own transition exists: the flow's refused write appended
    # nothing, so the history has one cancelled row and not two.
    assert transitions == [{"status": "cancelled"}]
