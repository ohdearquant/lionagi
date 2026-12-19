# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Version 4 is a written graph's checkpoint, and version and graph record agree at read."""

from __future__ import annotations

import json

import pytest

import lionhub.orchestration.flow.checkpoint_version as checkpoint_version
from lionhub.orchestration.flow.checkpoint import (
    CheckpointWriter,
    UnsupportedFlowCheckpointVersionError,
    load_checkpoint,
)

_RECORD = {"sha256": "0" * 64, "path": "/work/g.json", "resolved": "/work/g.json"}
_V2_RECORD = {"version": 2, "sources": [_RECORD]}


def _checkpoint(version, config) -> dict:
    checkpoint = {"session_id": "s", "prompt": "", "plan": [], "ops": {}, "config": config}
    if version is not None:
        checkpoint["version"] = version
    return checkpoint


async def test_a_written_graph_checkpoint_is_version_4_and_a_planned_one_stays_2(tmp_path):
    graph_path = tmp_path / "graph" / "checkpoint.json"
    await CheckpointWriter(graph_path, "s", "", [], {"graph": dict(_RECORD)}).flush()
    planned_path = tmp_path / "planned" / "checkpoint.json"
    await CheckpointWriter(planned_path, "s", "p", [], {"model_spec": "m"}).flush()

    assert json.loads(graph_path.read_text())["version"] == 4
    assert load_checkpoint(graph_path)["config"]["graph"] == _RECORD
    assert json.loads(planned_path.read_text())["version"] == 2


async def test_a_version_2_graph_checkpoint_is_version_5(tmp_path):
    path = tmp_path / "checkpoint.json"
    await CheckpointWriter(path, "s", "", [], {"graph": dict(_V2_RECORD)}).flush()
    assert json.loads(path.read_text())["version"] == 5
    assert load_checkpoint(path)["config"]["graph"] == _V2_RECORD


@pytest.mark.parametrize(
    ("version", "config"),
    [
        (4, {}),
        (4, {"model_spec": "m"}),
        (4, None),
        (2, {"graph": _RECORD}),
        (1, {"graph": _RECORD}),
        (None, {"graph": _RECORD}),
        # Version 3 is the journaled format, not read yet, with or without a graph record.
        (3, {"graph": _RECORD}),
        (3, {}),
        # Version 5 carries the version 2 record and no other; version 4 never carries it.
        (5, {}),
        (5, {"graph": _RECORD}),
        (4, {"graph": _V2_RECORD}),
        (2, {"graph": _V2_RECORD}),
        (None, {"graph": _V2_RECORD}),
        (6, {"graph": _V2_RECORD}),
        # A record is version 2 only when it declares the integer 2.
        (5, {"graph": {**_V2_RECORD, "version": "2"}}),
        (5, {"graph": {**_V2_RECORD, "version": 2.0}}),
        (5, {"graph": {**_V2_RECORD, "version": True}}),
        (5, {"graph": {**_V2_RECORD, "version": 3}}),
        (5, {"graph": {**_V2_RECORD, "version": 1}}),
        (5, {"graph": {**_V2_RECORD, "version": None}}),
        (4, {"graph": {**_RECORD, "version": 1}}),
    ],
)
def test_version_and_graph_record_must_agree(tmp_path, version, config):
    path = tmp_path / "checkpoint.json"
    path.write_text(json.dumps(_checkpoint(version, config)))
    with pytest.raises(UnsupportedFlowCheckpointVersionError, match="not supported"):
        load_checkpoint(path)


@pytest.mark.parametrize(
    ("version", "config"),
    [(5, {"graph": _V2_RECORD}), (4, {"graph": _RECORD}), (2, {}), (1, {}), (None, {})],
)
def test_agreeing_checkpoints_load(tmp_path, version, config):
    path = tmp_path / "checkpoint.json"
    path.write_text(json.dumps(_checkpoint(version, config)))
    assert load_checkpoint(path)["config"] == config


@pytest.mark.parametrize("record", [7, "version", ["version"]])
def test_a_graph_record_that_is_not_a_mapping_is_the_version_1_record_here(tmp_path, record):
    # It declares no version; the resume's own record check refuses its shape.
    path = tmp_path / "checkpoint.json"
    path.write_text(json.dumps(_checkpoint(4, {"graph": record})))
    assert load_checkpoint(path)["config"] == {"graph": record}


@pytest.mark.parametrize("declared", ["2", 2.0, True, 3])
async def test_a_writer_refuses_a_graph_record_of_any_other_version(tmp_path, declared):
    path = tmp_path / "checkpoint.json"
    writer = CheckpointWriter(path, "s", "", [], {"graph": {**_V2_RECORD, "version": declared}})
    with pytest.raises(checkpoint_version.UnsupportedCheckpointVersionError, match="version 2"):
        await writer.flush()
    assert not path.exists()


def test_every_writer_version_is_readable_and_3_is_not():
    assert checkpoint_version.CHECKPOINT_VERSION == 2
    assert checkpoint_version.GRAPH_CHECKPOINT_VERSION == 4
    assert checkpoint_version.GRAPH_V2_CHECKPOINT_VERSION == 5
    assert checkpoint_version._SUPPORTED_CHECKPOINT_VERSIONS == {1, 2, 4, 5}


def test_a_reader_of_1_2_and_4_refuses_a_version_5_checkpoint(tmp_path, monkeypatch):
    # A release that reads only {1, 2, 4} refuses version 5 by its version check (H9).
    path = tmp_path / "checkpoint.json"
    path.write_text(json.dumps(_checkpoint(5, {"graph": _V2_RECORD})))
    monkeypatch.setattr(checkpoint_version, "_SUPPORTED_CHECKPOINT_VERSIONS", frozenset({1, 2, 4}))
    with pytest.raises(UnsupportedFlowCheckpointVersionError, match="not supported"):
        load_checkpoint(path)


@pytest.mark.parametrize("writers", [(2, 3), (3, 4), (0, 4), (2, 4, 6)])
def test_the_import_time_check_fails_for_either_writer_outside_the_set(writers):
    with pytest.raises(RuntimeError, match="writer version is not supported"):
        checkpoint_version._check_writer_versions(
            writers, checkpoint_version._SUPPORTED_CHECKPOINT_VERSIONS
        )


@pytest.mark.parametrize(
    "field, row",
    [
        ("plan", {"node_id": None}),
        ("spawned", {"status": "pending", "response": None}),
        ("spawned", {"status": "completed", "escalated_from": None}),
    ],
    ids=["planned-id", "pending", "splice"],
)
async def test_graph_v4_excludes_planned_recovery_fields(tmp_path, field, row):
    path = tmp_path / "checkpoint.json"
    writer = CheckpointWriter(path, "s", "", [], {"graph": _RECORD})
    good = writer.to_dict()
    path.write_text(json.dumps({**good, field: [row]}))
    with pytest.raises(UnsupportedFlowCheckpointVersionError, match="version 4"):
        load_checkpoint(path)

    await writer.flush()
    getattr(writer, field).append(row)
    with pytest.raises(checkpoint_version.UnsupportedCheckpointVersionError, match="version 4"):
        await writer.flush()
    assert load_checkpoint(path)[field] == []


async def test_graph_v4_refuses_pending_replacement_before_commit(tmp_path):
    path = tmp_path / "checkpoint.json"
    writer = CheckpointWriter(path, "s", "", [], {"graph": _RECORD})
    await writer.flush()
    before = path.read_bytes()
    with pytest.raises(checkpoint_version.UnsupportedCheckpointVersionError, match="version 4"):
        await writer.record_spawned("child", status="pending", response=None)
    assert path.read_bytes() == before
    assert writer.spawned == []
