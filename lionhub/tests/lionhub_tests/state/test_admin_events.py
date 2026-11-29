# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0057 admin event log tests."""

from __future__ import annotations

from uuid import uuid4

import pytest
import pytest_asyncio

from lionhub.state.db import StateDB


@pytest_asyncio.fixture
async def db():
    state = StateDB(":memory:")
    await state.open()
    yield state
    await state.close()


async def test_insert_and_list_admin_event(db: StateDB):
    eid = await db.insert_admin_event(
        action="transition",
        target_id="abc",
        actor="admin",
        details={"target_status": "failed", "reason": "manual cleanup"},
    )
    assert isinstance(eid, str) and len(eid) == 12

    events = await db.list_admin_events()
    assert len(events) == 1
    e = events[0]
    assert e["action"] == "transition"
    assert e["target_id"] == "abc"
    assert e["actor"] == "admin"


async def test_list_filters_by_action(db: StateDB):
    await db.insert_admin_event(action="transition", details={})
    await db.insert_admin_event(action="prune", details={})
    await db.insert_admin_event(action="checkpoint", details={})

    transitions = await db.list_admin_events(action="transition")
    assert len(transitions) == 1
    assert transitions[0]["action"] == "transition"


async def test_list_filters_by_target_id(db: StateDB):
    await db.insert_admin_event(action="classify", target_id="s1", details={})
    await db.insert_admin_event(action="classify", target_id="s2", details={})

    only_s1 = await db.list_admin_events(target_id="s1")
    assert {r["target_id"] for r in only_s1} == {"s1"}


async def test_list_filters_by_target_id_finds_batch_actions_with_no_target_column(
    db: StateDB,
):
    """A batch action (transition/prune) writes one event with target_id=NULL
    and the affected session ids only inside `details` — filtering by one of
    those ids must still surface the event, not silently return nothing."""
    await db.insert_admin_event(
        action="transition",
        target_id=None,
        details={"transitioned": ["sess-batch-1", "sess-batch-2"], "skipped": []},
    )
    await db.insert_admin_event(action="checkpoint", target_id=None, details={})

    matches = await db.list_admin_events(target_id="sess-batch-1")
    assert len(matches) == 1
    assert matches[0]["action"] == "transition"


async def test_events_returned_newest_first(db: StateDB):
    import asyncio

    a = await db.insert_admin_event(action="a", details={})
    await asyncio.sleep(0.01)
    b = await db.insert_admin_event(action="b", details={})

    events = await db.list_admin_events()
    assert [e["id"] for e in events][0] == b
    assert [e["id"] for e in events][1] == a


@pytest_asyncio.fixture(params=["sqlite", "postgres"], loop_scope="function")
async def audit_db(request, tmp_path):
    if request.param == "postgres":
        store = StateDB(url=request.getfixturevalue("pg_url"))
    else:
        store = StateDB(tmp_path / "state.db")
    async with store:
        yield store


@pytest.mark.parametrize("suffix", ["Plain", "Like_%Id", 'Quoted"\\Id', "café"])
async def test_target_filter_matches_literal_direct_and_legacy_ids(audit_db, suffix):
    token = uuid4().hex
    action = f"target-filter-{token}"
    target = f"{token}-{suffix}"
    pattern_decoy = target.replace("_%", "XYZ") if "_%" in target else "unrelated"
    rows = [
        (action, target, {}),
        (action, None, {"skipped": [{"session_id": target}]}),
        (action, "another-target", {"affected": [target]}),
        (action, None, {target: {"affected": True}}),
        (action, None, {"nested": [target.swapcase()]}),
        (action, None, {"nested": [pattern_decoy]}),
        (action, None, {"description": f"prefix {target} suffix"}),
        (action, None, {"description": f'memo"{target}'}),
        (action + "-other", target, {}),
    ]
    ids = []
    for stamp, (event_action, event_target, details) in enumerate(rows):
        event_id = await audit_db.insert_admin_event(
            action=event_action, target_id=event_target, details=details
        )
        await audit_db.execute(
            "UPDATE admin_events SET created_at=? WHERE id=?", (stamp, event_id)
        )
        ids.append(event_id)

    result = await audit_db.list_admin_events(action=action, target_id=target)
    assert [event["id"] for event in result] == ids[:4][::-1]
    limited = await audit_db.list_admin_events(action=action, target_id=target, limit=2)
    assert [event["id"] for event in limited] == [ids[3], ids[2]]
    all_actions = await audit_db.list_admin_events(target_id=target)
    assert [event["id"] for event in all_actions] == [ids[-1], *ids[:4][::-1]]
    unfiltered = await audit_db.list_admin_events(action=action, target_id="")
    assert [event["id"] for event in unfiltered] == ids[:-1][::-1]


async def test_target_filter_reads_legacy_json_spellings(audit_db):
    action = f"encoded-{uuid4().hex}"
    # The first value of a duplicate key and a separate nested key use optional
    # escapes. Neither a numeric value nor an array index is a string target.
    raw = (
        r'{"duplicate":"\u0061\/b\uD83D\uDE03","duplicate":"other",'
        r'"nested":{"\u006b\/b\uD83D\uDE03":true},"numeric":[0],'
        r'"01":"number-as-key","num-string":"001"}'
    )
    event_id = await audit_db.insert_admin_event(action=action, details={})
    value = "CAST(CAST(:raw AS TEXT) AS JSON)" if audit_db.dialect == "postgresql" else ":raw"
    await audit_db.execute(
        f"UPDATE admin_events SET details={value} WHERE id=:id",
        {"raw": raw, "id": event_id},
    )
    for target in ["a/b😃", "k/b😃", "duplicate", "01", "001"]:
        matches = await audit_db.list_admin_events(action=action, target_id=target)
        assert [event["id"] for event in matches] == [event_id]
    assert await audit_db.list_admin_events(action=action, target_id="0") == []


async def test_target_filter_handles_json_outside_jsonb_range(pg_url):
    action = f"json-{uuid4().hex}"
    async with StateDB(url=pg_url) as db:
        event_id = await db.insert_admin_event(action=action, details={})
        raw = r'{"zero":"\u0000","lone":"\uD800","big":1e1000000,"leaf":"target"}'
        await db.execute(
            "UPDATE admin_events SET details=CAST(CAST(:raw AS TEXT) AS JSON) WHERE id=:id",
            {"raw": raw, "id": event_id},
        )
        matches = await db.list_admin_events(action=action, target_id="target")
        assert [event["id"] for event in matches] == [event_id]
        assert await db.list_admin_events(action=action, target_id="missing") == []


async def test_target_filter_tolerates_malformed_legacy_sqlite_details(db):
    event_id = await db.insert_admin_event(action="legacy", target_id="direct", details={})
    await db.execute("UPDATE admin_events SET details=? WHERE id=?", ("malformed", event_id))
    matches = await db.list_admin_events(action="legacy", target_id="direct")
    assert [event["id"] for event in matches] == [event_id]
    assert await db.list_admin_events(action="legacy", target_id="unrelated") == []
