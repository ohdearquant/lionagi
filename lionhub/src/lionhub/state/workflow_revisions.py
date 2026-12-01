# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Immutable workflow graph revisions (ADR-0073 A1)."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from .schema_meta import workflow_defs as definitions
from .schema_meta import workflow_revisions as revisions


class WorkflowRevisionConflictError(Exception):
    """An editor tried to save against an older workflow revision."""


def canonical_workflow_json(spec: Any) -> str:
    """Encode UTF-8 JSON with sorted keys and shortest round-tripping nonintegral numbers."""
    if isinstance(spec, dict):
        if any(not isinstance(key, str) for key in spec):
            raise ValueError("workflow JSON object keys must be strings")
        return (
            "{"
            + ",".join(
                json.dumps(key, ensure_ascii=False) + ":" + canonical_workflow_json(spec[key])
                for key in sorted(spec)
            )
            + "}"
        )
    if isinstance(spec, (list, tuple)):
        return "[" + ",".join(canonical_workflow_json(value) for value in spec) + "]"
    if isinstance(spec, float):
        if spec.is_integer():
            return str(int(spec))
        # repr supplies the shortest round-tripping significant digits. Choose the
        # shorter JSON spelling, removing exponent padding; prefer decimal on a tie.
        number = Decimal(json.dumps(spec, allow_nan=False))
        mantissa, exponent = format(number, "e").split("e")
        return min((format(number, "f"), f"{mantissa}e{int(exponent)}"), key=len)
    return json.dumps(spec, ensure_ascii=False, allow_nan=False)


def workflow_content_hash(encoded: str) -> str:
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ResolvedWorkflowRevision:
    workflow_def_id: str
    workflow_def_name: str
    revision_id: str
    revision: int
    content_hash: str
    canonical_spec: str

    @property
    def spec(self) -> dict[str, Any] | None:
        # A fresh graph keeps mutable compiler inputs out of the frozen admission record.
        return json.loads(self.canonical_spec)


def workflow_row_query():
    return select(
        definitions.c.id,
        definitions.c.name,
        definitions.c.description,
        definitions.c.created_at,
        definitions.c.updated_at,
        revisions.c.id.label("revision_id"),
        revisions.c.revision,
        revisions.c.content_hash,
        revisions.c.spec_json,
    ).select_from(definitions.join(revisions, definitions.c.head_revision_id == revisions.c.id))


def decode_workflow_row(row) -> dict[str, Any] | None:
    return None if row is None else {**row, "spec_json": json.loads(row["spec_json"])}


def new_workflow_revision(
    def_id: str,
    revision: int,
    encoded: str,
    digest: str,
    created_at: float,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4().hex,
        "workflow_def_id": def_id,
        "revision": revision,
        "spec_json": encoded,
        "content_hash": digest,
        "created_at": created_at,
        **{
            key: metadata.get(key)
            for key in (
                "source_kind",
                "source_session_id",
                "source_playbook_name",
                "source_plan_hash",
                "message",
            )
        },
    }
