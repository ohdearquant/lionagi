# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Progression-linked writes reject invalid message IDs before opening a transaction."""

import pytest
import pytest_asyncio

from lionhub.state.compat import StateCompatibilityRefused
from lionhub.state.db import StateDB, _insert_message_operation

from ._managed_store import _live_message, _setup_run
from ._managed_store import db as db
from ._managed_store import progression_db as progression_db
from ._managed_store import store as store


@_insert_message_operation
async def _insert_owned_batch(db, messages, *, progression_ids):
    await db.insert_messages(messages, progression_ids=progression_ids)


@pytest_asyncio.fixture
async def admitted_store(progression_db):
    await _setup_run(progression_db)
    return progression_db


async def _write(db, entry_point, message_id, *, attach_progressions=True):
    message = _live_message(message_id)
    if entry_point == "live":
        await db._persist_live_message(
            message,
            session_id="s1",
            branch_progression_id="bp" if attach_progressions else None,
            session_progression_id="sp" if attach_progressions else None,
        )
    else:
        await _insert_owned_batch(
            db, [message], progression_ids=("bp", "sp") if attach_progressions else ()
        )


@pytest.mark.parametrize("entry_point", ["live", "batch"])
@pytest.mark.parametrize("message_id", [12, "", None], ids=["integer", "empty", "null"])
async def test_invalid_message_id_does_not_enter_transaction(
    admitted_store, entry_point, message_id, monkeypatch
):
    def unexpected_transaction():
        pytest.fail("invalid message ID reached StateDB._tx")

    with monkeypatch.context() as patched:
        patched.setattr(admitted_store, "_tx", unexpected_transaction)
        with pytest.raises(
            ValueError, match=r"progression 'bp' requires non-empty string message IDs"
        ):
            await _write(admitted_store, entry_point, message_id)

    assert await admitted_store.get_message(str(message_id)) is None
    assert (
        await admitted_store.fetch_one("SELECT id FROM messages WHERE id = ?", (str(message_id),))
        is None
    )
    assert await admitted_store.fetch_one(
        "SELECT collection FROM progressions WHERE id = 'bp'"
    ) == {"collection": "[]"}
    assert await admitted_store.get_progression("bp") == []
    assert await admitted_store.get_progression("sp") == []


@pytest.mark.parametrize("entry_point", ["live", "batch"])
async def test_valid_message_id_is_listed_in_both_progressions(admitted_store, entry_point):
    await _write(admitted_store, entry_point, "m1")

    assert (await admitted_store.get_message("m1"))["id"] == "m1"
    assert await admitted_store.get_progression("bp") == ["m1"]
    assert await admitted_store.get_progression("sp") == ["m1"]


@pytest.mark.parametrize("entry_point", ["live", "batch"])
async def test_message_without_progression_keeps_existing_empty_id_behavior(
    admitted_store, entry_point
):
    await _write(admitted_store, entry_point, "", attach_progressions=False)

    assert (await admitted_store.get_message(""))["id"] == ""
    assert await admitted_store.get_progression("bp") == []
    assert await admitted_store.get_progression("sp") == []


@pytest.mark.parametrize("one_shot", [False, True], ids=["sequence", "one-shot"])
async def test_batch_validates_each_message_once_and_writes_all_targets(
    admitted_store, monkeypatch, one_shot
):
    db = admitted_store
    checks = []
    validate = db.validate_progression_message_id

    def record(target, message_id):
        checks.append((target, message_id))
        validate(target, message_id)

    monkeypatch.setattr(db, "validate_progression_message_id", record)
    targets = ("sp", "bp")
    await _insert_owned_batch(
        db,
        [_live_message("first"), _live_message("second")],
        progression_ids=iter(targets) if one_shot else targets,
    )
    for target in targets:
        assert await db.get_progression(target) == ["first", "second"]
    assert checks == [("sp", "first"), ("sp", "second")]


async def test_invalid_second_message_with_one_shot_targets_aborts_the_batch(admitted_store):
    db = admitted_store
    with pytest.raises(ValueError, match="progression 'sp' requires non-empty string"):
        await _insert_owned_batch(
            db, [_live_message("first"), _live_message("")], progression_ids=iter(("sp", "bp"))
        )
    assert await db.get_message("first") is None
    assert await db.get_message("") is None
    assert await db.get_progression("sp") == []
    assert await db.get_progression("bp") == []


async def test_live_write_validates_before_refusing_another_runs_progression(db, store):
    async with StateDB(store, compatibility=db.compatibility, owner="principal:b") as other:
        await other.create_progression("foreign")
    await _setup_run(db)
    with pytest.raises(ValueError, match="progression 'foreign' requires non-empty string"):
        await db._persist_live_message(
            _live_message(""), session_id="s1", branch_progression_id="foreign"
        )
    with pytest.raises(StateCompatibilityRefused, match="progression 'foreign' was not created"):
        await db._persist_live_message(
            _live_message("valid"), session_id="s1", branch_progression_id="foreign"
        )
    assert await db.get_progression("foreign") == []
    assert await db.get_message("") is None
    assert await db.get_message("valid") is None


async def test_standalone_batch_still_requires_a_compatibility_operation(db):
    await db.create_progression("bp")
    with pytest.raises(StateCompatibilityRefused, match="inside an operation"):
        await db.insert_messages([_live_message("unscoped")], progression_ids=("bp",))
    assert await db.get_progression("bp") == []
    assert await db.get_message("unscoped") is None
