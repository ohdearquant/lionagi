# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Compile a Studio WorkflowDef spec into an executable lionagi OperationGraph.

Security surface: `StudioExprCondition` is a restricted-grammar expression evaluator that never calls eval/exec/compile/__import__.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pydantic import Field, PrivateAttr

from lionagi.libs.path_safety import has_traversal
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.protocols.graph.edge import Edge, EdgeCondition
from lionagi.protocols.graph.graph import Graph

from .engine_defs import (
    _resolve_engine_export_dir,
    _validate_budget,
    _validate_preset_options,
    is_registered_engine_kind,
)

__all__ = (
    "StudioExprCondition",
    "UnsafeExpressionError",
    "WorkflowCompileError",
    "EXECUTABLE_NODE_KINDS",
    "DROPPED_NODE_KINDS",
    "compile_workflow_def",
    "build_early_graph",
    "make_engine_operation",
)


EXECUTABLE_NODE_KINDS: frozenset[str] = frozenset({"input", "chat", "engine"})
DROPPED_NODE_KINDS: frozenset[str] = frozenset({"parse", "fanout", "gate"})
_PROFILE_NODE_KINDS = frozenset({"agent", "gate"})

_MAX_EXPR_LEN = 1000
_MAX_AST_DEPTH = 20

_ALLOWED_COMPARE_OPS = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn)
_ALLOWED_BOOL_OPS = (ast.And, ast.Or)


class UnsafeExpressionError(ValueError):
    """A condition expression failed the restricted-grammar safety check."""


class WorkflowCompileError(Exception):
    """A WorkflowDef spec could not compile to an executable graph. Carries the offending node/edge id so callers can annotate the error in place."""

    def __init__(
        self, message: str, *, node_id: str | None = None, edge_id: str | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.node_id = node_id
        self.edge_id = edge_id

    def to_dict(self) -> dict[str, Any]:
        return {"error": self.message, "node_id": self.node_id, "edge_id": self.edge_id}


# ─── Safe expression grammar ───────────────────────────────────────────────
# Allowed: comparisons, boolean and/or/not, literals, list/tuple, names, attribute/subscript
# access, in/not in. Calls/lambdas/comprehensions/f-strings/walrus/imports/dunder are rejected.


def _check_depth(node: ast.AST, depth: int = 0) -> None:
    if depth > _MAX_AST_DEPTH:
        raise UnsafeExpressionError(f"expression exceeds max nesting depth ({_MAX_AST_DEPTH})")
    for child in ast.iter_child_nodes(node):
        _check_depth(child, depth + 1)


def _validate_node(node: ast.AST) -> None:
    """Raise UnsafeExpressionError for any construct outside the allowed grammar."""
    if isinstance(node, ast.Expression):
        _validate_node(node.body)
        return
    if isinstance(node, ast.BoolOp):
        if not isinstance(node.op, _ALLOWED_BOOL_OPS):
            raise UnsafeExpressionError(f"boolean operator {type(node.op).__name__} not allowed")
        for value in node.values:
            _validate_node(value)
        return
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, ast.Not):
            raise UnsafeExpressionError(f"unary operator {type(node.op).__name__} not allowed")
        _validate_node(node.operand)
        return
    if isinstance(node, ast.Compare):
        _validate_node(node.left)
        for op in node.ops:
            if not isinstance(op, _ALLOWED_COMPARE_OPS):
                raise UnsafeExpressionError(f"comparison operator {type(op).__name__} not allowed")
        for comparator in node.comparators:
            _validate_node(comparator)
        return
    if isinstance(node, ast.Attribute):
        if node.attr.startswith("_"):
            raise UnsafeExpressionError(f"attribute access to {node.attr!r} is not allowed")
        _validate_node(node.value)
        return
    if isinstance(node, ast.Subscript):
        _validate_node(node.value)
        _validate_node(node.slice)
        return
    if isinstance(node, ast.Name):
        if node.id.startswith("_"):
            raise UnsafeExpressionError(f"name {node.id!r} is not allowed")
        return
    if isinstance(node, ast.Constant):
        if node.value is not None and not isinstance(node.value, str | int | float | bool):
            raise UnsafeExpressionError(f"literal of type {type(node.value).__name__} not allowed")
        return
    if isinstance(node, ast.List | ast.Tuple):
        for element in node.elts:
            _validate_node(element)
        return
    raise UnsafeExpressionError(f"expression construct {type(node).__name__} is not allowed")


def _resolve_node_cwd(node_id: str, raw_cwd: Any, base_dir: str | None) -> str:
    """Resolve and contain a node's config.cwd against the run's base_dir. Order matters: traversal check, then symlink resolution, then containment, then existence."""
    if not isinstance(raw_cwd, str) or not raw_cwd:
        raise WorkflowCompileError(
            f"node {node_id!r} config.cwd must be a non-empty string, "
            f"got {raw_cwd!r} (base_dir={base_dir!r})",
            node_id=node_id,
        )
    raw_path = Path(raw_cwd)
    if has_traversal(raw_path):
        raise WorkflowCompileError(
            f"node {node_id!r} config.cwd {raw_cwd!r} contains directory "
            "traversal ('..') and is rejected before any path resolution "
            f"(base_dir={base_dir!r})",
            node_id=node_id,
        )
    if base_dir is None:
        raise WorkflowCompileError(
            f"node {node_id!r} sets config.cwd {raw_cwd!r} but the run "
            "supplied no base_dir; a node cwd requires a run-level "
            "base_dir to establish a containment root",
            node_id=node_id,
        )
    base_resolved = Path(base_dir).resolve()
    joined = raw_path if raw_path.is_absolute() else base_resolved / raw_path
    resolved = joined.resolve()
    try:
        resolved.relative_to(base_resolved)
    except ValueError:
        raise WorkflowCompileError(
            f"node {node_id!r} config.cwd {raw_cwd!r} resolves to "
            f"{resolved}, which escapes base_dir {base_resolved}",
            node_id=node_id,
        ) from None
    if not resolved.exists() or not resolved.is_dir():
        raise WorkflowCompileError(
            f"node {node_id!r} config.cwd {raw_cwd!r} resolves to "
            f"{resolved} under base_dir {base_resolved}, which does not "
            "exist or is not a directory",
            node_id=node_id,
        )
    return str(resolved)


def _parse_expr(expr: str) -> ast.Expression:
    if not isinstance(expr, str) or not expr.strip():
        raise UnsafeExpressionError("condition expression must be a non-empty string")
    if len(expr) > _MAX_EXPR_LEN:
        raise UnsafeExpressionError(
            f"condition expression exceeds max length ({_MAX_EXPR_LEN} chars)"
        )
    try:
        tree = ast.parse(expr, mode="eval")
        _check_depth(tree)
        _validate_node(tree)
    except SyntaxError as exc:
        raise UnsafeExpressionError(f"condition expression is not valid syntax: {exc}") from exc
    except RecursionError as exc:
        raise UnsafeExpressionError("condition expression is too deeply nested") from exc
    return tree


def _apply_compare(op: ast.cmpop, left: Any, right: Any) -> bool:
    if isinstance(op, ast.Eq):
        return left == right
    if isinstance(op, ast.NotEq):
        return left != right
    if isinstance(op, ast.Lt):
        return left < right
    if isinstance(op, ast.LtE):
        return left <= right
    if isinstance(op, ast.Gt):
        return left > right
    if isinstance(op, ast.GtE):
        return left >= right
    if isinstance(op, ast.In):
        return left in right
    if isinstance(op, ast.NotIn):
        return left not in right
    raise UnsafeExpressionError(f"comparison operator {type(op).__name__} not allowed")


def _eval_node(node: ast.AST, ctx: dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, ctx)
    if isinstance(node, ast.BoolOp):
        result: Any = isinstance(node.op, ast.And)
        for value in node.values:
            result = _eval_node(value, ctx)
            if isinstance(node.op, ast.And) and not result:
                return result
            if isinstance(node.op, ast.Or) and result:
                return result
        return result
    if isinstance(node, ast.UnaryOp):  # only ast.Not is allowed past _validate_node
        return not _eval_node(node.operand, ctx)
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, ctx)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _eval_node(comparator, ctx)
            if not _apply_compare(op, left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Attribute):
        base = _eval_node(node.value, ctx)
        if isinstance(base, dict):
            return base.get(node.attr)
        return getattr(base, node.attr, None)
    if isinstance(node, ast.Subscript):
        base = _eval_node(node.value, ctx)
        key = _eval_node(node.slice, ctx)
        try:
            return base[key]
        except (KeyError, IndexError, TypeError):
            return None
    if isinstance(node, ast.Name):
        if node.id not in ctx:
            raise UnsafeExpressionError(f"name {node.id!r} is not defined in the condition context")
        return ctx[node.id]
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.List):
        return [_eval_node(element, ctx) for element in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval_node(element, ctx) for element in node.elts)
    raise UnsafeExpressionError(f"expression construct {type(node).__name__} is not allowed")


class StudioExprCondition(EdgeCondition):
    """Restricted-grammar edge condition compiled from a Studio WorkflowEdge.condition string. Evaluated against ``{"result": ..., "context": ...}`` — no builtins, no globals, no calls."""

    expr: str = Field(...)
    _tree: Any = PrivateAttr(default=None)

    def __init__(self, **data: Any) -> None:
        # Parse BEFORE pydantic's validation machinery runs -- a model_validator
        # would wrap UnsafeExpressionError into pydantic_core.ValidationError.
        tree = _parse_expr(data.get("expr", ""))
        super().__init__(**data)
        self._tree = tree

    async def apply(self, context: Any = None, *args: Any, **kwargs: Any) -> bool:
        tree = self._tree if self._tree is not None else _parse_expr(self.expr)
        ctx = context if isinstance(context, dict) else {}
        return bool(_eval_node(tree, ctx))


# ─── Compile: WorkflowDef spec → OperationGraph ────────────────────────────


async def compile_workflow_def(
    spec: dict[str, Any],
    *,
    resolve_engine_def: Callable[[str], Awaitable[dict[str, Any] | None]],
    base_dir: str | None = None,
    inputs: dict[str, Any] | None = None,
    get_agent_session: Callable[[], Any] | None = None,
    check_only: bool = False,
    record_profiles: Callable[[dict[str, dict[str, Any]]], None] | None = None,
) -> tuple[Graph, dict[str, str]]:
    """Compile a saved spec to its graph and authored-id map.

    Profile nodes resolve and validate their named profiles in both modes. A check
    returns the prepared graph without binding worker branches. For execution,
    ``get_agent_session`` supplies the Session after graph, input and profile validation.
    """
    if "base_dir" in spec:
        raise WorkflowCompileError(
            "spec_json must not carry a top-level 'base_dir' field — "
            "base_dir is a run-level input supplied by the operator, never "
            "a def-authored field (a def that could pin its own "
            "containment root would defeat cwd containment)"
        )

    typed = spec.get("version") == 2
    nodes = spec.get("nodes", [])
    edges = spec.get("edges", [])
    if not isinstance(nodes, list):
        raise WorkflowCompileError("spec_json.nodes must be an array")
    executable = EXECUTABLE_NODE_KINDS | _PROFILE_NODE_KINDS if typed else EXECUTABLE_NODE_KINDS
    for node in nodes:
        if not isinstance(node, dict):
            raise WorkflowCompileError("each node must be an object")
        kind = node.get("kind")
        if isinstance(kind, str) and kind in executable:
            continue
        if isinstance(kind, str) and kind in DROPPED_NODE_KINDS:
            message = (
                f"node kind {kind!r} is not executable in v2"
                if typed
                else f"node kind {kind!r} is not executable in v1 "
                "(parse/fanout/gate were dropped — see the workflow-exec spec)"
            )
        else:
            message = f"unknown node kind {kind!r}"
        raise WorkflowCompileError(message, node_id=node.get("id"))

    if typed:
        from ._workflow_bindings import _bind_inputs

        nodes = _bind_inputs(spec, inputs)["nodes"]

    builder = OperationGraphBuilder("studio-workflow")
    id_map: dict[str, str] = {}
    predecessor_inputs: dict[str, str] = {}
    agents: dict[str, str] = {}

    for n in nodes:
        kind = n["kind"]
        node_id = n["id"]
        if kind == "input":
            # Compile-time marker only, not an Operation -- data reaches every
            # op via session.flow(context=...), so no graph edge is needed.
            continue

        config = n.get("config")
        if config is None:
            config = {}
        elif not isinstance(config, dict):
            # _validate_spec doesn't shape-check config for every kind; reject
            # here for a structured 422 instead of an AttributeError 500.
            raise WorkflowCompileError(
                f"node config must be a mapping, got {type(config).__name__}",
                node_id=node_id,
            )
        if kind == "chat":
            prompt = config.get("prompt")
            if not isinstance(prompt, str) or (not typed and not prompt):
                raise WorkflowCompileError("chat node requires config.prompt", node_id=node_id)
            chat_kwargs: dict[str, Any] = {}
            model = config.get("model")
            if model is not None:
                if not isinstance(model, str) or "/" not in model:
                    raise WorkflowCompileError(
                        f"node {node_id!r} config.model must be provider-prefixed "
                        f"(provider/name, e.g. openai/gpt-4.1-mini); got {model!r}. "
                        "Use provider/model, e.g. openai/gpt-4.1-mini.",
                        node_id=node_id,
                    )
                # chat_and_record forwards kwargs into Branch.chat(), whose model-override
                # parameter is `imodel` (an iModel instance), not a bare string.
                from lionagi.service.imodel import iModel

                chat_kwargs["imodel"] = iModel(model=model)
            # "chat_and_record", not native "chat": Branch.chat() doesn't add messages
            # to the branch, so a plain "chat" node would leave nothing to persist.
            op_id = builder.add_operation(
                "chat_and_record", node_id=node_id, instruction=prompt, **chat_kwargs
            )
        elif kind in _PROFILE_NODE_KINDS:
            op_id = builder.add_operation(
                "workflow_gate" if kind == "gate" else "chat_and_record",
                node_id=node_id,
                depends_on=[],
                is_gate=kind == "gate",
                instruction=config["prompt"],
            )
            agents[node_id] = config["role"]
        elif kind == "engine":
            engine_def_id = config.get("engine_def_id")
            if not engine_def_id or not isinstance(engine_def_id, str):
                raise WorkflowCompileError(
                    "engine node requires config.engine_def_id", node_id=node_id
                )
            defn = await resolve_engine_def(engine_def_id)
            if defn is None:
                raise WorkflowCompileError(
                    f"unknown engine_def_id {engine_def_id!r}", node_id=node_id
                )
            engine_kind = defn.get("kind")
            if not is_registered_engine_kind(engine_kind):
                raise WorkflowCompileError("Engine preset kind is not registered", node_id=node_id)
            # Node-level config overrides never went through engine_defs' creation-time
            # checks; re-validate so a saved workflow can't smuggle a hostile test_cmd.
            node_options = config.get("options")
            if node_options is not None and not isinstance(node_options, dict):
                # Non-mapping would raise TypeError on the ** unpack below,
                # escaping the ValueError wrapper as a 500.
                raise WorkflowCompileError(
                    "engine node config.options must be a mapping, got "
                    f"{type(node_options).__name__}",
                    node_id=node_id,
                )
            stored_options = defn.get("options")
            if stored_options is not None and not isinstance(stored_options, dict):
                raise WorkflowCompileError(
                    "Engine preset options must be an object", node_id=node_id
                )
            engine_options = {**(stored_options or {}), **(node_options or {})}

            # None override falls back to the def's value rather than
            # discarding the (stricter) stored budget.
            node_depth = config.get("max_depth")
            engine_max_depth = defn.get("max_depth") if node_depth is None else node_depth
            node_agents = config.get("max_agents")
            engine_max_agents = defn.get("max_agents") if node_agents is None else node_agents

            try:
                _validate_preset_options(engine_kind, engine_options)
                _validate_budget("max_depth", engine_max_depth)
                _validate_budget("max_agents", engine_max_agents)
            except ValueError as exc:
                raise WorkflowCompileError(str(exc), node_id=node_id) from exc

            # Per-node working directory, contained via _resolve_node_cwd. v1.1 only wires
            # it to 'coding' nodes -- other engine kinds have no such kwarg.
            engine_workspace: str | None = None
            node_cwd = config.get("cwd")
            if node_cwd is not None:
                resolved_cwd = _resolve_node_cwd(node_id, node_cwd, base_dir)
                if engine_kind != "coding":
                    raise WorkflowCompileError(
                        f"node {node_id!r} sets config.cwd but its engine "
                        f"kind is {engine_kind!r}; cwd is only "
                        "supported on 'coding' engine nodes in v1.1",
                        node_id=node_id,
                    )
                engine_workspace = resolved_cwd

            input_binding = {}
            if typed:
                if "input" in config:
                    input_binding["engine_input"] = config["input"]
                else:
                    predecessor_inputs[node_id] = config["input_from"]
            op_id = builder.add_operation(
                "engine",
                **input_binding,
                node_id=node_id,
                engine_kind=engine_kind,
                engine_model=config.get("model") or defn.get("model"),
                engine_max_depth=engine_max_depth,
                engine_max_agents=engine_max_agents,
                engine_options=engine_options,
                engine_workspace=engine_workspace,
            )
        else:  # pragma: no cover — unreachable, prefiltered above
            raise WorkflowCompileError(f"unknown node kind {kind!r}", node_id=node_id)

        # Edges are wired by hand below; sever the builder's own auto-chaining.
        builder._current_heads = []
        id_map[node_id] = op_id

    graph = builder.graph
    for e in edges:
        edge_id = e.get("id")
        src_wf, dst_wf = e.get("from"), e.get("to")
        dst_op = id_map.get(dst_wf)
        if dst_op is None:
            raise WorkflowCompileError(
                f"edge target {dst_wf!r} is not an executable node", edge_id=edge_id
            )
        src_op = id_map.get(src_wf)
        if dst_wf in predecessor_inputs and predecessor_inputs[dst_wf] == src_wf:
            graph.internal_nodes[dst_op].parameters.update(
                engine_input_key=f"{src_op}_result", engine_input_nodes=(src_wf, dst_wf)
            )
            del predecessor_inputs[dst_wf]
        if src_op is None:
            # Source is an 'input' node -- no Operation-level edge exists, so a condition
            # here would be silently dropped. Reject; gate via an intermediate node.
            if e.get("condition"):
                raise WorkflowCompileError(
                    "a condition on an edge from an 'input' node is not "
                    "supported (the edge carries no runtime gate); gate via an "
                    "intermediate node instead",
                    edge_id=edge_id,
                )
            continue

        condition = None
        expr = e.get("condition")
        if expr:
            try:
                condition = StudioExprCondition(expr=expr)
            except UnsafeExpressionError as exc:
                raise WorkflowCompileError(str(exc), edge_id=edge_id) from exc

        label = [e["label"]] if e.get("label") else []
        graph.add_edge(Edge(head=src_op, tail=dst_op, condition=condition, label=label))

    if not graph.is_acyclic():
        raise WorkflowCompileError(
            f"workflow contains a cycle; loops are not supported in v{2 if typed else 1} "
            "(iteration lives inside a node, not as a graph cycle)"
        )

    if agents:
        from ._workflow_agents import _bind_agent_branches, _prepare_agent_profiles

        profiles, identities = _prepare_agent_profiles(agents)
        if record_profiles is not None:
            record_profiles(identities)
        if not check_only:
            if get_agent_session is None:
                raise WorkflowCompileError(
                    "agent and gate nodes require their execution Session",
                    node_id=next(iter(agents)),
                )
            await _bind_agent_branches(builder, id_map, agents, profiles, get_agent_session())
    elif record_profiles is not None:
        record_profiles({})
    return graph, id_map


def build_early_graph(spec: dict[str, Any]) -> dict[str, Any]:
    """Build the authored-graph shape stored at session.node_metadata.early_graph, matching the frontend's WorkerGraph shape so the existing renderer can draw it."""
    nodes: list[dict[str, Any]] = []
    executable = (
        EXECUTABLE_NODE_KINDS | _PROFILE_NODE_KINDS
        if spec.get("version") == 2
        else EXECUTABLE_NODE_KINDS
    )
    for n in spec.get("nodes", []):
        if n.get("kind") not in executable:
            continue
        config = n.get("config") or {}
        kind = n["kind"]
        if kind == "chat":
            assignment = config.get("model") or ""
            prompt = config.get("prompt") or ""
        elif kind in _PROFILE_NODE_KINDS:
            assignment = config["role"]
            prompt = config["prompt"]
        elif kind == "engine":
            assignment = config.get("engine_def_id") or ""
            prompt = config.get("input", "") if spec.get("version") == 2 else ""
        else:
            assignment = ""
            prompt = ""
        nodes.append(
            {
                "id": n["id"],
                "label": n.get("label") or n["id"],
                "role": kind,
                "assignment": assignment,
                "prompt": prompt,
                "capacity": 1,
                "timeout": None,
                "inputs": [],
                "outputs": [],
            }
        )

    # by_id is also the membership test for an edge's endpoints.
    by_id = {n["id"]: n for n in nodes}
    edges: list[dict[str, Any]] = []
    for e in spec.get("edges", []):
        src, dst = e.get("from"), e.get("to")
        if src not in by_id or dst not in by_id:
            continue
        condition = e.get("condition")
        edges.append(
            {
                "id": e["id"],
                "source": src,
                "target": dst,
                "mode": "code" if condition else "simple",
                "condition": condition,
            }
        )
        by_id[dst]["inputs"].append(src)
        by_id[src]["outputs"].append(dst)

    early: dict[str, Any] = {"nodes": nodes, "edges": edges}
    if spec.get("version") == 2:
        early["bindings"] = {key: sorted(spec.get(key, {})) for key in ("inputs", "outputs")}
    return early


# ─── The 'engine' Operation kind ────────────────────────────────────────────


class _WorkflowEngineFailure(dict):
    """An engine result carrying the producer's total-agent-failure diagnosis."""


def _derive_engine_input(context: dict[str, Any] | None) -> str:
    """Heuristic mapping from upstream flow context to an engine's main positional input. Prefers a predecessor's ``{pred_id}_result`` text, falling back to flow-level inputs."""
    if not context:
        return ""
    for key, value in context.items():
        if key.endswith("_result") and value:
            return value if isinstance(value, str) else json.dumps(value, default=str)
    parts = [str(v) for v in context.values() if isinstance(v, str | int | float)]
    if parts:
        return "\n".join(parts)
    return json.dumps(context, default=str)


def make_engine_operation(
    session: Any,
    *,
    on_branch_created: Callable[[Any], None] | None = None,
    on_binding_error: Callable[[WorkflowCompileError], None] | None = None,
    predecessor_result: Callable[[str], Any] | None = None,
    mark_total_failure: bool = False,
) -> Callable[..., Awaitable[Any]]:
    """Build the 'engine' Branch-operation closure for one workflow run. Runs in-process against the SAME session so any sub-agent branches it spawns are wired into this run."""

    async def _engine_op(
        context: dict[str, Any] | None = None,
        engine_kind: str = "",
        engine_model: str | None = None,
        engine_max_depth: int | None = None,
        engine_max_agents: int | None = None,
        engine_options: dict[str, Any] | None = None,
        engine_workspace: str | None = None,
        engine_input: str | None = None,
        engine_input_key: str | None = None,
        engine_input_nodes: tuple[str, str] | None = None,
        **_ignored: Any,
    ) -> Any:
        from lionhub.orchestration.engine_definitions import KIND_META, import_engine_class

        meta = KIND_META.get(engine_kind)
        if meta is None:
            raise RuntimeError(f"unknown engine kind {engine_kind!r}")
        module, cls_name = meta["cls_path"]
        engine_class = import_engine_class(module, cls_name)

        engine_kwargs: dict[str, Any] = {}
        if engine_model:
            engine_kwargs["model"] = engine_model
        if engine_max_depth is not None:
            engine_kwargs["max_depth"] = engine_max_depth
        if engine_max_agents is not None:
            engine_kwargs["max_agents"] = engine_max_agents

        options = engine_options or {}
        run_kwargs: dict[str, Any] = {}
        if engine_kind == "coding":
            run_kwargs["test_cmd"] = options.get("test_cmd")
        if engine_kind in ("coding", "hypothesis") and options.get("export_dir"):
            run_kwargs["export_dir"] = _resolve_engine_export_dir(options["export_dir"])
        if engine_kind == "coding" and engine_workspace:
            run_kwargs["workspace"] = engine_workspace

        if engine_input_key is not None:
            source, consumer = engine_input_nodes or (engine_input_key, engine_kind)
            value = (context or {}).get(engine_input_key)
            if value is not None and predecessor_result is not None:
                # Flow projects compound values to dictionaries for generic context.
                # A declared predecessor binds its original JSON value, including arrays.
                value = predecessor_result(source)
            if value is None:
                error = WorkflowCompileError(
                    f"predecessor {source} has no result for engine node {consumer}",
                    node_id=consumer,
                )
                if on_binding_error is not None:
                    on_binding_error(error)
                raise error
            from ._workflow_bindings import _encode_result

            try:
                spec_input = _encode_result(
                    value, f"result of node {source} for engine node {consumer}"
                )
            except ValueError as exc:
                error = WorkflowCompileError(str(exc), node_id=consumer)
                if on_binding_error is not None:
                    on_binding_error(error)
                raise error from None
        elif engine_input is not None:
            spec_input = engine_input
        else:
            spec_input = _derive_engine_input(context)

        engine = engine_class(**engine_kwargs)
        result = await engine.run(
            spec_input, session=session, on_branch_created=on_branch_created, **run_kwargs
        )
        engine_span_id = getattr(getattr(result, "run", None), "run_id", None) or getattr(
            engine, "_last_run_id", None
        )

        if getattr(engine, "_total_agent_failure", False):
            agent_errors = getattr(engine, "_agent_errors", [])
            failure = {
                "error": f"all {len(agent_errors)} sub-agent(s) failed: {'; '.join(agent_errors)}",
                "engine_span_id": engine_span_id,
            }
            return _WorkflowEngineFailure(failure) if mark_total_failure else failure

        if hasattr(result, "model_dump"):
            return {**result.model_dump(mode="json"), "engine_span_id": engine_span_id}
        if isinstance(result, str):
            return {"result": result, "engine_span_id": engine_span_id}
        return {"result": str(result), "engine_span_id": engine_span_id}

    return _engine_op
