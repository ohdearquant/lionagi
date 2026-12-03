# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0071 Amendment 1: posting, reading, retrying and cancelling task requests, and
their terminal notice."""

from __future__ import annotations

import socket
import subprocess
import time
import uuid

import psutil
import pytest
from sqlalchemy import bindparam, text
from sqlalchemy.types import JSON

from lionagi.ln._proc import raw_create_time
from lionhub.orchestration import spawn as _spawn
from lionhub.orchestration.scheduler import subprocess as _subprocess
from lionhub.orchestration.scheduler import task_notice, task_runs
from lionhub.orchestration.scheduler.worker import reap_expired_leases
from lionhub.serve.daemon.services import task_applications as tasks
from lionhub.serve.daemon.services.task_applications import (
    TaskRequest,
    TaskRequestConflictError,
    TaskRequestNotFoundError,
    TaskRequestRefusedError,
)
from lionhub.serve.mcp import _notify_hook
from lionhub.state.db import StateDB
from lionhub.state.reasons import RunReasons
from lionhub.state.transitions import Actor, StateReason, TransitionRequest, transition
from tests._state_db_fixtures import db as db

ACTOR = Actor(type="system", id="test-canceller")


@pytest.fixture
def profiles(monkeypatch) -> set[str]:
    known = {"reviewer"}

    def _load(name, *, cwd=None):
        if name not in known:
            raise _spawn.AgentProfileNotFoundError(name)
        return {"name": name}

    monkeypatch.setattr(_spawn, "load_agent_profile", _load)
    return known


async def _schedule(db: StateDB, name: str, *, enabled: bool = True, **fields) -> str:
    schedule_id = str(uuid.uuid4())
    await db.create_schedule(
        {
            "id": schedule_id,
            "name": name,
            "trigger_type": "interval",
            "interval_sec": 60,
            "enabled": enabled,
            "action_kind": "agent",
            "action_model": "test-model",
            "action_prompt": "review {{title}}",
            **fields,
        }
    )
    return schedule_id


async def _raw(db: StateDB, request_id: str) -> dict:
    async with db._read() as conn:
        row = (
            (
                await conn.execute(
                    text("SELECT * FROM schedule_runs WHERE id = :id"), {"id": request_id}
                )
            )
            .mappings()
            .first()
        )
    found = dict(row)
    found["trigger_context"] = task_runs.trigger_context(found["trigger_context"])
    return found


async def _reason(db: StateDB, request_id: str) -> str | None:
    latest = await db.fetch_one(
        "SELECT reason_code FROM status_transitions WHERE entity_id = ? "
        "ORDER BY created_at DESC LIMIT 1",
        (request_id,),
    )
    return latest["reason_code"] if latest else None


async def _merge_context(db: StateDB, request_id: str, values: dict) -> None:
    context = (await _raw(db, request_id))["trigger_context"]
    context.update(values)
    async with db._tx() as conn:
        await conn.execute(
            text("UPDATE schedule_runs SET trigger_context = :tc WHERE id = :id").bindparams(
                bindparam("tc", type_=JSON)
            ),
            {"tc": context, "id": request_id},
        )


async def _start(db: StateDB, request_id: str, *, expires_at: float) -> None:
    result = await transition(
        db,
        TransitionRequest(
            entity_type="schedule_run",
            entity_id=request_id,
            from_state="queued",
            to_state="running",
            reason=StateReason(code=RunReasons.STARTED_OK),
            actor=Actor(type="system", id="w1"),
            idempotency_key=f"claim:{request_id}",
        ),
        patch={"leased_by": "w1", "lease_expires_at": expires_at, "lease_attempts": 1},
    )
    assert result.applied is True


async def _end(db: StateDB, request_id: str, to_state: str = "completed") -> None:
    row = await _raw(db, request_id)
    result = await transition(
        db,
        TransitionRequest(
            entity_type="schedule_run",
            entity_id=request_id,
            from_state="running",
            to_state=to_state,
            reason=StateReason(code=RunReasons.COMPLETED_OK),
            actor=Actor(type="system", id="w1"),
            idempotency_key=f"end:{request_id}",
        ),
        guard={"lease_expires_at": row["lease_expires_at"]},
    )
    assert result.applied is True


async def _post_profile(db: StateDB, **fields) -> str:
    return await tasks.post_task(
        db, TaskRequest(handler="profile:reviewer", payload="look at the diff", **fields)
    )


def _identity(proc: subprocess.Popen) -> dict:
    return {
        "pid": proc.pid,
        "pgid": proc.pid,
        "pid_create_time": raw_create_time(psutil.Process(proc.pid)),
        "pid_host": socket.gethostname(),
        "pid_boot_time": psutil.boot_time(),
        "process_identity_mode": "local",
    }


@pytest.fixture
def live_group():
    proc = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@pytest.fixture
def runs_root(tmp_path, monkeypatch):
    monkeypatch.setattr(task_runs._runs, "RUNS_ROOT", tmp_path)
    return tmp_path


# Posting (A1, A2)


async def test_a_profile_handler_is_checked_at_post_and_stored_by_name(
    db: StateDB, profiles
) -> None:
    request_id = await _post_profile(db)
    row = await _raw(db, request_id)
    assert row["status"] == "queued"
    assert row["schedule_id"] is None
    assert row["action_kind"] == "agent"
    assert task_runs.trigger_context(row["action_args"]) == {
        "action_agent": "reviewer",
        "action_prompt": "look at the diff",
    }
    assert row["trigger_context"]["handler"] == {"kind": "profile", "name": "reviewer"}
    assert row["trigger_context"]["payload"] == "look at the diff"


async def test_a_profile_that_does_not_resolve_is_refused_at_post(db: StateDB, profiles) -> None:
    with pytest.raises(TaskRequestRefusedError, match="does not resolve"):
        await tasks.post_task(db, TaskRequest(handler="profile:nobody", payload="x"))


@pytest.mark.parametrize("payload", [None, "", "   ", {"text": "x"}])
async def test_a_profile_payload_must_be_prompt_text(db: StateDB, profiles, payload) -> None:
    with pytest.raises(TaskRequestRefusedError, match="prompt"):
        await tasks.post_task(db, TaskRequest(handler="profile:reviewer", payload=payload))


@pytest.mark.parametrize(
    "handler", ["reviewer", "agent:reviewer", "profile:", "profile:two words", 7]
)
async def test_a_malformed_handler_is_refused(db: StateDB, profiles, handler) -> None:
    with pytest.raises(TaskRequestRefusedError):
        await tasks.post_task(db, TaskRequest(handler=handler, payload="x"))


async def test_a_schedule_handler_copies_the_schedule_when_posted(db: StateDB) -> None:
    schedule_id = await _schedule(db, "review-pr")
    request_id = await tasks.post_task(
        db, TaskRequest(handler="schedule:review-pr", payload={"title": "fix"})
    )
    await db.update_schedule(schedule_id, action_prompt="changed {{title}}", enabled=False)

    row = await _raw(db, request_id)
    args = task_runs.trigger_context(row["action_args"])
    assert row["action_kind"] == "agent"
    assert args["action_prompt"] == "review {{title}}"
    assert args["action_model"] == "test-model"
    handler = row["trigger_context"]["handler"]
    assert handler["kind"] == "schedule"
    assert handler["name"] == "review-pr"
    assert handler["schedule_id"] == schedule_id
    assert isinstance(handler["copied_at"], float)
    assert row["trigger_context"]["payload"] == {"title": "fix"}


async def test_a_disabled_schedule_is_refused_and_the_refusal_says_so(db: StateDB) -> None:
    await _schedule(db, "off", enabled=False)
    with pytest.raises(TaskRequestRefusedError, match="disabled"):
        await tasks.post_task(db, TaskRequest(handler="schedule:off", payload={"title": "x"}))


async def test_a_missing_schedule_is_refused(db: StateDB) -> None:
    with pytest.raises(TaskRequestRefusedError, match="no schedule"):
        await tasks.post_task(db, TaskRequest(handler="schedule:absent", payload={}))


async def test_a_template_key_the_payload_lacks_is_refused_at_post(db: StateDB) -> None:
    await _schedule(db, "needs-title")
    with pytest.raises(TaskRequestRefusedError, match="title"):
        await tasks.post_task(db, TaskRequest(handler="schedule:needs-title", payload={}))


async def test_a_command_argument_rendering_to_a_flag_is_refused_at_post(
    db: StateDB, monkeypatch
) -> None:
    monkeypatch.setattr(_subprocess, "validate_launch_fields", lambda schedule: "command")
    await _schedule(
        db,
        "run-tool",
        action_kind="command",
        action_prompt=None,
        action_command="tool",
        action_command_args=["{{title}}"],
    )
    with pytest.raises(TaskRequestRefusedError, match="inject a flag"):
        await tasks.post_task(
            db, TaskRequest(handler="schedule:run-tool", payload={"title": "--evil"})
        )


@pytest.mark.parametrize("payload", [["title"], "title", {1: "x"}])
async def test_a_schedule_payload_must_be_an_object_with_string_keys(db: StateDB, payload) -> None:
    await _schedule(db, "shape")
    with pytest.raises(TaskRequestRefusedError):
        await tasks.post_task(db, TaskRequest(handler="schedule:shape", payload=payload))


async def test_an_unsafe_notify_seat_is_refused_at_post(db: StateDB, profiles) -> None:
    with pytest.raises(TaskRequestRefusedError, match="notify_seat"):
        await _post_profile(db, notify_seat="two words")


async def test_a_notify_sender_without_a_posting_directory_is_refused(
    db: StateDB, profiles
) -> None:
    with pytest.raises(TaskRequestRefusedError, match="notify_sender"):
        await _post_profile(db, notify_sender="someone")


async def test_notice_fields_are_kept_on_the_request(db: StateDB, profiles, tmp_path) -> None:
    request_id = await _post_profile(
        db, notify_seat="inbox-a", notify_command="/bin/true", submit_cwd=str(tmp_path)
    )
    notify = (await _raw(db, request_id))["trigger_context"]["notify"]
    assert notify == {
        "seat": "inbox-a",
        "sender": None,
        "command": "/bin/true",
        "cwd": str(tmp_path),
    }


async def test_a_relative_posting_directory_is_refused(db: StateDB, profiles) -> None:
    with pytest.raises(TaskRequestRefusedError, match="absolute"):
        await _post_profile(db, submit_cwd="relative/dir")


# Reading (A7)


async def test_list_filters_by_status_and_by_handler(db: StateDB, profiles) -> None:
    await _schedule(db, "review-pr")
    first = await _post_profile(db)
    second = await tasks.post_task(
        db, TaskRequest(handler="schedule:review-pr", payload={"title": "t"})
    )
    await tasks.cancel_request(db, first, actor=ACTOR)

    queued = await tasks.list_tasks(db, status="queued")
    assert [item["id"] for item in queued] == [second]
    by_profile = await tasks.list_tasks(db, handler="profile:reviewer")
    assert [item["id"] for item in by_profile] == [first]
    assert by_profile[0]["status"] == "cancelled"
    assert by_profile[0]["handler"] == "profile:reviewer"
    assert {item["id"] for item in await tasks.list_tasks(db)} == {first, second}


@pytest.mark.parametrize("limit", [0, tasks.MAX_LIST_LIMIT + 1, True])
async def test_list_refuses_a_limit_out_of_range(db: StateDB, limit) -> None:
    with pytest.raises(TaskRequestRefusedError, match="limit"):
        await tasks.list_tasks(db, limit=limit)


async def test_show_returns_handler_runs_notice_and_retry_of(db: StateDB, profiles) -> None:
    request_id = await _post_profile(db, notify_seat="inbox-a")
    shown = await tasks.show_task(db, request_id)
    assert shown["handler"] == "profile:reviewer"
    assert shown["handler_record"] == {"kind": "profile", "name": "reviewer"}
    assert shown["runs"] == []
    assert shown["notice"] is None
    assert shown["retry_of"] is None
    assert shown["notify"] == {"seat": "inbox-a", "sender": None, "command": None}


async def test_show_of_an_unknown_id_is_not_found(db: StateDB) -> None:
    with pytest.raises(TaskRequestNotFoundError):
        await tasks.show_task(db, "no-such-request")


# Retry (A6)


async def test_retry_is_refused_for_a_request_that_has_not_ended(db: StateDB, profiles) -> None:
    request_id = await _post_profile(db)
    with pytest.raises(TaskRequestRefusedError, match="queued"):
        await tasks.retry_task(db, request_id)


async def test_retry_posts_a_new_row_from_the_old_one_without_resolving_the_schedule(
    db: StateDB,
) -> None:
    schedule_id = await _schedule(db, "review-pr")
    old = await tasks.post_task(
        db, TaskRequest(handler="schedule:review-pr", payload={"title": "t"}, notify_seat="s")
    )
    await tasks.cancel_request(db, old, actor=ACTOR)
    await db.update_schedule(schedule_id, enabled=False)

    new = await tasks.retry_task(db, old)
    old_row, new_row = await _raw(db, old), await _raw(db, new)
    assert new != old
    assert new_row["status"] == "queued"
    assert new_row["trigger_context"]["retry_of"] == old
    for key in ("handler", "payload", "notify"):
        assert new_row["trigger_context"][key] == old_row["trigger_context"][key]
    assert new_row["action_kind"] == old_row["action_kind"]
    assert task_runs.trigger_context(new_row["action_args"]) == task_runs.trigger_context(
        old_row["action_args"]
    )
    assert (await tasks.show_task(db, new))["retry_of"] == old


# Cancel (A6)


async def test_cancel_of_a_queued_request_closes_it(db: StateDB, profiles) -> None:
    request_id = await _post_profile(db)
    result = await tasks.cancel_request(db, request_id, actor=ACTOR)
    assert result["status"] == "cancelled"
    assert (await _raw(db, request_id))["status"] == "cancelled"


async def test_cancel_of_an_ended_request_is_refused(db: StateDB, profiles) -> None:
    request_id = await _post_profile(db)
    await tasks.cancel_request(db, request_id, actor=ACTOR)
    with pytest.raises(TaskRequestRefusedError, match="cancelled"):
        await tasks.cancel_request(db, request_id, actor=ACTOR)


async def test_cancel_of_a_running_request_with_no_run_closes_it(db: StateDB, profiles) -> None:
    request_id = await _post_profile(db)
    await _start(db, request_id, expires_at=time.time() + 300)
    result = await tasks.cancel_request(db, request_id, actor=ACTOR)
    assert result["status"] == "cancelled"
    row = await _raw(db, request_id)
    assert row["status"] == "cancelled"
    assert isinstance(row["trigger_context"]["cancel_requested_at"], float)
    assert await _reason(db, request_id) == RunReasons.CANCELLED_REQUEST


async def test_cancel_of_a_running_request_ends_its_process_group_first(
    db: StateDB, profiles, live_group
) -> None:
    request_id = await _post_profile(db)
    await _start(db, request_id, expires_at=time.time() + 300)
    entry = {"run_id": "run-live", "started_at": time.time(), **_identity(live_group)}
    await _merge_context(db, request_id, {"runs": [entry]})

    result = await tasks.cancel_request(db, request_id, actor=ACTOR)

    assert result["status"] == "cancelled"
    live_group.wait(timeout=10)
    assert live_group.returncode is not None
    row = await _raw(db, request_id)
    assert row["status"] == "cancelled"
    assert row["leased_by"].startswith("cancel:")


async def test_a_cancel_that_loses_its_lease_guard_is_a_repeatable_conflict(
    db: StateDB, profiles
) -> None:
    request_id = await _post_profile(db)
    expiry = time.time() + 300
    await _start(db, request_id, expires_at=expiry)
    stale = await tasks._read_request(db, request_id)
    assert await task_runs.extend_lease(
        db, request_id, observed_expiry=expiry, new_expiry=expiry + 300
    )

    with pytest.raises(TaskRequestConflictError, match="cancel again"):
        await tasks._cancel_running(db, stale, actor=ACTOR, lease_ttl=300)
    assert (await _raw(db, request_id))["status"] == "running"

    result = await tasks.cancel_request(db, request_id, actor=ACTOR)
    assert result["status"] == "cancelled"


async def test_a_run_still_starting_keeps_the_cancel_for_the_reaper(
    db: StateDB, profiles, runs_root
) -> None:
    request_id = await _post_profile(db)
    await _start(db, request_id, expires_at=time.time() + 300)
    started = time.time()
    await _merge_context(db, request_id, {"runs": [{"run_id": "run-new", "started_at": started}]})

    result = await tasks.cancel_request(db, request_id, actor=ACTOR, lease_ttl=30)

    assert result["outcome"] == "cancel_requested"
    row = await _raw(db, request_id)
    assert row["status"] == "running"
    assert row["leased_by"].startswith("cancel:")
    assert row["trigger_context"]["cancel_requested_at"] >= started

    later = started + task_runs.RUN_RECORD_GRACE_SECONDS + 600
    await reap_expired_leases(db, now=later, lease_ttl=30)
    row = await _raw(db, request_id)
    assert row["status"] == "cancelled"
    assert await _reason(db, request_id) == RunReasons.CANCELLED_REQUEST


async def test_the_reaper_closes_a_cancelled_request_with_no_run_and_never_requeues_it(
    db: StateDB, profiles
) -> None:
    request_id = await _post_profile(db)
    now = time.time()
    await _start(db, request_id, expires_at=now - 1)
    await _merge_context(db, request_id, {"cancel_requested_at": now - 5})

    counts = await reap_expired_leases(db, now=now, lease_ttl=30)

    assert counts == {"requeued": 0, "failed": 0}
    assert (await _raw(db, request_id))["status"] == "cancelled"


# Notice (A5)


@pytest.fixture
def deliveries(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def _deliver(run_id, job, status, **kwargs):
        calls.append({"run_id": run_id, "job": job, "status": status, **kwargs})
        return {"attempted": True, "ok": True, "exit_code": 0}

    monkeypatch.setattr(_notify_hook, "deliver_terminal_notice", _deliver)
    return calls


async def _ended_with_notice(db: StateDB, tmp_path) -> str:
    request_id = await _post_profile(db, notify_seat="inbox-a", submit_cwd=str(tmp_path))
    await _start(db, request_id, expires_at=time.time() + 300)
    await _merge_context(
        db,
        request_id,
        {"runs": [{"run_id": "run-1", "started_at": 1.0}, {"run_id": "run-2", "started_at": 2.0}]},
    )
    await _end(db, request_id)
    return request_id


async def test_an_ended_request_is_noticed_once_with_its_last_run(
    db: StateDB, profiles, deliveries, tmp_path
) -> None:
    request_id = await _ended_with_notice(db, tmp_path)

    assert await task_notice.deliver_notices(db) == 1
    assert await task_notice.deliver_notices(db) == 0

    assert len(deliveries) == 1
    call = deliveries[0]
    assert call["run_id"] == "run-2"
    assert call["status"] == "completed"
    assert call["request_id"] == request_id
    assert call["target"] == "inbox-a"
    assert call["job"]["submit_cwd"] == str(tmp_path)
    notice = (await _raw(db, request_id))["trigger_context"]["notice"]
    assert notice["state"] == "delivered"
    assert notice["ok"] is True


async def test_of_two_claims_on_one_notice_only_one_wins(
    db: StateDB, profiles, deliveries, tmp_path
) -> None:
    request_id = await _ended_with_notice(db, tmp_path)
    first = await task_notice.claim_notice(db, request_id, now=time.time())
    second = await task_notice.claim_notice(db, request_id, now=time.time())
    assert first is not None
    assert second is None
    assert not await task_notice.record_notice(
        db, request_id, claim="not-the-claim", outcome={"ok": True}, now=time.time()
    )
    assert await task_notice.record_notice(
        db, request_id, claim=first, outcome={"ok": True, "attempted": True}, now=time.time()
    )


async def test_a_claim_left_delivering_past_the_timeout_is_taken_back(
    db: StateDB, profiles, deliveries, tmp_path
) -> None:
    request_id = await _ended_with_notice(db, tmp_path)
    now = time.time()
    stale_at = now - task_notice.NOTICE_CLAIM_TIMEOUT_SECONDS - 1
    assert await task_notice.claim_notice(db, request_id, now=stale_at) is not None

    assert await task_notice.deliver_notices(db, now=now) == 1
    assert len(deliveries) == 1


async def test_a_fresh_claim_is_not_taken_back(db: StateDB, profiles, deliveries, tmp_path) -> None:
    request_id = await _ended_with_notice(db, tmp_path)
    assert await task_notice.claim_notice(db, request_id, now=time.time()) is not None
    assert await task_notice.deliver_notices(db) == 0
    assert deliveries == []


async def test_no_notice_for_a_request_without_notice_fields_or_still_running(
    db: StateDB, profiles, deliveries, tmp_path
) -> None:
    silent = await _post_profile(db)
    await tasks.cancel_request(db, silent, actor=ACTOR)
    running = await _post_profile(db, notify_seat="inbox-a")
    await _start(db, running, expires_at=time.time() + 300)

    assert await task_notice.deliver_notices(db) == 0
    assert deliveries == []


async def test_a_failed_delivery_is_recorded_as_failed(
    db: StateDB, profiles, monkeypatch, tmp_path
) -> None:
    def _boom(*args, **kwargs):
        raise OSError("no such program")

    monkeypatch.setattr(_notify_hook, "deliver_terminal_notice", _boom)
    request_id = await _ended_with_notice(db, tmp_path)
    assert await task_notice.deliver_notices(db) == 1
    notice = (await _raw(db, request_id))["trigger_context"]["notice"]
    assert notice["state"] == "failed"
    assert "no such program" in notice["error"]


def test_the_delivered_notice_carries_the_request_id(monkeypatch) -> None:
    sent: list[tuple] = []
    monkeypatch.setattr(
        _notify_hook,
        "_deliver",
        lambda argv, payload, env, **kwargs: sent.append((argv, payload)) or {"ok": True},
    )
    outcome = _notify_hook.deliver_terminal_notice(
        "run-9",
        {"kind": "task"},
        "completed",
        target="inbox-a",
        command='["/bin/echo", "{run_id}"]',
        request_id="request-9",
    )
    assert outcome == {"ok": True}
    argv, payload = sent[0]
    assert argv[-1] == "run-9"
    assert payload["request_id"] == "request-9"
    assert payload["run_id"] == "run-9"
