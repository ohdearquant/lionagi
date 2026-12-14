# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The durable Operator frame record must be bounded and say when it was capped."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from lionagi_studio.operator import store as store_mod
from lionagi_studio.operator.store import OperatorStore, OperatorValidationError
from lionhub.orchestration.state_store import open_db


async def _start_turn(store: OperatorStore) -> tuple[str, str]:
    conversation = await store.create_conversation(title="Retention")
    conversation_id = conversation["id"]
    accepted = await store.submit_turn(
        conversation_id,
        instruction="hello",
        context={"space": "mission", "route": "/", "filters": {}},
        expected_last_sequence=0,
    )
    request_id = accepted["requestId"]
    assert await store.mark_running(request_id)
    return conversation_id, request_id


async def _stored(store: OperatorStore, request_id: str) -> tuple[int, int]:
    """Return the real row count and payload bytes SQLite holds for one turn."""
    async with open_db(str(store.path())) as db:
        row = await (
            await db.execute(
                "SELECT COUNT(*) AS rows_stored, "
                "COALESCE(SUM(LENGTH(CAST(payload_json AS BLOB))), 0) AS bytes_stored "
                "FROM studio_operator_frames WHERE request_id=?",
                (request_id,),
            )
        ).fetchone()
    return int(row["rows_stored"]), int(row["bytes_stored"])


async def _stored_frame_bytes(store: OperatorStore, request_id: str, frame_type: str) -> int:
    """Return the payload bytes SQLite holds for the one frame of a type in a turn."""
    async with open_db(str(store.path())) as db:
        rows = await (
            await db.execute(
                "SELECT LENGTH(CAST(payload_json AS BLOB)) AS bytes_stored "
                "FROM studio_operator_frames WHERE request_id=? AND frame_type=?",
                (request_id, frame_type),
            )
        ).fetchall()
    assert len(rows) == 1
    return int(rows[0]["bytes_stored"])


@pytest.mark.asyncio
async def test_frame_count_cap_bounds_rows_and_records_what_it_elided(tmp_path, monkeypatch):
    frame_limit = 12
    monkeypatch.setattr(store_mod, "MAX_FRAMES_PER_TURN", frame_limit, raising=False)
    store = OperatorStore(tmp_path / "state.db")
    conversation_id, request_id = await _start_turn(store)

    for index in range(200):
        await store.append_frame(
            conversation_id,
            request_id,
            "text",
            {"content": f"chunk {index}", "format": "plain", "role": "assistant"},
        )

    rows, _ = await _stored(store, request_id)
    # The refused frames are counted, not stored: one notice row, so the turn stays bounded.
    assert rows <= frame_limit + 1

    frames = await store.list_frames(conversation_id, limit=10_000)
    notices = [f for f in frames if f["type"] == store_mod.TRUNCATION_FRAME_TYPE]
    assert len(notices) == 1
    notice = notices[0]["payload"]
    assert notice["reason"] == "frames_per_turn"
    assert notice["final"] is False
    assert notice["limits"]["maxFramesPerTurn"] == frame_limit
    # The first notice counts only the frame stored in its place.
    assert notice["elidedFrames"] == 1
    assert notice["message"]
    stored_text = len([f for f in frames if f["type"] == "text"])

    # A terminal frame is never refused: the turn can always be closed, and its end
    # carries the totals in a second notice immediately before done.
    await store.finish_turn(request_id, outcome="completed")
    frames = await store.list_frames(conversation_id, limit=10_000)
    assert [f["type"] for f in frames[-2:]] == [store_mod.TRUNCATION_FRAME_TYPE, "done"]
    totals = frames[-2]["payload"]
    assert totals["final"] is True
    # 200 appended + the submit frame, minus what actually survived.
    assert totals["elidedFrames"] == 201 - stored_text
    assert totals["elidedFrameTypes"] == {"text": totals["elidedFrames"]}
    assert totals["elidedBytes"] > 0


@pytest.mark.asyncio
async def test_turn_byte_cap_bounds_stored_bytes_and_names_the_limit(tmp_path, monkeypatch):
    byte_limit = 8 * 1024
    monkeypatch.setattr(store_mod, "MAX_TURN_PAYLOAD_BYTES", byte_limit, raising=False)
    store = OperatorStore(tmp_path / "state.db")
    conversation_id, request_id = await _start_turn(store)

    for _ in range(200):
        await store.append_frame(
            conversation_id,
            request_id,
            "text",
            {"content": "x" * 512, "format": "plain", "role": "assistant"},
        )

    _, stored_bytes = await _stored(store, request_id)
    # Only the single summary row may be written past the cap.
    assert stored_bytes <= byte_limit + 1024

    frames = await store.list_frames(conversation_id, limit=10_000)
    summaries = [f for f in frames if f["type"] == store_mod.TRUNCATION_FRAME_TYPE]
    assert len(summaries) == 1
    summary = summaries[0]["payload"]
    assert summary["reason"] == "turn_payload_bytes"
    assert summary["limits"]["maxTurnPayloadBytes"] == byte_limit
    assert summary["elidedFrames"] > 0
    assert summary["elidedBytes"] >= summary["elidedFrames"] * 512


@pytest.mark.asyncio
async def test_oversized_payload_is_stored_truncated_and_reports_the_original_size(tmp_path):
    store = OperatorStore(tmp_path / "state.db")
    conversation_id, request_id = await _start_turn(store)
    oversized = "a" * (256 * 1024)

    frame = await store.append_frame(
        conversation_id,
        request_id,
        "text",
        {"content": oversized, "format": "plain", "role": "assistant"},
    )

    assert frame is not None
    note = frame["payload"]["truncation"]
    assert note["reason"] == "frame_payload_bytes"
    assert note["originalBytes"] > store_mod.MAX_FRAME_PAYLOAD_BYTES
    assert note["storedBytes"] <= store_mod.MAX_FRAME_PAYLOAD_BYTES
    assert "bytes elided" in frame["payload"]["content"]
    assert len(frame["payload"]["content"]) < len(oversized)

    _, stored_bytes = await _stored(store, request_id)
    assert stored_bytes <= store_mod.MAX_FRAME_PAYLOAD_BYTES + 1024

    # The truncated payload is what a reader gets back, not the original.
    frames = await store.list_frames(conversation_id, limit=10_000)
    assert frames[-1]["payload"]["truncation"]["originalBytes"] == note["originalBytes"]


@pytest.mark.asyncio
async def test_oversized_terminal_error_is_stored_truncated_and_keeps_its_code(
    tmp_path, monkeypatch
):
    store = OperatorStore(tmp_path / "state.db")
    conversation_id, request_id = await _start_turn(store)
    # A turn's end writes its terminal frames outside the turn limits, even when none is left.
    monkeypatch.setattr(store_mod, "MAX_FRAMES_PER_TURN", 1)
    monkeypatch.setattr(store_mod, "MAX_TURN_PAYLOAD_BYTES", 1)
    error = {"code": "service_failure", "message": "m" * (256 * 1024), "retryable": True}

    inserted = await store.finish_turn(request_id, outcome="failed", error=error)

    assert [frame["type"] for frame in inserted] == ["error", "done"]
    frames = await store.list_frames(conversation_id, limit=10_000)
    assert [frame["type"] for frame in frames] == ["text", "error", "done"]
    stored = frames[1]["payload"]
    assert stored == inserted[0]["payload"]
    assert stored["error"]["code"] == "service_failure"
    assert stored["error"]["retryable"] is True
    assert "bytes elided" in stored["error"]["message"]
    note = stored["truncation"]
    assert note["reason"] == "frame_payload_bytes"
    assert note["limitBytes"] == store_mod.MAX_FRAME_PAYLOAD_BYTES
    assert note["originalBytes"] > store_mod.MAX_FRAME_PAYLOAD_BYTES
    assert note["storedBytes"] <= store_mod.MAX_FRAME_PAYLOAD_BYTES
    stored_bytes = await _stored_frame_bytes(store, request_id, "error")
    assert stored_bytes <= store_mod.MAX_FRAME_PAYLOAD_BYTES
    turn = await store.get_turn(request_id)
    assert turn["status"] == "failed"
    assert turn["errorCode"] == "service_failure"


@pytest.mark.asyncio
async def test_terminal_error_over_the_limit_in_its_structure_keeps_a_complete_error(tmp_path):
    store = OperatorStore(tmp_path / "state.db")
    conversation_id, request_id = await _start_turn(store)
    # Each string is cut to half the frame limit, and five such strings still exceed it.
    details = {f"field{index}": "d" * (40 * 1024) for index in range(4)}
    error = {
        "code": "service_failure",
        "message": "m" * (40 * 1024),
        "retryable": False,
        "retryAfterMs": 1500,
        "details": details,
    }

    inserted = await store.finish_turn(request_id, outcome="failed", error=error)

    frames = await store.list_frames(conversation_id, limit=10_000)
    assert [frame["type"] for frame in frames] == ["text", "error", "done"]
    stored = frames[1]["payload"]
    assert stored == inserted[0]["payload"]
    assert set(stored["error"]) == {"code", "message", "retryable", "retryAfterMs"}
    assert stored["error"]["code"] == "service_failure"
    assert stored["error"]["retryable"] is False
    assert stored["error"]["retryAfterMs"] == 1500
    assert stored["error"]["message"].startswith("m" * 1024)
    assert "bytes elided" in stored["error"]["message"]
    note = stored["truncation"]
    assert note["reason"] == "frame_payload_bytes"
    assert note["elidedFieldCount"] == 1
    assert note["elidedFields"] == ["error.details"]
    assert note["storedBytes"] <= store_mod.MAX_FRAME_PAYLOAD_BYTES
    stored_bytes = await _stored_frame_bytes(store, request_id, "error")
    assert stored_bytes <= store_mod.MAX_FRAME_PAYLOAD_BYTES


@pytest.mark.asyncio
async def test_terminal_error_drops_a_container_or_long_number_under_a_kept_name(tmp_path):
    store = OperatorStore(tmp_path / "state.db")
    conversation_id, request_id = await _start_turn(store)
    error = {
        "code": "service_failure",
        "message": ["m" * 1024] * 200,
        "retryable": {"attempts": ["r" * 1024] * 200},
        "retryAfterMs": 10**40,
        "details": {"trace": "d" * 1024},
    }

    await store.finish_turn(request_id, outcome="failed", error=error)

    frames = await store.list_frames(conversation_id, limit=10_000)
    stored = frames[1]["payload"]
    assert stored["error"] == {"code": "service_failure"}
    note = stored["truncation"]
    assert note["elidedFieldCount"] == 4
    assert note["elidedFields"] == [
        "error.details",
        "error.message",
        "error.retryAfterMs",
        "error.retryable",
    ]
    stored_bytes = await _stored_frame_bytes(store, request_id, "error")
    assert stored_bytes <= store_mod.MAX_FRAME_PAYLOAD_BYTES


@pytest.mark.asyncio
async def test_normal_short_turn_is_stored_complete_and_unmodified(tmp_path):
    """Control: the cap must not pass by truncating an ordinary turn."""
    store = OperatorStore(tmp_path / "state.db")
    conversation_id, request_id = await _start_turn(store)
    payloads = [
        {"content": f"line {index}", "format": "plain", "role": "assistant"} for index in range(5)
    ]
    for payload in payloads:
        assert (await store.append_frame(conversation_id, request_id, "text", payload)) is not None
    await store.finish_turn(request_id, outcome="completed")

    frames = await store.list_frames(conversation_id, limit=10_000)
    assert [frame["type"] for frame in frames] == ["text"] * 6 + ["done"]
    assert [frame["sequence"] for frame in frames] == list(range(1, 8))
    assert [frame["payload"] for frame in frames[1:6]] == payloads
    assert not any(
        frame["type"] == "truncation" or "truncation" in frame["payload"] for frame in frames
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge", ["application", "permission"])
async def test_oversized_proposal_returns_a_tool_error_without_waiting(
    tmp_path, monkeypatch, bridge
):
    from lionagi_studio.operator import application_mcp, permission_mcp
    from lionagi_studio.services import playbooks

    store = OperatorStore(tmp_path / "state.db")
    cid, rid = await _start_turn(store)
    monkeypatch.setenv("LIONAGI_OPERATOR_DB_PATH", str(store.path()))
    monkeypatch.setenv("LIONAGI_OPERATOR_CONVERSATION_ID", cid)
    monkeypatch.setenv("LIONAGI_OPERATOR_REQUEST_ID", rid)
    # The argument map must fit in 64 KiB before the larger proposal reaches the frame limit.
    overhead = len(b'{"label":""}') if bridge == "application" else 0
    value = "é" * ((store_mod.MAX_FRAME_PAYLOAD_BYTES - overhead) // 2)

    async def unexpected_wait(*_args, **_kwargs):
        pytest.fail("a refused proposal entered the decision wait")

    if bridge == "application":
        monkeypatch.setattr(playbooks, "_PLAYBOOKS_ROOT", tmp_path)
        (tmp_path / "report.playbook.yaml").write_text(
            "prompt: 'Report {label}'\nargs: {label: {type: str}}\n"
        )
        monkeypatch.setattr(application_mcp._common, "wait_for_proposal", unexpected_wait)
        dispatch = application_mcp._dispatch
        name = "launch_playbook"
        arguments = {"playbook": "report", "args": {"label": value}}
    else:
        monkeypatch.setattr(permission_mcp, "sleep", unexpected_wait)
        dispatch = permission_mcp._dispatch
        name = "request_permission"
        arguments = {"tool_name": "Label", "tool_use_id": "label-1", "input": {"label": value}}

    response = await dispatch(
        {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )
    result = response["result"]
    assert result["isError"] is True
    decision = json.loads(result["content"][0]["text"])
    if bridge == "permission":
        assert decision["behavior"] == "deny"
    assert "per-frame payload limit" in decision.get("error", decision.get("message", ""))
    assert await store.list_proposals_for_request(rid) == []
    assert (await store.get_turn(rid))["status"] == "running"
    await store.finish_turn(rid, outcome="completed")
    frames = await store.list_frames(cid)
    assert [(f["sequence"], f["type"]) for f in frames] == [(1, "text"), (2, "done")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "reason"),
    [("MAX_FRAMES_PER_TURN", "frames_per_turn"), ("MAX_TURN_PAYLOAD_BYTES", "turn_payload_bytes")],
)
async def test_turn_budget_refuses_proposals_and_keeps_the_notice(
    tmp_path, monkeypatch, limit, reason
):
    store = OperatorStore(tmp_path / "state.db")
    cid, rid = await _start_turn(store)
    monkeypatch.setattr(store_mod, limit, 1)
    for _ in range(2):
        with pytest.raises(OperatorValidationError, match="turn's retention limit"):
            await store.create_proposal(
                cid, rid, command_type="launch", command={}, risk="execute", summary="Launch"
            )

    assert await store.list_proposals_for_request(rid) == []
    assert (await store.get_turn(rid))["status"] == "running"
    error = {"code": "service_failure", "message": "Turn failed", "retryable": False}
    await store.finish_turn(rid, outcome="failed", error=error)
    frames = await store.list_frames(cid)
    assert [f["type"] for f in frames] == ["text", "truncation", "error", "truncation", "done"]
    assert [f["sequence"] for f in frames] == [1, 2, 3, 4, 5]
    assert frames[1]["payload"]["reason"] == reason
    assert frames[1]["payload"]["final"] is False
    assert frames[1]["payload"]["elidedFrameTypes"] == {"proposal": 1}
    assert frames[2]["payload"] == {"error": error}
    assert frames[3]["payload"]["final"] is True
    assert frames[3]["payload"]["elidedFrameTypes"] == {"proposal": 2}
    assert frames[4]["payload"] == {"outcome": "failed", "lastSequence": 5}
    assert (await store.get_conversation(cid))["activeRequestId"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("risk", ["mutate", "execute", "admin"])
async def test_proposal_can_be_confirmed_when_required_frame_is_folded(tmp_path, monkeypatch, risk):
    store = OperatorStore(tmp_path / "state.db")
    cid, rid = await _start_turn(store)
    frame_count, _ = await _stored(store, rid)
    monkeypatch.setattr(store_mod, "MAX_FRAMES_PER_TURN", frame_count + 1)

    await store.create_proposal(
        cid, rid, command_type="launch", command={}, risk=risk, summary="Launch"
    )

    frames = await store.list_frames(cid)
    assert [frame["type"] for frame in frames] == ["text", "proposal", "truncation"]
    assert frames[2]["payload"]["elidedFrameTypes"] == {"confirmation": 1}
    proposal = frames[1]["payload"]["proposal"]
    assert (await store.get_proposal(proposal["id"]))["status"] == "pending"
    assert (await store.get_turn(rid))["status"] == "awaiting_confirmation"

    decision = await store.decide_proposal(
        cid,
        proposal["id"],
        allow=True,
        expected_command_hash=proposal["commandHash"],
        expected_target_version=None,
    )
    assert decision["status"] == "confirmed"


@pytest.mark.asyncio
async def test_fitting_proposal_frame_and_row_commit_in_order_or_roll_back_together(tmp_path):
    store = OperatorStore(tmp_path / "state.db")
    cid, rid = await _start_turn(store)
    args = dict(
        command_type="launch",
        command={"label": "sample"},
        risk="execute",
        summary="Launch",
        idempotency_key="proposal-1",
    )
    # Fail the insert only if its own full proposal frame is already visible inside the transaction.
    async with open_db(str(store.path())) as db:
        await db.execute("""
            CREATE TRIGGER interrupt_proposal BEFORE INSERT ON studio_operator_proposals
            WHEN EXISTS (
                SELECT 1 FROM studio_operator_frames WHERE request_id=NEW.request_id
                AND frame_type='proposal' AND json_extract(payload_json,'$.proposal.id')=NEW.id
                AND json_extract(payload_json,'$.proposal.commandHash')=NEW.command_hash
            ) BEGIN SELECT RAISE(ABORT, 'proposal insert interrupted'); END
        """)
        await db.commit()
    with pytest.raises(sqlite3.IntegrityError, match="proposal insert interrupted"):
        await store.create_proposal(cid, rid, **args)
    assert [f["type"] for f in await store.list_frames(cid)] == ["text"]
    assert await store.list_proposals_for_request(rid) == []
    assert (await store.get_turn(rid))["status"] == "running"

    async with open_db(str(store.path())) as db:
        await db.execute("DROP TRIGGER interrupt_proposal")
        await db.commit()
    proposal = await store.create_proposal(cid, rid, **args)
    assert proposal == await store.create_proposal(cid, rid, **args)
    assert await store.list_proposals_for_request(rid) == [proposal]
    assert proposal["status"] == "pending"
    assert (await store.get_turn(rid))["status"] == "awaiting_confirmation"
    frames = await store.list_frames(cid)
    assert [(f["sequence"], f["type"]) for f in frames] == [
        (1, "text"),
        (2, "proposal"),
        (3, "confirmation"),
    ]
    assert frames[1]["payload"]["proposal"]["command"] == args["command"]
    assert frames[1]["payload"]["proposal"]["id"] == proposal["id"]
    assert frames[2]["payload"] == {"proposalId": proposal["id"], "state": "required"}


@pytest.mark.asyncio
async def test_proposal_limit_counts_the_exact_utf8_wire_payload(tmp_path, monkeypatch):
    store = OperatorStore(tmp_path / "state.db")
    cid, rid = await _start_turn(store)
    monkeypatch.setattr(store_mod, "time", SimpleNamespace(time=lambda: 1000.0))
    args = dict(command_type="launch", command={"label": "café"}, risk="execute")
    await store.create_proposal(cid, rid, **args, summary="Launch", idempotency_key="one")
    frame = next(f for f in await store.list_frames(cid) if f["type"] == "proposal")
    wire = json.dumps(frame["payload"], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    monkeypatch.setattr(store_mod, "MAX_FRAME_PAYLOAD_BYTES", len(wire.encode("utf-8")))
    exact = await store.create_proposal(cid, rid, **args, summary="Launch", idempotency_key="two")
    with pytest.raises(OperatorValidationError, match="per-frame payload limit"):
        await store.create_proposal(cid, rid, **args, summary="Launch!", idempotency_key="tri")
    assert await store.find_proposal_by_idempotency("tri") is None
    assert (await store.get_turn(rid))["status"] == "awaiting_confirmation"
    frames = await store.list_frames(cid)
    assert [f["type"] for f in frames] == [
        "text",
        "proposal",
        "confirmation",
        "proposal",
        "confirmation",
    ]
    assert frames[-2]["payload"]["proposal"]["id"] == exact["id"]
    assert frames[-2]["payload"]["proposal"]["command"] == {"label": "café"}


@pytest.mark.asyncio
async def test_direct_proposal_frame_cannot_store_a_shortened_copy(tmp_path):
    store = OperatorStore(tmp_path / "state.db")
    cid, rid = await _start_turn(store)
    payload = {"proposal": {"summary": "x" * store_mod.MAX_FRAME_PAYLOAD_BYTES}}
    with pytest.raises(OperatorValidationError, match="per-frame payload limit"):
        await store.append_frame(cid, rid, "proposal", payload)
    frames = await store.list_frames(cid)
    assert [(f["sequence"], f["type"]) for f in frames] == [(1, "text")]
    assert (await store.get_conversation(cid))["nextSequence"] == 2
