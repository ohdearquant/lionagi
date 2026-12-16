# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A checkpoint write checks the assembled candidate once, before any of it reaches disk."""

from __future__ import annotations

import json

import pytest

import lionhub.orchestration.flow.checkpoint as checkpoint
from lionhub.orchestration.flow.checkpoint import CheckpointWriter, load_checkpoint
from lionhub.orchestration.flow.checkpoint_version import UnsupportedCheckpointVersionError

_RETRY = {"node_id": "retry", "status": "completed", "response": None, "escalated_from": "a"}


@pytest.fixture
def checks(monkeypatch):
    """Every checkpoint the module checks, as JSON would write it."""
    seen: list[dict] = []
    real = checkpoint._check_recovery_fields

    def record(state):
        seen.append(json.loads(json.dumps(state, default=str)))
        real(state)

    monkeypatch.setattr(checkpoint, "_check_recovery_fields", record)
    return seen


def _writer(tmp_path, **parts) -> CheckpointWriter:
    return CheckpointWriter(
        tmp_path / "checkpoint.json", "s", "p", [{"agent_id": "a"}], {}, **parts
    )


async def test_a_retry_with_planned_ids_is_checked_once_as_written(tmp_path, checks):
    writer = _writer(tmp_path)
    await writer.flush()
    checks.clear()

    await writer._save_spawn(dict(_RETRY), None, planned_ids=["n-a"])

    on_disk = json.loads(writer.path.read_text())
    assert checks == [on_disk]
    assert on_disk["plan"] == [{"agent_id": "a", "node_id": "n-a"}]
    assert on_disk["spawned"][0]["escalated_from"] == "a"


@pytest.mark.parametrize("write", ["flush", "record", "record_items"])
async def test_a_write_of_other_parts_is_checked_once(tmp_path, checks, write):
    writer = _writer(tmp_path)
    if write == "flush":
        await writer.flush()
    elif write == "record":
        await writer.record("a", status="completed", response="done")
    else:
        await writer.record_items({"scope": {"state": "open"}})
    assert checks == [json.loads(writer.path.read_text())]


async def test_a_valid_checkpoint_survives_an_unguarded_retry(tmp_path, checks):
    writer = _writer(tmp_path)
    await writer.flush()
    before = writer.path.read_bytes()
    checks.clear()

    with pytest.raises(UnsupportedCheckpointVersionError, match="unguarded escalation retry"):
        await writer._save_spawn(dict(_RETRY), None)

    assert len(checks) == 1
    assert writer.path.read_bytes() == before
    assert writer.plan == [{"agent_id": "a"}]
    assert writer.spawned == []
    assert not list(tmp_path.glob("checkpoint.*.tmp"))


async def test_ending_a_pending_retry_without_planned_ids_is_refused_before_disk(tmp_path, checks):
    # The pending row is the guard on disk; the write that ends it would leave the retry
    # with neither a pending row nor planned node ids.
    pending = {**_RETRY, "status": "pending"}
    writer = _writer(tmp_path, spawned=[pending])
    await writer.flush()
    before = writer.path.read_bytes()
    checks.clear()

    with pytest.raises(UnsupportedCheckpointVersionError, match="unguarded escalation retry"):
        await writer.record_spawned("retry", status="completed", response="done")

    assert len(checks) == 1
    assert checks[0]["spawned"][0]["status"] == "completed"
    assert writer.path.read_bytes() == before
    assert writer.spawned == [pending]
    assert load_checkpoint(writer.path)["spawned"] == [pending]


async def test_a_refused_config_replacement_leaves_the_writer_as_it_was(tmp_path, checks):
    graph = {"sha256": "0" * 64, "path": "/work/g.json", "resolved": "/work/g.json"}
    writer = CheckpointWriter(tmp_path / "checkpoint.json", "s", "", [], {"graph": graph})
    await writer.flush()
    before = writer.path.read_bytes()
    writer.spawned.append({"node_id": "c", "status": "pending", "response": None})

    with pytest.raises(UnsupportedCheckpointVersionError, match="version 4"):
        await writer.record_workspace("scope", {"path": "/work/item"})

    assert writer.path.read_bytes() == before
    assert "scope_workspaces" not in writer.config


def test_to_dict_still_refuses_an_unguarded_retry(tmp_path):
    writer = _writer(tmp_path, spawned=[dict(_RETRY)])
    with pytest.raises(UnsupportedCheckpointVersionError, match="unguarded escalation retry"):
        writer.to_dict()


def test_to_dict_checks_only_the_committed_state(tmp_path, checks):
    writer = _writer(tmp_path)
    assert writer.to_dict()["plan"] == [{"agent_id": "a"}]
    assert len(checks) == 1
