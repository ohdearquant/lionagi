# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Coordinator for durable Operator turns, cancellation, and permissions."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from contextlib import suppress
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any

import anyio

from lionagi.ln import short_id
from lionagi.ln.concurrency import sleep
from lionhub.serve.daemon.launch_access import DecisionPrincipal

from ..config import (
    OperatorExecutionRootResolution,
    resolve_operator_execution_root_config,
)
from .catalog import OperatorSelectionError, resolve_selection
from .engine import (
    BranchOperatorEngine,
    OperatorExecutionRootError,
    OperatorProviderUnavailableError,
    build_operator_branch,
    compile_operator_history,
    resolve_operator_execution_root,
    resolve_operator_provider_model,
    write_resumable_operator_snapshot,
)
from .store import (
    OperatorAuditUnavailableError,
    OperatorConflictError,
    OperatorStore,
    OperatorValidationError,
)
from .types import (
    CommandExecutor,
    OperatorEngineEvent,
    OperatorEngineFactory,
    OperatorEngineTurn,
    PermissionDecision,
)

if TYPE_CHECKING:
    from lionhub.orchestration.kill import CancelPersistenceError

# The name it logged under before the move, kept through 1.x so a handler on
# lionagi.studio still receives it.
_log = logging.getLogger("lionagi.studio.operator.coordinator")

# The provider CLI's mirrored transcript row gets this display name once it is
# attributed to its canonical Operator run; the mirror's own choice is the
# transcript's first prompt, which for the Operator is its system prompt.
_ENGINE_CHILD_NAME = "Operator · engine transcript"
_ENGINE_LINK_RETRIES = 10
_ENGINE_LINK_RETRY_INTERVAL = 3.0
_SETUP_RECOVERY_TIMEOUT_SECONDS = 2.0


async def _recover_setup_session(run_id: str) -> tuple[bool, dict[str, Any] | None]:
    """Try recovery with a deadline, distinguishing an absent row from a timeout."""
    from lionhub.orchestration import runs as cli_runs

    session = None
    with anyio.move_on_after(_SETUP_RECOVERY_TIMEOUT_SECONDS) as scope:
        session = await cli_runs.find_incomplete_session_for_run(run_id)
    return not scope.cancel_called, session


async def _link_engine_child(db: Any, session_uid: str, *, parent_run_id: str) -> bool:
    """Stamp the mirrored CLI transcript as this run's engine child, retrying
    while the mirror may not have minted the row yet. Borrows the turn's open
    db handle; the caller settles this task before that handle closes."""
    from lionhub.state.claude_mirror import link_engine_child_session

    for attempt in range(_ENGINE_LINK_RETRIES):
        if attempt:
            await sleep(_ENGINE_LINK_RETRY_INTERVAL)
        try:
            linked = await link_engine_child_session(
                db,
                session_uid=session_uid,
                parent_run_id=parent_run_id,
                name=_ENGINE_CHILD_NAME,
            )
        except Exception:  # noqa: BLE001 — attribution must never fail the turn
            _log.exception("engine child link failed for session %s", session_uid[:8])
            return False
        if linked:
            return True
    return False


def _in_compatibility_mode(db: Any) -> bool:
    """True when *db* is a StateDB open in compatibility mode (ADR-0128)."""
    from lionhub.state.compat import CompatibilityProfile

    return isinstance(getattr(db, "compatibility", None), CompatibilityProfile)


# The turn record's outcome for each terminal status teardown can decide: a run that did not
# complete and was not stopped by a caller failed.
_TURN_OUTCOME_BY_STATUS = {
    "completed": "completed",
    "cancelled": "cancelled",
    "aborted": "cancelled",
}


async def _link_engine_child_once(session_uid: str, *, parent_run_id: str) -> bool:
    """One last stamp attempt on a short-lived handle of our own, for turns
    that end before the borrowed-handle retries could land."""
    from lionhub.state.claude_mirror import link_engine_child_session
    from lionhub.state.db import StateDB

    db = StateDB()
    await db.open()
    try:
        return await link_engine_child_session(
            db,
            session_uid=session_uid,
            parent_run_id=parent_run_id,
            name=_ENGINE_CHILD_NAME,
        )
    finally:
        with suppress(Exception):
            await db.close()


class ApplicationTargetConflictError(RuntimeError):
    """The exact target approved by a human is no longer current."""


class ApplicationCommandError(RuntimeError):
    """An application command failed; carries whatever evidence existed at the time.

    ``invocation_id`` is set only once ``launch()`` has durably recorded the
    invocation -- a failure before that point genuinely has nothing to point at.
    """

    def __init__(self, message: str, *, invocation_id: str | None = None) -> None:
        super().__init__(message)
        self.invocation_id = invocation_id


async def _verify_application_target(proposal: dict[str, Any]) -> None:
    target_version = proposal.get("targetVersion")
    if target_version is None:
        return
    command = proposal["command"]
    if (
        proposal["commandType"] != "launch"
        or command.get("action_kind") != "play"
        or not isinstance(command.get("action_playbook"), str)
    ):
        raise ApplicationTargetConflictError("Unsupported versioned application target")
    from .application_mcp import resolve_playbook_version

    try:
        current_version = await resolve_playbook_version(command["action_playbook"])
    except Exception as exc:  # noqa: BLE001
        raise ApplicationTargetConflictError(
            "The approved playbook target is no longer available"
        ) from exc
    if current_version != target_version:
        raise ApplicationTargetConflictError("The approved playbook changed before execution")


async def _execute_application_command(
    command_type: str, command: dict[str, Any]
) -> dict[str, Any]:
    if command_type == "cancel":
        from .cancel_run import apply_cancel_command

        return await apply_cancel_command(command)
    if command_type == "resume":
        from .resume_run import execute_resume_command

        return await execute_resume_command(command)
    if command_type == "rename_session":
        from .rename_session import execute_rename_session_command

        return await execute_rename_session_command(command)
    if command_type == "pause_run":
        from .run_control import execute_pause_run_command

        return await execute_pause_run_command(command)
    if command_type == "release_run_pause":
        from .run_control import execute_release_run_pause_command

        return await execute_release_run_pause_command(command)
    if command_type == "steer_run":
        from .run_control import execute_steer_run_command

        return await execute_steer_run_command(command)
    if command_type != "launch":
        raise ValueError(f"Unsupported Operator application command: {command_type!r}")
    from lionhub.serve.daemon.services.launches import launch

    try:
        result = await launch(command)
    except Exception as exc:  # noqa: BLE001
        # Nothing has been recorded yet -- validation, launch-cap, and
        # executable-resolution failures all happen before any invocation row
        # exists, so there is no id to hand back to the caller.
        raise ApplicationCommandError(str(exc)) from exc
    invocation_id = result.get("invocation_id")
    if not invocation_id:
        return result

    # A launch's canonical Run row is created by the child process. Give it a
    # short opportunity to appear so the confirmation can carry a direct run
    # link; retain the invocation link if startup takes longer.
    from lionhub.serve.daemon.services.invocations import get_invocation

    run_id = None
    try:
        for _ in range(20):
            detail = await get_invocation(str(invocation_id))
            sessions = detail.get("sessions", []) if detail else []
            if sessions:
                run_id = sessions[0].get("id")
                break
            await sleep(0.1)
    except Exception as exc:  # noqa: BLE001
        # The invocation itself is durable even though polling it failed --
        # carry its id forward so the failure can still point at it.
        raise ApplicationCommandError(str(exc), invocation_id=str(invocation_id)) from exc
    return {
        **result,
        "run_id": run_id,
        "href": f"/runs/{run_id}" if run_id else f"/invocations/{invocation_id}",
    }


class OperatorCoordinator:
    def __init__(
        self,
        *,
        store: OperatorStore | None = None,
        engine_factory: OperatorEngineFactory | None = None,
        command_executor: CommandExecutor | None = None,
    ) -> None:
        self.store = store or OperatorStore()
        self.engine_factory = engine_factory or BranchOperatorEngine
        self.command_executor = command_executor or _execute_application_command
        self._tasks: dict[str, asyncio.Task] = {}
        # A task becomes managed only after mark_running returns. A task cancelled
        # before then may never reach its cleanup, so cancel() must finish it.
        self._managed_turns: set[str] = set()
        # Track delivered cancellation separately from its durable request marker.
        self._cancel_delivered: set[str] = set()
        # Once an outcome is known, shutdown waits for teardown and final records.
        self._finishing_turns: set[str] = set()
        self._started = False
        self._execution_root_resolution: OperatorExecutionRootResolution | None = None

    async def startup(self) -> list[str]:
        resolution = resolve_operator_execution_root_config()
        self._execution_root_resolution = resolution
        if resolution.root is None:
            _log.error(
                "Studio Operator execution root unresolved at startup: "
                "configured_value=%r rule=%s; Operator turns will refuse",
                resolution.configured_value,
                resolution.rule,
            )
        else:
            _log.warning(
                "Studio Operator execution root resolved at startup: root=%s rule=%s",
                resolution.root,
                resolution.rule,
            )
        await self.store.ensure_schema()
        recovered = await self.store.recover_interrupted_turns()
        self._started = True
        return recovered

    async def ensure_started(self) -> None:
        if not self._started:
            # Route-level fallback for direct ASGI/service tests. Normal daemon
            # startup calls startup() before accepting requests.
            await self.startup()

    async def shutdown(self) -> None:
        tasks = list(self._tasks.items())
        for request_id, task in tasks:
            if task.done():
                continue
            if request_id in self._finishing_turns:
                # The stream has ended and teardown is running; its record and
                # its run.json are still to be written, so wait for it rather
                # than cancelling it (ADR-0128 D6).
                continue
            try:
                turn = await self.store.get_turn(request_id)
            except Exception:  # noqa: BLE001
                turn = None
            if request_id in self._finishing_turns:
                # The stream ended while the turn was read: teardown is running now, and the
                # read describes the turn as it stood before.
                continue
            # A done frame makes the turn terminal before canonical Run
            # teardown closes its StateDB handle and writes its final
            # snapshot. Let that bounded cleanup finish; cancelling it here
            # can strand the aiosqlite worker/connection.
            if turn is None or turn["status"] not in {
                "completed",
                "failed",
                "cancelled",
            }:
                self._cancel_task_once(request_id, task)
        if tasks:
            await asyncio.gather(
                *(task for _request_id, task in tasks),
                return_exceptions=True,
            )
        self._tasks.clear()
        self._managed_turns.clear()
        self._cancel_delivered.clear()
        self._finishing_turns.clear()
        self._started = False
        self._execution_root_resolution = None

    async def create_conversation(
        self, *, project: str | None = None, title: str | None = None
    ) -> dict[str, Any]:
        await self.ensure_started()
        conversation = await self.store.create_conversation(project=project, title=title)
        return {"conversation": conversation, "frames": []}

    async def snapshot(
        self,
        conversation_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
    ) -> dict[str, Any]:
        await self.ensure_started()
        frames = await self.store.list_frames(
            conversation_id, after_sequence=after_sequence, limit=limit
        )
        # Read the tail after the page so metadata cannot predate a frame the
        # page itself already contains.
        conversation = await self.store.get_conversation(conversation_id)
        page_tail = frames[-1]["sequence"] if frames else after_sequence
        latest = int(conversation["nextSequence"]) - 1
        return {
            "conversation": conversation,
            "frames": frames,
            "hasMore": page_tail < latest,
            "nextAfterSequence": page_tail,
            "latestSequence": latest,
        }

    async def submit(
        self,
        conversation_id: str,
        *,
        instruction: str,
        context: dict[str, Any],
        expected_last_sequence: int,
        model: str | None = None,
        provider: str | None = None,
        effort: str | None = None,
        clear_selection: bool = False,
    ) -> dict[str, Any]:
        await self.ensure_started()
        try:
            resolved_provider, resolved_model, resolved_effort = resolve_selection(
                provider=provider, model=model, effort=effort
            )
        except OperatorSelectionError as exc:
            raise OperatorValidationError(str(exc)) from exc
        # The selection travels with the turn rather than being written first:
        # a turn that is refused for an active turn or a stale cursor must
        # leave the conversation exactly as it found it. It still applies to
        # this turn, because the store commits it before the turn is readable.
        accepted = await self.store.submit_turn(
            conversation_id,
            instruction=instruction,
            context=context,
            expected_last_sequence=expected_last_sequence,
            effort=resolved_effort,
            select_provider=resolved_provider,
            select_model=resolved_model,
            clear_selection=clear_selection,
        )
        request_id = accepted["requestId"]
        ready = asyncio.Event()
        task = asyncio.create_task(
            self._run_turn(request_id, ready), name=f"operator-turn-{request_id}"
        )
        self._tasks[request_id] = task

        def discard(done: asyncio.Task) -> None:
            ready.set()
            self._tasks.pop(request_id, None)
            self._managed_turns.discard(request_id)
            self._cancel_delivered.discard(request_id)
            self._finishing_turns.discard(request_id)
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                _log.error("Operator turn task escaped", exc_info=exc)

        task.add_done_callback(discard)
        # A successful 202 identifies a canonical Run, not merely a future
        # intention to create one. The event is set after the durable run-link
        # frames land (or when setup terminally fails).
        await ready.wait()
        return accepted

    async def _run_turn(self, request_id: str, ready: asyncio.Event) -> None:
        turn_row = await self.store.get_turn(request_id)
        if not await self.store.mark_running(request_id):
            return
        self._managed_turns.add(request_id)
        conversation_id = turn_row["conversationId"]
        live = None
        run_branch = None
        run_dir = None
        started_at: float | None = None
        terminal_status = "completed"
        terminal_exc: BaseException | None = None
        engine_link_task: asyncio.Task | None = None
        opening_write: asyncio.Future | None = None
        engine_session_uid: str | None = None
        # Keep the turn active until its canonical run has completed teardown.
        deferred_outcome: str | None = None
        deferred_error: dict[str, Any] | None = None

        async def record(outcome: str, error: dict[str, Any] | None) -> None:
            """Keep the turn's outcome for the record written after teardown.

            Teardown closes the canonical run before the turn becomes terminal.
            A lost terminal write or a compatibility refusal can change the recorded outcome.
            """
            nonlocal deferred_outcome, deferred_error
            deferred_outcome = outcome
            deferred_error = error
            # Shutdown waits for teardown instead of interrupting the final record.
            self._finishing_turns.add(request_id)

        try:
            complete_turns = await self.store.list_complete_turn_frame_groups(
                conversation_id,
                exclude_request_id=request_id,
                limit=64,
            )
            compiled = compile_operator_history(complete_turns)
            compiled_context = await self.store.record_context_compilation(
                request_id, compiled.metadata
            )

            async def request_permission(
                command_type: str,
                command: dict[str, Any],
                risk: str,
                summary: str,
            ) -> PermissionDecision:
                proposal = await self.store.create_proposal(
                    conversation_id,
                    request_id,
                    command_type=command_type,
                    command=command,
                    risk=risk,
                    summary=summary,
                )
                while True:
                    current = await self.store.get_proposal(proposal["id"])
                    if current["status"] == "pending" and current["expiresAt"] <= time.time():
                        current = await self.store.expire_proposal(current["id"])
                    if current["status"] in {"confirmed", "succeeded"}:
                        return PermissionDecision(True, current["id"], result=current.get("result"))
                    if current["status"] in {
                        "cancelled",
                        "expired",
                        "failed",
                        "conflict",
                    }:
                        return PermissionDecision(False, current["id"])
                    await sleep(0.05)

            conversation_row = await self.store.get_conversation(conversation_id)
            context_project = turn_row["context"].get("project")
            project = (
                context_project
                if isinstance(context_project, str) and context_project
                else conversation_row.get("project")
            )
            execution_root = await resolve_operator_execution_root(
                project if isinstance(project, str) else None,
                self._execution_root_resolution,
            )
            selected_provider = conversation_row.get("provider")
            selected_model = conversation_row.get("providerModel")
            selected_effort = turn_row.get("effort")
            # The conversation's own durable branch identity, claimed once and
            # reused by every turn so the log groups them as one branch instead
            # of a fresh one per turn (see OperatorStore.claim_branch_id).
            branch_id = await self.store.claim_branch_id(conversation_id)
            engine_turn = OperatorEngineTurn(
                conversation_id=conversation_id,
                request_id=request_id,
                instruction=turn_row["instruction"],
                context=compiled_context,
                history=compiled.frames,
                request_permission=request_permission,
                store_path=str(self.store.path()),
                # Filled in below, once the store has said whether the session
                # still belongs to what this turn is about to run on.
                provider_session_id=None,
                branch_id=branch_id,
                provider=selected_provider if isinstance(selected_provider, str) else None,
                model=selected_model if isinstance(selected_model, str) else None,
                effort=selected_effort if isinstance(selected_effort, str) else None,
            )
            # Resolve once, here, and hand the same pair to the store, the
            # branch and the manifest. The environment is re-read on every
            # resolution, so two calls a few lines apart are two chances to
            # disagree about what ran.
            resolved_provider, resolved_model = resolve_operator_provider_model(engine_turn)
            resumed_session_id = await self.store.claim_resolved_pair(
                conversation_id,
                provider=resolved_provider,
                model=resolved_model,
            )
            engine_turn = replace(
                engine_turn,
                # Hand the resolved PAIR through, which is what "the same pair to
                # the store, the branch and the manifest" above means. It is
                # recorded beside the caller's selection rather than over it: a
                # turn that cleared its selection must still reach the engine
                # with none, so `provider`/`model` stay as the caller left them.
                resolved_provider=resolved_provider,
                resolved_model=resolved_model,
                provider_session_id=(
                    resumed_session_id if isinstance(resumed_session_id, str) else None
                ),
            )
            run_branch = build_operator_branch(engine_turn, execution_root=execution_root)
            engine_turn = replace(engine_turn, runtime_branch=run_branch)
            from lionhub.orchestration import runs as cli_runs

            file_run_id = f"operator-{short_id(12)}"
            run_dir = cli_runs.RunDir(
                run_id=file_run_id,
                state_root=cli_runs.RUNS_ROOT / file_run_id,
                artifact_root=cli_runs.RUNS_ROOT / file_run_id / "artifacts",
            )
            run_dir.ensure_state_dirs()
            run_dir.ensure_artifact_root()
            started_at = time.time()
            # each write takes the run's manifest lock, which another writer of the run can hold: off
            # the event loop, so a held lock stalls this turn and not every turn the loop serves. The
            # write is kept, never cancelled by a wait on it, and the terminal write below waits for it
            # through any number of cancels, so `running` cannot land after the turn's terminal record.
            # asyncio.wait rather than shield: from Python 3.14 a shield whose waiter was cancelled
            # logs the write's failure itself, and the cleanup below already logs it once
            opening_write = asyncio.ensure_future(
                asyncio.to_thread(
                    run_dir.write_manifest,
                    {
                        "kind": "agent",
                        "agent_name": "Operator",
                        "branch_id": str(run_branch.id),
                        "provider": resolved_provider,
                        "model": resolved_model,
                        "status": "running",
                        "started_at": started_at,
                        "ended_at": None,
                    },
                )
            )
            await asyncio.wait((opening_write,))
            opening_write.result()
            # Scripted/test engines may not call Branch.run themselves; the
            # canonical snapshot still exists before the run link is emitted.
            await write_resumable_operator_snapshot(run_branch, run_dir.branches_dir)

            try:
                live = await cli_runs.setup_agent_persist(
                    run_branch,
                    agent_name="Operator",
                    artifacts_path=str(run_dir.artifact_root),
                    model=resolved_model,
                    provider=resolved_provider,
                    project=turn_row["context"].get("project"),
                    run_id=run_dir.run_id,
                    share_db=False,
                )
            except cli_runs._RunningSessionAdmissionError as exc:
                # Setup refused before admitting this turn. Its fresh run id cannot identify
                # the execution already attached to the conversation's branch.
                terminal_status = "failed"
                terminal_exc = exc
                await record(
                    "failed",
                    {
                        "code": "conflict",
                        "message": str(exc),
                        "retryable": False,
                        "details": {
                            "runId": None,
                            "blockingSessionId": exc.session_id,
                            "href": f"/runs/{exc.session_id}",
                        },
                    },
                )
                return
            if live is None:
                raise RuntimeError("Could not create the canonical Operator run")
            run_id = live["session_id"]
            await self.store.append_frame(
                conversation_id,
                request_id,
                "tool_result",
                {
                    "callId": f"run:{request_id}",
                    "ok": True,
                    "result": {
                        "runId": run_id,
                        "branchId": str(run_branch.id),
                        "href": f"/runs/{run_id}",
                    },
                },
            )
            await self.store.append_frame(
                conversation_id,
                request_id,
                "text",
                {
                    # Trailing break: consecutive assistant text frames are
                    # concatenated for display, so without it this link runs
                    # straight into the first word of the model's reply.
                    "content": f"[Open this Operator run](/runs/{run_id})\n\n",
                    "format": "markdown",
                    "role": "assistant",
                },
            )
            ready.set()
            engine = self.engine_factory()
            # Only run_dir changes here. Copying field by field means every
            # field added later has to be remembered at this call site, and one
            # already was not: provider and effort were being dropped.
            engine_turn = replace(engine_turn, run_dir=run_dir)
            async for event in engine.stream(engine_turn):
                if not isinstance(event, OperatorEngineEvent):
                    raise TypeError("Operator engine yielded an invalid event")
                if event.type == "done":
                    continue
                if event.type == "session":
                    # Continuity state, not conversation content: remembered on
                    # the conversation so the next turn resumes, never appended
                    # as a frame the human has to read.
                    session_id = event.payload.get("providerSessionId")
                    if isinstance(session_id, str) and session_id:
                        await self.store.set_provider_session_id(conversation_id, session_id)
                        # The provider CLI's transcript is mirrored into the
                        # store as an independent session, duplicating this
                        # canonical run in every listing. Stamp the mirrored
                        # row as this run's engine child so listings collapse
                        # the pair; the mirror may not have minted the row
                        # yet, so retry in the background for a bounded window.
                        engine_session_uid = session_id
                        # Not on a store in compatibility mode: the run may write only the rows
                        # it created there (ADR-0128 D4), and the mirrored row is not one.
                        if not _in_compatibility_mode(live["db"]) and (
                            engine_link_task is None or engine_link_task.done()
                        ):
                            engine_link_task = asyncio.ensure_future(
                                _link_engine_child(live["db"], session_id, parent_run_id=run_id)
                            )
                    continue
                if event.type == "ui_command":
                    effect = event.payload.get("effect")
                    if not isinstance(effect, dict):
                        raise TypeError("Operator engine yielded an invalid UI effect")
                    await self.store.append_effect(conversation_id, request_id, effect)
                else:
                    if event.type == "tool_result":
                        call_id = event.payload.get("callId")
                        if isinstance(call_id, str):
                            await self.store.complete_provider_permission(
                                request_id,
                                call_id,
                                ok=bool(event.payload.get("ok")),
                            )
                    await self.store.append_frame(
                        conversation_id, request_id, event.type, event.payload
                    )
            await record("completed", None)
        except asyncio.CancelledError:
            terminal_status = "cancelled"
            await record(
                "cancelled",
                {
                    "code": "cancelled",
                    "message": "The operator cancelled this turn",
                    "retryable": False,
                },
            )
            raise
        except OperatorProviderUnavailableError as exc:
            terminal_status = "failed"
            terminal_exc = exc
            await record(
                "failed",
                {
                    "code": "provider_unavailable",
                    "message": str(exc),
                    "retryable": False,
                },
            )
        except OperatorExecutionRootError as exc:
            terminal_status = "failed"
            terminal_exc = exc
            await record(
                "failed",
                {
                    "code": "service_failure",
                    "message": str(exc),
                    "retryable": False,
                },
            )
        except Exception as exc:  # noqa: BLE001
            terminal_status = "failed"
            terminal_exc = exc
            _log.exception("Operator turn failed: %s", request_id)
            # A canonical run only exists once setup_agent_persist() has
            # returned (live is not None); an exception before that point --
            # history compilation, provider selection, branch/run-dir setup --
            # has no run to point at, so say that plainly instead of guessing.
            # setup_agent_persist() can also commit the session row and then
            # fail on a later step of the same setup, leaving `live` None even
            # though a durable record exists -- recover that row before
            # concluding nothing was recorded.
            from lionhub.state.compat import refusal_in

            original_refusal = refusal_in(exc)
            refusal = original_refusal
            orphaned_session = None
            recovery_complete = run_dir is None
            recovery_cancelled = None
            # A refused setup was writing to a store in compatibility mode, which refuses this
            # recovery (ADR-0128 A.1), so its rows are left as they stand.
            if live is None and run_dir is not None and refusal is None:
                # cancel() uses Task.cancel(), which bypasses an AnyIO shield in this
                # task. Own the bounded recovery task and hold cancellation while it
                # settles so its observation cannot outlive the terminal record.
                recovery = asyncio.create_task(_recover_setup_session(run_dir.run_id))
                while not recovery.done():
                    try:
                        await asyncio.wait((recovery,))
                    except asyncio.CancelledError as cancel_exc:
                        recovery_cancelled = recovery_cancelled or cancel_exc
                try:
                    recovery_complete, orphaned_session = recovery.result()
                    if not recovery_complete:
                        _log.warning("Operator turn %s: setup recovery timed out", request_id)
                except asyncio.CancelledError:
                    recovery_complete = False
                    _log.warning("Operator turn %s: setup recovery was cancelled", request_id)
                except Exception as recovery_exc:  # noqa: BLE001
                    recovery_complete = False
                    _log.warning(
                        "Operator turn %s: setup recovery failed", request_id, exc_info=True
                    )
                    from lionhub.state.db import (
                        ForeignLineageError,
                        SchemaMigrationRequiredError,
                        SchemaTooNewError,
                        UnrecognizedStoreError,
                    )

                    refusal = refusal_in(recovery_exc)
                    if refusal is None and isinstance(
                        recovery_exc,
                        (
                            ForeignLineageError,
                            SchemaMigrationRequiredError,
                            SchemaTooNewError,
                            UnrecognizedStoreError,
                        ),
                    ):
                        # The recovery opens the store natively, and a store another application
                        # manages, one at a later schema than this package, or one holding tables
                        # this package never creates refuses that open. A store requiring explicit
                        # migration also refuses until the operator runs the migration.
                        refusal = recovery_exc
            if live is not None:
                run_id = live["session_id"]
                evidence = f"open the run at /runs/{run_id} for its status and history"
                details: dict[str, Any] = {"runId": run_id, "href": f"/runs/{run_id}"}
            elif orphaned_session is not None:
                run_id = orphaned_session["id"]
                evidence = f"open the run at /runs/{run_id} for its status and history"
                details = {"runId": run_id, "href": f"/runs/{run_id}"}
            elif recovery_complete:
                evidence = "no run was recorded for this turn before it failed"
                details = {"runId": None}
            else:
                evidence = "run recovery did not complete"
                details = {}
            if refusal is not None:
                # The store refused a write in compatibility mode (ADR-0128 D6), including
                # one of the setup writes themselves, or refused the recovery's native open as
                # a store another application manages or at a later schema: stopping here did not
                # need a retry, and the turn's own run details point at the refused write's run.
                await record(
                    "failed",
                    {
                        "code": "store_refused",
                        "message": (
                            f"{refusal}; run recovery did not complete"
                            if not recovery_complete and refusal is not original_refusal
                            else str(refusal)
                        ),
                        "retryable": False,
                        "details": details,
                    },
                )
            else:
                await record(
                    "failed",
                    {
                        "code": "model_failure",
                        "message": (
                            f"The Operator engine failed ({type(exc).__name__}); {evidence}."
                        ),
                        "retryable": True,
                        "details": details,
                    },
                )
            if recovery_cancelled is not None:
                raise recovery_cancelled from exc
        finally:
            # An exception handler may itself be interrupted before it records an
            # outcome (for example while recovering a partially created run).
            # Every managed turn still needs one terminal record after cleanup.
            if deferred_outcome is None:
                interrupted = sys.exc_info()[1]
                if isinstance(interrupted, asyncio.CancelledError):
                    terminal_status = "cancelled"
                    deferred_outcome = "cancelled"
                    deferred_error = {
                        "code": "cancelled",
                        "message": "The operator cancelled this turn",
                        "retryable": False,
                    }
                else:
                    terminal_status = "failed"
                    deferred_outcome = "failed"
                    deferred_error = {
                        "code": "service_failure",
                        "message": "The Operator turn ended before its outcome was recorded",
                        "retryable": False,
                    }
                self._finishing_turns.add(request_id)
            # The deferred finish runs in a finally of its own, so a step before it that
            # raises -- a cancel landing in the checkpoint write included -- cannot leave the
            # turn's record unwritten for startup recovery. A cancel in the checkpoint write
            # must not skip teardown either: it is held and re-raised once both records exist.
            early_failure: BaseException | None = None
            try:
                # Publish the final checkpoint before marking the canonical
                # session terminal. Queued resume workers use that transition as
                # the hand-off boundary.
                if run_branch is not None and run_dir is not None:
                    try:
                        with suppress(Exception):
                            await write_resumable_operator_snapshot(
                                run_branch, run_dir.branches_dir
                            )
                    except BaseException as exc:  # a cancel here must not skip teardown
                        early_failure = exc
                if engine_link_task is not None:
                    # Settle the stamp before teardown closes the db handle it
                    # borrowed. A turn that ends before the mirror mints the row
                    # must not wait out the retry window here: cancel, then make
                    # one last attempt on a short-lived handle of our own. A miss
                    # is cosmetic and self-heals on the conversation's next turn,
                    # which carries the same provider session id.
                    if not engine_link_task.done():
                        engine_link_task.cancel()
                    # asyncio.wait never raises the task's own outcome, so a cancel it raises is
                    # this turn's: held like the checkpoint's, not swallowed.
                    while not engine_link_task.done():
                        try:
                            await asyncio.wait((engine_link_task,))
                        except asyncio.CancelledError as exc:
                            early_failure = early_failure or exc
                    if engine_session_uid is not None and not (
                        not engine_link_task.cancelled()
                        and engine_link_task.exception() is None
                        and engine_link_task.result()
                    ):
                        # Held like the task above: a cancel here must not skip teardown.
                        last_link = asyncio.ensure_future(
                            _link_engine_child_once(
                                engine_session_uid, parent_run_id=live["session_id"]
                            )
                        )
                        while not last_link.done():
                            try:
                                await asyncio.wait((last_link,))
                            except asyncio.CancelledError as exc:
                                early_failure = early_failure or exc
                        if not last_link.cancelled() and last_link.exception() is not None:
                            _log.warning(
                                "engine child link failed for session %s: %r",
                                engine_session_uid[:8],
                                last_link.exception(),
                            )
                if live is not None:
                    # Teardown runs to its end through a cancel, held like the checkpoint's:
                    # interrupted, it would leave the session and run.json as they stood and
                    # lose the status a refusal decided.
                    teardown = asyncio.ensure_future(
                        cli_runs.teardown_agent_persist(
                            live,
                            status=terminal_status,
                            exception=terminal_exc,
                        )
                    )
                    while not teardown.done():
                        try:
                            await asyncio.wait((teardown,))
                        except asyncio.CancelledError as exc:
                            early_failure = early_failure or exc
                    if not teardown.cancelled() and teardown.exception() is None:
                        status = teardown.result()
                        lost = cli_runs.lost_terminal_write(
                            live, requested=terminal_status, exception=terminal_exc, returned=status
                        )
                        if lost is not None:
                            run_id = live["session_id"]
                            terminal_status = (
                                "cancelled" if deferred_outcome == "cancelled" else "failed"
                            )
                            error = dict(deferred_error or {"code": "service_failure"})
                            previous = error.get("message", "")
                            error.update(
                                message=(
                                    f"{previous} The state store could not confirm the "
                                    f"{lost['status']} status for Session {run_id}. "
                                    f"The recorded status is {status}."
                                ).lstrip(),
                                retryable=False,
                                details={
                                    **error.get("details", {}),
                                    "runId": run_id,
                                    "href": f"/runs/{run_id}",
                                },
                            )
                            await record(terminal_status, error)
                        elif _in_compatibility_mode(live.get("db")):
                            # In compatibility mode run.json records the status teardown
                            # decided, as `li agent`'s does: a turn the engine finished fails
                            # when the store refused one of its writes (ADR-0128 D6). Only a
                            # terminal status takes over: teardown reads the session row back
                            # when it fails with an ordinary error, and a row still `running`
                            # must not land in run.json as a non-terminal status beside its
                            # end time.
                            from lionhub.state.db import SESSION_TERMINAL_STATUSES

                            if status in SESSION_TERMINAL_STATUSES:
                                terminal_status = status
            finally:
                # Write the turn record after cleanup, including when an earlier
                # cleanup step raises. Compatibility mode uses teardown's status.
                finish = asyncio.ensure_future(
                    self._finish_turn_after_teardown(
                        request_id,
                        terminal_status,
                        live,
                        recorded_outcome=deferred_outcome,
                        recorded_error=deferred_error,
                    )
                )
                while not finish.done():
                    try:
                        await asyncio.wait((finish,))
                    except asyncio.CancelledError as exc:
                        early_failure = early_failure or exc
            if run_branch is not None and run_dir is not None:
                if opening_write is not None:
                    # its thread writes whatever happens to this wait, so the wait holds through any
                    # number of cancels and `running` lands before the terminal record; a failure the
                    # turn stopped waiting for is logged here, once
                    while not opening_write.done():
                        with suppress(asyncio.CancelledError, Exception):
                            await asyncio.wait((opening_write,))
                    if not opening_write.cancelled():
                        failure = opening_write.exception()
                        if failure is not None and failure is not terminal_exc:
                            _log.error(
                                "Operator turn %s: its opening run.json write failed",
                                request_id,
                                exc_info=failure,
                            )
                try:
                    final_provider, final_model = resolve_operator_provider_model(engine_turn)
                    terminal_write = asyncio.ensure_future(
                        asyncio.to_thread(
                            run_dir.write_manifest,
                            {
                                "kind": "agent",
                                "agent_name": "Operator",
                                "branch_id": str(run_branch.id),
                                "session_id": live["session_id"] if live is not None else None,
                                "provider": final_provider,
                                "model": final_model,
                                "status": terminal_status,
                                "started_at": started_at or time.time(),
                                "ended_at": time.time(),
                            },
                        )
                    )
                    # Held like the other records: a cancel that lands while this write is in
                    # flight waits for it, so run.json is not left `running`.
                    while not terminal_write.done():
                        try:
                            await asyncio.wait((terminal_write,))
                        except asyncio.CancelledError as exc:
                            early_failure = early_failure or exc
                    terminal_write.result()
                except Exception:
                    # The run's record keeps its last status; say why, as the opening
                    # write's failure is said.
                    _log.error(
                        "Operator turn %s: its terminal run.json write failed",
                        request_id,
                        exc_info=True,
                    )
            ready.set()
            if early_failure is not None:
                raise early_failure

    async def _finish_turn_after_teardown(
        self,
        request_id: str,
        terminal_status: str,
        live: dict[str, Any] | None,
        *,
        recorded_outcome: str | None = None,
        recorded_error: dict[str, Any] | None = None,
    ) -> None:
        """Write a turn's record after teardown has decided the run's status.

        In compatibility mode, the record follows the status teardown decided and a refused
        write fails the turn. A lost terminal write is reflected in the recorded outcome and error.
        Preserve the recorded error when the outcome is unchanged, including on cancellation.
        Log a turn-record failure so the final run.json write can still proceed.
        """
        outcome = _TURN_OUTCOME_BY_STATUS.get(terminal_status, "failed")
        error = recorded_error
        refusal = (
            live.get("store_refusal")
            if live is not None and _in_compatibility_mode(live.get("db"))
            else None
        )
        if refusal is not None:
            # Teardown's own write was refused: the turn fails with that refusal, which is not
            # retryable work, whatever the engine reached -- a retryable engine failure included.
            outcome = "failed"
            run_id = live["session_id"]
            error = {
                "code": "store_refused",
                "message": str(refusal),
                "retryable": False,
                "details": {"runId": run_id, "href": f"/runs/{run_id}"},
            }
        elif outcome == "failed" and outcome != recorded_outcome:
            decided = live.get("terminal_reason") if live is not None else None
            error = {
                "code": "service_failure",
                "message": (
                    decided[1]
                    if decided and decided[0] == terminal_status
                    else f"The turn's run ended {terminal_status} while it was torn down"
                ),
                "retryable": False,
            }
        try:
            await self.store.finish_turn(request_id, outcome=outcome, error=error)
        except Exception:  # noqa: BLE001 -- run.json must still be written
            _log.exception("Operator turn %s: its record could not be finished", request_id)

    def _cancel_task_once(self, request_id: str, task: asyncio.Task) -> None:
        # A marker may already be persisted even if its cancellation never
        # reached the task. Conversely, do not inject a second cancellation
        # while the first one is unwinding cleanup. A guarded Task.cancelling()
        # cannot tell whether cancellation was delivered on Python 3.10.
        if request_id not in self._cancel_delivered and task.cancel():
            self._cancel_delivered.add(request_id)

    async def cancel(self, conversation_id: str, request_id: str) -> dict[str, Any]:
        await self.ensure_started()
        result = await self.store.request_cancel(conversation_id, request_id)
        task = self._tasks.get(request_id)
        nonterminal = result["status"] not in {"completed", "failed", "cancelled"}
        if task is not None and not task.done():
            self._cancel_task_once(request_id, task)
        if nonterminal and request_id not in self._managed_turns:
            # Do not rely on the task's coroutine body having started: a task
            # cancelled immediately after create_task() never enters its
            # try/except. finish_turn is idempotent with the running task's
            # cancellation cleanup.
            # A managed turn writes its record after teardown. Only a task that
            # never reached that cleanup needs this fallback.
            await self.store.finish_turn(
                request_id,
                outcome="cancelled",
                error={
                    "code": "cancelled",
                    "message": "The operator cancelled this turn",
                    "retryable": False,
                },
            )
        return result

    async def decide(
        self,
        conversation_id: str,
        proposal_id: str,
        *,
        allow: bool,
        expected_command_hash: str | None,
        expected_target_version: str | None,
        principal: DecisionPrincipal | None = None,
    ) -> dict[str, Any]:
        """Decide a proposal, recording the verified *principal* when one is given.

        *principal* comes from the decision-capability store, never from a caller's
        identity string. The store writes it with the decision in one transaction.
        """
        await self.ensure_started()
        before = await self.store.get_proposal(proposal_id)
        if before["conversationId"] != conversation_id:
            raise OperatorConflictError("Proposal does not belong to this conversation")

        try:
            # Validation, audit insertion, and the pending -> executing claim
            # share one SQLite transaction. A concurrent allow therefore sees
            # executing and cannot invoke the application command again.
            proposal = await self.store.decide_proposal(
                conversation_id,
                proposal_id,
                allow=allow,
                expected_command_hash=expected_command_hash,
                expected_target_version=expected_target_version,
                audit=True,
                claim_execution=True,
                principal=principal,
            )
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, OperatorConflictError):
                raise
            raise OperatorAuditUnavailableError("Mutation audit is unavailable") from exc

        if not allow:
            return self._proposal_result(proposal)

        if proposal["commandType"] == "provider_permission":
            return self._proposal_result(proposal)
        if not proposal.get("_claimedExecution"):
            return self._proposal_result(proposal)

        if proposal["commandType"] == "cancel":
            from .cancel_run import await_cancel_completion

            return await await_cancel_completion(
                self._execute_claimed_proposal(conversation_id, proposal_id, proposal),
                audit_persistence_failure=partial(
                    self._audit_cancel_persistence_failure, proposal_id
                ),
            )
        return await self._execute_claimed_proposal(conversation_id, proposal_id, proposal)

    async def _audit_cancel_persistence_failure(
        self, proposal_id: str, error: CancelPersistenceError
    ) -> dict[str, Any]:
        from .cancel_run import CancelFailureReason

        reason = CancelFailureReason.STATE_WRITE_FAILED.value
        try:
            proposal = await self.store.complete_proposal(
                proposal_id,
                status="failed",
                error_code=reason,
                result={
                    "status": "indeterminate",
                    "reason": reason,
                    "message": str(error),
                    "signal_sent": error.signal_sent,
                    "failed_entity_kind": error.entity_type,
                    "run_untouched": None,
                },
                audit=True,
            )
        except Exception as exc:  # noqa: BLE001
            raise OperatorAuditUnavailableError(
                "Command outcome is indeterminate; reconciliation is required"
            ) from exc
        return self._proposal_result(proposal)

    async def _execute_claimed_proposal(
        self, conversation_id: str, proposal_id: str, proposal: dict[str, Any]
    ) -> Any:
        try:
            # Re-fingerprint after the durable execution claim and immediately
            # before invoking the application service. A changed or removed
            # playbook fails closed without executing the approved command.
            await _verify_application_target(proposal)
        except ApplicationTargetConflictError as exc:
            _log.warning("Operator application target conflict: %s", proposal_id)
            stale_result: dict[str, Any] = {"message": str(exc)}
            if proposal["commandType"] == "cancel":
                stale_result["run_untouched"] = True
            try:
                proposal = await self.store.complete_proposal(
                    proposal_id,
                    status="conflict",
                    error_code="stale_context",
                    result=stale_result,
                    audit=True,
                )
            except Exception as persist_exc:  # noqa: BLE001
                raise OperatorAuditUnavailableError(
                    "Target conflict outcome is indeterminate; reconciliation is required"
                ) from persist_exc
            return self._proposal_result(proposal)

        try:
            command = proposal["command"]
            if (version := proposal.get("targetVersion")) is not None:
                name = (
                    command["action_playbook"].removesuffix(".playbook.yaml").removesuffix(".yaml")
                )
                command = {
                    **command,
                    "action_playbook": f"global/{name}",
                    "_playbook_version": version,
                }
            result = await self.command_executor(proposal["commandType"], command)
        except Exception as exc:  # noqa: BLE001
            if proposal["commandType"] == "cancel":
                from lionhub.orchestration.kill import CancelPersistenceError

                if isinstance(exc, CancelPersistenceError):
                    raise
            # A launch that failed before recording an invocation has nothing
            # durable to point at; one that failed after has an invocation_id
            # attached by _execute_application_command.
            invocation_id = getattr(exc, "invocation_id", None)
            if invocation_id:
                evidence = f"open invocation {invocation_id} at /invocations/{invocation_id}"
                details: dict[str, Any] = {
                    "invocationId": invocation_id,
                    "href": f"/invocations/{invocation_id}",
                }
            else:
                evidence = "no invocation was recorded for this command before it failed"
                details = {"invocationId": None}
            public_message = f"Application command failed ({type(exc).__name__}); {evidence}."
            _log.exception("Operator application command failed: %s", proposal_id)
            try:
                proposal = await self.store.complete_proposal(
                    proposal_id,
                    status="failed",
                    error_code="service_failure",
                    result={"message": public_message, "details": details},
                    audit=True,
                )
            except Exception as persist_exc:  # noqa: BLE001
                # The application was attempted but its terminal audit could
                # not be committed. Leave the durable claim executing so an
                # automatic retry cannot duplicate an indeterminate command.
                _log.exception(
                    "Operator command failure outcome could not be audited: %s",
                    proposal_id,
                )
                raise OperatorAuditUnavailableError(
                    "Command outcome is indeterminate; reconciliation is required"
                ) from persist_exc
            return self._proposal_result(proposal)

        try:
            proposal = await self.store.complete_proposal(
                proposal_id,
                status="succeeded",
                result=result,
                audit=True,
            )
        except Exception as exc:  # noqa: BLE001
            # Execution happened. Never rewrite this as a safe failure or run
            # it again: the executing claim and idempotency key intentionally
            # remain for manual reconciliation.
            _log.exception("Operator command result audit failed: %s", proposal_id)
            raise OperatorAuditUnavailableError(
                "Command outcome is indeterminate; reconciliation is required"
            ) from exc
        href = result.get("href")
        if isinstance(href, str):
            label = "Open run" if result.get("run_id") else "Open launch invocation"
            await self.store.append_frame(
                conversation_id,
                proposal["requestId"],
                "text",
                {
                    "content": f"[{label}]({href})",
                    "format": "markdown",
                    "role": "assistant",
                },
            )
        return self._proposal_result(proposal)

    @staticmethod
    def _proposal_result(proposal: dict[str, Any]) -> dict[str, Any]:
        status = proposal["status"]
        wire_status = {
            "confirmed": "executing",
            "cancelled": "failed",
        }.get(status, status)
        return {
            "proposalId": proposal["id"],
            "status": wire_status,
            "result": proposal.get("result"),
            "error": (
                {
                    "code": proposal.get("errorCode") or "denied",
                    "message": (
                        "The approved target changed before execution"
                        if proposal.get("errorCode") == "stale_context"
                        else "Cancellation state could not be recorded; the outcome is indeterminate"
                        if proposal.get("errorCode") == "cancel_state_write_failed"
                        else "Permission was not granted"
                    ),
                    "retryable": False,
                }
                if status in {"cancelled", "failed", "expired", "conflict"}
                else None
            ),
        }


_COORDINATOR: OperatorCoordinator | None = None


def get_operator_coordinator() -> OperatorCoordinator:
    global _COORDINATOR
    if _COORDINATOR is None:
        _COORDINATOR = OperatorCoordinator()
    return _COORDINATOR


async def reset_operator_coordinator_for_testing(
    coordinator: OperatorCoordinator | None = None,
) -> OperatorCoordinator:
    global _COORDINATOR
    if _COORDINATOR is not None:
        with suppress(Exception):
            await _COORDINATOR.shutdown()
    _COORDINATOR = coordinator or OperatorCoordinator()
    return _COORDINATOR
