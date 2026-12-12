# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for get_run() reading from StateDB with correct key contract."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

import lionhub.state.db as state_db_mod
from tests._state_path_fixtures import temp_db_path_without_url as temp_db_path_without_url

aiosqlite = pytest.importorskip("aiosqlite", reason="aiosqlite not installed")
fastapi = pytest.importorskip("fastapi", reason="studio extra not installed")

from lionagi_studio_tests.server._state_fixtures import patched_runs_svc as patched_runs_svc
from lionhub.state.db import StateDB  # noqa: E402
from lionhub.state.reasons import RunReasons  # noqa: E402

# Shared seed helpers (mirror test_sessions_detail.py idioms)


async def seed_session(
    db_path: Path,
    *,
    session_id: str,
    status: str = "completed",
    agent_name: str | None = None,
    model: str | None = None,
    started_at: float | None = None,
    ended_at: float | None = None,
    artifacts_path: str | None = None,
    artifact_contract_json: dict | None = None,
    artifact_verification_json: dict | None = None,
    node_metadata: dict | None = None,
    invocation_kind: str = "agent",
    run_id: str | None = None,
) -> None:
    prog_id = f"{session_id}-prog"
    async with StateDB(db_path) as db:
        await db.create_progression(prog_id)
        await db.create_session(
            {
                "id": session_id,
                "progression_id": prog_id,
                "name": f"run-{session_id}",
                "status": status,
                "agent_name": agent_name,
                "model": model,
                "started_at": started_at,
                "ended_at": ended_at,
                "artifacts_path": artifacts_path,
                "artifact_contract_json": artifact_contract_json,
                "artifact_verification_json": artifact_verification_json,
                "node_metadata": node_metadata,
                "invocation_kind": invocation_kind,
                "source_kind": "live",
                "run_id": run_id,
            }
        )


async def seed_branch(
    db_path: Path,
    *,
    branch_id: str,
    session_id: str,
    name: str = "worker",
    model: str = "gpt-5",
    msg_ids: list[str] | None = None,
) -> None:
    prog_id = f"{branch_id}-prog"
    async with StateDB(db_path) as db:
        if msg_ids:
            await db.create_progression(prog_id, msg_ids)
        else:
            await db.create_progression(prog_id)
        await db.create_branch(
            {
                "id": branch_id,
                "created_at": 200.0,
                "name": name,
                "session_id": session_id,
                "progression_id": prog_id,
                "model": model,
                "provider": "openai",
                "agent_name": name,
            }
        )


# Test 1 — get_run returns None for a missing run id


async def test_get_run_returns_none_for_missing_id(patched_runs_svc):
    svc, db_path = patched_runs_svc
    # Create DB file with no matching session
    async with StateDB(db_path) as db:
        await db.create_progression("init")

    result = await svc.get_run("nonexistent-id")
    assert result is None


# Test 2 — get_run returns None when DB file does not exist


async def test_get_run_returns_none_when_db_absent(patched_runs_svc):
    svc, db_path = patched_runs_svc
    # Do NOT create the DB file

    result = await svc.get_run("any-id")
    assert result is None


# Test 3 — get_run returns all required keys for a DB-seeded run


_REQUIRED_KEYS = {
    "id",
    "session_id",
    "run_id",
    "state_root",
    "artifact_root",
    "worker_name",
    "task",
    "status",
    "step_count",
    "started_at",
    "finished_at",
    "model",
    "error",
    "cwd",
    "steps",
    "graph",
    "manifest",
    "branches",
    "artifact_contract_json",
    "artifact_verification_json",
}


async def test_get_run_returns_all_required_keys(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid, status="completed")

    result = await svc.get_run(sid)

    assert result is not None
    missing = _REQUIRED_KEYS - result.keys()
    assert not missing, f"Missing keys in get_run response: {missing}"


async def test_get_run_populates_missing_branch_start_from_creation_time(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    branch_id = f"{sid}-br"
    await seed_session(db_path, session_id=sid, status="cancelled")
    await seed_branch(db_path, branch_id=branch_id, session_id=sid)
    async with StateDB(db_path) as db:
        await db.update_branch(branch_id, status="cancelled", ended_at=278.1)

    result = await svc.get_run(sid)

    assert result is not None
    branch = result["branches"][0]
    assert branch["created_at"] == 200.0
    assert branch["started_at"] == 200.0
    assert branch["ended_at"] == 278.1


# Test 4 — get_run maps session fields to correct response keys


async def test_get_run_maps_session_fields_correctly(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(
        db_path,
        session_id=sid,
        status="failed",
        agent_name="researcher",
        model="openai/gpt-5",
        started_at=1000.0,
        ended_at=2000.0,
    )

    result = await svc.get_run(sid)

    assert result is not None
    assert result["id"] == sid
    assert result["run_id"] is None
    assert result["session_id"] == sid
    assert result["status"] == "failed"
    assert result["worker_name"] == "researcher"
    assert result["model"] == "openai/gpt-5"
    assert result["started_at"] == 1000.0
    assert result["finished_at"] == 2000.0
    # DB-path fields with no direct equivalent
    assert result["error"] is None
    assert result["cwd"] is None
    assert result["manifest"] == {}
    assert result["task"] == ""


async def test_get_run_keeps_session_and_cli_run_identities_distinct(patched_runs_svc):
    svc, db_path = patched_runs_svc
    session_id = str(uuid.uuid4())
    cli_run_id = "20260829T120000-linked"
    await seed_session(db_path, session_id=session_id, run_id=cli_run_id)

    result = await svc.get_run(session_id)

    assert result is not None
    assert result["id"] == session_id
    assert result["session_id"] == session_id
    assert result["run_id"] == cli_run_id


@pytest.mark.usefixtures("temp_db_path_without_url")
async def test_current_run_detail_uses_session_key_and_emits_placeholders(
    patched_runs_svc, monkeypatch
):
    """ADR-0123 row 6. Detail has its own placeholder fields and missing-count defaults."""
    from unittest.mock import AsyncMock

    from lionhub.serve.daemon.services import sessions

    svc, db_path = patched_runs_svc
    session_id, cli_run_id = str(uuid.uuid4()), "fixture-cli-run"
    await seed_session(db_path, session_id=session_id, run_id=cli_run_id)
    async with StateDB(db_path) as db:
        await db.update_session(session_id, total_cost_usd=0.0)
    assert await svc.get_run(cli_run_id) is None
    observed = await svc.get_run(session_id)
    assert observed["id"] == observed["session_id"] == session_id
    assert observed["run_id"] == cli_run_id
    assert (observed["branch_count"], observed["message_count"], observed["total_cost_usd"]) == (
        0,
        0,
        0.0,
    )

    source = await sessions.get_session(session_id)
    assert source["ended_at"] is not None
    # An older reader can omit aggregate evidence. Add distinguishable values for the
    # four placeholder fields to detect accidental pass-through.
    for key in ("branches", "message_stats", "total_cost_usd"):
        source.pop(key)
    source.update(
        task="provided task", manifest={"provided": True}, error="provided error", cwd="/provided"
    )
    monkeypatch.setattr(sessions, "get_session", AsyncMock(return_value=source))
    projected = await svc.get_run(session_id)
    assert projected["status"] == source["status"]
    assert projected["finished_at"] == source["ended_at"]
    assert (projected["task"], projected["manifest"], projected["error"], projected["cwd"]) == (
        "",
        {},
        None,
        None,
    )
    assert (projected["branch_count"], projected["message_count"], projected["total_cost_usd"]) == (
        0,
        0,
        None,
    )


# Test 5 — step_count matches branch count; steps list is populated


async def test_get_run_step_count_and_steps_from_branches(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid)
    await seed_branch(db_path, branch_id=f"{sid}-br1", session_id=sid, name="alpha")
    await seed_branch(db_path, branch_id=f"{sid}-br2", session_id=sid, name="beta")

    result = await svc.get_run(sid)

    assert result is not None
    assert result["step_count"] == 2
    assert isinstance(result["steps"], list)
    assert len(result["steps"]) == 2
    step_names = {s["step"] for s in result["steps"]}
    assert step_names == {"alpha", "beta"}


# Test 6 — artifact_contract_json and artifact_verification_json are passed through


async def test_get_run_passes_artifact_json_fields(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    contract = {"files": ["report.md"], "required": True}
    verification = {"passed": True, "score": 1.0}
    await seed_session(
        db_path,
        session_id=sid,
        artifact_contract_json=contract,
        artifact_verification_json=verification,
    )

    result = await svc.get_run(sid)

    assert result is not None
    assert result["artifact_contract_json"] == contract
    resolved = result["artifact_verification_json"]
    assert {k: v for k, v in resolved.items() if k != "staleness_check"} == verification
    # `verification` has no checked_at/produced, so staleness cannot be derived.
    assert resolved["staleness_check"] == "unknown"


# Test 7 — graph is populated from node_metadata when present


async def test_get_run_graph_from_node_metadata(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    meta = {
        "agents": [{"id": "a1", "name": "Analyst", "model": "gpt-5"}],
        "operations": [{"id": "collect", "agent_id": "a1", "depends_on": []}],
    }
    await seed_session(db_path, session_id=sid, node_metadata=meta)

    result = await svc.get_run(sid)

    assert result is not None
    graph = result["graph"]
    assert graph is not None
    assert len(graph["nodes"]) == 1
    assert graph["nodes"][0]["id"] == "collect"


# Test 8 — graph is None when no node_metadata present


async def test_get_run_graph_is_none_without_node_metadata(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid, node_metadata=None)

    result = await svc.get_run(sid)

    assert result is not None
    assert result["graph"] is None


# Test 9 — steps is None when no branches exist


async def test_get_run_steps_is_none_with_no_branches(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid)

    result = await svc.get_run(sid)

    assert result is not None
    assert result["steps"] is None
    assert result["step_count"] == 0
    assert result["branches"] == []


# Test 10 — HTTP endpoint returns 404 for missing run


def test_get_run_endpoint_returns_404_for_missing(tmp_path, monkeypatch):
    fastapi = pytest.importorskip("fastapi", reason="studio extra not installed")

    db_path = tmp_path / "state.db"
    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", db_path)

    from fastapi.testclient import TestClient

    from lionagi_studio.app import app

    client = TestClient(app, base_url="http://127.0.0.1:8765")
    r = client.get(f"/api/runs/{uuid.uuid4()}")
    assert r.status_code == 404


# Test 11 — detail route satisfies the list Run contract (no field drift)

# The fields the extension's `Run` TS interface (apps/vscode/src/api/types.ts)
# requires from GET /api/runs/{id}. The detail route once dropped these (e.g.
# invocation_id), which erased the failure-reason banner after a detail refresh.
_RUN_CONTRACT_KEYS = {
    "session_id",
    "run_id",
    "id",
    "name",
    "playbook_name",
    "agent_name",
    "invocation_kind",
    "model",
    "provider",
    "effort",
    "status",
    "started_at",
    "ended_at",
    "created_at",
    "updated_at",
    "last_message_at",
    "effective_health",
    "branch_count",
    "message_count",
    "project",
    "project_source",
    "invocation_id",
    "status_reason_code",
    "status_reason_summary",
    "status_evidence_refs",
}


async def test_get_run_satisfies_run_list_contract(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(
        db_path,
        session_id=sid,
        status="failed",
        agent_name="researcher",
        invocation_kind="flow",
    )
    await seed_branch(db_path, branch_id=f"{sid}-br1", session_id=sid, name="alpha")
    await seed_branch(db_path, branch_id=f"{sid}-br2", session_id=sid, name="beta")

    result = await svc.get_run(sid)

    assert result is not None
    missing = _RUN_CONTRACT_KEYS - result.keys()
    assert not missing, f"detail route drifted from Run contract; missing: {missing}"
    # The field whose absence suppressed the reason banner must round-trip.
    assert "invocation_id" in result
    assert result["invocation_kind"] == "flow"
    # branch_count / message_count derive from the hydrated branches, not the JOIN.
    assert result["branch_count"] == 2


async def test_completed_run_has_no_effective_liveness_health(patched_runs_svc):
    """A terminal success is described by status, not a live-process signal."""
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid, status="completed")

    result = await svc.get_run(sid)

    assert result is not None
    assert result["status"] == "completed"
    assert result["effective_health"] is None


@pytest.mark.parametrize(
    "status", ["completed_empty", "failed", "timed_out", "aborted", "cancelled"]
)
async def test_unsuccessful_terminal_run_has_no_false_healthy_liveness(
    patched_runs_svc, status: str
):
    """Terminal outcome remains explicit while inapplicable liveness is absent."""
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid, status=status)

    result = await svc.get_run(sid)

    assert result is not None
    assert result["status"] == status
    assert result["effective_health"] is None


async def test_get_run_surfaces_status_reason(patched_runs_svc):
    """ADR-0057: a failed run surfaces the reason fields the detail banner reads."""
    svc, db_path = patched_runs_svc

    # A run transitioned to failed with a reason round-trips all three fields.
    sid = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid, status="running")
    evidence = [{"type": "log", "path": "/tmp/run.log"}]
    async with StateDB(db_path) as db:
        await db.update_status(
            "session",
            sid,
            new_status="failed",
            reason_code=RunReasons.FAILED_EXIT_NONZERO,
            reason_summary="worker exited with code 1",
            evidence_refs=evidence,
        )

    failed = await svc.get_run(sid)
    assert failed is not None
    assert failed["status"] == "failed"
    assert failed["status_reason_code"] == RunReasons.FAILED_EXIT_NONZERO
    assert failed["status_reason_summary"] == "worker exited with code 1"
    assert failed["status_evidence_refs"] == evidence

    # A run with no recorded reason returns the fields as None, not missing.
    sid2 = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid2, status="completed")
    ok = await svc.get_run(sid2)
    assert ok is not None
    assert ok["status_reason_code"] is None
    assert ok["status_reason_summary"] is None
    assert ok["status_evidence_refs"] is None


async def test_get_run_zombie_recorded_pid_reports_stale(patched_runs_svc, monkeypatch, tmp_path):
    """A "running" row whose recorded pid is confirmed dead must not read
    healthy just because it's inside the (nonexistent) zombie grace window —
    the shared liveness oracle is the single source of truth here."""
    svc, db_path = patched_runs_svc
    import lionhub.orchestration.scheduler.liveness as admin_mod

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    monkeypatch.setattr(admin_mod, "_pid_is_live", lambda _pid: False)

    sid = str(uuid.uuid4())
    await seed_session(
        db_path,
        session_id=sid,
        status="running",
        artifacts_path=str(artifacts),
        node_metadata={"pid": 999999, "pid_create_time": 42.0},
    )

    result = await svc.get_run(sid)
    assert result is not None
    assert result["effective_health"] == "stale"


# get_run() / _build_steps_from_db() over the default 200-message window


async def seed_over_limit_branch(
    db_path: Path,
    *,
    session_id: str,
    branch_id: str,
    count: int = 205,
    action_pair_at: tuple[int, int] | None = None,
    file_path: str = "",
    error_output: str = "",
) -> list[str]:
    """Seed one branch with `count` messages, alternating user/assistant roles.

    When `action_pair_at` is given as (request_index, response_index), those
    two positions hold a paired ActionRequest/ActionResponse instead of a
    plain message, carrying `file_path` and `error_output`.
    """
    msg_ids = [f"{branch_id}-msg-{i}" for i in range(count)]
    await seed_branch(db_path, branch_id=branch_id, session_id=session_id, msg_ids=msg_ids)
    async with StateDB(db_path) as db:
        for i, mid in enumerate(msg_ids):
            if action_pair_at and i == action_pair_at[0]:
                await db.insert_message(
                    {
                        "id": mid,
                        "created_at": 100.0 + i,
                        "content": {
                            "function": "Write",
                            "arguments": {"file_path": file_path},
                            "action_response_id": msg_ids[action_pair_at[1]],
                        },
                        "sender": "worker",
                        "recipient": "user",
                        "role": "action",
                        "node_metadata": {"lion_class": "ActionRequest"},
                    }
                )
            elif action_pair_at and i == action_pair_at[1]:
                await db.insert_message(
                    {
                        "id": mid,
                        "created_at": 100.0 + i,
                        "content": {"function": "Write", "output": error_output},
                        "sender": "worker",
                        "recipient": "user",
                        "role": "action",
                        "node_metadata": {"lion_class": "ActionResponse"},
                    }
                )
            else:
                await db.insert_message(
                    {
                        "id": mid,
                        "created_at": 100.0 + i,
                        "content": {"text": f"m{i}"},
                        "sender": "worker",
                        "recipient": "user",
                        "role": "assistant" if i % 2 else "user",
                        "node_metadata": {},
                    }
                )
    return msg_ids


async def test_get_run_over_limit_session_uses_full_counts_and_window_metadata(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid, status="completed")
    await seed_over_limit_branch(db_path, session_id=sid, branch_id=f"{sid}-br", count=205)

    result = await svc.get_run(sid)

    assert result is not None
    branch = result["branches"][0]
    assert result["message_count"] == 205
    assert branch["message_total"] == 205
    assert branch["message_window_count"] == 200
    assert branch["messages_truncated"] is True
    assert branch["message_has_older"] is True
    assert len(branch["messages"]) == 200
    assert result["message_next_cursor"]
    assert result["message_stats"]["message_count"] == 205


async def test_get_run_over_limit_session_computes_full_aggregates_from_all_messages(
    patched_runs_svc,
):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    branch_id = f"{sid}-br"
    await seed_session(db_path, session_id=sid, status="completed")
    # The action pair sits at the oldest two positions, outside the newest-200 window.
    await seed_over_limit_branch(
        db_path,
        session_id=sid,
        branch_id=branch_id,
        count=205,
        action_pair_at=(0, 1),
        file_path="/tmp/outside_window.txt",
        error_output="process exited with code 1.",
    )

    result = await svc.get_run(sid)

    assert result is not None
    stats = result["message_stats"]
    assert stats["tool_call_count"] == 1
    assert stats["error_count"] == 1
    assert "/tmp/outside_window.txt" in stats["files"]
    assert any(e["output"] == "process exited with code 1." for e in stats["errors"])

    branch = result["branches"][0]
    window_ids = {m["id"] for m in branch["messages"]}
    assert f"{branch_id}-msg-0" not in window_ids
    assert f"{branch_id}-msg-1" not in window_ids


async def test_build_steps_from_db_uses_full_branch_stats_for_windowed_messages(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid, status="completed")
    await seed_over_limit_branch(db_path, session_id=sid, branch_id=f"{sid}-br", count=205)

    result = await svc.get_run(sid)

    assert result is not None
    step = result["steps"][0]
    assert step["result"]["message_count"] == 205
    assert step["result"]["roles"] == {"user": 103, "assistant": 102}


async def test_build_steps_from_db_zero_db_aggregate_is_not_swallowed_by_progression_length(
    patched_runs_svc,
):
    """A stale progression referencing pruned/never-persisted message ids aggregates to a
    real DB message_count of 0; the step result must report that 0, not fall back to the
    (larger, wrong) progression length via a truthiness `x or y` check."""
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    branch_id = f"{sid}-br"
    await seed_session(db_path, session_id=sid, status="completed")
    # Progression references two ids; neither was ever persisted as a message row.
    await seed_branch(db_path, branch_id=branch_id, session_id=sid, msg_ids=["stale-0", "stale-1"])

    result = await svc.get_run(sid)

    assert result is not None
    branch = result["branches"][0]
    assert branch["message_total"] == 2  # progression length, kept separate
    step = result["steps"][0]
    assert step["result"]["message_count"] == 0  # real DB aggregate, not progression length


async def test_get_run_last_message_at_reflects_full_session_not_windowed_page(patched_runs_svc):
    """Regression: last_message_at must report the session's newest message timestamp
    regardless of which page of messages the caller is currently viewing, not the max
    timestamp within the current display window."""
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    branch_id = f"{sid}-br"
    await seed_session(db_path, session_id=sid, status="completed")
    msg_ids = [f"{branch_id}-msg-{i}" for i in range(10)]
    await seed_branch(db_path, branch_id=branch_id, session_id=sid, msg_ids=msg_ids)
    async with StateDB(db_path) as db:
        for i, mid in enumerate(msg_ids):
            await db.insert_message(
                {
                    "id": mid,
                    "created_at": float(i),
                    "content": {"text": f"m{i}"},
                    "sender": "worker",
                    "recipient": "user",
                    "role": "assistant" if i % 2 else "user",
                    "node_metadata": {},
                }
            )
            await db.touch_session_activity(sid, at=float(i))

    page1 = await svc.get_run(sid, message_limit=3, message_cursor=None)
    assert page1 is not None
    branch1 = page1["branches"][0]
    assert [m["id"] for m in branch1["messages"]] == [f"{branch_id}-msg-{i}" for i in (7, 8, 9)]
    assert page1["last_message_at"] == 9.0

    cursor = page1["message_next_cursor"]
    assert cursor

    page2 = await svc.get_run(sid, message_limit=3, message_cursor=cursor)
    assert page2 is not None
    branch2 = page2["branches"][0]
    assert [m["id"] for m in branch2["messages"]] == [f"{branch_id}-msg-{i}" for i in (4, 5, 6)]
    assert page2["last_message_at"] == 9.0


async def test_get_run_route_accepts_message_cursor_and_limit(patched_runs_svc):
    svc, db_path = patched_runs_svc
    sid = str(uuid.uuid4())
    await seed_session(db_path, session_id=sid, status="completed")
    await seed_over_limit_branch(db_path, session_id=sid, branch_id=f"{sid}-br", count=205)

    page1 = await svc.get_run_route(sid, message_limit=3, message_cursor=None)
    assert len(page1["branches"][0]["messages"]) == 3
    cursor = page1["message_next_cursor"]
    assert cursor

    page2 = await svc.get_run_route(sid, message_limit=3, message_cursor=cursor)
    ids1 = {m["id"] for m in page1["branches"][0]["messages"]}
    ids2 = {m["id"] for m in page2["branches"][0]["messages"]}
    assert ids1.isdisjoint(ids2)

    with pytest.raises(fastapi.HTTPException) as exc_info:
        await svc.get_run_route(sid, message_limit=3, message_cursor="not-a-valid-cursor")
    assert exc_info.value.status_code == 400
