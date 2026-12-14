# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Workflow definitions service — backs /api/workflow-defs endpoints."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections.abc import AsyncGenerator
from functools import partial as _partial
from typing import Any

from fastapi import HTTPException, Query, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.exc import IntegrityError as SAIntegrityError

from lionagi.ln import short_id
from lionhub.state.db import _WORKFLOW_SPEC_MAX_BYTES, StateDB, state_db_known_absent
from lionhub.state.workflow_revisions import WorkflowRevisionConflictError

from ..registry import studio_route


class NameConflictError(Exception):
    """Workflow definition name is already taken."""


# The original canvas vocabulary. Version 2 additionally admits profile agents and
# verdict gates. A stored version 1 gate keeps its historical load refusal.
_VALID_NODE_KINDS: frozenset[str] = frozenset({"input", "chat", "parse", "fanout", "engine"})

_MAX_NODES = 200
_MAX_EDGES = 400


def _validate_spec(spec: dict[str, Any] | None) -> None:
    """Validate a workflow spec's graph shape; raises ValueError on problems."""
    if spec is None:
        return
    _validate_graph_shape(spec)
    if spec["version"] == 2:
        from ._workflow_bindings import _validate_declarations
        from .workflow_compile import WorkflowCompileError

        try:
            _validate_declarations(spec)
        except WorkflowCompileError as exc:
            raise ValueError(f"node {exc.node_id}: {exc.message}") from exc
        return
    for field in ("inputs", "outputs"):
        vals = spec.get(field, [])
        if not isinstance(vals, list) or not all(isinstance(v, str) for v in vals):
            raise ValueError(f"spec_json.{field} must be an array of strings")


def _validate_graph_shape(spec: dict[str, Any]) -> None:
    if not isinstance(spec, dict):
        raise ValueError("spec_json must be an object")
    version = spec.get("version")
    if type(version) is not int or version not in (1, 2):
        raise ValueError(f"spec_json.version must be 1 or 2, got {spec.get('version')!r}")
    if "base_dir" in spec:
        raise ValueError(
            "spec_json must not carry a top-level 'base_dir' field — base_dir "
            "is a run-level input supplied by the operator at run time, never "
            "a def-authored field"
        )

    nodes = spec.get("nodes", [])
    edges = spec.get("edges", [])
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise ValueError("spec_json.nodes and spec_json.edges must be arrays")
    if len(nodes) > _MAX_NODES:
        raise ValueError(f"spec_json.nodes exceeds the {_MAX_NODES}-node limit")
    if len(edges) > _MAX_EDGES:
        raise ValueError(f"spec_json.edges exceeds the {_MAX_EDGES}-edge limit")

    valid_kinds = _VALID_NODE_KINDS | {"agent", "gate"} if version == 2 else _VALID_NODE_KINDS
    node_ids: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError("each node must be an object")
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id:
            raise ValueError("each node requires a non-empty string id")
        if node_id in node_ids:
            raise ValueError(f"duplicate node id {node_id!r}")
        node_ids.add(node_id)
        try:
            kind = node.get("kind")
            if not isinstance(kind, str) or kind not in valid_kinds:
                raise ValueError(
                    f"node {node_id!r} has invalid kind {kind!r}. Valid kinds: {sorted(valid_kinds)}"
                )
            if kind == "chat":
                _validate_chat_config(node_id, node.get("config"))
            pos = node.get("pos")
            if not isinstance(pos, dict) or not all(
                isinstance(pos.get(axis), int | float) and not isinstance(pos.get(axis), bool)
                for axis in ("x", "y")
            ):
                raise ValueError(f"node {node_id!r} requires numeric pos.x and pos.y")
        except ValueError as exc:
            # The cause carries the node so a run or check-run refusal can point at it.
            from .workflow_compile import WorkflowCompileError

            raise ValueError(str(exc)) from WorkflowCompileError(str(exc), node_id=node_id)

    edge_ids: set[str] = set()
    for edge in edges:
        if not isinstance(edge, dict):
            raise ValueError("each edge must be an object")
        edge_id = edge.get("id")
        if not isinstance(edge_id, str) or not edge_id:
            raise ValueError("each edge requires a non-empty string id")
        if edge_id in edge_ids:
            raise ValueError(f"duplicate edge id {edge_id!r}")
        edge_ids.add(edge_id)
        for endpoint in ("from", "to"):
            target = edge.get(endpoint)
            if target not in node_ids:
                raise ValueError(f"edge {edge_id!r} {endpoint} references unknown node {target!r}")
        condition = edge.get("condition")
        if condition is not None and (not isinstance(condition, str) or not condition.strip()):
            raise ValueError(f"edge {edge_id!r} condition must be a non-empty string")


def _validate_chat_config(node_id: str, config: Any) -> None:
    """WorkflowChatConfig: {prompt: str (required), model?: str}."""
    if not isinstance(config, dict) or not config.get("prompt"):
        raise ValueError(f"node {node_id!r} (kind 'chat') requires config.prompt")
    if not isinstance(config["prompt"], str):
        raise ValueError(f"node {node_id!r} config.prompt must be a string")
    model = config.get("model")
    if model is not None:
        if not isinstance(model, str):
            raise ValueError(f"node {node_id!r} config.model must be a string")
        if "/" not in model:
            raise ValueError(
                f"node {node_id!r} config.model must be provider-prefixed "
                f"(provider/name, e.g. openai/gpt-4.1-mini); got {model!r}. "
                "Use provider/model, e.g. openai/gpt-4.1-mini."
            )


def _find_gate_node_ids(spec: dict[str, Any] | None) -> list[str]:
    """Find removed gates in stored definitions that predate version 2 verdict gates."""
    if not isinstance(spec, dict):
        return []
    version = spec.get("version")
    if type(version) is int and version == 2:
        return []
    return [
        node.get("id")
        for node in spec.get("nodes", [])
        if isinstance(node, dict) and node.get("kind") == "gate"
    ]


def _validate_name(name: str) -> None:
    if not name or len(name) > 120:
        raise ValueError("name must be 1-120 characters")


async def list_workflow_defs(*, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    if state_db_known_absent():
        return []
    async with StateDB() as db:
        return await db.list_workflow_defs(limit=limit, offset=offset)


async def get_workflow_def(
    def_id: str,
    *,
    revision: int | None = None,
    content_hash: str | None = None,
) -> dict[str, Any] | None:
    if state_db_known_absent():
        return None
    async with StateDB() as db:
        return await db.get_workflow_def(def_id, revision=revision, content_hash=content_hash)


async def create_workflow_def(data: dict[str, Any]) -> dict[str, Any]:
    _check_scalars(data)
    name = data.get("name", "").strip()
    _validate_name(name)
    _validate_spec(data.get("spec_json"))

    def_id = short_id(12)
    now = time.time()
    defn = {
        "id": def_id,
        "name": name,
        "description": data.get("description"),
        "spec_json": data.get("spec_json"),
        "created_at": now,
        "updated_at": now,
    }
    async with StateDB() as db:
        try:
            await db.create_workflow_def(defn)
        except (sqlite3.IntegrityError, SAIntegrityError) as exc:
            raise NameConflictError(f"Workflow definition name {name!r} already exists") from exc
    return {"id": def_id, "name": name, "created_at": now}


async def _save_workflow_def(def_id: str, fields: dict[str, Any]) -> int | None:
    _check_scalars(fields)
    if "name" in fields:
        fields = {**fields, "name": fields["name"].strip()}
        _validate_name(fields["name"])
    if "spec_json" in fields:
        _validate_spec(fields["spec_json"])
    async with StateDB() as db:
        try:
            return await db.update_workflow_def(def_id, **fields)
        except (sqlite3.IntegrityError, SAIntegrityError) as exc:
            raise NameConflictError(
                f"Workflow definition name {fields.get('name')!r} already exists"
            ) from exc


async def update_workflow_def(def_id: str, fields: dict[str, Any]) -> bool:
    """Keep the service's existing success predicate for in-process callers."""
    return await _save_workflow_def(def_id, fields) is not None


async def delete_workflow_def(def_id: str) -> bool:
    async with StateDB() as db:
        return await db.delete_workflow_def(def_id)


_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _scalar_error(value: Any) -> str | None:
    if isinstance(value, str) and _SURROGATE.search(value):
        return "Expected Unicode scalar values"
    if isinstance(value, float) and not math.isfinite(value):
        return "Expected a finite JSON number"
    return None


def _check_scalars(value: Any) -> None:
    """Direct callers supply decoded mappings. Leave their containers intact."""
    pending = [value]
    visited = set()
    while pending:
        item = pending.pop()
        if isinstance(item, (dict, list, tuple)):
            if id(item) in visited:
                continue
            visited.add(id(item))
            pending.extend(item)
            if isinstance(item, dict):
                pending.extend(item.values())
        elif error := _scalar_error(item):
            raise ValueError(error)


def _body_error(path: tuple[str | int, ...], message: str) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail=[{"loc": list(path), "msg": message, "type": "value_error"}],
    )


def _workflow_value(value: Any, path: tuple[str | int, ...]) -> Any:
    """Check names before including them in a location or building a mapping."""
    if isinstance(value, tuple):
        seen = set()
        for name, _ in value:
            if _SURROGATE.search(name):
                raise _body_error(path, "Invalid Unicode object name")
            if name in seen:
                raise _body_error((*path, name), "Duplicate JSON name")
            seen.add(name)
        return {name: _workflow_value(item, (*path, name)) for name, item in value}
    if isinstance(value, list):
        for index, item in enumerate(value):
            value[index] = _workflow_value(item, (*path, index))
    elif error := _scalar_error(value):
        raise _body_error(path, error)
    return value


class _WorkflowRequest(Request):
    async def stream(self) -> AsyncGenerator[bytes, None]:
        # FastAPI reads body() before json(). Check each chunk before it joins that buffer.
        for header in self.headers.getlist("content-encoding"):
            if any(encoding.strip().lower() != "identity" for encoding in header.split(",")):
                raise HTTPException(415, "Workflow requests support only Content-Encoding identity")
        limit = 2 * _WORKFLOW_SPEC_MAX_BYTES
        received = 0
        async for chunk in super().stream():
            received += len(chunk)
            if received > limit:
                raise HTTPException(413, f"Workflow request exceeds {limit} bytes")
            yield chunk

    async def json(self) -> Any:
        # Arrays remain lists. Keep object members in order until each key is checked.
        if not hasattr(self, "_json"):
            try:
                text = (await self.body()).decode("utf-8-sig")
            except UnicodeDecodeError:
                raise _body_error(("body",), "Expected UTF-8 JSON") from None
            pairs = json.loads(text, object_pairs_hook=tuple)
            self._json = _workflow_value(pairs, ("body",))
        return self._json


class _WorkflowRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def read_body(request: Request):
            return await handle(_WorkflowRequest(request.scope, request.receive))

        return read_body


def _workflow_body(handler):
    # FastAPI decodes JSON before it evaluates dependencies or validates the model.
    handler._studio_route_class = _WorkflowRoute
    return handler


class _WorkflowWriteRequest(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def _reserve_namespace(cls, value: Any) -> Any:
        if isinstance(value, dict) and "namespace" in value:
            raise ValueError("workflow namespace is reserved")
        return value


class CreateWorkflowDefRequest(_WorkflowWriteRequest):
    name: str
    description: str | None = None
    spec_json: dict[str, Any] | None = None


class UpdateWorkflowDefRequest(_WorkflowWriteRequest):
    expected_revision: int | None = Field(None, ge=1)
    message: str | None = None
    name: str | None = None
    description: str | None = None
    spec_json: dict[str, Any] | None = None


_get = _partial(studio_route, method="GET", area="workflow-defs")
_post = _partial(studio_route, method="POST", area="workflow-defs")


@_get("/workflow-defs/", name="list_workflow_defs")
async def list_workflow_defs_route(
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, Any]]:
    return await list_workflow_defs(limit=limit, offset=offset)


@_post("/workflow-defs/", status_code=201, name="create_workflow_def")
@_workflow_body
async def create_workflow_def_route(body: CreateWorkflowDefRequest) -> dict[str, Any]:
    try:
        return await create_workflow_def(body.model_dump(exclude_none=True))
    except NameConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@_get("/workflow-defs/{def_id}", name="get_workflow_def")
async def get_workflow_def_route(
    def_id: str,
    revision: int | None = None,
    content_hash: str | None = None,
    validate_shape: bool = False,
) -> dict[str, Any]:
    try:
        data = await get_workflow_def(def_id, revision=revision, content_hash=content_hash)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if data is None:
        raise HTTPException(status_code=404, detail=f"Workflow definition '{def_id}' not found")
    gate_ids = _find_gate_node_ids(data.get("spec_json"))
    if gate_ids:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Workflow definition {def_id!r} contains removed 'gate' node(s) "
                f"{gate_ids!r}. The 'gate' node kind was removed — conditions now "
                "live on edges (WorkflowEdge.condition). Edit the definition to "
                "remove or replace these nodes before it can be loaded."
            ),
        )
    if validate_shape and revision is None and content_hash is None:
        try:
            _validate_spec(data.get("spec_json"))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return data


@studio_route(
    "/workflow-defs/{def_id}", method="PUT", area="workflow-defs", name="update_workflow_def"
)
@_workflow_body
async def update_workflow_def_route(def_id: str, body: UpdateWorkflowDefRequest) -> dict[str, Any]:
    """Save a definition and return its head revision.

    A changed graph appends a revision that records ``message``. A name or
    description edit, or a resent graph with the same content, keeps the current
    revision and ignores ``message``.
    """
    fields = body.model_dump(exclude_none=True)
    try:
        revision = await _save_workflow_def(def_id, fields)
    except (WorkflowRevisionConflictError, NameConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if revision is None:
        raise HTTPException(status_code=404, detail=f"Workflow definition '{def_id}' not found")
    return {"ok": True, "revision": revision}


@studio_route(
    "/workflow-defs/{def_id}", method="DELETE", area="workflow-defs", name="delete_workflow_def"
)
async def delete_workflow_def_route(def_id: str) -> dict[str, Any]:
    ok = await delete_workflow_def(def_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Workflow definition '{def_id}' not found")
    return {"ok": True}


class RunWorkflowDefRequest(BaseModel):
    inputs: dict[str, Any] | None = None
    base_dir: str | None = None
    expected_spec: dict[str, Any] | None = None
    expected_profiles: dict[str, Any] | None = None


@studio_route(
    "/workflow-defs/{def_id}/check-run",
    method="POST",
    area="workflow-defs",
    name="check_workflow_run",
)
@_workflow_body
async def check_workflow_run_route(def_id: str, body: RunWorkflowDefRequest) -> dict[str, Any]:
    """Compile the supplied run arguments against the saved definition without starting a session."""
    return await _workflow_request(def_id, body, check_only=True)


@_post("/workflow-defs/{def_id}/run", status_code=202, name="run_workflow_def")
@_workflow_body
async def run_workflow_def_route(def_id: str, body: RunWorkflowDefRequest) -> dict[str, Any]:
    """Compile *def_id* and execute it via Session.flow; returns {run_id, status}.

    run_id is the same id GET /api/sessions/{id} already reads — no new telemetry surface.
    """
    return await _workflow_request(def_id, body, check_only=False)


async def _workflow_request(
    def_id: str, body: RunWorkflowDefRequest, *, check_only: bool
) -> dict[str, Any]:
    from .workflow_compile import WorkflowCompileError
    from .workflow_run import WorkflowNotFoundError, run_workflow_def

    try:
        return await run_workflow_def(
            def_id,
            body.inputs,
            base_dir=body.base_dir,
            _check_only=check_only,
            _expected_spec=body.expected_spec,
            _expected_profiles=body.expected_profiles,
        )
    except WorkflowNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkflowCompileError as exc:
        raise HTTPException(status_code=422, detail=exc.to_dict()) from exc
