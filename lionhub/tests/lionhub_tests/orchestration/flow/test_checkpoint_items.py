# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A run's item rows, item event outbox and manifest (ADR-0069 Amendment 6 H8)."""

from __future__ import annotations

import json
import os
import stat

import pytest

from lionhub.orchestration.flow.checkpoint import (
    CHILD_FLOWS_FILENAME,
    ITEM_EVENTS_KEY,
    ITEMS_KEY,
    MANIFEST_REVISION_KEY,
    CheckpointWriter,
    load_checkpoint,
    write_child_flows,
)


def _writer(tmp_path) -> CheckpointWriter:
    return CheckpointWriter(
        path=tmp_path / "checkpoint.json", session_id="s", prompt="p", plan=[], config={}
    )


@pytest.mark.asyncio
async def test_record_items_writes_rows_and_stamped_events_under_the_next_revision(tmp_path):
    writer = _writer(tmp_path)
    pending = {
        "F/a": {"scope": "F/a", "status": "pending"},
        "F/b": {"scope": "F/b", "status": "pending"},
    }

    assert await writer.record_items(pending) == 1
    # A later write of anything else keeps the rows.
    await writer.flush()
    assert load_checkpoint(writer.path)[ITEMS_KEY] == pending

    event = {"event_id": "e1", "payload": {"status": "completed", "item": {"scope": "F/a"}}}
    done = {"F/a": {"scope": "F/a", "status": "completed"}}
    assert await writer.record_items(done, [event]) == 2

    on_disk = load_checkpoint(writer.path)
    assert on_disk[ITEMS_KEY] == {**pending, **done}
    assert list(on_disk[ITEMS_KEY]) == ["F/a", "F/b"]
    assert on_disk[ITEM_EVENTS_KEY] == [
        {
            "event_id": "e1",
            "manifest_revision": 2,
            "payload": {"status": "completed", "item": {"scope": "F/a", "manifest_revision": 2}},
        }
    ]
    assert on_disk[MANIFEST_REVISION_KEY] == 2
    assert event["payload"]["item"] == {"scope": "F/a"}, "the caller's event was changed"
    assert (writer.items, writer.item_events, writer.manifest_revision) == (
        on_disk[ITEMS_KEY],
        on_disk[ITEM_EVENTS_KEY],
        2,
    )


@pytest.mark.asyncio
async def test_a_writer_without_items_writes_no_item_record(tmp_path):
    writer = _writer(tmp_path)

    await writer.flush()

    assert not {ITEMS_KEY, ITEM_EVENTS_KEY, MANIFEST_REVISION_KEY} & set(
        load_checkpoint(writer.path)
    )


@pytest.mark.asyncio
async def test_a_record_whose_write_fails_leaves_the_writer_as_it_was(tmp_path):
    writer = _writer(tmp_path)
    await writer.record_items({"F/a": {"scope": "F/a", "status": "pending"}})
    before = writer.path.read_bytes()

    with pytest.raises(ValueError):
        await writer.record_items({"F/a": {"scope": "F/a", "score": float("nan")}})

    assert writer.path.read_bytes() == before
    assert (writer.items, writer.manifest_revision) == (
        {"F/a": {"scope": "F/a", "status": "pending"}},
        1,
    )


def test_write_child_flows_writes_each_row_in_order_owner_only(tmp_path):
    rows = {"F/b": {"scope": "F/b"}, "F/a": {"scope": "F/a"}}

    write_child_flows(tmp_path, rows, 3)

    path = tmp_path / CHILD_FLOWS_FILENAME
    assert json.loads(path.read_text()) == {
        "schema_version": 1,
        "revision": 3,
        "items": [{"scope": "F/b"}, {"scope": "F/a"}],
    }
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600
    write_child_flows(tmp_path, {"F/a": {"scope": "F/a"}}, 4)
    assert json.loads(path.read_text())["revision"] == 4
    assert [p.name for p in tmp_path.iterdir()] == [CHILD_FLOWS_FILENAME]


def test_write_child_flows_replaces_what_a_crashed_write_left_at_its_temporary_name(tmp_path):
    (tmp_path / f".{CHILD_FLOWS_FILENAME}.5.tmp").write_text("x" * 4096)

    write_child_flows(tmp_path, {}, 5)

    assert json.loads((tmp_path / CHILD_FLOWS_FILENAME).read_text())["revision"] == 5


def test_write_child_flows_follows_no_link_at_its_temporary_name(tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("kept")
    (tmp_path / f".{CHILD_FLOWS_FILENAME}.5.tmp").symlink_to(target)

    with pytest.raises(OSError):
        write_child_flows(tmp_path, {}, 5)

    assert target.read_text() == "kept"
    assert not (tmp_path / CHILD_FLOWS_FILENAME).exists()
