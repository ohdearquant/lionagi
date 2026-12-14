# Copyright (c) 2026, HaiyangLi
# SPDX-License-Identifier: Apache-2.0
"""Typed inputs, prompt binding and output selection for version 2 workflow specs."""

from __future__ import annotations

import math
import re
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lionhub.orchestration.flow._templates import _placeholder_names, _render_prompt
from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS
from lionhub.state.workflow_revisions import canonical_workflow_json

from .workflow_compile import WorkflowCompileError

_Declaration = TypeVar("_Declaration", bound=BaseModel)
_JSONType = Literal["string", "integer", "number", "boolean", "object", "array"]
_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,127}")
_MAX_DEPTH = 32
_MAX_ITEMS = 4096
_MAX_FIELDS = 128
_TYPES = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    type: _JSONType
    required: bool = False
    sensitive: bool = False
    default: Any = None
    minimum: int | float | None = None
    maximum: int | float | None = None
    max_length: int | None = Field(default=None, ge=0, le=MAX_SPEC_PROMPT_CHARS)
    max_items: int | None = Field(default=None, ge=0, le=_MAX_ITEMS)
    max_depth: int = Field(default=_MAX_DEPTH, ge=1, le=_MAX_DEPTH)


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    type: _JSONType
    required: bool = False
    from_node: str = Field(min_length=1)


def _declarations(spec: dict, field: str, model: type[_Declaration]) -> dict[str, _Declaration]:
    declarations = spec.get(field, {})
    if not isinstance(declarations, dict) or len(declarations) > _MAX_FIELDS:
        raise ValueError(f"{field} must be an object of at most {_MAX_FIELDS} declarations")
    parsed = {}
    for name, raw in declarations.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError(
                f"{field} declaration requires an identifier of at most 128 characters"
            )
        try:
            parsed[name] = model.model_validate(raw)
        except ValidationError as exc:
            bad = exc.errors(include_input=False, include_url=False)[0]
            path = ".".join(map(str, bad["loc"]))
            raise ValueError(f"{field}.{name}.{path}: {bad['type']}") from None
    return parsed


def _check_json(
    value: Any,
    kind: str | None,
    label: str,
    *,
    max_depth: int = _MAX_DEPTH,
    max_items: int | None = None,
    max_chars: int | None = None,
) -> None:
    """Check that ``value`` is finite JSON of ``kind``, within the bounds that are given.

    Nesting is always bounded: the canonical encoder and the run route's response encoder
    recurse once per level, and a deeper value fails inside them instead of here.
    """
    from .workflow_defs import _SURROGATE

    if kind is not None and type(value) not in _TYPES[kind]:
        raise ValueError(f"{label} must have type {kind}")
    size = 0
    items = 0
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        items += 1
        if max_items is not None and (items > max_items or depth > max_depth):
            raise ValueError(f"{label} exceeds {max_items} JSON values or depth {max_depth}")
        if depth > max_depth:
            raise ValueError(f"{label} exceeds depth {max_depth}")
        if type(item) is dict:
            for key in item:
                if not isinstance(key, str):
                    raise ValueError(f"{label} must have string object keys")
                if _SURROGATE.search(key):
                    raise ValueError(f"{label} must contain Unicode scalar values")
                size += len(key)
            pending.extend((child, depth + 1) for child in reversed(item.values()))
        elif type(item) is list:
            pending.extend((child, depth + 1) for child in reversed(item))
        elif isinstance(item, str):
            if _SURROGATE.search(item):
                raise ValueError(f"{label} must contain Unicode scalar values")
            size += len(item)
        elif type(item) is int:
            if item.bit_length() > 4096:
                raise ValueError(f"{label} exceeds the 4096-bit integer limit")
            # The encoding writes an integer as decimal digits, which would otherwise go
            # uncounted until the whole encoding is built. A b-bit integer is at least
            # 2 ** (b - 1), whose logarithm is above (b - 1) * 0.30102999, so the count
            # starts at or below the number of digits and the loop brings it to the exact
            # number, 1 for zero.
            magnitude = abs(item)
            digits = max(magnitude.bit_length() - 1, 0) * 30102999 // 100_000_000 + 1
            while magnitude >= 10**digits:
                digits += 1
            size += digits + (item < 0)
        elif not (
            item is None or type(item) in (bool, int) or type(item) is float and math.isfinite(item)
        ):
            raise ValueError(f"{label} must contain finite JSON values")
        if max_chars is not None and size > max_chars:
            raise ValueError(f"{label} exceeds {max_chars} characters")


def _encoded(
    value: Any,
    kind: str | None,
    label: str,
    max_depth: int = _MAX_DEPTH,
    max_items: int | None = _MAX_ITEMS,
) -> str:
    _check_json(
        value,
        kind,
        label,
        max_depth=max_depth,
        max_items=max_items,
        max_chars=MAX_SPEC_PROMPT_CHARS,
    )
    text = value if type(value) is str else canonical_workflow_json(value)
    if len(text) > MAX_SPEC_PROMPT_CHARS:
        raise ValueError(f"{label} exceeds {MAX_SPEC_PROMPT_CHARS} characters")
    return text


def _encode_result(value: Any, label: str = "engine input_from") -> str:
    """Encode an explicit predecessor result under the prompt length and nesting limits."""
    return _encoded(value, None, label, max_items=None)


def _input_text(name: str, field: _Input, value: Any) -> str:
    text = _encoded(value, field.type, name, field.max_depth)
    if field.max_length is not None and len(value) > field.max_length:
        raise ValueError(f"{name} exceeds max_length {field.max_length}")
    if field.max_items is not None and len(value) > field.max_items:
        raise ValueError(f"{name} exceeds max_items {field.max_items}")
    if field.minimum is not None and value < field.minimum:
        raise ValueError(f"{name} is below minimum {field.minimum}")
    if field.maximum is not None and value > field.maximum:
        raise ValueError(f"{name} exceeds maximum {field.maximum}")
    return text


def _validate_declarations(spec: dict):
    inputs = _declarations(spec, "inputs", _Input)
    outputs = _declarations(spec, "outputs", _Output)
    nodes = {n["id"]: n for n in spec.get("nodes", [])}
    templates = {}
    owners = {}
    edges = {(edge["from"], edge["to"]) for edge in spec.get("edges", [])}
    for node_id, node in nodes.items():
        key = {"chat": "prompt", "engine": "input", "agent": "prompt", "gate": "prompt"}.get(
            node["kind"]
        )
        if key is None:
            continue
        config = node.get("config") or {}
        if not isinstance(config, dict):
            raise WorkflowCompileError("node config must be an object", node_id=node_id)
        if node["kind"] in ("agent", "gate"):
            from ._workflow_agents import _validate_agent_config

            _validate_agent_config(node_id, config)
        if node["kind"] == "engine":
            if ("input" in config) == ("input_from" in config):
                raise WorkflowCompileError(
                    "engine requires exactly one of config.input or config.input_from",
                    node_id=node_id,
                )
            if "input_from" in config:
                source = config["input_from"]
                if not isinstance(source, str) or (source, node_id) not in edges:
                    raise WorkflowCompileError(
                        "config.input_from requires a direct predecessor", node_id=node_id
                    )
                if nodes[source]["kind"] not in ("engine", "chat", "agent", "gate"):
                    raise WorkflowCompileError(
                        "config.input_from requires an executable predecessor", node_id=node_id
                    )
                continue
        template = config.get(key)
        if not isinstance(template, str):
            raise WorkflowCompileError(f"config.{key} must be a string", node_id=node_id)
        templates[node_id] = (key, template)
        for name in sorted(_placeholder_names(template)):
            field = inputs.get(name)
            if field is None:
                raise WorkflowCompileError(f"undeclared placeholder {name}", node_id=node_id)
            if field.sensitive:
                raise WorkflowCompileError(
                    f"sensitive input {name} requires a reference resolver", node_id=node_id
                )
            if not field.required and "default" not in field.model_fields_set:
                raise WorkflowCompileError(
                    f"placeholder {name} requires a required input or a default", node_id=node_id
                )
            owners.setdefault(name, node_id)
    for name, field in inputs.items():
        if field.max_length is not None and field.type != "string":
            raise ValueError(f"{name}.max_length requires a string")
        if field.max_items is not None and field.type not in ("object", "array"):
            raise ValueError(f"{name}.max_items requires an object or array")
        if "max_depth" in field.model_fields_set and field.type not in ("object", "array"):
            raise ValueError(f"{name}.max_depth requires an object or array")
        if field.minimum is not None or field.maximum is not None:
            if field.type not in ("integer", "number"):
                raise ValueError(f"{name} has numeric bounds on a nonnumeric type")
            if (
                field.minimum is not None
                and field.maximum is not None
                and field.minimum > field.maximum
            ):
                raise ValueError(f"{name}.minimum exceeds maximum")
        if field.sensitive:
            raise ValueError(f"sensitive input {name} requires a reference resolver")
        if "default" in field.model_fields_set:
            if field.required:
                raise ValueError(f"required input {name} cannot declare a default")
            _input_text(name, field, field.default)
    for name, output in outputs.items():
        if output.from_node not in nodes or nodes[output.from_node]["kind"] not in (
            "chat",
            "engine",
            "agent",
            "gate",
        ):
            raise ValueError(f"output {name} requires an executable from_node")
    return inputs, templates, owners


def _bind_inputs(spec: dict, supplied: dict[str, Any] | None) -> dict:
    """Build an execution-only spec. The caller persists the original authored graph."""
    from .workflow_defs import _validate_graph_shape

    try:
        _validate_graph_shape(spec)
        fields, templates, owners = _validate_declarations(spec)
    except ValueError as exc:
        raise WorkflowCompileError(str(exc)) from None
    values = supplied if supplied is not None else {}
    rendered = {}
    unknown = values.keys() - fields.keys()
    if unknown:
        raise WorkflowCompileError(f"undeclared workflow input {min(unknown)!r}")
    for name, field in fields.items():
        try:
            if name in values:
                value = values[name]
            elif "default" in field.model_fields_set:
                value = field.default
            elif field.required or name in owners:
                raise ValueError(f"missing workflow input {name}")
            else:
                continue
            rendered[name] = _input_text(name, field, value)
        except ValueError as exc:
            raise WorkflowCompileError(str(exc), node_id=owners.get(name)) from None
    nodes = []
    for node in spec.get("nodes", []):
        if node["id"] in templates:
            key, template = templates[node["id"]]
            try:
                text = _render_prompt(template, rendered)
            except ValueError as exc:
                names = ", ".join(sorted(_placeholder_names(template)))
                raise WorkflowCompileError(
                    f"config.{key} ({names}): {exc}", node_id=node["id"]
                ) from None
            node = {**node, "config": {**node["config"], key: text}}
        nodes.append(node)
    return {**spec, "nodes": nodes}


def _select_outputs(declarations: dict, node_ids: dict, results: dict) -> dict:
    """Select successful results by the authored declaration validated during compilation."""
    selected = {}
    for name, output in declarations.items():
        source = output["from_node"]
        op_id = node_ids[source]
        value = results.get(op_id)
        if value is None:
            if output.get("required"):
                raise WorkflowCompileError(
                    f"missing required output {name} from node {source}", node_id=source
                )
            selected[name] = None
            continue
        try:
            _check_json(value, output["type"], f"output {name} from node {source}")
        except ValueError as exc:
            raise WorkflowCompileError(str(exc), node_id=source) from None
        selected[name] = value
    return selected
