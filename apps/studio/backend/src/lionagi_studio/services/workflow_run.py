# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Run a compiled WorkflowDef through lionagi's Session.flow, persisted like any other run.

Does not reuse `_orchestration.setup_orchestration_persist`/`teardown_persist` verbatim: those
close a process-wide shared StateDB singleton, which would tear down every concurrent run's
connection on this long-lived server. This module opens its own request-scoped connection instead.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from typing import Any

from lionhub.state.workflow_revisions import ResolvedWorkflowRevision, canonical_workflow_json

__all__ = ("run_workflow_def", "WorkflowNotFoundError")


class WorkflowNotFoundError(Exception):
    """No WorkflowDef with the given id."""


async def _setup_run_persist(
    session: Any,
    *,
    invocation_kind: str,
    extra_node_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from lionhub.orchestration.runs import register_branch_hook
    from lionhub.state.db import StateDB

    db = StateDB()
    await db.open()

    session_id = str(session.id)
    session_dict = session.to_dict(mode="db")
    session_prog_id = str(uuid.uuid4())
    await db.create_progression(session_prog_id)

    node_metadata = {
        **(session_dict.get("node_metadata") or {}),
        **(extra_node_metadata or {}),
    }
    await db.create_session(
        {
            "id": session_id,
            "created_at": session_dict["created_at"],
            "node_metadata": node_metadata,
            "name": session_dict.get("name"),
            "user": session_dict.get("user"),
            "progression_id": session_prog_id,
            "first_msg_id": None,
            "last_msg_id": None,
            "invocation_kind": invocation_kind,
            "status": "running",
            "started_at": time.time(),
        }
    )

    ctx: dict[str, Any] = {
        "db": db,
        "session": session,
        "session_id": session_id,
        "session_prog_id": session_prog_id,
        "branch_prog_ids": {},
        "hooks": [],
        "message_retry_queues": [],
    }
    session.observer.bind_db_persistence(session_id, db=db)
    for branch in session.branches:
        register_branch_hook(ctx, branch)
    return ctx


async def _teardown_run_persist(
    ctx: dict[str, Any] | None,
    *,
    status: str = "completed",
    exception: BaseException | None = None,
) -> str:
    if ctx is None:
        return status

    from lionagi.hooks import unroute_message_persistence
    from lionhub.orchestration.runs import _flush_pending_message_events, _teardown_common

    db = ctx["db"]
    try:
        await _flush_pending_message_events(ctx)
        final_status = await _teardown_common(
            db,
            session_id=ctx["session_id"],
            session_prog_id=ctx["session_prog_id"],
            status=status,
            exception=exception,
            artifacts_path=None,
            artifact_contract=None,
        )
        for branch, handler in ctx.get("hooks", []):
            unroute_message_persistence(branch, handler)
        session_obj = ctx.get("session")
        if session_obj is not None:
            try:
                session_obj.observer.unbind_db_persistence()
            except Exception:  # noqa: BLE001, S110
                pass
        return final_status
    finally:
        await db.close()


async def _compile_revision(
    revision: ResolvedWorkflowRevision,
    *,
    base_dir: str | None,
    inputs: dict[str, Any] | None,
    check_only: bool = False,
    expected_spec: dict[str, Any] | None = None,
    get_agent_session: Callable[[], Any] | None = None,
    record_profiles: Callable[[dict[str, dict[str, Any]]], None] | None = None,
):
    from . import engine_defs
    from .workflow_compile import WorkflowCompileError, build_early_graph, compile_workflow_def

    spec = revision.spec
    if not spec:
        raise WorkflowCompileError("workflow definition has no spec_json to run")

    # Older stored definitions can contain a map that bypassed the v1 save format.
    # Every spec the compiler runs untyped (any version other than 2) treats an
    # explicit sensitive declaration as a refusal before compiling either route.
    declarations = spec.get("inputs")
    if spec.get("version") != 2 and isinstance(declarations, dict):
        for name, declaration in declarations.items():
            if isinstance(declaration, dict) and declaration.get("sensitive") is True:
                raise WorkflowCompileError(
                    f"sensitive input {name!r} requires a reference resolver"
                )

    # Every route validates the stored spec before compiling, so a direct run refuses what
    # check-run refuses. ``expected_spec`` only adds the stale-revision comparison.
    from .workflow_defs import _check_scalars, _validate_spec

    try:
        _check_scalars(expected_spec)
        # Typed inputs are checked with their owning node and declared bounds.
        if spec.get("version") != 2:
            _check_scalars(inputs)
        elif inputs:
            _check_scalars(tuple(inputs))
        if (
            expected_spec is not None
            and canonical_workflow_json(expected_spec) != revision.canonical_spec
        ):
            raise WorkflowCompileError("The saved workflow has changed. Reopen it before running.")
        _validate_spec(spec)
    except (TypeError, ValueError) as exc:
        # A refusal that names a node keeps it, so the caller can mark that node.
        if isinstance(exc.__cause__, WorkflowCompileError):
            raise exc.__cause__ from None
        raise WorkflowCompileError(str(exc)) from exc

    async def resolve_engine(ref: str) -> dict[str, Any] | None:
        return await engine_defs.get_engine_def(ref) or await engine_defs.get_engine_def_by_name(
            ref
        )

    graph, node_ids = await compile_workflow_def(
        spec,
        resolve_engine_def=resolve_engine,
        base_dir=base_dir,
        inputs=inputs,
        get_agent_session=get_agent_session,
        check_only=check_only,
        record_profiles=record_profiles,
    )
    if not graph.internal_nodes:
        raise WorkflowCompileError("The workflow has no executable nodes.")
    return graph, node_ids, build_early_graph(spec), spec


async def run_workflow_def(
    def_id: str,
    inputs: dict[str, Any] | None = None,
    *,
    base_dir: str | None = None,
    _session: Any | None = None,
    _check_only: bool = False,
    _expected_spec: dict[str, Any] | None = None,
    _expected_profiles: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load, compile, and execute a WorkflowDef; return ``{run_id, status}``.
    Raises WorkflowNotFoundError (404) or WorkflowCompileError (422) on
    compile failure -- never a bare 500 for those two cases."""
    from lionagi.protocols.generic.event import EventStatus
    from lionagi.session.session import Session
    from lionhub.state.db import StateDB, state_db_known_absent

    from .workflow_compile import (
        WorkflowCompileError,
        _WorkflowEngineFailure,
        make_engine_operation,
    )

    revision = None
    if not state_db_known_absent():
        async with StateDB() as db:
            revision = await db.resolve_workflow_revision(def_id)
    if revision is None:
        raise WorkflowNotFoundError(f"Workflow definition {def_id!r} not found")

    from .workflow_defs import _check_scalars

    try:
        _check_scalars((_expected_profiles, base_dir))
    except ValueError as exc:
        raise WorkflowCompileError(str(exc)) from None

    session = _session

    def get_session():
        nonlocal session
        if session is None:
            session = Session()
        return session

    profiles: dict[str, dict[str, Any]] = {}

    def record_profiles(resolved: dict[str, dict[str, Any]]) -> None:
        if _expected_profiles is not None:
            missing = object()
            for node_id in sorted(resolved.keys() | _expected_profiles.keys()):
                if resolved.get(node_id, missing) != _expected_profiles.get(node_id, missing):
                    raise WorkflowCompileError(
                        "The saved workflow profile has changed. Check it again before running.",
                        node_id=node_id,
                    )
        profiles.update(resolved)

    graph, node_ids, early_graph, spec = await _compile_revision(
        revision,
        base_dir=base_dir,
        inputs=inputs,
        check_only=_check_only,
        expected_spec=_expected_spec,
        get_agent_session=None if _check_only else get_session,
        record_profiles=record_profiles,
    )
    if _check_only:
        return {"ready": True, **({"profiles": profiles} if profiles else {})}

    from ._workflow_bindings import _select_outputs

    typed = spec.get("version") == 2

    session = get_session()

    ctx = await _setup_run_persist(
        session,
        invocation_kind="flow",
        extra_node_metadata={
            "early_graph": early_graph,
            "workflow_def_id": revision.workflow_def_id,
            "workflow_def_name": revision.workflow_def_name,
            "workflow_revision_id": revision.revision_id,
            "workflow_revision": revision.revision,
            "workflow_content_hash": revision.content_hash,
            **({"workflow_profiles": profiles} if profiles else {}),
        },
    )

    from lionhub.orchestration.runs import register_branch_hook

    # ctx must exist before the "engine" operation is registered: engine
    # sub-agent branches are born mid-run and need the same on_branch_created
    # seam as session.flow(), not the setup-time-only loop in _setup_run_persist.
    binding_errors: list[WorkflowCompileError] = []

    def predecessor_result(source: str) -> Any:
        operation = graph.internal_nodes[node_ids[source]]
        value = operation.response
        if operation.execution.status != EventStatus.COMPLETED or isinstance(
            value, _WorkflowEngineFailure
        ):
            return None
        return value

    session.register_operation(
        "engine",
        make_engine_operation(
            session,
            on_branch_created=lambda b: register_branch_hook(ctx, b),
            on_binding_error=binding_errors.append,
            predecessor_result=predecessor_result,
            mark_total_failure=typed,
        ),
    )

    response = {"run_id": str(session.id)}
    status = "completed"
    exc: BaseException | None = None
    try:
        from lionhub.orchestration.engines.flow_signals import flow_progress_signals

        # Emit per-node lifecycle signals; run_workflow_def drives session.flow
        # directly (bypassing the engine, the usual signal source), so without
        # this RunDetail would show no node-progress rows.
        async with flow_progress_signals(session, graph) as on_progress:
            result = await session.flow(
                graph,
                context={} if typed else inputs or {},
                on_progress=on_progress,
                # Flow-created clone branches are born after _setup_run_persist
                # already registered persistence for setup-time branches;
                # without this a clone's transcript never persists.
                on_branch_created=lambda b: register_branch_hook(ctx, b),
            )
        flow_result = result if isinstance(result, dict) else {}
        op_results = flow_result.get("operation_results", {})
        if typed:
            failed = set(flow_result.get("failed_operations", ()))
            failed.update(
                op_id
                for op_id, value in op_results.items()
                if isinstance(value, _WorkflowEngineFailure)
            )
            if failed:
                status = "failed"
            # A vetoed node has a diagnostic in the raw flow results, but produced no output.
            unavailable = failed.union(flow_result.get("skipped_operations", ()))
            if unavailable:
                op_results = {
                    op_id: value for op_id, value in op_results.items() if op_id not in unavailable
                }
        elif any(isinstance(value, dict) and "error" in value for value in op_results.values()):
            status = "failed"
        if binding_errors:
            raise binding_errors[0]
        if typed:
            response["outputs"] = _select_outputs(spec.get("outputs", {}), node_ids, op_results)
    except WorkflowCompileError as e:
        status = "failed"
        exc = e
        response["error"] = e.to_dict()
    except asyncio.CancelledError:
        # CancelledError is a BaseException and bypasses `except Exception`
        # below; record the run as cancelled before re-propagating.
        status = "cancelled"
        raise
    except Exception as e:  # noqa: BLE001
        status = "failed"
        exc = e
    finally:
        await _teardown_run_persist(ctx, status=status, exception=exc)

    return {**response, "status": status}
