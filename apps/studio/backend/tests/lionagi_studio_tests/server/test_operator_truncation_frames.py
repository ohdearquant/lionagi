# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A turn's truncation frames are immutable and its totals arrive in a final frame."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from lionagi_studio.operator import store as store_mod
from lionagi_studio.operator.store import TRUNCATION_FRAME_TYPE, OperatorStore
from lionhub.orchestration.state_store import open_db


def _payload_bytes(payload: dict[str, Any]) -> int:
    return len(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    )


async def _start_turn(store: OperatorStore) -> tuple[str, str]:
    conversation = await store.create_conversation(title="Truncation")
    conversation_id = conversation["id"]
    accepted = await store.submit_turn(
        conversation_id,
        instruction="go",
        context={"space": "mission", "route": "/", "filters": {}},
        expected_last_sequence=0,
    )
    request_id = accepted["requestId"]
    assert await store.mark_running(request_id)
    return conversation_id, request_id


async def _stored_payloads(store: OperatorStore, request_id: str) -> dict[int, str]:
    """Return each stored frame's raw payload text by sequence."""
    async with open_db(str(store.path())) as db:
        rows = await (
            await db.execute(
                "SELECT sequence, payload_json FROM studio_operator_frames WHERE request_id=?",
                (request_id,),
            )
        ).fetchall()
    return {int(row["sequence"]): row["payload_json"] for row in rows}


@pytest.mark.asyncio
async def test_first_truncation_frame_is_never_rewritten_and_totals_arrive_before_done(
    tmp_path, monkeypatch
):
    store = OperatorStore(tmp_path / "state.db")
    cid, rid = await _start_turn(store)
    monkeypatch.setattr(store_mod, "MAX_FRAMES_PER_TURN", 3)

    # Sequence 1 is the instruction; 2 and 3 fill the budget.
    assert await store.append_frame(cid, rid, "text", {"content": "chunk-1"}) is not None
    assert await store.append_frame(cid, rid, "text", {"content": "chunk-2"}) is not None

    refused = [
        ("text", {"content": "refused-1"}),
        ("text", {"content": "refused-2"}),
        ("tool_call", {"callId": "call-1", "name": "inspect"}),
    ]
    first = await store.append_frame(cid, rid, *refused[0])
    assert first is not None
    assert first["type"] == TRUNCATION_FRAME_TYPE
    initial = copy.deepcopy(first["payload"])
    assert initial["final"] is False
    assert initial["reason"] == "frames_per_turn"
    assert initial["elidedFrames"] == 1
    assert initial["elidedBytes"] == _payload_bytes(refused[0][1])
    assert initial["elidedFrameTypes"] == {"text": 1}
    raw_before = (await _stored_payloads(store, rid))[first["sequence"]]

    for frame_type, payload in refused[1:]:
        assert await store.append_frame(cid, rid, frame_type, payload) is None

    # The stored notice is byte-for-byte what was first written and streamed.
    raw_after = await _stored_payloads(store, rid)
    assert raw_after[first["sequence"]] == raw_before
    assert len(raw_after) == 4

    terminal = await store.finish_turn(rid, outcome="completed")
    assert [frame["type"] for frame in terminal] == [TRUNCATION_FRAME_TYPE, "done"]
    final, done = terminal
    assert final["sequence"] == first["sequence"] + 1
    assert done["sequence"] == final["sequence"] + 1
    assert done["payload"]["lastSequence"] == done["sequence"]
    assert final["payload"]["final"] is True
    assert final["payload"]["elidedFrames"] == 3
    assert final["payload"]["elidedBytes"] == sum(_payload_bytes(p) for _, p in refused)
    assert final["payload"]["elidedFrameTypes"] == {"text": 2, "tool_call": 1}
    assert final["payload"]["firstElidedAt"] == initial["firstElidedAt"]
    assert final["payload"]["lastElidedAt"] >= initial["lastElidedAt"]

    # A client whose cursor already passed the first notice still receives the totals.
    streamed = await store.list_frames(cid, after_sequence=first["sequence"])
    assert [frame["type"] for frame in streamed] == [TRUNCATION_FRAME_TYPE, "done"]
    assert streamed[0]["payload"] == final["payload"]
    frames = await store.list_frames(cid)
    notices = [frame for frame in frames if frame["type"] == TRUNCATION_FRAME_TYPE]
    assert [notice["payload"] for notice in notices] == [initial, final["payload"]]


@pytest.mark.asyncio
async def test_final_truncation_frame_follows_the_error_and_precedes_done(tmp_path, monkeypatch):
    store = OperatorStore(tmp_path / "state.db")
    cid, rid = await _start_turn(store)
    monkeypatch.setattr(store_mod, "MAX_FRAMES_PER_TURN", 2)

    assert await store.append_frame(cid, rid, "text", {"content": "ok"}) is not None
    first = await store.append_frame(cid, rid, "text", {"content": "dropped-1"})
    assert first is not None and first["type"] == TRUNCATION_FRAME_TYPE
    assert await store.append_frame(cid, rid, "text", {"content": "dropped-2"}) is None

    error = {"code": "service_failure", "message": "boom", "retryable": False}
    terminal = await store.finish_turn(rid, outcome="failed", error=error)
    assert [frame["type"] for frame in terminal] == ["error", TRUNCATION_FRAME_TYPE, "done"]
    assert terminal[1]["payload"]["final"] is True
    assert terminal[1]["payload"]["elidedFrames"] == 2
    assert terminal[2]["payload"]["lastSequence"] == terminal[2]["sequence"]


@pytest.mark.asyncio
async def test_restart_recovery_writes_the_final_totals(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    store = OperatorStore(db_path)
    cid, rid = await _start_turn(store)
    monkeypatch.setattr(store_mod, "MAX_FRAMES_PER_TURN", 2)

    assert await store.append_frame(cid, rid, "text", {"content": "ok"}) is not None
    assert (await store.append_frame(cid, rid, "text", {"content": "dropped-1"}))[
        "type"
    ] == TRUNCATION_FRAME_TYPE
    assert await store.append_frame(cid, rid, "text", {"content": "dropped-2"}) is None

    restarted = OperatorStore(db_path)
    assert await restarted.recover_interrupted_turns() == [rid]
    frames = await restarted.list_frames(cid)
    assert [frame["type"] for frame in frames[-3:]] == ["error", TRUNCATION_FRAME_TYPE, "done"]
    assert frames[-2]["payload"]["final"] is True
    assert frames[-2]["payload"]["elidedFrames"] == 2


@pytest.mark.asyncio
async def test_turn_truncated_without_running_counts_continues_from_its_stored_frame(
    tmp_path, monkeypatch
):
    """A turn whose counts live only in its stored frame still gets correct totals.

    Such a turn was truncated before the turn row kept running counts and is
    finished after an upgrade, typically by restart recovery.
    """
    store = OperatorStore(tmp_path / "state.db")
    cid, rid = await _start_turn(store)
    monkeypatch.setattr(store_mod, "MAX_FRAMES_PER_TURN", 2)

    assert await store.append_frame(cid, rid, "text", {"content": "ok"}) is not None
    first = await store.append_frame(cid, rid, "text", {"content": "dropped-1"})
    assert first is not None and first["type"] == TRUNCATION_FRAME_TYPE
    async with open_db(str(store.path())) as db:
        await db.execute(
            "UPDATE studio_operator_turns SET truncation_json=NULL WHERE request_id=?", (rid,)
        )
        await db.commit()

    assert await store.append_frame(cid, rid, "text", {"content": "dropped-2"}) is None
    terminal = await store.finish_turn(rid, outcome="completed")
    assert [frame["type"] for frame in terminal] == [TRUNCATION_FRAME_TYPE, "done"]
    assert terminal[0]["payload"]["final"] is True
    assert terminal[0]["payload"]["elidedFrames"] == 2


@pytest.mark.asyncio
async def test_finish_without_running_counts_uses_the_stored_frame(tmp_path, monkeypatch):
    store = OperatorStore(tmp_path / "state.db")
    cid, rid = await _start_turn(store)
    monkeypatch.setattr(store_mod, "MAX_FRAMES_PER_TURN", 2)

    assert await store.append_frame(cid, rid, "text", {"content": "ok"}) is not None
    assert await store.append_frame(cid, rid, "text", {"content": "dropped-1"}) is not None
    async with open_db(str(store.path())) as db:
        await db.execute(
            "UPDATE studio_operator_turns SET truncation_json=NULL WHERE request_id=?", (rid,)
        )
        await db.commit()

    terminal = await store.finish_turn(rid, outcome="completed")
    assert [frame["type"] for frame in terminal] == [TRUNCATION_FRAME_TYPE, "done"]
    assert terminal[0]["payload"]["final"] is True
    assert terminal[0]["payload"]["elidedFrames"] == 1
