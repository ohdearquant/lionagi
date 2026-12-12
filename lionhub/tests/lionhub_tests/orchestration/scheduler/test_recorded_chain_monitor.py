# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Observe a real scheduler's recorded chain outcome before and after child creation."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio

from lionhub.orchestration.schedule.parsing import _MAX_CHAIN_DEPTH
from lionhub.orchestration.scheduler import engine as scheduler
from lionhub.orchestration.scheduler import subprocess as launcher
from lionhub.orchestration.scheduler.scheduler_state import (
    _DBSchedulerStateService,
    create_skipped_run,
)
from lionhub.serve.cli.monitor import (
    _advance_chains,
    _dispatch_wait,
    _new_chain_state,
    _poll_pending_once,
)
from lionhub.state import db as db_mod
from lionhub.state.db import StateDB
from lionhub.state.reasons import RunReasons, ScheduleReasons
from tests.state.test_chain_decision_readers import _isolated_postgres_store

from ...state.conftest import pg_url  # noqa: F401
from .test_scheduler_occurrence_atomicity import _schedule_row, _seed_dispatched_run_with_session

_SCHEDULE = "chain-schedule"
_PARENT = "chain-parent"
_CHILD_PROMPT = "run the follow-up"


@pytest_asyncio.fixture(params=["sqlite", "postgresql"], loop_scope="function")
async def chain_store(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        path = tmp_path / "state.db"
        monkeypatch.setattr(
            db_mod,
            "settings",
            db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": None}),
        )
        monkeypatch.setattr(db_mod, "DEFAULT_DB_PATH", path)
        async with StateDB(path) as db:
            yield db
        return

    # Recovery scans every dispatched run, so give it its own database even
    # when normal backend tests share a server or test worker.
    async with _isolated_postgres_store(request.getfixturevalue("pg_url"), monkeypatch) as db:
        yield db


async def _seed_session(db, invocation_id, status):
    progression = f"{invocation_id}-progression"
    await db.create_progression(progression)
    await db.create_session(
        {
            "id": f"{invocation_id}-session",
            "progression_id": progression,
            "invocation_id": invocation_id,
            "status": status,
        }
    )


class _ObservedScheduler:
    def __init__(self, db, tmp_path, monkeypatch):
        self.db = db
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.svc = _DBSchedulerStateService(persistent=True)
        self.engine = scheduler.SchedulerEngine(svc=self.svc)
        self.pending = {_PARENT: {}}
        self.done = []
        self.monitor = _new_chain_state(self.pending, chain=True)
        self.processed = 0
        self.waited_before_child = None
        self.followed_child = None
        self.recorded_before_child = None
        self.launches = []
        monkeypatch.setattr(
            scheduler, "time", SimpleNamespace(time=lambda: 1001.0, monotonic=time.monotonic)
        )
        monkeypatch.setattr(launcher, "resolve_li_executable", lambda: (["/usr/bin/true"], None))

    async def tick(self):
        await _poll_pending_once(self.db, self.pending, {}, self.done)
        self.processed = await _advance_chains(
            self.db, self.pending, self.done, chain_state=self.monitor, processed=self.processed
        )

    async def children(self):
        return await self.db.fetch_all(
            "SELECT * FROM schedule_runs WHERE chain_parent_id = ?", (_PARENT,)
        )

    async def parent_snapshot(self):
        history = await self.db.fetch_all(
            "SELECT * FROM status_transitions WHERE entity_type = 'schedule_run' "
            "AND entity_id = ? ORDER BY created_at, id",
            (_PARENT,),
        )
        return await self.db.get_schedule_run(_PARENT), history

    async def assert_invocation(self, parent, *, status, session_id=None):
        invocation = await self.db.get_invocation(parent["invocation_id"])
        assert invocation["status"] == status
        assert invocation["ended_at"] is not None
        expected_refs = [] if session_id is None else [{"kind": "session", "id": session_id}]
        assert (invocation["status_evidence_refs"] or []) == expected_refs

    def observe_launches(
        self,
        *,
        session_status,
        child_exit=0,
        child_status="completed",
        remove_branch=None,
        running_schedule_update=None,
        stop_before_child=False,
    ):
        real_fire = self.engine._fire

        async def observe_fire(schedule, run_id, *, chain_depth=0, **kwargs):
            if chain_depth == 1:
                assert await self.children() == []
                if remove_branch is not None:
                    await self.db.update_schedule(_SCHEDULE, **{remove_branch: None})
                await self.tick()
                self.waited_before_child = _PARENT in self.monitor["awaiting_grace"]
                parent = await self.db.get_schedule_run(_PARENT)
                self.recorded_before_child = _decisions(parent)
                if stop_before_child:
                    raise RuntimeError("interrupted before recording the follow-up")
            return await real_fire(schedule, run_id, chain_depth=chain_depth, **kwargs)

        async def spawn_in_process(argv, invocation_id, *, on_launched, **_):
            await on_launched()
            if _CHILD_PROMPT in argv:
                self.launches.append("child")
                [child] = await self.children()
                assert child["dispatched_at"] is not None
                await self.tick()
                self.followed_child = child["id"] in self.pending
                await _seed_session(self.db, invocation_id, child_status)
                return child_exit, ""
            self.launches.append("parent")
            parent = await self.db.get_schedule_run(_PARENT)
            assert parent["dispatched_at"] is not None and parent["status"] == "running"
            if running_schedule_update is not None:
                # Keep the action in flight until the stored definition has changed.
                await self.db.update_schedule(_SCHEDULE, **running_schedule_update)
            await _seed_session(self.db, invocation_id, session_status)
            return 0, ""

        self.monkeypatch.setattr(self.engine, "_fire", observe_fire)
        self.monkeypatch.setattr(launcher, "spawn_and_wait", spawn_in_process)

    def schedule_fields(self, branch):
        fields = {"action_cwd": str(self.tmp_path)}
        if branch is not None:
            fields[branch] = {
                "kind": "agent",
                "prompt": _CHILD_PROMPT,
                "on_success": None,
                "on_fail": None,
            }
        return fields

    async def create_schedule(self, branch):
        await self.db.create_schedule(_schedule_row(_SCHEDULE, **self.schedule_fields(branch)))

    async def fire(self, *, chain_depth=0):
        schedule = await self.db.get_schedule(_SCHEDULE)
        return await asyncio.wait_for(
            self.engine._fire(
                schedule,
                _PARENT,
                trigger_context={},
                chain_depth=chain_depth,
                expect_next_fire_at=schedule["next_fire_at"],
            ),
            timeout=10,
        )

    async def recover(self, *, session_status, branch):
        await _seed_dispatched_run_with_session(
            self.db,
            sid=_SCHEDULE,
            run_id=_PARENT,
            inv_id="orphan-invocation",
            sess_id="orphan-session",
            session_status=session_status,
        )
        await self.db.update_schedule(_SCHEDULE, **self.schedule_fields(branch))
        await self.engine._reconcile_dispatched_orphans()
        if self.engine._fire_tasks:
            await asyncio.wait_for(asyncio.gather(*tuple(self.engine._fire_tasks)), timeout=10)

    async def wait_exit(self, *, chain=True):
        return await asyncio.to_thread(
            _dispatch_wait, [_PARENT], interval=0, follow=False, chain=chain, max_wait=10
        )

    async def assert_followed(self, *, launches, child_exit, child_status):
        await self.tick()
        assert self.launches == launches
        assert self.waited_before_child is True
        assert self.followed_child is True
        [child] = await self.children()
        assert child["exit_code"] == child_exit
        assert child["status"] == child_status
        assert self.monitor["resolved_roots"] == {_PARENT}
        assert self.monitor["chain_tail_status"][_PARENT] == child_status

    async def assert_resolved_without_child(self):
        await self.tick()
        assert await self.children() == []
        assert self.monitor["awaiting_grace"] == {}
        assert self.monitor["resolved_roots"] == {_PARENT}


@pytest_asyncio.fixture(loop_scope="function")
async def observed(chain_store, tmp_path, monkeypatch):
    scheduler = _ObservedScheduler(chain_store, tmp_path, monkeypatch)
    try:
        yield scheduler
    finally:
        await scheduler.svc.close()


def _decisions(row):
    refs = row.get("status_evidence_refs")
    if isinstance(refs, str):
        refs = json.loads(refs)
    return [ref for ref in refs or [] if ref["kind"] == "chain_decision"]


def _decision(ref):
    return [{"kind": "chain_decision", "v": 1, "ref": ref}]


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["on_fail", "on_success"])
async def test_completed_empty_follows_only_selected_failure_action(observed, branch):
    await observed.create_schedule(branch)
    observed.observe_launches(session_status="running", child_exit=0)

    assert await observed.fire()
    parent = await observed.db.get_schedule_run(_PARENT)
    assert (parent["status"], parent["exit_code"]) == ("failed", 0)
    assert parent["status_reason_code"] == RunReasons.COMPLETED_EMPTY_NO_EVIDENCE
    assert {"kind": "invocation", "id": parent["invocation_id"]} in parent["status_evidence_refs"]
    if branch == "on_fail":
        await observed.assert_followed(
            launches=["parent", "child"], child_exit=0, child_status="completed"
        )
        assert await observed.wait_exit() == 0
        assert observed.recorded_before_child == _decision("on_fail")
        expected = "on_fail"
    else:
        await observed.assert_resolved_without_child()
        assert observed.launches == ["parent"]
        assert await observed.wait_exit() == 1
        expected = "none"
    assert _decisions(parent) == _decision(expected)
    invocation = await observed.db.get_invocation(parent["invocation_id"])
    assert _decisions(invocation) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edit",
    [None, "after-decision", "while-running"],
    ids=[
        "unchanged",
        "removed-after-decision",
        "removed-while-running",
    ],
)
async def test_successful_run_follows_the_selected_action(observed, edit):
    await observed.create_schedule("on_success")
    observed.observe_launches(
        session_status="completed",
        child_status="failed",
        remove_branch="on_success" if edit == "after-decision" else None,
        running_schedule_update={"on_success": None} if edit == "while-running" else None,
    )

    assert await observed.fire()
    await observed.assert_followed(
        launches=["parent", "child"], child_exit=0, child_status="failed"
    )
    # The child process exited cleanly, but its independently stored outcome failed.
    assert await observed.wait_exit() == 1
    assert await observed.wait_exit(chain=False) == 0
    assert observed.recorded_before_child == _decision("on_success")
    parent = await observed.db.get_schedule_run(_PARENT)
    assert (parent["status"], parent["exit_code"]) == ("completed", 0)
    assert _decisions(parent) == _decision("on_success")
    await observed.assert_invocation(
        parent, status="completed", session_id=f"{parent['invocation_id']}-session"
    )
    if edit:
        schedule = await observed.db.get_schedule(_SCHEDULE)
        assert schedule["on_success"] is None


@pytest.mark.asyncio
async def test_success_action_added_while_running_does_not_open_grace(observed):
    await observed.create_schedule(None)
    update = observed.schedule_fields("on_success")
    observed.observe_launches(session_status="completed", running_schedule_update=update)

    assert await observed.fire()
    schedule = await observed.db.get_schedule(_SCHEDULE)
    assert schedule["on_success"] == update["on_success"]
    parent = await observed.db.get_schedule_run(_PARENT)
    assert parent["status"] == "completed"
    assert _decisions(parent) == _decision("none")
    await observed.assert_resolved_without_child()
    assert observed.launches == ["parent"]
    assert await observed.wait_exit() == 0


@pytest.mark.asyncio
async def test_nested_child_follows_its_effective_failure_action(observed, monkeypatch):
    grandchild_prompt = "run the nested failure action"
    fields = observed.schedule_fields("on_success")
    fields["on_success"]["on_fail"] = {
        "kind": "agent",
        "prompt": grandchild_prompt,
        "on_success": None,
        "on_fail": None,
    }
    await observed.db.create_schedule(_schedule_row(_SCHEDULE, **fields))
    observed.observe_launches(session_status="completed", child_status="failed")
    fire = observed.engine._fire
    spawn = launcher.spawn_and_wait
    grandchild_id = None

    async def observe_nested_fire(schedule, run_id, *, chain_depth=0, **kwargs):
        nonlocal grandchild_id
        if chain_depth == 2:
            grandchild_id = run_id
            assert schedule["action_prompt"] == grandchild_prompt
            [child] = await observed.children()
            assert kwargs["chain_parent_id"] == child["id"]
            assert (child["status"], child["exit_code"]) == ("failed", 0)
            assert _decisions(child) == _decision("on_fail")
            assert await observed.db.get_schedule_run(run_id) is None
            await observed.tick()
            assert observed.monitor["awaiting_grace"][child["id"]]["roots"] == {_PARENT}
            assert _PARENT not in observed.monitor["resolved_roots"]
        return await fire(schedule, run_id, chain_depth=chain_depth, **kwargs)

    async def spawn_nested(argv, invocation_id, *, on_launched, **kwargs):
        if grandchild_prompt not in argv:
            return await spawn(argv, invocation_id, on_launched=on_launched, **kwargs)
        await on_launched()
        observed.launches.append("grandchild")
        await observed.tick()
        assert grandchild_id in observed.pending
        await _seed_session(observed.db, invocation_id, "completed")
        return 0, ""

    monkeypatch.setattr(observed.engine, "_fire", observe_nested_fire)
    monkeypatch.setattr(launcher, "spawn_and_wait", spawn_nested)

    assert await observed.fire()
    await observed.tick()
    assert observed.launches == ["parent", "child", "grandchild"]
    parent = await observed.db.get_schedule_run(_PARENT)
    [child] = await observed.children()
    grandchild = await observed.db.get_schedule_run(grandchild_id)
    assert parent["schedule_id"] == child["schedule_id"] == grandchild["schedule_id"] == _SCHEDULE
    assert (grandchild["chain_parent_id"], grandchild["chain_depth"]) == (child["id"], 2)
    assert _decisions(parent) == _decision("on_success")
    assert grandchild["status"] == "completed"
    assert _decisions(grandchild) == _decision("none")
    assert observed.pending == {}
    assert observed.monitor["awaiting_grace"] == {}
    assert observed.monitor["resolved_roots"] == {_PARENT}
    assert observed.monitor["chain_tail_status"][_PARENT] == "completed"
    assert await observed.wait_exit() == 0
    assert (await observed.db.get_schedule(_SCHEDULE))["on_fail"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True], ids=["unchanged", "removed-before-terminal-write"])
async def test_dispatched_startup_recovery_follows_failure_without_exit_code(observed, edit):
    observed.observe_launches(session_status="failed", child_exit=0)
    if edit:
        update_status = observed.svc.update_status

        async def edit_before_terminal_write(entity_type, entity_id, **kwargs):
            if (entity_type, entity_id) == ("schedule_run", _PARENT):
                await observed.db.update_schedule(_SCHEDULE, on_fail=None)
            return await update_status(entity_type, entity_id, **kwargs)

        observed.monkeypatch.setattr(observed.svc, "update_status", edit_before_terminal_write)

    await observed.recover(session_status="failed", branch="on_fail")

    if edit:
        schedule = await observed.db.get_schedule(_SCHEDULE)
        assert schedule["on_fail"] is None
    await observed.assert_followed(launches=["child"], child_exit=0, child_status="completed")
    assert await observed.wait_exit() == 0
    assert observed.recorded_before_child == _decision("on_fail")
    parent = await observed.db.get_schedule_run(_PARENT)
    assert (parent["status"], parent["exit_code"]) == ("failed", None)
    assert _decisions(parent) == _decision("on_fail")
    await observed.assert_invocation(parent, status="failed", session_id="orphan-session")


@pytest.mark.asyncio
async def test_selection_is_none_at_depth_cap(observed):
    await observed.create_schedule("on_success")
    observed.observe_launches(session_status="completed")

    assert await observed.fire(chain_depth=_MAX_CHAIN_DEPTH)

    await observed.assert_resolved_without_child()
    assert observed.launches == ["parent"]
    parent = await observed.db.get_schedule_run(_PARENT)
    assert (parent["status"], parent["chain_depth"]) == ("completed", _MAX_CHAIN_DEPTH)
    assert _decisions(parent) == _decision("none")


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True], ids=["normal", "startup"])
async def test_lost_schedule_run_cas_preserves_winner_and_launches_no_child(observed, startup):
    observed.observe_launches(session_status="failed")
    update_status = observed.svc.update_status
    winner_refs = [{"kind": "schedule", "id": _SCHEDULE}]
    winner_snapshot = None
    scheduler_results = []

    async def finalize_before_scheduler(entity_type, entity_id, **kwargs):
        nonlocal winner_snapshot
        if (entity_type, entity_id, kwargs["new_status"]) != ("schedule_run", _PARENT, "failed"):
            return await update_status(entity_type, entity_id, **kwargs)
        assert await observed.db.update_status(
            "schedule_run",
            _PARENT,
            new_status="timed_out",
            reason_code=RunReasons.TIMED_OUT_DEADLINE,
            reason_summary="The deadline reaper finalized the run first.",
            evidence_refs=winner_refs,
            source="system",
            actor="deadline-reaper",
            expected_statuses={"running"},
        )
        winner_snapshot = await observed.parent_snapshot()
        result = await update_status(entity_type, entity_id, **kwargs)
        scheduler_results.append(result)
        return result

    observed.monkeypatch.setattr(observed.svc, "update_status", finalize_before_scheduler)
    if startup:
        await observed.recover(session_status="failed", branch="on_fail")
    else:
        await observed.create_schedule("on_fail")
        assert await observed.fire()

    assert scheduler_results == [False]
    parent, history = await observed.parent_snapshot()
    assert (parent, history) == winner_snapshot
    assert parent["status"] == "timed_out"
    assert parent["status_evidence_refs"] == winner_refs
    assert await observed.children() == []
    assert observed.launches == ([] if startup else ["parent"])


@pytest.mark.asyncio
async def test_pre_dispatch_failure_resolves_without_waiting_for_failure_action(observed):
    await observed.create_schedule("on_fail")
    observed.observe_launches(session_status="failed")
    observed.monkeypatch.setattr(
        launcher, "resolve_li_executable", lambda: (None, "unavailable in this test")
    )

    assert not await observed.fire()
    await observed.assert_resolved_without_child()
    assert observed.launches == []
    parent = await observed.db.get_schedule_run(_PARENT)
    assert (parent["status"], parent["exit_code"], parent["dispatched_at"]) == (
        "failed",
        None,
        None,
    )
    assert _decisions(parent) == _decision("none")
    await observed.assert_invocation(parent, status="failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True], ids=["normal", "startup"])
@pytest.mark.parametrize("session_status", ["cancelled", "aborted"])
async def test_cancelled_run_follows_the_recorded_failure_action(observed, startup, session_status):
    observed.observe_launches(session_status=session_status, child_exit=0)
    if startup:
        await observed.recover(session_status=session_status, branch="on_fail")
    else:
        await observed.create_schedule("on_fail")
        assert await observed.fire()

    await observed.assert_followed(
        launches=["child"] if startup else ["parent", "child"],
        child_exit=0,
        child_status="completed",
    )
    assert await observed.wait_exit() == 0
    assert observed.recorded_before_child == _decision("on_fail")
    parent = await observed.db.get_schedule_run(_PARENT)
    assert parent["status"] == "cancelled"
    assert _decisions(parent) == _decision("on_fail")
    session_id = "orphan-session" if startup else f"{parent['invocation_id']}-session"
    await observed.assert_invocation(parent, status=session_status, session_id=session_id)


@pytest.mark.asyncio
async def test_scheduler_shutdown_keeps_invocation_evidence_separate(observed):
    await observed.create_schedule("on_fail")

    async def cancel_after_launch(argv, invocation_id, *, on_launched, **_):
        await on_launched()
        await _seed_session(observed.db, invocation_id, "cancelled")
        raise asyncio.CancelledError()

    observed.monkeypatch.setattr(launcher, "spawn_and_wait", cancel_after_launch)
    with pytest.raises(asyncio.CancelledError):
        await observed.fire()

    parent = await observed.db.get_schedule_run(_PARENT)
    assert (parent["status"], parent["status_reason_code"]) == (
        "cancelled",
        RunReasons.CANCELLED_SYSTEM,
    )
    assert parent["dispatched_at"] is not None
    assert parent["status_evidence_refs"] == [{"kind": "schedule", "id": _SCHEDULE}]
    await observed.assert_invocation(
        parent, status="cancelled", session_id=f"{parent['invocation_id']}-session"
    )
    assert await observed.children() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("loses_cas", [False, True], ids=["wins", "loses"])
@pytest.mark.parametrize("failure", ["exception", "deadline"])
async def test_dispatched_launcher_failure_records_none_or_preserves_winner(
    observed, failure, loses_cas
):
    await observed.create_schedule("on_fail")
    winner_snapshot = None

    async def fail_after_launch(argv, invocation_id, *, on_launched, **_):
        nonlocal winner_snapshot
        await on_launched()
        if loses_cas:
            assert await observed.db.update_status(
                "schedule_run",
                _PARENT,
                new_status="failed",
                reason_code=RunReasons.FAILED_EXIT_NONZERO,
                reason_summary="The prior finalizer recorded a nonzero exit.",
                evidence_refs=[{"kind": "invocation", "id": invocation_id}, *_decision("on_fail")],
                source="executor",
                actor="prior-finalizer",
                expected_statuses={"running"},
                record_chain_decision=True,
            )
            winner_snapshot = await observed.parent_snapshot()
        if failure == "deadline":
            raise launcher.SubprocessDeadlineExceededError(
                invocation_id=invocation_id, deadline_seconds=2
            )
        raise RuntimeError("launcher failed after dispatch")

    observed.monkeypatch.setattr(launcher, "spawn_and_wait", fail_after_launch)
    assert await observed.fire()

    parent, history = await observed.parent_snapshot()
    assert parent["dispatched_at"] is not None
    assert await observed.children() == []
    assert await observed.db.list_admin_events(action="status_transition_rejected") == []
    expected_status, expected_reason = (
        ("timed_out", RunReasons.TIMED_OUT_DEADLINE)
        if failure == "deadline"
        else ("failed", RunReasons.FAILED_EXCEPTION)
    )
    if loses_cas:
        assert (parent, history) == winner_snapshot
        assert parent["status_evidence_refs"] == [
            {"kind": "invocation", "id": parent["invocation_id"]},
            *_decision("on_fail"),
        ]
    else:
        assert (parent["status"], parent["status_reason_code"]) == (
            expected_status,
            expected_reason,
        )
        assert parent["status_evidence_refs"] == [
            {"kind": "schedule", "id": _SCHEDULE},
            *_decision("none"),
        ]
    await observed.assert_invocation(parent, status=expected_status)


@pytest.mark.asyncio
async def test_skipped_run_resolves_without_waiting_for_failure_action(observed):
    await observed.create_schedule("on_fail")
    schedule = await observed.db.get_schedule(_SCHEDULE)

    await create_skipped_run(
        observed.svc,
        run_id=_PARENT,
        schedule=schedule,
        trigger_context={},
        now=1001.0,
        reason_code=ScheduleReasons.SKIPPED_OVERLAP,
        reason_summary="Another occurrence already owns this schedule.",
        metadata={},
    )

    await observed.assert_resolved_without_child()
    parent = await observed.db.get_schedule_run(_PARENT)
    assert (parent["status"], parent["exit_code"]) == ("skipped", None)
    assert _decisions(parent) == _decision("none")


@pytest.mark.asyncio
async def test_recorded_failure_action_expires_grace_when_child_does_not_start(observed):
    await observed.create_schedule("on_fail")
    observed.observe_launches(session_status="running", stop_before_child=True)
    update_status = observed.svc.update_status
    terminal_writes = []

    async def record_parent_write(entity_type, entity_id, **kwargs):
        written = await update_status(entity_type, entity_id, **kwargs)
        if (entity_type, entity_id) == ("schedule_run", _PARENT) and kwargs[
            "new_status"
        ] != "running":
            terminal_writes.append((kwargs["evidence_refs"][-1], written))
        return written

    observed.monkeypatch.setattr(observed.svc, "update_status", record_parent_write)
    assert await observed.fire()

    assert terminal_writes == [(_decision("on_fail")[0], True), (_decision("none")[0], False)]
    assert observed.waited_before_child is True
    assert observed.launches == ["parent"]
    assert _PARENT in observed.monitor["awaiting_grace"]
    assert observed.monitor["resolved_roots"] == set()
    await observed.assert_resolved_without_child()
    parent = await observed.db.get_schedule_run(_PARENT)
    assert (parent["status"], parent["exit_code"]) == ("failed", 0)
    assert _decisions(parent) == _decision("on_fail")
    await observed.assert_invocation(
        parent, status="completed_empty", session_id=f"{parent['invocation_id']}-session"
    )
    assert await observed.db.list_admin_events(action="status_transition_rejected") == []
    assert observed.recorded_before_child == _decision("on_fail")
    assert observed.monitor["chain_tail_status"][_PARENT] == "failed"
    assert await observed.wait_exit() == 1


# ADR-0141 Amendment 3: an operator's cancel launches no failure action.


def _mark(*, stale=False, now=None):
    """What `li kill` leaves on a row before it signals the row's process.

    *now* is the clock the row's end is read on: the scheduler's (fixed by the fixture) for an
    invocation it finalizes, the wall clock for a session. A stale mark was written an hour
    before that, far past its grace and margin: a kill that died before removing it.
    """
    return {
        "operator_cancel": {
            "reason_code": RunReasons.CANCELLED_MANUAL_KILL,
            "requested_at": (time.time() if now is None else now) - (3600.0 if stale else 0.0),
            "grace_seconds": 5.0,
        }
    }


def _operator_evidence(row):
    """(evidence, reason, entity type) of each ref recorded beside an operator's cancel."""
    refs = [ref for ref in row["status_evidence_refs"] if ref["kind"] == "operator_cancel"]
    assert all(isinstance(ref["requested_at"], float) for ref in refs if ref["evidence"] == "mark")
    return [(ref["evidence"], ref["reason_code"], ref["entity_type"]) for ref in refs]


async def _stop_session(db, session_id, status, reason, *, marked):
    if marked:
        # What `li kill` leaves on the row before the session records its own end.
        await db.merge_session_node_metadata(session_id, _mark(stale=marked == "stale"))
    assert await db.update_status(
        "session",
        session_id,
        new_status=status,
        reason_code=reason,
        reason_summary="Stopped by the test.",
        source="executor",
        actor="test",
    )


async def _seed_stopped_sessions(db, invocation_id, stops):
    for index, (status, reason, marked) in enumerate(stops):
        session_id = f"{invocation_id}-session-{index}"
        progression = f"{session_id}-progression"
        await db.create_progression(progression)
        await db.create_session(
            {
                "id": session_id,
                "progression_id": progression,
                "invocation_id": invocation_id,
                "status": "running",
            }
        )
        await _stop_session(db, session_id, status, reason, marked=marked)


def _stop_parent_children(observed, stops, *, mark_invocation=False, exit_code=143):
    observed.observe_launches(session_status="completed")
    launch_child = launcher.spawn_and_wait

    async def stop_parent(argv, invocation_id, *, on_launched, **kwargs):
        if _CHILD_PROMPT in argv:
            return await launch_child(argv, invocation_id, on_launched=on_launched, **kwargs)
        await on_launched()
        observed.launches.append("parent")
        if mark_invocation:
            assert await observed.db.merge_invocation_node_metadata_if_running(
                invocation_id,
                _mark(stale=mark_invocation == "stale", now=scheduler.time.time()),
            )
        await _seed_stopped_sessions(observed.db, invocation_id, stops)
        return exit_code, ""

    observed.monkeypatch.setattr(launcher, "spawn_and_wait", stop_parent)


async def _recover_stopped(observed, stops, *, mark_invocation=False):
    observed.observe_launches(session_status="completed")
    (status, reason, marked), *rest = stops
    await _seed_dispatched_run_with_session(
        observed.db,
        sid=_SCHEDULE,
        run_id=_PARENT,
        inv_id="orphan-invocation",
        sess_id="orphan-session",
        session_status="running",
    )
    if mark_invocation:
        # `li kill <invocation>` marks the row before it signals; the children end after.
        assert await observed.db.merge_invocation_node_metadata_if_running(
            "orphan-invocation", _mark(stale=mark_invocation == "stale")
        )
    await _stop_session(observed.db, "orphan-session", status, reason, marked=marked)
    await _seed_stopped_sessions(observed.db, "orphan-invocation", rest)
    await observed.db.update_schedule(_SCHEDULE, **observed.schedule_fields("on_fail"))
    await observed.engine._reconcile_dispatched_orphans()
    if observed.engine._fire_tasks:
        await asyncio.wait_for(asyncio.gather(*tuple(observed.engine._fire_tasks)), timeout=10)


async def _stop(observed, startup, stops, *, mark_invocation=False):
    if startup:
        await _recover_stopped(observed, stops, mark_invocation=mark_invocation)
    else:
        await observed.create_schedule("on_fail")
        _stop_parent_children(observed, stops, mark_invocation=mark_invocation)
        assert await observed.fire()


_MANUAL = RunReasons.CANCELLED_MANUAL_KILL
_OPERATOR_STOPS = {
    "kill": (
        [("cancelled", _MANUAL, False)],
        _MANUAL,
        [("reason_code", _MANUAL, "session")],
    ),
    "forced-kill": (
        [("cancelled", RunReasons.CANCELLED_FORCE_KILL, False)],
        RunReasons.CANCELLED_FORCE_KILL,
        [("reason_code", RunReasons.CANCELLED_FORCE_KILL, "session")],
    ),
    # `li kill` signals first: the live session records the SIGTERM, and the mark decides.
    "kill-after-the-session-ended-itself": (
        [("cancelled", RunReasons.CANCELLED_SIGTERM, True)],
        _MANUAL,
        [("mark", _MANUAL, "session")],
    ),
    "ctrl-c": (
        [("aborted", RunReasons.CANCELLED_SIGINT, False)],
        RunReasons.CANCELLED_SIGINT,
        [("reason_code", RunReasons.CANCELLED_SIGINT, "session")],
    ),
    "every-child-killed": (
        [
            ("cancelled", _MANUAL, False),
            ("cancelled", RunReasons.CANCELLED_SIGTERM, True),
        ],
        _MANUAL,
        [("reason_code", _MANUAL, "session"), ("mark", _MANUAL, "session")],
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True], ids=["normal", "startup"])
@pytest.mark.parametrize("stop", sorted(_OPERATOR_STOPS))
async def test_an_operator_cancel_launches_no_failure_action(observed, startup, stop):
    stops, reason, evidence = _OPERATOR_STOPS[stop]
    await _stop(observed, startup, stops)

    parent = await observed.db.get_schedule_run(_PARENT)
    # The reason beside the decision: status and the monitor read why nothing chained, and the
    # refs say which evidence decided, a reason code or a `li kill` mark with its time.
    assert (parent["status"], parent["status_reason_code"]) == ("cancelled", reason)
    assert _decisions(parent) == _decision("none")
    assert _operator_evidence(parent) == evidence
    assert observed.launches == ([] if startup else ["parent"])
    await observed.assert_resolved_without_child()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True], ids=["normal", "startup"])
async def test_killing_the_invocation_launches_no_failure_action(observed, startup):
    # `li kill <invocation>` marks the invocation row; its child records only the SIGTERM.
    await _stop(
        observed,
        startup,
        [("cancelled", RunReasons.CANCELLED_SIGTERM, False)],
        mark_invocation=True,
    )

    parent = await observed.db.get_schedule_run(_PARENT)
    assert (parent["status"], parent["status_reason_code"]) == (
        "cancelled",
        RunReasons.CANCELLED_MANUAL_KILL,
    )
    assert _decisions(parent) == _decision("none")
    assert _operator_evidence(parent) == [("mark", _MANUAL, "invocation")]
    invocation = await observed.db.get_invocation(parent["invocation_id"])
    assert (invocation["status"], invocation["status_reason_code"]) == (
        "cancelled",
        RunReasons.CANCELLED_MANUAL_KILL,
    )
    await observed.assert_resolved_without_child()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exit_code", "selection"),
    [(143, "none"), (-15, "none"), (-9, "none"), (1, "on_fail")],
    ids=["sigterm-handled", "sigterm", "sigkill", "exit-1"],
)
async def test_a_marked_process_without_children_is_cancelled_only_when_a_signal_ended_it(
    observed, exit_code, selection
):
    # A command run has no child session; `li kill <invocation>` marks the invocation and the
    # process exits. Only a signal's exit code shows the run was stopped rather than failed.
    await observed.create_schedule("on_fail")
    _stop_parent_children(observed, [], mark_invocation=True, exit_code=exit_code)
    assert await observed.fire()

    if selection == "none":
        await observed.assert_resolved_without_child()
    else:
        await observed.assert_followed(
            launches=["parent", "child"], child_exit=0, child_status="completed"
        )
    parent = await observed.db.get_schedule_run(_PARENT)
    assert _decisions(parent) == _decision(selection)
    if selection == "none":
        assert parent["status_reason_code"] == _MANUAL
        assert _operator_evidence(parent) == [("mark", _MANUAL, "invocation")]
    else:
        assert parent["status"] == "failed"
        assert _operator_evidence(parent) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True], ids=["normal", "startup"])
@pytest.mark.parametrize(
    ("stops", "mark_invocation"),
    [
        ([("cancelled", RunReasons.CANCELLED_SIGTERM, False)], "stale"),
        ([("failed", RunReasons.FAILED_EXCEPTION, False)], True),
    ],
    ids=["stale-mark-then-a-system-cancel", "marked-run-that-failed"],
)
async def test_an_invocation_mark_does_not_decide_a_stop_it_did_not_cause(
    observed, startup, stops, mark_invocation
):
    await _stop(observed, startup, stops, mark_invocation=mark_invocation)

    await observed.assert_followed(
        launches=["child"] if startup else ["parent", "child"],
        child_exit=0,
        child_status="completed",
    )
    parent = await observed.db.get_schedule_run(_PARENT)
    assert _decisions(parent) == _decision("on_fail")
    assert parent["status_reason_code"] not in (
        RunReasons.CANCELLED_MANUAL_KILL,
        RunReasons.CANCELLED_FORCE_KILL,
        RunReasons.CANCELLED_SIGINT,
    )
    assert _operator_evidence(parent) == []


_OTHER_STOPS = {
    "sigterm": [("cancelled", RunReasons.CANCELLED_SIGTERM, False)],
    "admin-abort": [("aborted", RunReasons.ABORTED_USER, False)],
    "reaper": [("cancelled", RunReasons.CANCELLED_STALE_AUTO, False)],
    "one-child-killed-one-sigterm": [
        ("cancelled", RunReasons.CANCELLED_MANUAL_KILL, False),
        ("cancelled", RunReasons.CANCELLED_SIGTERM, False),
    ],
    "one-child-interrupted-one-admin-aborted": [
        ("aborted", RunReasons.CANCELLED_SIGINT, False),
        ("aborted", RunReasons.ABORTED_USER, False),
    ],
    "one-child-killed-one-failed": [
        ("cancelled", RunReasons.CANCELLED_MANUAL_KILL, False),
        ("failed", RunReasons.FAILED_EXCEPTION, False),
    ],
    # A mark counts only beside a cancelled or aborted end inside its bound.
    "stale-kill-mark-then-a-system-cancel": [("cancelled", RunReasons.CANCELLED_SIGTERM, "stale")],
    "kill-mark-on-a-session-that-failed": [("failed", RunReasons.FAILED_EXCEPTION, True)],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True], ids=["normal", "startup"])
@pytest.mark.parametrize("stop", sorted(_OTHER_STOPS))
async def test_a_stop_no_operator_asked_for_follows_the_failure_action(observed, startup, stop):
    await _stop(observed, startup, _OTHER_STOPS[stop])

    await observed.assert_followed(
        launches=["child"] if startup else ["parent", "child"],
        child_exit=0,
        child_status="completed",
    )
    assert observed.recorded_before_child == _decision("on_fail")
    parent = await observed.db.get_schedule_run(_PARENT)
    assert _decisions(parent) == _decision("on_fail")
    assert parent["status_reason_code"] not in (
        RunReasons.CANCELLED_MANUAL_KILL,
        RunReasons.CANCELLED_FORCE_KILL,
        RunReasons.CANCELLED_SIGINT,
    )


@pytest.mark.asyncio
async def test_recovery_after_an_unrecorded_daemon_stop_follows_the_failure_action(observed):
    # Stopping the daemon ends each child's group with SIGTERM. When the stopping daemon did
    # not record the run, startup recovery reads those children: not an operator's cancel.
    await _recover_stopped(observed, [("cancelled", RunReasons.CANCELLED_SIGTERM, False)])

    await observed.assert_followed(launches=["child"], child_exit=0, child_status="completed")
    parent = await observed.db.get_schedule_run(_PARENT)
    assert (parent["status"], parent["status_reason_code"]) == (
        "cancelled",
        RunReasons.CANCELLED_SYSTEM,
    )
    assert _decisions(parent) == _decision("on_fail")
