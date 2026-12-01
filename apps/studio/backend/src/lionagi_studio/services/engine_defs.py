# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Engine definitions service — backs /api/engine-defs endpoints."""

from __future__ import annotations

import asyncio
import math
import os
import re
import sqlite3
import time
from functools import partial as _partial
from itertools import accumulate
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import IntegrityError as SAIntegrityError

import lionhub.orchestration.engine_definitions as _engine_registry
from lionagi._paths import LIONAGI_HOME
from lionagi.libs.path_safety import contain_relative_path
from lionagi.ln import short_id
from lionhub.orchestration.schedule.validation import (
    _svc_validate_action_model,
    _svc_validate_identifier,
)
from lionhub.serve.daemon.services.engine_lookup import (  # noqa: F401
    get_engine_def,
    get_engine_def_by_name,
    is_registered_engine_kind,
)
from lionhub.state.db import (
    _CATALOG_OPTIONS_MAX_BYTES,
    StateDB,
    _get_engine_def_for_update_in_tx,
    _update_engine_def_in_tx,
    state_db_known_absent,
)

from ..registry import studio_route

KIND_META = _engine_registry.KIND_META


class NameConflictError(Exception):
    """Engine definition name is already taken."""


_PRESET_BUDGET_BOUNDS = (1, 100)

_ENGINE_EXPORT_ROOT = Path(
    os.environ.get(
        "LIONAGI_STUDIO_ENGINE_EXPORT_ROOT", (LIONAGI_HOME / "engine-exports").absolute()
    )
)

# Safe shell-token pattern: no leading '-', no shell metacharacters.
_SAFE_TOKEN_RE = re.compile(r"^[a-zA-Z0-9_./:@\-\+= ]+$")


def _validate_kind(kind: str) -> None:
    if not is_registered_engine_kind(kind):
        raise ValueError(
            f"Invalid engine kind {kind!r}. Valid kinds: {sorted(_engine_registry.KIND_META)}"
        )


def _option_value_error(key: str, val: Any, *, allow_final_newline: bool = False) -> str | None:
    if not isinstance(val, str):
        return f"options.{key} must be a string, got {type(val).__name__}"
    if val.startswith("-"):
        return f"options.{key} starts with '-' and would inject a CLI flag"
    if not (_SAFE_TOKEN_RE.match(val) if allow_final_newline else _SAFE_TOKEN_RE.fullmatch(val)):
        return f"options.{key} contains shell metacharacters not allowed in engine option values"
    return None


def _missing_preset_options(definitions: dict, options: dict) -> list[str]:
    return [
        key
        for key, definition in definitions.items()
        if definition.get("required") and not str(options.get(key) or "").strip()
    ]


def _resolve_engine_export_dir(value: str) -> str:
    """Resolve an export option inside the daemon's configured output directory."""
    try:
        root = _ENGINE_EXPORT_ROOT.expanduser()
        if not root.is_absolute():
            raise ValueError("the configured root must be absolute")
        target = contain_relative_path(value, root, "options.export_dir")
        if target.exists() and not target.is_dir():
            raise ValueError("the export destination is not a directory")
        return str(target)
    except (ValueError, OSError, RuntimeError):
        raise ValueError(
            "options.export_dir must name a directory inside the Studio export root"
        ) from None


def _validate_preset_options(kind: str, options: Any) -> None:
    """Check submitted or compiled options against the registered kind's descriptor."""
    if not isinstance(options, dict):
        raise ValueError("options must be an object")
    if any(not isinstance(key, str) for key in options):
        raise ValueError("options keys must be strings")
    definitions = _engine_registry.KIND_META[kind]["preset_options"]
    bad_keys = set(options) - set(definitions)
    if bad_keys:
        raise ValueError(
            f"options contains disallowed keys {sorted(bad_keys)}. Allowed: {sorted(definitions)}"
        )
    for key, val in options.items():
        if error := _option_value_error(key, val):
            raise ValueError(error)
        if key == "export_dir":
            _resolve_engine_export_dir(val)
    if missing := _missing_preset_options(definitions, options):
        raise ValueError(f"the {kind!r} engine kind requires a non-blank options.{missing[0]}")


def _validate_budget(field: str, val: Any) -> None:
    """Validate an optional max_depth/max_agents override against the preset bounds."""
    if val is None:
        return
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValueError(f"{field} must be an integer")
    low, high = _PRESET_BUDGET_BOUNDS
    if not (low <= val <= high):
        raise ValueError(f"{field} must be in [{low}, {high}], got {val}")


async def list_engine_defs(
    *,
    kind: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    if state_db_known_absent():
        return []
    async with StateDB() as db:
        return await db.list_engine_defs(kind=kind, limit=limit, offset=offset)


async def create_engine_def(data: dict[str, Any]) -> dict[str, Any]:
    name = data.get("name", "")
    if not isinstance(name, str):
        raise ValueError("Engine definition name must be a string")
    name = name.strip()
    if not name:
        raise ValueError("Engine definition name is required")
    _svc_validate_identifier(name, "name")

    kind = data.get("kind", "")
    _validate_kind(kind)

    _svc_validate_action_model(data.get("model"))

    for field in ("max_depth", "max_agents"):
        _validate_budget(field, data.get(field))

    options = data.get("options")
    if isinstance(options, dict):
        options = dict(options)
    elif options is None:
        options = {}
    _validate_preset_options(kind, options)

    if "options" in data:
        stored_options = options
    else:
        stored_options = None

    def_id = short_id(12)
    now = time.time()
    defn = {
        "id": def_id,
        "name": name,
        "kind": kind,
        "model": data.get("model"),
        "max_depth": data.get("max_depth"),
        "max_agents": data.get("max_agents"),
        "options": stored_options,
        "description": data.get("description"),
        "created_at": now,
        "updated_at": now,
    }
    async with StateDB() as db:
        try:
            await db.create_engine_def(defn)
        except (sqlite3.IntegrityError, SAIntegrityError) as exc:
            raise NameConflictError(f"Engine definition name {name!r} already exists") from exc
    return {"id": def_id, "name": name, "created_at": now}


async def update_engine_def(def_id: str, fields: dict[str, Any]) -> dict[str, Any] | bool:
    fields = dict(fields)
    if "name" in fields:
        if not isinstance(fields["name"], str):
            raise ValueError("Engine definition name must be a string")
        fields["name"] = fields["name"].strip()
        if not fields["name"]:
            raise ValueError("Engine definition name is required")
        _svc_validate_identifier(fields["name"], "name")
    if "kind" in fields:
        _validate_kind(fields["kind"])
    if "model" in fields:
        _svc_validate_action_model(fields["model"])
    for field in ("max_depth", "max_agents"):
        if field in fields:
            _validate_budget(field, fields[field])
    if "options" in fields:
        if fields["options"] is None:
            fields["options"] = {}
        elif isinstance(fields["options"], dict):
            fields["options"] = dict(fields["options"])

    async with StateDB() as db:
        if not fields:
            async with db._read() as conn:
                existing = await _get_engine_def_for_update_in_tx(
                    db, conn, def_id, for_update=False
                )
            if existing is None:
                return False
            # A read-only no-op does not interpret or rewrite legacy options.
            return existing

        try:
            async with db.transaction() as conn:
                existing = await _get_engine_def_for_update_in_tx(db, conn, def_id)
                if existing is None:
                    return False
                old_kind = existing.get("kind")
                if not is_registered_engine_kind(old_kind):
                    raise ValueError("Stored engine kind is unavailable")
                effective_kind = fields.get("kind", old_kind)
                if "options" in fields:
                    _validate_preset_options(effective_kind, fields["options"])
                elif effective_kind != old_kind:
                    options, reason = _catalog_options(existing.get("options"))
                    if reason is not None or options is None:
                        raise ValueError(
                            "Stored options cannot be validated; supply replacement options"
                        )
                    _validate_preset_options(effective_kind, options)
                if not await _update_engine_def_in_tx(conn, def_id, fields):
                    return False
        except (sqlite3.IntegrityError, SAIntegrityError) as exc:
            raise NameConflictError(
                f"Engine definition name {fields.get('name')!r} already exists"
            ) from exc
    return True


async def delete_engine_def(def_id: str) -> bool:
    async with StateDB() as db:
        return await db.delete_engine_def(def_id)


class CreateEngineDefRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    kind: str
    model: str | None = None
    max_depth: int | None = None
    max_agents: int | None = None
    options: dict[str, str] | None = None
    description: str | None = None


class UpdateEngineDefRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    kind: str | None = None
    model: str | None = None
    max_depth: int | None = None
    max_agents: int | None = None
    options: dict[str, str] | None = None
    description: str | None = None


_get = _partial(studio_route, method="GET", area="engine-defs")


@_get("/engine-defs/", name="list_engine_defs")
async def list_engine_defs_route(
    kind: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, Any]]:
    return await list_engine_defs(kind=kind, limit=limit, offset=offset)


@studio_route(
    "/engine-defs/", method="POST", area="engine-defs", status_code=201, name="create_engine_def"
)
async def create_engine_def_route(body: CreateEngineDefRequest) -> dict[str, Any]:
    try:
        return await create_engine_def(body.model_dump(exclude_unset=True))
    except NameConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@_get("/engine-defs/{def_id}", name="get_engine_def")
async def get_engine_def_route(def_id: str) -> dict[str, Any]:
    data = await get_engine_def(def_id)
    if data is None:
        raise HTTPException(status_code=404, detail=f"Engine definition '{def_id}' not found")
    return data


@studio_route("/engine-defs/{def_id}", method="PUT", area="engine-defs", name="update_engine_def")
async def update_engine_def_route(def_id: str, body: UpdateEngineDefRequest) -> dict[str, Any]:
    fields = body.model_dump(exclude_unset=True)
    try:
        ok = await update_engine_def(def_id, fields)
    except NameConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail=f"Engine definition '{def_id}' not found")
    return {"ok": True}


@studio_route(
    "/engine-defs/{def_id}", method="DELETE", area="engine-defs", name="delete_engine_def"
)
async def delete_engine_def_route(def_id: str) -> dict[str, Any]:
    ok = await delete_engine_def(def_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Engine definition '{def_id}' not found")
    return {"ok": True}


_CATALOG_CURSOR_ID_BYTES = 4096
_CATALOG_OPTIONS_MAX_DEPTH = 32
_CATALOG_JSON_STRING = r'"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"'
# The depth preflight skips whole quoted strings, including unterminated ones.
# Escape validity is classified by the JSON decoder after checking the depth.
_CATALOG_QUOTED = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"?', re.DOTALL)
_CATALOG_DEPTH_STEPS = bytes.maketrans(b"{[}]", b"\x01\x01\xff\xff")
_CATALOG_NON_BRACKETS = bytes(range(256)).translate(None, b"{[}]")
_CATALOG_CURSOR_SHAPE = re.compile(
    rf'\{{"v":1,"after":{_CATALOG_JSON_STRING},"kind":(?:null|{_CATALOG_JSON_STRING})\}}'
)


def _catalog_encode_cursor(after: str, kind: str | None) -> str:
    import base64
    import json

    payload = json.dumps(
        {"v": 1, "after": after, "kind": kind}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _catalog_decode_cursor(cursor: str, kind: str | None) -> str:
    import base64
    import binascii
    import json

    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", cursor):
            raise ValueError("invalid encoding")
        data = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        payload = data.decode("utf-8")
        # The shape check forbids nested containers and duplicate keys before JSON
        # decoding, so hostile nesting cannot trigger decoder recursion.
        if _CATALOG_CURSOR_SHAPE.fullmatch(payload) is None:
            raise ValueError("invalid shape")
        obj = json.loads(payload)
        after = obj["after"]
        if (
            not isinstance(after, str)
            or obj["kind"] != kind
            or "\x00" in after
            or len(after.encode("utf-8")) > _CATALOG_CURSOR_ID_BYTES
        ):
            raise ValueError("invalid cursor")
        if _catalog_encode_cursor(after, kind) != cursor:
            raise ValueError("noncanonical cursor")
        return after
    except (binascii.Error, UnicodeError, ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=422, detail="Invalid engine catalog cursor") from exc


def _catalog_options(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    import json

    if raw is None:
        return {}, None
    if isinstance(raw, bytes | bytearray | memoryview):
        size = raw.nbytes if isinstance(raw, memoryview) else len(raw)
        if size > _CATALOG_OPTIONS_MAX_BYTES:
            return None, "options_undecodable"
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return None, "options_undecodable"
    if isinstance(raw, str):
        # UTF-8 uses at least one byte per character; avoid encoding an already oversized value.
        if len(raw) > _CATALOG_OPTIONS_MAX_BYTES:
            return None, "options_undecodable"
        try:
            utf8 = raw.encode("utf-8")
            if len(utf8) > _CATALOG_OPTIONS_MAX_BYTES:
                return None, "options_undecodable"
        except UnicodeEncodeError:
            return None, "options_undecodable"
        # Only inputs with enough openers to exceed the limit need a depth pass.
        if utf8.count(b"{") + utf8.count(b"[") > _CATALOG_OPTIONS_MAX_DEPTH:
            # Each unquoted opener contributes +1 and each closer -1. Using the
            # running sum preserves the old depth result even for malformed JSON.
            steps = _CATALOG_QUOTED.sub(b"", utf8).translate(
                _CATALOG_DEPTH_STEPS, _CATALOG_NON_BRACKETS
            )
            if _CATALOG_OPTIONS_MAX_DEPTH + 1 in accumulate(memoryview(steps).cast("b")):
                return None, "options_undecodable"

        class NonJsonConstantError(ValueError):
            pass

        def reject_constant(_constant: str) -> None:
            raise NonJsonConstantError("non-JSON constant")

        try:
            value = json.loads(raw, parse_constant=reject_constant)
        except (json.JSONDecodeError, NonJsonConstantError):
            return None, "options_malformed"
        except (RecursionError, UnicodeError, ValueError):
            return None, "options_undecodable"
    else:
        value = raw
    try:
        # The response must be encodable: reject lone surrogates and non-finite values.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (RecursionError, UnicodeError, ValueError, TypeError):
        return None, "options_undecodable"
    if value is None:
        return {}, None
    if not isinstance(value, dict):
        return None, "options_not_object"
    return value, None


def _catalog_annotate_row(row: dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    low, high = _PRESET_BUDGET_BOUNDS
    budget_invalid = any(
        value is not None
        and (not isinstance(value, int) or isinstance(value, bool) or not (low <= value <= high))
        for value in (result.get("max_depth"), result.get("max_agents"))
    )
    for field in ("name", "model", "description"):
        value = result.get(field)
        if isinstance(value, bytes):
            try:
                value.decode("utf-8")
            except UnicodeDecodeError:
                result[field] = None
    for field in ("max_depth", "max_agents"):
        value = result.get(field)
        if isinstance(value, bytes | bytearray | memoryview) or (
            isinstance(value, float) and not math.isfinite(value)
        ):
            result[field] = None
    raw = result.pop("options", None)
    if result.pop("had_options", False) and raw is None:
        options, options_reason = None, "options_undecodable"
    else:
        options, options_reason = _catalog_options(raw)
    result["options"] = options
    result["unused_option_keys"] = None
    result["stored_option_keys"] = None
    result["missing_option_keys"] = None
    result["invalid_option_keys"] = None
    reasons = []
    kind = result.get("kind")
    registered = is_registered_engine_kind(kind)
    if not isinstance(kind, str):
        result["kind"] = None
        reasons.append("kind_not_text")
    elif not registered:
        reasons.append("kind_not_registered")
    if options_reason is not None:
        reasons.append(options_reason)
    if options is not None:
        keys = sorted(options)
        result["stored_option_keys"] = keys
        if registered:
            definitions = KIND_META[kind]["preset_options"]
            result["unused_option_keys"] = sorted(set(keys) - set(definitions))
            missing_keys = sorted(_missing_preset_options(definitions, options))
            result["missing_option_keys"] = missing_keys
            if missing_keys:
                reasons.append("required_option_missing")
            # The catalog also displays legacy options consumed by a different kind.
            known_keys = {key for meta in KIND_META.values() for key in meta["preset_options"]}
            invalid_keys = [
                key
                for key in keys
                if key not in known_keys
                or _option_value_error(key, options[key], allow_final_newline=True)
            ]
            result["invalid_option_keys"] = invalid_keys
            if invalid_keys:
                result["options"] = None
                reasons.append("options_invalid")
    if budget_invalid:
        reasons.append("budget_invalid")
    result["availability"] = "unavailable" if reasons else "available"
    result["reasons"] = reasons
    return result


def _catalog_validate_kind(kind: str | None) -> None:
    if kind is not None and not is_registered_engine_kind(kind):
        raise HTTPException(status_code=422, detail="Invalid engine catalog kind")


def _reviewed_topologies() -> tuple[dict[str, Any], str]:
    import json
    from hashlib import sha256
    from importlib.resources import files

    data = files("lionagi_studio").joinpath("engine_topologies.json").read_bytes()
    return json.loads(data), sha256(data).hexdigest()


def engine_catalog_blueprints() -> dict[str, Any]:
    """Describe preset inputs from the runtime engine registry."""
    topologies, version = _reviewed_topologies()
    items = []
    for kind, meta in KIND_META.items():
        items.append(
            {
                "kind": kind,
                "topology": topologies.get(kind),
                "topology_version": version if kind in topologies else None,
                "input": {"name": meta["pos_arg"], "help": meta["pos_help"]},
                "options": [
                    {"name": name, **option} for name, option in meta["preset_options"].items()
                ],
                "common_fields": {
                    "model": {"type": "string", "nullable": True, "scope": "preset"},
                    "max_depth": {
                        "type": "integer",
                        "nullable": True,
                        "minimum": _PRESET_BUDGET_BOUNDS[0],
                        "maximum": _PRESET_BUDGET_BOUNDS[1],
                        "scope": "preset",
                    },
                    "max_agents": {
                        "type": "integer",
                        "nullable": True,
                        "minimum": _PRESET_BUDGET_BOUNDS[0],
                        "maximum": _PRESET_BUDGET_BOUNDS[1],
                        "scope": "preset",
                    },
                },
            }
        )
    return {"schema_version": 1, "items": items}


async def list_engine_catalog_presets(
    *, kind: str | None = None, limit: int = 100, cursor: str | None = None
) -> dict[str, Any]:
    """List non-NULL-ID presets by ID, without snapshot isolation.

    An insertion before the cursor can be missed; deletes and renames preserve the ID order.
    Rows with NULL, non-text or NUL-containing IDs are outside this catalog.
    Trailing IDs above the cursor bound are deferred if a page contains an encodable ID.
    If every ID in the page is oversized, return that page with no cursor and include
    stop_reason only if additional rows exist.
    """
    from lionhub.state.db import _list_engine_catalog_rows

    _catalog_validate_kind(kind)
    after = _catalog_decode_cursor(cursor, kind) if cursor is not None else None
    if state_db_known_absent():
        return {"items": [], "next_cursor": None}
    async with StateDB() as db:
        rows = await _list_engine_catalog_rows(db, kind=kind, after=after, limit=limit + 1)
    page = rows[:limit]
    visible = page.copy()
    # A trailing oversized ID cannot be encoded as the next seek position.
    while visible and len(visible[-1]["id"].encode("utf-8")) > _CATALOG_CURSOR_ID_BYTES:
        visible.pop()
    if not visible:
        items = await asyncio.to_thread(lambda: [_catalog_annotate_row(row) for row in page])
        result = {"items": items, "next_cursor": None}
        if page and len(rows) > limit:
            result["stop_reason"] = "id_exceeds_cursor_bound"
        return result
    has_more = len(rows) > len(visible)
    next_cursor = _catalog_encode_cursor(visible[-1]["id"], kind) if has_more else None
    items = await asyncio.to_thread(lambda: [_catalog_annotate_row(row) for row in visible])
    return {"items": items, "next_cursor": next_cursor}


async def get_engine_catalog_preset(def_id: str) -> dict[str, Any] | None:
    """Return a text-ID preset independently of the loaded page."""
    from lionhub.state.db import _get_engine_catalog_row, _recent_engine_preset_sessions

    if "\x00" in def_id or state_db_known_absent():
        return None
    async with StateDB() as db:
        row = await _get_engine_catalog_row(db, def_id)
        if row is None:
            return None
        recent = await _recent_engine_preset_sessions(db, def_id)
    result = await asyncio.to_thread(_catalog_annotate_row, row)
    return {**result, "recent_session_ids": recent}


@_get("/engine-catalog/blueprints", name="engine_catalog_blueprints")
async def engine_catalog_blueprints_route() -> dict[str, Any]:
    return engine_catalog_blueprints()


_CATALOG_PRESETS_DESCRIPTION = (
    "List text-ID presets; paging is not a snapshot. Rows with NULL, non-text or "
    "NUL-containing IDs are not listed. If a page contains an encodable ID, trailing oversized IDs are "
    "deferred; when more rows exist, the cursor names the last encodable ID. "
    "If every ID on a page is "
    "oversized, the page is returned with next_cursor null; stop_reason is "
    "id_exceeds_cursor_bound only if additional rows exist.\n\n"
    f"Stored options over {_CATALOG_OPTIONS_MAX_BYTES} UTF-8 bytes or "
    f"{_CATALOG_OPTIONS_MAX_DEPTH} JSON nesting levels are unavailable. "
    "Preset inputs are flat key/value pairs, so the nesting limit does not exclude "
    "normal preset options. "
    f"Preset budget overrides accept integers from {_PRESET_BUDGET_BOUNDS[0]} to "
    f"{_PRESET_BUDGET_BOUNDS[1]}, or null; invalid stored budgets have reason budget_invalid. "
    "Each row includes stored_option_keys, unused_option_keys, missing_option_keys "
    "and invalid_option_keys: null when not computed, otherwise a sorted list "
    "([] when none)."
)


@_get(
    "/engine-catalog/presets",
    name="list_engine_catalog_presets",
    description=_CATALOG_PRESETS_DESCRIPTION,
)
async def list_engine_catalog_presets_route(
    kind: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    """List text-ID presets with documented pagination and preset limits."""
    return await list_engine_catalog_presets(kind=kind, limit=limit, cursor=cursor)


@_get("/engine-catalog/preset", name="get_engine_catalog_preset")
async def get_engine_catalog_preset_route(def_id: str = Query(..., alias="id")) -> dict[str, Any]:
    """Look up a text-ID preset by query parameter, including an empty ID."""
    row = await get_engine_catalog_preset(def_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Engine preset not found")
    return row
