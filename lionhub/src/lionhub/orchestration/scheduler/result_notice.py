# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The notices a GitHub schedule with ``notify`` sends: one once a head's result file is written,
and, with ``result_within``, one alert when a head goes that long without a completed result.

The notice goes through the delivery command the rest of lionagi's terminal notices use: the
schedule's own ``notify_command`` when it has one, else the ``notify.on_terminal`` setting. The
command is run by argv, never through a shell, with ``{target}``, ``{run_id}`` and ``{status}``
substituted into its arguments and the notice's fields offered as JSON on standard input. Every
way the notice can fail to go out comes back as a reason, so a caller can record it: a target
that may not reach the command, no command configured, a command that cannot be used, one that
failed to start, ran past its time or exited non-zero.
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from typing import Any

from lionhub.orchestration.schedule.validation import is_valid_notify_target
from lionhub.orchestration.scheduler.result_file import ResultTarget
from lionhub.state.lifecycle.callbacks import Correlation, EntityRef, RunTerminalEnvelope
from lionhub.state.lifecycle.notify_settings import (
    ResolvedNotifyHandler,
    build_handler,
    resolve_notify_config,
)

__all__ = (
    "MISSING_RESULT_STATUS",
    "NoticeOutcome",
    "NoticeRoute",
    "resolve_delivery_command",
    "send_missing_result_alert",
    "send_result_notice",
)

# The status a missing-result alert carries in place of a run's, in ``{status}`` and the payload.
MISSING_RESULT_STATUS = "result_missing"

# One pass over each argument, so a value that itself holds placeholder text is never expanded.
_PLACEHOLDER = re.compile(r"\{(target|run_id|status)\}")


@dataclass(frozen=True, slots=True)
class NoticeRoute:
    """Where one fire's notice goes and which delivery command carries it.

    *target* is the schedule's ``github_filter.notify``; *notify_command* is the schedule's own
    command, and *project_dir* the directory whose settings are read when it has none.
    """

    target: str
    notify_command: Any = None
    project_dir: str | None = None


@dataclass(frozen=True, slots=True)
class NoticeOutcome:
    """Whether a notice went out, and why not when it did not."""

    delivered: bool
    reason: str | None = None
    exit_code: int | None = None


def resolve_delivery_command(
    notify_command: Any, *, project_dir: str | None
) -> tuple[tuple[str, ...] | None, str | None]:
    """The delivery argv, or None and the reason there is none.

    The schedule's *notify_command* wins when it is set; otherwise ``notify.on_terminal`` is
    read from the settings for *project_dir*. Unlike a terminal notice, which stays silent when
    nothing is configured, a schedule that names a ``notify`` target asked for this notice, so
    an absent command is a reason too (``no_delivery_command``). Never raises.
    """
    try:
        if notify_command:
            resolution = resolve_notify_config(override=notify_command)
        else:
            resolution = resolve_notify_config(project_dir=project_dir)
    except Exception as exc:  # noqa: BLE001 -- a settings problem is a reason, never a crash
        return None, f"notify_settings_unreadable:{type(exc).__name__}"
    if resolution.reason is not None:
        return None, resolution.reason
    if resolution.handler is None:
        return None, "no_delivery_command"
    if resolution.handler.argv is None:
        return None, "configured_notifier_has_no_delivery_command"
    return resolution.handler.argv, None


async def send_result_notice(
    target: str,
    result: ResultTarget,
    *,
    run_id: str,
    status: str,
    ended_at: float,
    notify_command: Any = None,
    project_dir: str | None = None,
) -> NoticeOutcome:
    """Tell *target* that run *run_id* on *result*'s head ended with *status*.

    The JSON on standard input carries ``repo``, ``pr``, ``head``, ``run_id``, ``status``,
    ``result_path`` and ``target``. The command's own standard error is not kept: it is free
    text that can hold anything the command read. Never raises except on cancellation.
    """
    payload = {
        "repo": result.repo,
        "pr": result.pr_number,
        "head": result.head_sha,
        "run_id": run_id,
        "status": status,
        "result_path": str(result.path),
        "target": target,
    }
    return await _deliver(
        payload,
        target=target,
        run_id=run_id,
        status=status,
        occurred_at=ended_at,
        notify_command=notify_command,
        project_dir=project_dir,
    )


async def send_missing_result_alert(
    target: str,
    result: ResultTarget,
    *,
    case: str,
    first_seen_at: float,
    result_within: float,
    alerted_at: float,
    notify_command: Any = None,
    project_dir: str | None = None,
) -> NoticeOutcome:
    """Tell *target* that *result*'s head has gone *result_within* seconds without a completed
    result.

    *case* is ``none`` when the head has no result file and ``failed`` when its file names a
    status other than ``completed``. The delivery command is the one a result notice uses, with
    ``{status}`` replaced by :data:`MISSING_RESULT_STATUS` and ``{run_id}`` by an empty string,
    since no run is named. The JSON on standard input carries ``repo``, ``pr``, ``head``,
    ``status``, ``case``, ``first_seen_at``, ``result_within_seconds``, ``result_path`` and
    ``target``. Never raises except on cancellation.
    """
    payload = {
        "repo": result.repo,
        "pr": result.pr_number,
        "head": result.head_sha,
        "status": MISSING_RESULT_STATUS,
        "case": case,
        "first_seen_at": first_seen_at,
        "result_within_seconds": result_within,
        "result_path": str(result.path),
        "target": target,
    }
    return await _deliver(
        payload,
        target=target,
        run_id="",
        status=MISSING_RESULT_STATUS,
        occurred_at=alerted_at,
        notify_command=notify_command,
        project_dir=project_dir,
    )


async def _deliver(
    payload: dict[str, Any],
    *,
    target: str,
    run_id: str,
    status: str,
    occurred_at: float,
    notify_command: Any,
    project_dir: str | None,
) -> NoticeOutcome:
    """Run the delivery command once with *payload* on standard input; every failure a reason.

    *target* is checked again here, as the schedule's own was when it was saved, because a
    stored schedule can predate that check or be written around it: a target the check refuses
    is never substituted into the command (``notify_target_refused``).
    """
    if not is_valid_notify_target(target):
        return NoticeOutcome(delivered=False, reason="notify_target_refused")
    argv, reason = resolve_delivery_command(notify_command, project_dir=project_dir)
    if argv is None:
        return NoticeOutcome(delivered=False, reason=reason)

    fields = {"target": target, "run_id": run_id, "status": status}
    outcome: dict[str, Any] = {}

    def _recorded(*, ok: bool, exit_code: int | None, stderr_text: str | None) -> None:
        # The callback contract hands over the command's standard error; a notice keeps none.
        if ok:
            outcome.update(delivered=True, exit_code=exit_code, reason=None)
        elif exit_code is None:
            outcome.update(delivered=False, exit_code=None, reason="delivery_command_failed")
        else:
            outcome.update(
                delivered=False,
                exit_code=exit_code,
                reason=f"delivery_command_exited_{exit_code}",
            )

    def _timed_out() -> None:
        outcome.update(delivered=False, reason="delivery_command_timed_out")

    def _failed(why: str) -> None:
        outcome.update(delivered=False, reason=why)

    def _argv(static: tuple[str, ...], _envelope: RunTerminalEnvelope) -> list[str]:
        return [_PLACEHOLDER.sub(lambda m: fields[m.group(1)], token) for token in static]

    handler = build_handler(
        ResolvedNotifyHandler(argv=argv),
        payload_fn=lambda _envelope: payload,
        argv_fn=_argv,
        outcome_fn=_recorded,
        on_timeout=_timed_out,
        on_exec_failure=_failed,
        on_build_failure=_failed,
    )
    if handler is None:
        return NoticeOutcome(
            delivered=False, reason=outcome.get("reason") or "delivery_unbuildable"
        )
    envelope = RunTerminalEnvelope(
        event_id=uuid.uuid4().hex,
        # An alert names no run, so its envelope names the pull request head it is about.
        entity=(
            EntityRef(kind="schedule_run", id=run_id)
            if run_id
            else EntityRef(
                kind="pull_request_head",
                id=f"{payload['repo']}#{payload['pr']}@{payload['head']}",
            )
        ),
        previous_status="running",
        terminal_status=status,
        reason_code="result_notice",
        occurred_at=occurred_at or time.time(),
        correlation=Correlation(schedule_run_id=run_id or None),
    )
    try:
        await handler(envelope)
    except Exception as exc:  # noqa: BLE001 -- a notice failure is a reason, never a crash
        return NoticeOutcome(delivered=False, reason=f"delivery_failed:{type(exc).__name__}")
    if not outcome:
        return NoticeOutcome(delivered=False, reason="delivery_outcome_unknown")
    return NoticeOutcome(
        delivered=outcome["delivered"],
        reason=outcome.get("reason"),
        exit_code=outcome.get("exit_code"),
    )
