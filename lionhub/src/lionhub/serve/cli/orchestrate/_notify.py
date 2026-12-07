# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Flow/play `--notify` compatibility sugar over the terminal-callback
registry: registers the legacy payload shape as a scoped, overriding exec
adapter for this run's entity. See docs/internals/cli.md.
"""

from __future__ import annotations

import json
import logging
import os
import re
import traceback
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING

from lionagi.ln.concurrency import is_coro_func, maybe_await
from lionagi.ln.concurrency import run_sync as _run_sync
from lionhub.serve.cli.status import _classify
from lionhub.state.lifecycle.callbacks import (
    DEFAULT_TERMINAL_CALLBACKS,
    EntityRef,
    RunTerminalEnvelope,
    TerminalCallbackRegistry,
)
from lionhub.state.lifecycle.notify_settings import (
    TerminalNoticeContext,
    build_handler,
    record_notify_outcome_to_run,
    record_notify_rejection_to_run,
    resolve_notify_config,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from lionhub.orchestration.runs import RunDir
    from lionhub.state.lifecycle.notify_settings import OutcomeFn, ResolvedNotifyHandler

__all__ = (
    "deliver_flow_notify_now",
    "register_flow_notify_scope",
    "unregister_flow_notify_scope",
)

logger = logging.getLogger("lionagi.cli.orchestrate._notify")

_PAYLOAD_ENV = "LIONAGI_NOTIFY_PAYLOAD"
_STATUS_ENV = "LIONAGI_NOTIFY_STATUS"
_INVOCATION_ID_ENV = "LIONAGI_NOTIFY_INVOCATION_ID"
_STATUS_PLACEHOLDER = re.compile(r"\{status\}")
_FINAL_RESPONSE_MAX_BYTES = 4096


def notice_context_for_run(
    run: RunDir,
    *,
    cwd: str | None,
    sender: str | None,
    correlation_id: str | None = None,
) -> TerminalNoticeContext:
    return TerminalNoticeContext(
        run_id=run.run_id,
        sender=sender,
        cwd=os.path.abspath(os.path.expanduser(cwd or os.getcwd())),
        output_dir=str(run.artifact_root),
        correlation_id=correlation_id,
    )


def _legacy_payload_builder(
    *,
    invocation_id: str | None,
    kind: str,
    playbook: str | None,
    save_dir: str | None,
    cwd: str,
    started_at: float,
    response_fields: ContextVar[tuple[str | None, bool, str | None]],
    run_id: str | None = None,
    label: str | None = None,
    sender: str | None = None,
    output_dir: str | None = None,
    correlation_id: str | None = None,
    run_record: ContextVar[dict[str, object]] | None = None,
):
    def _build(envelope: RunTerminalEnvelope) -> dict:
        _, exit_class, _ = _classify("invocation", envelope.terminal_status)
        preview, truncated, response_path = response_fields.get()
        payload = {
            "invocation_id": invocation_id,
            "kind": kind,
            "playbook": playbook,
            "status": envelope.terminal_status,
            "reason_code": envelope.reason_code,
            "save_dir": save_dir,
            "cwd": cwd,
            "exit_class": exit_class,
            "started_at": started_at,
            "ended_at": envelope.occurred_at,
            "final_response": preview,
            "final_response_truncated": truncated,
            "final_response_path": response_path,
            # The common notice fields a reader of the other notice shapes keys
            # on. Added after the legacy keys, none of which changes or moves.
            "schema_version": envelope.schema_version,
            "run_id": run_id,
            "label": label,
            "sender": sender,
            "output_dir": output_dir,
            "correlation_id": correlation_id,
            "correlation": envelope.correlation.to_dict(),
        }
        # Each only for a run whose run.json records it, so every other notice keeps the keys
        # it had (ADR-0108 Amendment 3, ADR-0041 Amendment 13 D4).
        if run_record is not None:
            payload.update(run_record.get({}))
        return payload

    return _build


def _legacy_argv_env_builders(payload_fn, *, invocation_id: str | None):
    """The `{status}` argv substitution and the payload, status and invocation
    id env vars, shared by every caller that launches the legacy `--notify`
    adapter (registered or delivered directly).

    `{payload}` and `{invocation_id}` never reach here: resolving the notify
    config refuses a template that puts either in argv, because their values
    come from outside the config."""

    def _argv_fn(argv: tuple[str, ...], envelope: RunTerminalEnvelope) -> list[str]:
        status = envelope.terminal_status
        return [_STATUS_PLACEHOLDER.sub(lambda _match: status, tok) for tok in argv]

    def _env_fn(envelope: RunTerminalEnvelope) -> dict[str, str]:
        return {
            _PAYLOAD_ENV: json.dumps(payload_fn(envelope)),
            _STATUS_ENV: envelope.terminal_status,
            _INVOCATION_ID_ENV: invocation_id or "",
        }

    return _argv_fn, _env_fn


def _response_bytes_and_preview(text: str) -> tuple[bytes, str, bool]:
    # A lone surrogate has no UTF-8 encoding; it becomes "?" in both the
    # file and the preview so neither can fail to encode.
    data = text.encode("utf-8", errors="replace")
    if len(data) <= _FINAL_RESPONSE_MAX_BYTES:
        return data, data.decode("utf-8"), False
    # The bytes are valid UTF-8. Only an incomplete last character can be
    # dropped when decoding the truncated prefix.
    return data, data[:_FINAL_RESPONSE_MAX_BYTES].decode("utf-8", errors="ignore"), True


def _read_run_manifest(run: RunDir | None) -> dict | None:
    """*run*'s run.json, or None when there is no run or it cannot be read."""
    read_manifest = getattr(run, "read_manifest", None)
    if read_manifest is None:
        return None
    try:
        manifest = read_manifest()
    except (OSError, ValueError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _marker_final_state(manifest: dict | None) -> str | None:
    record = manifest.get("completion_marker") if manifest is not None else None
    state = record.get("final_state") if isinstance(record, dict) else None
    return state if isinstance(state, str) else None


def _completion_marker_state(run: RunDir | None) -> str | None:
    """The ``final_state`` *run*'s run.json records for its completion marker, or None.

    None when the run declared no marker, no check has decided it yet, or run.json cannot be
    read: the notice goes out regardless, without the key.
    """
    return _marker_final_state(_read_run_manifest(run))


_MODEL_AVAILABILITY_KEYS = ("model", "availability", "reason")


def _run_record_fields(run: RunDir | None) -> dict[str, object]:
    """The keys a ``--notify`` notice copies from *run*'s run.json, read at notice time.

    ``completion_marker_state`` when a check has decided the run's completion marker (ADR-0108
    Amendment 3); ``model_availability`` when the run recorded the pre-launch check of its
    model, and ``input_incomplete`` when a turn answered a prompt its CLI did not receive whole
    (ADR-0041 Amendment 13 D2, D3, D4). A key the manifest does not record, or records in
    another shape, is left out, and so is every key when run.json cannot be read: the notice
    goes out regardless.
    """
    manifest = _read_run_manifest(run)
    if manifest is None:
        return {}
    fields: dict[str, object] = {}
    state = _marker_final_state(manifest)
    if state is not None:
        fields["completion_marker_state"] = state
    availability = manifest.get("model_availability")
    if isinstance(availability, dict) and all(
        isinstance(availability.get(key), str) for key in _MODEL_AVAILABILITY_KEYS
    ):
        fields["model_availability"] = {key: availability[key] for key in _MODEL_AVAILABILITY_KEYS}
    incomplete = manifest.get("input_incomplete")
    if isinstance(incomplete, str) and incomplete:
        fields["input_incomplete"] = incomplete
    return fields


def _build_legacy_handler(
    resolved: ResolvedNotifyHandler,
    *,
    invocation_id: str | None,
    kind: str,
    playbook: str | None,
    save_dir: str | None,
    cwd: str,
    started_at: float,
    run: RunDir | None,
    final_response: Callable[[], str | None] | None,
    on_rejection: Callable[[str], None],
    outcome_fn: OutcomeFn | None = None,
    notice_context: TerminalNoticeContext | None = None,
) -> Callable[[RunTerminalEnvelope], Awaitable[None]] | None:
    # One snapshot per delivery, shared by stdin, argv and env. Concurrent
    # dispatches have separate context, and Python handlers keep their envelope.
    response_fields: ContextVar[tuple[str | None, bool, str | None]] = ContextVar(
        "notify_response_fields"
    )
    run_record: ContextVar[dict[str, object]] = ContextVar("notify_run_record_fields")
    context = notice_context or TerminalNoticeContext()
    payload_fn = _legacy_payload_builder(
        invocation_id=invocation_id,
        kind=kind,
        playbook=playbook,
        save_dir=save_dir,
        cwd=cwd,
        started_at=started_at,
        response_fields=response_fields,
        run_id=context.run_id or (run.run_id if run is not None else None),
        label=context.label,
        sender=context.sender,
        output_dir=context.output_dir or (str(run.artifact_root) if run is not None else None),
        correlation_id=context.correlation_id,
        run_record=run_record,
    )
    argv_fn, env_fn = _legacy_argv_env_builders(payload_fn, invocation_id=invocation_id)
    handler = build_handler(
        resolved,
        payload_fn=payload_fn,
        argv_fn=argv_fn,
        env_fn=env_fn,
        outcome_fn=outcome_fn,
        on_build_failure=on_rejection,
    )
    if handler is None:
        return None

    async def _deliver(envelope: RunTerminalEnvelope) -> None:
        fields: tuple[str | None, bool, str | None] = (None, False, None)
        if run is not None and final_response is not None:
            text = final_response()
            if text is not None:
                data, preview, truncated = _response_bytes_and_preview(text)
                path: str | None = None
                try:
                    written = await _run_sync(
                        run.write_notify_final_response, data, abandon_on_cancel=True
                    )
                    path = str(written)
                except OSError:
                    # The notification is the run's outcome channel, so it still
                    # goes out; a null path tells the notifier the file is missing.
                    # The response text stays out of the log.
                    logger.warning("Could not write the final response file for the run notifier")
                fields = (preview, truncated, path)
        token = response_fields.set(fields)
        record_token = run_record.set(_run_record_fields(run))
        try:
            if is_coro_func(handler):
                await maybe_await(handler(envelope))
            else:
                await maybe_await(await _run_sync(handler, envelope, abandon_on_cancel=True))
        finally:
            run_record.reset(record_token)
            response_fields.reset(token)

    return _deliver


def register_flow_notify_scope(
    registry: TerminalCallbackRegistry = DEFAULT_TERMINAL_CALLBACKS,
    *,
    override: str,
    entity_kind: str,
    entity_id: str,
    invocation_id: str | None,
    flow_kind: str,
    playbook: str | None,
    save_dir: str | None,
    cwd: str,
    started_at: float,
    on_rejection: Callable[[str], None] | None = None,
    run: RunDir | None = None,
    final_response: Callable[[], str | None] | None = None,
    notice_context: TerminalNoticeContext | None = None,
    on_resolved: Callable[[ResolvedNotifyHandler], None] | None = None,
) -> str | None:
    """Register the `--notify` legacy-payload adapter scoped to this run's
    own terminal entity. Returns the registration name (pass to
    ``unregister_flow_notify_scope`` in a ``finally`` block), or ``None`` if
    *override* resolved to disabled (never raised).

    *notice_context* supplies the run id, sender and caller correlation the
    payload carries beside its legacy fields; without it they are ``None``.

    *on_rejection*, if given, is called with a stable reason when an override
    was asked for and refused, whether the spec itself was rejected or the
    handler could not be built from it. A caller bound to a run passes this to
    record the refusal; without it, asking for a notifier and being refused
    looks exactly like never having asked, since both return ``None``.

    *on_resolved*, if given, is called with the resolved spec once the adapter is
    registered, so the run can send its other notices through the same adapter.
    """

    def _report(reason: str) -> None:
        # Bookkeeping about a refusal must never turn into a second failure:
        # the caller's notifier is already not going to fire, and aborting
        # registration here would lose the reason as well.
        if on_rejection is None:
            return
        try:
            on_rejection(reason)
        except Exception:  # noqa: BLE001 -- bookkeeping must never affect the run
            logger.debug("failed to record notify override rejection", exc_info=True)

    resolution = resolve_notify_config(override=override)
    if resolution.reason is not None:
        _report(resolution.reason)
        return None
    resolved = resolution.handler
    if resolved is None:
        return None
    handler = _build_legacy_handler(
        resolved,
        invocation_id=invocation_id,
        kind=flow_kind,
        playbook=playbook,
        save_dir=save_dir,
        cwd=cwd,
        started_at=started_at,
        run=run,
        final_response=final_response,
        on_rejection=_report,
        notice_context=notice_context,
    )
    if handler is None:
        return None
    name = f"notify.flow.{entity_kind}.{entity_id}"
    registry.register(
        name,
        handler,
        kinds=[entity_kind],
        ids=[entity_id],
        override=True,
    )
    if on_resolved is not None:
        on_resolved(resolved)
    return name


def unregister_flow_notify_scope(
    name: str | None,
    registry: TerminalCallbackRegistry = DEFAULT_TERMINAL_CALLBACKS,
) -> None:
    if name is not None:
        registry.unregister(name)


async def deliver_flow_notify_now(
    *,
    override: str,
    run: RunDir,
    entity_kind: str,
    entity_id: str,
    invocation_id: str | None,
    flow_kind: str,
    playbook: str | None,
    save_dir: str | None,
    cwd: str,
    started_at: float,
    terminal_status: str,
    reason_code: str,
    occurred_at: float,
    final_response: str | None = None,
    notice_context: TerminalNoticeContext | None = None,
) -> None:
    """Deliver this run's `--notify` adapter directly, at process end, for a
    run that never got a session entity to fire the registered callback path
    on (``setup_agent_persist`` failed -- see docs/internals/cli.md). Same
    resolution, same legacy payload/argv/env shape as
    ``register_flow_notify_scope``, invoked immediately against a
    process-local envelope instead of registered for a transition that can
    never happen.

    Idempotent: a run that already has a recorded notify outcome (an earlier
    rejection, or an earlier direct-path attempt) is skipped rather than
    notified twice -- see docs/internals/cli.md for why a file check is
    sufficient here rather than the per-run lock the MCP job record uses.

    A notifier that was never asked for is not this function's job to notice;
    callers only reach here once they know an override was actually given.
    """
    if run.notify_outcome_path.exists():
        return

    def _report(reason: str) -> None:
        try:
            record_notify_rejection_to_run(run, reason)
        except Exception:  # noqa: BLE001 -- bookkeeping must never affect the run
            logger.debug("failed to record notify direct-delivery rejection", exc_info=True)

    resolution = resolve_notify_config(override=override)
    if resolution.reason is not None:
        _report(resolution.reason)
        return
    resolved = resolution.handler
    if resolved is None:
        return

    def _outcome_fn(*, ok: bool, exit_code: int | None, stderr_text: str | None) -> str | None:
        return record_notify_outcome_to_run(
            run, ok=ok, exit_code=exit_code, stderr_text=stderr_text
        )

    handler = _build_legacy_handler(
        resolved,
        invocation_id=invocation_id,
        kind=flow_kind,
        playbook=playbook,
        save_dir=save_dir,
        cwd=cwd,
        started_at=started_at,
        run=run,
        final_response=lambda: final_response,
        outcome_fn=_outcome_fn,
        on_rejection=_report,
        notice_context=notice_context,
    )
    if handler is None:
        return

    envelope = RunTerminalEnvelope(
        event_id=str(uuid.uuid4()),
        entity=EntityRef(kind=entity_kind, id=entity_id),
        previous_status=None,
        terminal_status=terminal_status,
        reason_code=reason_code,
        occurred_at=occurred_at,
    )
    stderr_text: str | None = None
    try:
        await handler(envelope)
    except Exception as exc:  # noqa: BLE001 -- a notifier failure must never affect the run
        logger.warning(
            "direct-path notify.on_terminal delivery failed for run %s (%s)",
            run.run_id,
            type(exc).__name__,
        )
        # A python adapter's raise otherwise reaches only the log line above,
        # leaving nothing queryable — unlike the exec adapter, which records
        # every failure mode as part of outcome recording. Recorded here too
        # so durability doesn't depend on adapter type. Traceback goes to the
        # same owner-only file the exec adapter's stderr does (free text can
        # carry a credential), referenced by path, never inlined.
        stderr_text = traceback.format_exc()
    if stderr_text is not None:
        # Record after leaving the handler's exception context. The recorder
        # also avoids logging chains when an outer context is still active.
        record_notify_outcome_to_run(run, ok=False, exit_code=None, stderr_text=stderr_text)
