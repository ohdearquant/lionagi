# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Read legacy checkpoints without accepting an unsupported version as complete."""

from __future__ import annotations

import json
from typing import Any

__all__ = (
    "CHECKPOINT_VERSION",
    "GRAPH_CHECKPOINT_VERSION",
    "GRAPH_V2_CHECKPOINT_VERSION",
    "UnsupportedCheckpointVersionError",
    "checkpoint_version_for",
    "load_legacy_checkpoint_json",
)

CHECKPOINT_VERSION = 2
# A flow that runs a written graph writes this version, and only such a flow: its config
# carries a ``graph`` record, which a resume checks against the run's copy of the graph.
# Version 3 is the journaled format (ADR-0069 Amendment 2), which no reader here accepts yet.
GRAPH_CHECKPOINT_VERSION = 4
# A flow that runs a version 2 written graph writes this version (ADR-0069 Amendment 6 H9):
# its ``graph`` record names the sources the run copied, as ``{"version": 2, "sources": [...]}``.
GRAPH_V2_CHECKPOINT_VERSION = 5
_SUPPORTED_CHECKPOINT_VERSIONS = frozenset({1, 2, 4, 5})


def _check_writer_versions(writers: tuple[int, ...], supported: frozenset[int]) -> None:
    if any(version not in supported for version in writers):
        raise RuntimeError("A checkpoint writer version is not supported by the reader.")


_check_writer_versions(
    (CHECKPOINT_VERSION, GRAPH_CHECKPOINT_VERSION, GRAPH_V2_CHECKPOINT_VERSION),
    _SUPPORTED_CHECKPOINT_VERSIONS,
)


def _graph_record_version(config: Any) -> int | None:
    """The version of graph a config's ``graph`` record is for: None when it has none, 1 for the
    Amendment 4 record, which declares none, and 2 for a record that declares the integer 2.

    A record that declares any other version, ``"2"`` and ``2.0`` included, is refused with
    :class:`UnsupportedCheckpointVersionError`: no writer here writes one, and reading it as
    either known record would check the run's copies against a shape it does not have.
    """
    if not isinstance(config, dict) or "graph" not in config:
        return None
    record = config["graph"]
    if not isinstance(record, dict) or "version" not in record:
        return 1
    version = record["version"]
    if type(version) is not int or version != 2:
        raise UnsupportedCheckpointVersionError(
            f"Checkpoint version is not supported: its graph record declares version {version!r}, "
            "and only version 2 is read."
        )
    return 2


def checkpoint_version_for(config: Any, *, plain: int = CHECKPOINT_VERSION) -> int:
    """The version a checkpoint with this config is written as.

    *plain* is the version of a checkpoint whose config has no ``graph`` record. A writer passes
    the ``CHECKPOINT_VERSION`` of its own module, read when it writes, so the value that module
    exports is the one it writes.
    """
    return {
        None: plain,
        1: GRAPH_CHECKPOINT_VERSION,
        2: GRAPH_V2_CHECKPOINT_VERSION,
    }[_graph_record_version(config)]


class UnsupportedCheckpointVersionError(ValueError):
    """The checkpoint version cannot be read safely by this reader."""


def load_legacy_checkpoint_json(text: str) -> Any:
    """Parse a checkpoint, refusing unsupported or ambiguous top-level versions.

    A missing version retains the old parser's behavior. Nested duplicate keys
    retain JSON's normal last-value behavior for legacy payloads.
    """
    ambiguous = False

    def object_from_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal ambiguous
        # The JSON decoder visits child objects first, so this flag is last
        # assigned by the top-level object when the parsed value is a mapping.
        ambiguous = sum(key == "version" for key, _ in pairs) > 1
        return dict(pairs)

    checkpoint = json.loads(text, object_pairs_hook=object_from_pairs)
    if isinstance(checkpoint, dict):
        if ambiguous:
            raise UnsupportedCheckpointVersionError("Checkpoint version is ambiguous.")
        if "version" in checkpoint:
            version = checkpoint["version"]
            if type(version) is not int or version not in _SUPPORTED_CHECKPOINT_VERSIONS:
                raise UnsupportedCheckpointVersionError("Checkpoint version is not supported.")
        _refuse_graph_version_mismatch(checkpoint)
        _check_recovery_fields(checkpoint)
    return checkpoint


def _check_recovery_fields(checkpoint: dict[str, Any]) -> None:
    """Enforce the v2 replay guard and v4 exclusions (ADR-0069 A3 items 5 and 9)."""
    version = checkpoint.get("version")
    plan = checkpoint.get("plan") or []
    spawned = checkpoint.get("spawned") or []
    if (
        version == CHECKPOINT_VERSION
        and isinstance(spawned, list)
        and any(isinstance(row, dict) and "escalated_from" in row for row in spawned)
    ):
        if not (
            (
                isinstance(plan, list)
                and plan
                and all(isinstance(row, dict) and "node_id" in row for row in plan)
            )
            or any(isinstance(row, dict) and row.get("status") == "pending" for row in spawned)
        ):
            raise UnsupportedCheckpointVersionError("Checkpoint has an unguarded escalation retry.")
    if version != GRAPH_CHECKPOINT_VERSION:
        return
    if any(isinstance(row, dict) and "node_id" in row for row in plan) or any(
        isinstance(row, dict) and (row.get("status") == "pending" or "escalated_from" in row)
        for row in spawned
    ):
        raise UnsupportedCheckpointVersionError(
            "Checkpoint version 4 cannot carry planned node IDs, pending spawns or retries."
        )


def _refuse_graph_version_mismatch(checkpoint: dict[str, Any]) -> None:
    """Refuse a checkpoint whose version and ``graph`` record disagree.

    Version 4 is the version of a written-graph run, and its config must carry the
    ``graph`` record a resume checks; version 5 is a version 2 graph's run, and its record
    must be the version 2 one. Any other version, a missing one included, must not carry a
    record. Without this the version would only be a label, and an edited version 2
    checkpoint with a ``graph`` record would resume with no digest check.
    """
    version = checkpoint.get("version")
    record_version = _graph_record_version(checkpoint.get("config"))
    if version == GRAPH_CHECKPOINT_VERSION and record_version != 1:
        raise UnsupportedCheckpointVersionError(
            "Checkpoint version is not supported: version 4 is a written-graph run's, "
            "and its config has no version 1 graph record."
        )
    if version == GRAPH_V2_CHECKPOINT_VERSION and record_version != 2:
        raise UnsupportedCheckpointVersionError(
            "Checkpoint version is not supported: version 5 is a version 2 graph's run, "
            "and its config has no version 2 graph record."
        )
    if record_version is not None and version not in (
        GRAPH_CHECKPOINT_VERSION,
        GRAPH_V2_CHECKPOINT_VERSION,
    ):
        raise UnsupportedCheckpointVersionError(
            "Checkpoint version is not supported: its config carries a graph record, "
            "which only a version 4 or 5 checkpoint may."
        )
