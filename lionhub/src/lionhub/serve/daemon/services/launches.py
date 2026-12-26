# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Launch service — backs POST /api/launches."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

from fastapi import HTTPException, Request
from pydantic import BaseModel
from starlette.responses import StreamingResponse

from lionagi.ln import short_id
from lionhub.orchestration.engine_definitions import resolve_engine_export_dir
from lionhub.orchestration.schedule.action_validation import (
    _ENGINE_OPT_VALUE_RE,
    _validate_engine_options,
)
from lionhub.orchestration.schedule.execution_root import _is_usable_execution_root
from lionhub.orchestration.schedule.validation import PassEnvField, normalize_pass_env
from lionhub.orchestration.scheduler import settings as config
from lionhub.orchestration.scheduler.command_credentials import credential_entries
from lionhub.orchestration.scheduler.subprocess import (
    GroupEnd,
    _run_to_end,
    build_argv,
    resolve_li_executable,
)
from lionhub.serve.daemon import leg_files, leg_host
from lionhub.serve.daemon.routes import studio_route
from lionhub.serve.daemon.services import engine_lookup
from lionhub.serve.daemon.services.engine_lookup import is_registered_engine_kind
from lionhub.state.db import StateDB

from ..services.schedules import (
    _svc_validate_action_model,
    _svc_validate_extra_args,
    _svc_validate_identifier,
    _svc_validate_prompt,
)

_log = logging.getLogger("lionagi.studio.services.launches")

_LAUNCH_VALID_KINDS = frozenset(
    {"agent", "flow", "fanout", "play", "flow_yaml", "engine", "command"}
)

_detached_tasks: set[asyncio.Task] = set()
_user_cancelled: set[str] = set()

_launch_semaphore: asyncio.Semaphore | None = None


class TooManyLaunchesError(Exception):
    """Raised when the in-flight launch count reaches the configured cap."""


class LiExecutableUnavailableError(RuntimeError):
    """The daemon cannot resolve the installed ``li`` console script."""


def _get_semaphore() -> asyncio.Semaphore:
    """Return (creating on first call) the module-level admission semaphore."""
    global _launch_semaphore  # noqa: PLW0603
    if _launch_semaphore is None:
        cap = leg_host.max_launches() if leg_host.enabled() else config.MAX_LAUNCHES
        _launch_semaphore = asyncio.Semaphore(cap)
    return _launch_semaphore


def _validate_action_cwd(cwd: object) -> None:
    """Refuse a working directory that is not an existing absolute directory on this host.

    The rule is the one a schedule's ``action_cwd`` is held to. A launch that names a
    directory runs there or not at all: there is no fallback to the daemon's own.
    """
    if cwd is None:
        return
    if not isinstance(cwd, str) or "\x00" in cwd or not _is_usable_execution_root(cwd):
        raise ValueError(
            f"action_cwd {cwd!r} is not usable: it must be an existing absolute directory "
            "on the Studio daemon's host"
        )


def _validate_request(data: dict[str, Any]) -> leg_host.LegLaunch | None:
    """Validate the request and return the resolved leg when running on a leg host."""
    leg = None
    if leg_host.enabled():
        leg = leg_host.validate_launch(data)
    elif any(
        data.get(field)
        for field in (
            "action_repo",
            "action_head",
            "action_account",
            "action_inputs",
            "action_outputs",
        )
    ):
        raise ValueError(
            "action_repo, action_head, action_account, action_inputs and action_outputs are "
            "served only by a Studio daemon in leg-host mode"
        )
    kind = data.get("action_kind") or ""
    if kind not in _LAUNCH_VALID_KINDS:
        raise ValueError(
            f"action_kind {kind!r} is not supported for on-demand launches. "
            f"Valid kinds: {sorted(_LAUNCH_VALID_KINDS)}"
        )
    _svc_validate_action_model(data.get("action_model"))
    _svc_validate_prompt(data.get("action_prompt"))
    _svc_validate_identifier(data.get("action_agent"), "action_agent")
    _svc_validate_identifier(data.get("action_project"), "action_project")
    _svc_validate_identifier(data.get("action_playbook"), "action_playbook")
    _validate_action_cwd(data.get("action_cwd"))
    _svc_validate_extra_args(data.get("action_extra_args"))
    if data.get("action_playbook_args") is not None and data["action_playbook_args"] != {}:
        from lionhub.orchestration.schedule.action_validation import _validate_playbook_args

        _validate_playbook_args(
            data["action_playbook_args"],
            prompt=data.get("action_prompt") if kind == "play" else None,
        )
        if kind != "play":
            raise ValueError("action_playbook_args is only valid for play launches")
    if kind == "engine":
        if not (data.get("action_engine_def") or "").strip():
            raise ValueError(
                "action_engine_def (an engine definition id or name) is required "
                "for engine launches"
            )
        if not (data.get("action_prompt") or "").strip():
            raise ValueError("action_prompt (the engine spec) is required for engine launches")
        _svc_validate_identifier(data.get("action_engine_def"), "action_engine_def")
    if kind == "flow_yaml" and not (data.get("action_flow_yaml") or "").strip():
        raise ValueError(
            "action_flow_yaml (the inline flow spec) is required for flow_yaml launches"
        )
    if kind == "command":
        from lionhub.orchestration.schedule.action_validation import (
            _validate_action_command,
            _validate_command_allowlisted,
        )

        command = data.get("action_command") or ""
        if not command.strip():
            raise ValueError("action_command is required for command launches")
        _validate_action_command(command)
        _validate_command_allowlisted(command)
        command_args = data.get("action_command_args")
        if command_args is not None and not isinstance(command_args, list):
            raise ValueError("action_command_args must be a list of strings")
    normalize_pass_env(data.get("action_pass_env"), "action_pass_env", action_kind=kind)
    return leg


async def launch(data: dict[str, Any]) -> dict[str, Any]:
    """Validate *data*, record an invocation, spawn a detached process, return identifiers.

    Raises TooManyLaunchesError at the in-flight cap; session IDs appear in the DB
    only after the process starts.
    """
    leg = _validate_request(data)

    schedule_dict: dict[str, Any] = {
        "action_kind": data["action_kind"],
        "action_model": data.get("action_model") or "",
        "action_prompt": data.get("action_prompt"),
        "action_agent": data.get("action_agent"),
        "action_playbook": data.get("action_playbook"),
        "action_playbook_args": data.get("action_playbook_args"),
        "action_project": data.get("action_project"),
        "action_extra_args": data.get("action_extra_args") or [],
        "action_flow_yaml": data.get("action_flow_yaml"),
        "action_command": data.get("action_command"),
        "action_command_args": data.get("action_command_args") or [],
        "action_pass_env": data.get("action_pass_env"),
    }
    cwd = data.get("action_cwd")
    metadata = {"cwd": cwd} if cwd else {}
    if data["action_kind"] == "engine":
        defn = await _resolve_engine_def(data["action_engine_def"])
        if not is_registered_engine_kind(defn.get("kind")):
            raise ValueError("Engine preset kind is not registered")
        # The saved definition supplies engine kind/model/flags; the request
        # supplies the spec prompt and may override the model.
        # A legacy definition found by name can predate a usable text ID.
        if isinstance(def_id := defn.get("id"), str):
            metadata["engine_preset_id"] = def_id
        schedule_dict["action_agent"] = defn["kind"]
        if not schedule_dict["action_model"]:
            schedule_dict["action_model"] = defn.get("model") or ""
        opts: dict[str, Any] = dict(defn.get("options") or {})
        for k in ("max_depth", "max_agents"):
            if defn.get(k) is not None:
                opts[k] = defn[k]
        if isinstance(export_dir := opts.get("export_dir"), str) and export_dir:
            # Saving a preset and compiling a workflow resolve export_dir inside the
            # export root; a launch writes to that same directory and refuses a stored
            # value that would leave it. A bad stored value is named as the option first.
            _validate_engine_options({"export_dir": export_dir})
            resolved = resolve_engine_export_dir(export_dir)
            # The engine receives the absolute path, so the root's own path has to pass the
            # option rule too; when it does not, the root is the cause, not the preset.
            if not _ENGINE_OPT_VALUE_RE.fullmatch(resolved):
                raise ValueError(
                    "The Studio engine export root has characters an engine option cannot "
                    "carry; set LIONAGI_STUDIO_ENGINE_EXPORT_ROOT to a directory whose path "
                    "uses only letters, digits, spaces and _ . / : @ - + ="
                )
            opts["export_dir"] = resolved
        schedule_dict["action_engine_options"] = opts
    if data["action_kind"] == "command":
        # Allow-listed command actions execute their own binary directly.
        argv, tmp_path = build_argv(schedule_dict, {})
    else:
        executable_prefix, resolve_error = resolve_li_executable()
        if executable_prefix is None:
            raise LiExecutableUnavailableError(
                "The Studio daemon could not resolve the installed `li` executable"
                + (f": {resolve_error}" if resolve_error else "")
            )
        argv, tmp_path = build_argv(
            schedule_dict,
            {},
            executable_prefix=executable_prefix,
        )
        if data["action_kind"] == "play" and "_playbook_version" in data:
            argv.append(f"--playbook.version={data['_playbook_version']}")

    digests = [item.sha256 for item in leg.inputs] if leg is not None else []
    # Pinned before anything awaits, so no sweep can remove an input between the check that
    # it is stored and its placement; the launched task releases the pins when it ends.
    pins = leg_files.pin_blobs(digests)
    try:
        if leg is not None:
            # The leg reaches no MCP server: none is configured on a leg host, and this
            # turns off the search for one from the worktree upward.
            metadata = {"repo": leg.repo.name, "head": leg.head}
            if leg.inputs:
                metadata["inputs"] = _input_refs(leg)
            if leg.outputs:
                metadata["outputs"] = list(leg.outputs)
            flags = ["--no-mcp-config"]
            if leg.account is not None:
                metadata["account"] = leg.account
                flags += ["--account", leg.account]
            separator = argv.index("--")
            argv[separator:separator] = flags
            # A worktree a crash or restart left behind goes before another is made.
            await leg_host.sweep_worktrees(leg.repo, live=_live_invocation_ids())
            leg_files.sweep_blobs_if_due()
        prompt = data.get("action_prompt")
        if prompt is None or (not prompt and data["action_kind"] != "play"):
            prompt = data.get("action_playbook")
        inv_id = await launch_detached_argv(
            argv,
            skill=f"launch:{data['action_kind']}",
            plugin="studio_launch",
            prompt=prompt,
            tmp_path=tmp_path,
            action_kind=data["action_kind"],
            node_metadata=metadata or None,
            cwd=cwd,
            leg=leg,
            pins=pins,
            evidence_refs=credential_entries(
                f"Launched command {data.get('action_command')!r}", schedule_dict
            ),
        )
    except BaseException:
        # Releasing is done once whichever path comes first, so this cannot undo a pin the
        # launched task already released, nor one another launch holds.
        pins.release()
        raise

    response = {"invocation_id": inv_id, "action_kind": data["action_kind"]}
    if leg is not None:
        response["action_head"] = leg.head
        if leg.account is not None:
            # Echoed so a caller can tell a host that ran the account from one that dropped
            # the field and ran the role's own.
            response["action_account"] = leg.account
        if leg.inputs:
            response["action_inputs"] = _input_refs(leg)
        if leg.outputs:
            response["action_outputs"] = list(leg.outputs)
    return response


def _input_refs(leg: leg_host.LegLaunch) -> list[dict[str, str]]:
    return [{"path": item.path, "sha256": item.sha256} for item in leg.inputs]


def _with_action_kind(
    node_metadata: dict[str, Any] | None, action_kind: str | None
) -> dict[str, Any] | None:
    """Fold *action_kind* into *node_metadata* without disturbing its other keys.

    The kind was passed to the spawn path and dropped before the row was
    written, so the stored invocation could not say what it had launched.
    """
    if action_kind is None:
        return node_metadata
    return {**(node_metadata or {}), "action_kind": action_kind}


async def launch_detached_argv(
    argv: list[str],
    *,
    skill: str,
    plugin: str,
    prompt: str | None,
    tmp_path: str | None = None,
    action_kind: str | None = None,
    node_metadata: dict[str, Any] | None = None,
    cwd: str | None = None,
    leg: leg_host.LegLaunch | None = None,
    pins: leg_files.BlobPins | None = None,
    evidence_refs: list[dict[str, Any]] | None = None,
) -> str:
    """Record and supervise one already-validated argv launch.

    Callers own argv construction and validation, including *cwd*, the directory
    the process starts in (``None`` inherits the daemon's own). This helper owns
    the shared launch admission cap, canonical invocation row, detached task
    retention, cancellation lookup, and terminal status update. *pins*, if given,
    are released when the launched task ends. *evidence_refs* go on the new row.
    """
    if not argv or any(not isinstance(token, str) or "\x00" in token for token in argv):
        raise ValueError("argv must be a non-empty list of NUL-free string tokens")

    leg_host._check_hold_lock()
    sem = _get_semaphore()
    if sem.locked():
        raise TooManyLaunchesError(
            f"Maximum concurrent launches ({config.MAX_LAUNCHES}) reached. "
            "Retry when an existing launch completes."
        )
    await sem.acquire()

    inv_id = short_id(12)
    now = time.time()

    try:
        async with StateDB() as db:
            await db.create_invocation(
                {
                    "id": inv_id,
                    "skill": skill,
                    "plugin": plugin,
                    "prompt": prompt,
                    "started_at": now,
                    "status": "running",
                    "node_metadata": _with_action_kind(node_metadata, action_kind),
                    "status_evidence_refs": evidence_refs,
                }
            )

        task = asyncio.create_task(
            _spawn_detached(
                argv, inv_id, tmp_path=tmp_path, action_kind=action_kind, cwd=cwd, leg=leg
            ),
            name=f"launch-{inv_id}",
        )
    except BaseException:
        sem.release()
        raise

    task.add_done_callback(lambda _t: sem.release())
    if pins is not None:
        # The pins launch() took for this leg's inputs end with the leg.
        task.add_done_callback(lambda _t: pins.release())
    _detached_tasks.add(task)
    task.add_done_callback(_detached_tasks.discard)
    return inv_id


async def _resolve_engine_def(ref: str) -> dict[str, Any]:
    """Resolve *ref* (engine definition id, then name) or raise ValueError."""
    defn = await engine_lookup.get_engine_def(ref)
    if defn is None:
        defn = await engine_lookup.get_engine_def_by_name(ref)
    if defn is None:
        raise ValueError(f"Engine definition {ref!r} not found")
    return defn


async def shutdown_launches() -> None:
    """Cancel all in-flight launch tasks on shutdown; each task writes a terminal DB row before re-raising."""
    tasks = [t for t in list(_detached_tasks) if not t.done()]
    if not tasks:
        return
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


_MAX_FAILURE_REASON_CHARS = 4000


def _failure_reason_summary(status: str, output_tail: str) -> str:
    """Prefer the subprocess's own diagnostic tail over a generic message.

    A failed detached launch (e.g. a checkpoint resume refused for a
    concrete reason) names that reason in its own output; discarding it
    here would surface as an unexplained "Detached launch failed." Kept
    short and tail-truncated — this lands in a DB column meant for a
    summary, not a full traceback.
    """
    if status != "failed" or not output_tail.strip():
        return f"Detached launch {status}."
    tail = output_tail.strip()
    if len(tail) > _MAX_FAILURE_REASON_CHARS:
        tail = tail[-_MAX_FAILURE_REASON_CHARS:]
    return tail


async def _remove_leg_worktree(leg: leg_host.LegLaunch | None, inv_id: str) -> None:
    """Remove a leg's worktree; a cancel waits for the removal to end, so it is never half done."""
    if leg is None:
        return

    async def _remove() -> None:
        try:
            if not await leg_host.remove_worktree(leg.repo, inv_id):
                _log.warning("Leg worktree for invocation %s was not removed", inv_id)
        except Exception:
            _log.exception("Removing the leg worktree for invocation %s failed", inv_id)

    await _run_to_end(_remove())


def _collect_and_record(
    leg: leg_host.LegLaunch, inv_id: str, worktree: Path | None, group_end: GroupEnd
) -> None:
    try:
        if worktree is None or not group_end.spawned:
            outputs = [{"path": path, "error": "not_run"} for path in leg.outputs]
        else:
            outputs = leg_files.collect_outputs(worktree, leg.outputs, group_gone=group_end.gone)
        leg_host.write_outputs(inv_id, outputs)
    except Exception:
        _log.exception("Keeping the outputs of invocation %s failed", inv_id)


async def _collect_leg_outputs(
    leg: leg_host.LegLaunch | None,
    inv_id: str,
    worktree: Path | None,
    group_end: GroupEnd | None,
) -> None:
    """Keep the files a leg named as outputs and record them, before its worktree goes.

    Collection and the record are one step in a worker thread, and a cancel waits for that step
    to end: it cannot leave files kept and no record naming them, nor let the worktree be removed
    while the files are still being read.
    """
    if leg is None or not leg.outputs or group_end is None:
        return
    try:
        await _run_to_end(asyncio.to_thread(_collect_and_record, leg, inv_id, worktree, group_end))
    except Exception:
        _log.exception("Keeping the outputs of invocation %s failed", inv_id)


async def _write_exit(inv_id: str, status: str, reason: str, output_tail: str) -> None:
    """Move a launch's row from running to the terminal *status* it ended with."""
    try:
        async with StateDB() as db:
            exit_written = await db.update_status(
                "invocation",
                inv_id,
                new_status=status,
                reason_code=reason,
                reason_summary=(
                    output_tail
                    if status == "timed_out"
                    else _failure_reason_summary(status, output_tail)
                ),
                evidence_refs=[],
                source="executor",
                actor=inv_id,
                metadata={},
                expected_statuses={"running"},
                extra_fields={"ended_at": time.time()},
            )
            if not exit_written:
                stored = await db.get_invocation(inv_id)
                _log.info(
                    "Refused exit write for launch invocation %s: stored status %s refused %s.",
                    inv_id,
                    (stored or {}).get("status"),
                    status,
                )
    except Exception:
        _log.exception("Failed to update invocation %s after detached launch", inv_id)


def _live_invocation_ids() -> set[str]:
    """The invocation ids of launches still running in this process."""
    return {t.get_name().removeprefix("launch-") for t in _detached_tasks if not t.done()}


async def _spawn_detached(
    argv: list[str],
    inv_id: str,
    *,
    tmp_path: str | None,
    action_kind: str | None = None,
    cwd: str | None = None,
    leg: leg_host.LegLaunch | None = None,
) -> None:
    """Spawn the process and update the invocation row when it exits.

    A leg-host launch (*leg*) first gets a worktree at its head, runs there with the
    leg's allow-listed environment, keeps its standard output as the result, and has the
    worktree removed on every way out, cancellation included. A leg that names outputs
    has them kept first, on every way out too, read only once its process group is
    confirmed gone.
    """
    from lionhub.orchestration.scheduler.subprocess import (
        SubprocessDeadlineExceededError,
        spawn_and_wait,
    )
    from lionhub.state.reasons import RunReasons

    output_tail = ""
    worktree: Path | None = None
    group_end = GroupEnd() if leg is not None and leg.outputs else None
    try:
        if leg is not None:
            worktree = await leg_host.make_worktree(leg, inv_id)
            # Placed before the configuration check, so that check sees the placed files.
            await asyncio.to_thread(leg_files.place_inputs, worktree, leg.inputs)
            refusal = leg_host.worktree_refusal(worktree)
            if refusal is not None:
                raise leg_host.LegSetupError(refusal)
            exit_code, output_tail = await spawn_and_wait(
                argv,
                inv_id,
                tmp_path=tmp_path,
                cwd=str(worktree),
                action_kind=action_kind,
                env=leg_host.leg_env(os.environ),
                stdout_sink=lambda out, total: leg_host.write_result(inv_id, out, total=total),
                stdout_sink_bytes=leg_host.RESULT_CAP_BYTES,
                group_end=group_end,
            )
        else:
            exit_code, output_tail = await spawn_and_wait(
                argv, inv_id, tmp_path=tmp_path, cwd=cwd, action_kind=action_kind
            )
        if exit_code == 0:
            status, reason = "completed", RunReasons.COMPLETED_OK
        else:
            status, reason = "failed", RunReasons.FAILED_EXIT_NONZERO
    except asyncio.CancelledError:
        # Outputs are kept and the worktree removed before the row reads cancelled, in the order
        # of every other way out, so a caller that reads the terminal status reads the outputs'
        # record with it.
        with contextlib.suppress(asyncio.CancelledError):
            await _collect_leg_outputs(leg, inv_id, worktree, group_end)
        with contextlib.suppress(asyncio.CancelledError):
            await _remove_leg_worktree(leg, inv_id)
        # Write a terminal row before propagating; distinguish user vs shutdown.
        is_user = inv_id in _user_cancelled
        _user_cancelled.discard(inv_id)
        reason_summary = (
            "Launch cancelled by user." if is_user else "Launch cancelled by server shutdown."
        )
        try:
            async with StateDB() as db:
                # ended_at rides in extra_fields so it lands in the same
                # atomic transition as the status write -- a separate prior
                # update_invocation() call could persist ended_at on a row
                # this status write then fails or loses the race to update.
                cancelled_written = await db.update_status(
                    "invocation",
                    inv_id,
                    new_status="cancelled",
                    reason_code=RunReasons.CANCELLED_SYSTEM,
                    reason_summary=reason_summary,
                    evidence_refs=[],
                    source="executor",
                    actor=inv_id,
                    metadata={},
                    expected_statuses={"running"},
                    extra_fields={"ended_at": time.time()},
                )
                if not cancelled_written:
                    stored = await db.get_invocation(inv_id)
                    _log.info(
                        "Refused cancellation write for launch invocation %s: stored status "
                        "%s refused %s.",
                        inv_id,
                        (stored or {}).get("status"),
                        "cancelled",
                    )
        except Exception:
            _log.exception(
                "Failed to record cancellation for launch invocation %s",
                inv_id,
            )
        raise
    except SubprocessDeadlineExceededError as exc:
        status, reason = "timed_out", RunReasons.TIMED_OUT_DEADLINE
        output_tail = str(exc)
    except (leg_host.LegSetupError, leg_files.LegFileError) as exc:
        status, reason = "failed", RunReasons.FAILED_EXCEPTION
        output_tail = str(exc)
    except Exception:
        _log.exception("Detached launch failed for invocation %s", inv_id)
        status, reason = "failed", RunReasons.FAILED_EXCEPTION

    # The leg's process has ended, so the status set above is the one it earned: its exit code,
    # its deadline or its setup failure. A cancel that lands from here on finds nothing left to
    # stop and does not change that status. Each step below runs to its end, the row is written
    # terminal, and only then is the cancel raised again.
    tail_cancel: asyncio.CancelledError | None = None
    try:
        await _collect_leg_outputs(leg, inv_id, worktree, group_end)
    except asyncio.CancelledError as exc:
        tail_cancel = exc
    try:
        await _remove_leg_worktree(leg, inv_id)
    except asyncio.CancelledError as exc:
        tail_cancel = tail_cancel or exc
    try:
        await _run_to_end(_write_exit(inv_id, status, reason, output_tail))
    except asyncio.CancelledError as exc:
        tail_cancel = tail_cancel or exc
    if tail_cancel is not None:
        # A user's cancel arriving now leaves a mark nothing else would clear.
        _user_cancelled.discard(inv_id)
        raise tail_cancel


class LaunchRequest(BaseModel):
    action_kind: str
    action_model: str | None = None
    action_prompt: str | None = None
    action_agent: str | None = None
    action_playbook: str | None = None
    action_playbook_args: dict[str, Any] | None = None
    action_project: str | None = None
    action_flow_yaml: str | None = None
    action_engine_def: str | None = None
    action_extra_args: list[str] | None = None
    action_command: str | None = None
    action_command_args: list[str] | None = None
    action_pass_env: PassEnvField = None
    action_cwd: str | None = None
    action_repo: str | None = None
    action_head: str | None = None
    action_account: str | None = None
    action_inputs: list[dict[str, Any]] | None = None
    action_outputs: list[str] | None = None


@studio_route("/launches/", method="POST", area="launches", status_code=202)
async def launch_run(body: LaunchRequest) -> dict[str, Any]:
    """Fire an orchestration run immediately; process runs detached.

    Returns invocation_id; monitor via GET /api/invocations/{id} and GET /api/sessions/{id}/signals.
    """
    try:
        return await launch(body.model_dump(exclude_none=True))
    except TooManyLaunchesError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except (LiExecutableUnavailableError, leg_host.HoldLockError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@studio_route("/launches/capabilities", method="GET", area="launches")
async def launch_capabilities() -> dict[str, Any]:
    """What this daemon launches: a client of a leg host refuses a daemon that is not one."""
    return leg_host.capabilities()


@studio_route("/leg-blobs/{digest}", method="PUT", area="launches")
async def put_leg_blob(digest: str, request: Request) -> dict[str, Any]:
    """Store a file a leg launch can name as an input, under its SHA-256.

    The body is the file's bytes, with a required Content-Length (411 without one). A body
    whose length or digest differs from what it declares is refused 422 and nothing is
    stored; one over the size of a blob is refused 413, and one that would take the store
    past its total is refused 507. A digest already stored is kept, marked used, and its body
    is not read. Only a leg host stores blobs; any other daemon answers 404.
    """
    if not leg_host.enabled():
        raise HTTPException(status_code=404, detail="Only a leg host stores leg inputs")
    raw_length = request.headers.get("content-length") or ""
    if not raw_length.isdigit():
        raise HTTPException(
            status_code=411, detail="A leg input upload must declare its Content-Length"
        )
    try:
        leg_files.sweep_blobs_if_due()
        stored = await leg_files.store_blob(digest, request.stream(), length=int(raw_length))
    except leg_files.BlobTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except leg_files.StoreFullError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"sha256": digest, "size": leg_files.blob_size(digest), "stored": stored}


class _BlobResponse(StreamingResponse):
    """A blob's bytes, so the route's published contract names their media type.

    The open file is closed once the response is sent or abandoned, also when the client
    goes before the first chunk is read. ``status_code`` stays in the signature because the
    route's published contract reads its default from there.
    """

    media_type = "application/octet-stream"

    def __init__(self, handle: IO[bytes], *, size: int, status_code: int = 200) -> None:
        self._handle = handle
        super().__init__(
            self._chunks(), status_code=status_code, headers={"Content-Length": str(size)}
        )

    def _chunks(self) -> Iterator[bytes]:
        while chunk := self._handle.read(1024 * 1024):
            yield chunk

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._handle.close()


@studio_route("/leg-blobs/{digest}", method="GET", area="launches", response_class=_BlobResponse)
async def get_leg_blob(digest: str) -> _BlobResponse:
    """The bytes of blob *digest*: an uploaded input, or a file a leg left at an output path.

    A blob read is marked used. A digest the host does not hold is 404. Only a leg host
    stores blobs; any other daemon answers 404.
    """
    if not leg_host.enabled():
        raise HTTPException(status_code=404, detail="Only a leg host stores leg files")
    try:
        opened = leg_files.open_blob(digest)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if opened is None:
        raise HTTPException(status_code=404, detail=f"This host holds no blob {digest}")
    handle, size = opened
    try:
        leg_files.refresh_blob(digest)
    except BaseException:
        handle.close()
        raise
    return _BlobResponse(handle, size=size)


@studio_route("/leg-blobs/{digest}/stat", method="GET", area="launches")
async def leg_blob_stat(digest: str) -> dict[str, Any]:
    """Whether a leg host holds blob *digest*, and its size. A blob found is marked used."""
    if not leg_host.enabled():
        raise HTTPException(status_code=404, detail="Only a leg host stores leg inputs")
    try:
        size = leg_files.blob_size(digest)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if size is not None:
        leg_files.refresh_blob(digest)
    return {"sha256": digest, "present": size is not None, "size": size}


@studio_route("/launches/{invocation_id}/result", method="GET", area="launches")
async def launch_result(invocation_id: str) -> dict[str, Any]:
    """A leg-host launch's result: the last part of the leg's standard output, once it exits.

    ``result`` is null while the leg runs, and stays null for a leg that never started.
    ``outputs`` is null until the leg's named outputs are kept, and then one entry per
    path: its digest and size, readable at ``GET /api/leg-blobs/{digest}``, or the reason
    none was kept. Only a leg host keeps results; any other daemon answers 404.
    """
    if not leg_host.enabled():
        raise HTTPException(status_code=404, detail="Only a leg host keeps launch results")
    try:
        stored = leg_host.read_result(invocation_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    async with StateDB() as db:
        row = await db.get_invocation(invocation_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No invocation {invocation_id!r}")
    return {
        "invocation_id": invocation_id,
        "status": row["status"],
        "result": stored.get("result") if stored else None,
        "truncated": bool(stored and stored.get("truncated")),
        "outputs": stored.get("outputs") if stored else None,
    }


@studio_route(
    "/invocations/{invocation_id}/cancel", method="POST", area="launches", status_code=202
)
async def cancel_launch(invocation_id: str) -> dict[str, Any]:
    """Cancel an in-flight launch: terminate its detached process; the task records a cancelled invocation row."""
    for t in list(_detached_tasks):
        if t.get_name() == f"launch-{invocation_id}" and not t.done():
            _user_cancelled.add(invocation_id)
            t.cancel()
            return {"invocation_id": invocation_id, "status": "cancelling"}
    raise HTTPException(
        status_code=404, detail=f"No in-flight launch for invocation {invocation_id!r}"
    )
