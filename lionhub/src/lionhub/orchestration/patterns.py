# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Orchestration patterns: spawn_roles, plan, fanout, and DAG/fanout graph builders."""

from __future__ import annotations

import itertools
import json
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from lionagi.ln.types import Spec
from lionagi.operations.node import Operation, create_operation
from lionagi.protocols.graph.edge import Edge
from lionagi.protocols.graph.graph import Graph
from lionhub.agent import AgentSpec, create_agent
from lionhub.agent.casts.emission import (
    SPAWN_ALLOWED_OPERATIONS,
    SpawnRequest,
    TaskAssignment,
    build_emission_operable,
)

from .prompts import (
    DECOMPOSE_DAG_INSTRUCTION,
    DECOMPOSE_DISCIPLINE,
    DECOMPOSE_INSTRUCTION,
    SPAWN_GUIDANCE,
    SYNTHESIS_INSTRUCTION,
)

if TYPE_CHECKING:
    from lionagi.session.branch import Branch
    from lionagi.session.session import Session

# The logger keeps its name from before the move, so logging set up for "lionagi"
# still covers it.
logger = logging.getLogger("lionagi.orchestration.patterns")

__all__ = (
    "grant_spawn",
    "normalize_dep_indices",
    "role_node_builder",
    "spawn_roles",
    "plan",
    "build_fanout_graph",
    "build_dag_graph",
    "fanout",
)

# The orchestrator's plan IS a list[TaskAssignment] — no bespoke plan model.
# Named "assignments" so a parsed operate() result exposes ``res.assignments``.
_ASSIGNMENTS_FIELD = Spec(list[TaskAssignment], name="assignments", nullable=False, listable=False)

# Appended to the planning guidance when a worker cap is in effect, so the
# orchestrator packs coverage into the cap instead of a downstream truncation
# silently dropping assignments it was never told to avoid.
_MAX_TASKS_CONSTRAINT = (
    "HARD CAP: emit AT MOST {max_tasks} assignments total. If the work is "
    "wider than that, consolidate steps onto shared roles rather than "
    "dropping coverage — every assignment must still be packed within the cap."
)


def grant_spawn(
    branch: Branch,
    *,
    prompt: bool = True,
    assignees: list[str] | tuple[str, ...] | set[str] | None = None,
) -> None:
    """Grant ``SpawnRequest`` emission and render its routing contract."""
    operable = build_emission_operable((SpawnRequest,), name="spawn")
    branch.grant_capabilities(operable, prompt=prompt)
    if not prompt:
        return

    from lionagi.session.capabilities import CAP_END

    roster = sorted(set(assignees or ()))
    roster_text = (
        "Valid assignees: " + ", ".join(roster) + "."
        if roster
        else "Valid assignees: omit `assignee` to keep the work on your branch."
    )
    operations = ", ".join(sorted(SPAWN_ALLOWED_OPERATIONS))
    example_request: dict[str, Any] = {
        "instruction": "Verify the discovered edge case",
        "independent": False,
        "reason": "The edge case must be checked before completion",
        "operation": "operate",
    }
    if roster:
        example_request["assignee"] = roster[0]
    specialized = (
        f"## Spawn-request guidance\n\n{SPAWN_GUIDANCE}\n\n"
        f"{roster_text}\n\nAllowed operations: {operations}.\n\n"
        f"Example:\n```json\n{json.dumps({'spawn_request': example_request}, indent=2)}\n```"
    )
    current = branch._system_text()
    enhanced = current.replace(CAP_END, f"\n\n{specialized}\n{CAP_END}", 1)
    branch.msgs.set_system(branch.msgs.create_system(system=enhanced))


def role_node_builder(
    roles: dict[str, Branch],
    *,
    decorate_instruction: Callable[[SpawnRequest, str], str] | None = None,
    role_aliases: dict[str, str] | None = None,
    start: int = 1,
):
    """Return a node_builder closure that routes SpawnRequests to role branches.
    *role_aliases* maps advertised names to role keys while exact role keys win.
    *decorate_instruction* customizes child instruction text (CLI artifact injection);
    *start* seeds spawn-id past prior-generation ordinals to avoid collisions on resume.
    """
    # Closure-scoped monotonic sequence: must be allocated at construction
    # time, not at completion, or spawn_id is not a stable correlation key.
    _next_spawn_seq = itertools.count(start)

    def build(req: SpawnRequest, emitter: Operation) -> Operation:
        # Defense-in-depth: re-validate operation at the routing boundary — custom
        # operation names must NOT be reachable via model-emitted spawn requests. Fail closed.
        op = req.operation or "operate"
        if op not in SPAWN_ALLOWED_OPERATIONS:
            logger.warning(
                "SpawnRequest.operation %r is outside the allowed set %r — "
                "falling back to 'operate'. (Possible prompt injection.)",
                op,
                sorted(SPAWN_ALLOWED_OPERATIONS),
            )
            op = "operate"

        target = None
        resolved_assignee = req.assignee
        if req.assignee:
            target = roles.get(req.assignee)
            if target is None and role_aliases is not None:
                resolved_assignee = role_aliases.get(req.assignee, req.assignee)
                target = roles.get(resolved_assignee)
            if target is None:
                raise ValueError(
                    f"SpawnRequest assignee {req.assignee!r} is not a "
                    f"recognized role (known: {sorted(roles)})"
                )

        # Allocate only after assignee validation succeeds — unknown assignees
        # never consume a sequence number, keeping ids dense for real children.
        spawn_id = f"spawn-{next(_next_spawn_seq)}"
        instruction = req.instruction
        if decorate_instruction is not None:
            routed_request = (
                req
                if resolved_assignee == req.assignee
                else req.model_copy(update={"assignee": resolved_assignee})
            )
            instruction = decorate_instruction(routed_request, spawn_id)

        node = create_operation(
            op,
            parameters={"instruction": instruction},
        )
        # Stamped so post-run callers can attribute a spawned node back to its
        # role after branch_id gets overwritten.
        node.metadata["spawn_id"] = spawn_id
        node.metadata["reference_id"] = spawn_id
        if target is not None:
            node.branch_id = target.id
            node.metadata["assignee"] = resolved_assignee
        return node

    return build


async def spawn_roles(
    session: Session,
    specs: dict[str, AgentSpec | str],
    *,
    spawners: tuple[str, ...] | set[str] = (),
) -> dict[str, Branch]:
    """Create one Branch per role spec and wire into session; returns role-name → Branch map."""
    roles: dict[str, Branch] = {}
    spawn_set = set(spawners)
    for name, spec in specs.items():
        if isinstance(spec, str):
            spec = AgentSpec.compose(spec)
        branch = await create_agent(spec, load_settings=False)
        branch.name = name
        session.include_branches(branch)
        if name in spawn_set:
            grant_spawn(branch, assignees=set(specs))
        roles[name] = branch
    return roles


async def plan(
    orchestrator: Branch,
    prompt: str,
    *,
    roles: list[str] | set[str],
    dag: bool = True,
    guidance: str = "",
    max_tasks: int = 0,
    context: dict | None = None,
) -> list[TaskAssignment]:
    """Have orchestrator decompose prompt into TaskAssignments; unknown assignees are dropped.

    When *max_tasks* is set, the cap is stated in the planning guidance so a
    compliant plan never needs truncation. If the orchestrator still returns
    more assignments than the cap after being told it, this raises
    ``ValueError`` rather than silently dropping the overflow — a warning
    alone reads as "covered everything" to a caller that isn't watching logs.
    """
    instruction = DECOMPOSE_DAG_INSTRUCTION if dag else DECOMPOSE_INSTRUCTION
    full_guidance = f"{guidance} {DECOMPOSE_DISCIPLINE}".strip()
    if max_tasks:
        full_guidance = (
            f"{full_guidance} {_MAX_TASKS_CONSTRAINT.format(max_tasks=max_tasks)}".strip()
        )
    res = await orchestrator.operate(
        instruction=instruction,
        context={"task": prompt, **(context or {})},
        guidance=full_guidance,
        field_models=[_ASSIGNMENTS_FIELD],
        reason=True,
    )
    raw = list(getattr(res, "assignments", None) or [])
    known = set(roles)
    # '-' and '_' are interchangeable in a role name, so an assignment that
    # spells the separator the other way still names a listed role. It is
    # rewritten to the listed spelling, so everything downstream of the plan
    # sees one name per role. An exact match always wins, and a spelling that
    # would match more than one listed role is not resolved by guessing.
    by_separator: dict[str, list[str]] = {}
    for r in roles:
        by_separator.setdefault(r.replace("-", "_"), []).append(r)
    valid: list[TaskAssignment] = []
    for ta in raw:
        if ta.assignee not in known:
            matches = by_separator.get(ta.assignee.replace("-", "_"), [])
            if len(matches) != 1:
                logger.warning("plan: dropping assignment with unknown assignee %r", ta.assignee)
                continue
            ta = ta.model_copy(update={"assignee": matches[0]})
        valid.append(ta)
    if max_tasks and len(valid) > max_tasks:
        raise ValueError(
            f"plan: orchestrator returned {len(valid)} assignments, exceeding "
            f"max_tasks={max_tasks} even after the cap was stated in its guidance"
        )
    return valid


def normalize_dep_indices(assignments: list[TaskAssignment]) -> list[list[int]]:
    """Normalize one-based dependency ordinals into earlier zero-based indices.

    Forward references are dropped after the structurally valid reference graph
    is checked for cycles. This matches incremental CLI construction, keeps the
    planner's "earlier assignments" contract, and rejects cyclic input instead
    of silently repairing it by discarding one of the cycle's forward edges.
    """
    candidates: list[list[int]] = []
    n = len(assignments)
    for i, ta in enumerate(assignments):
        preds: list[int] = []
        for ref in ta.depends_on or []:
            try:
                j = int(str(ref).strip()) - 1
            except (TypeError, ValueError):
                logger.warning("depends_on: non-integer ref %r on step %d; dropping", ref, i + 1)
                continue
            if j == i:
                logger.warning("depends_on: self ref %r on step %d; dropping", ref, i + 1)
                continue
            if not (0 <= j < n):
                logger.warning("depends_on: out-of-range ref %r on step %d; dropping", ref, i + 1)
                continue
            preds.append(j)
        candidates.append(preds)

    state = [0] * n

    def visit(node: int) -> None:
        if state[node] == 1:
            raise ValueError(f"depends_on cycle detected at step {node + 1}")
        if state[node] == 2:
            return
        state[node] = 1
        for pred in candidates[node]:
            visit(pred)
        state[node] = 2

    for node in range(n):
        visit(node)

    normalized: list[list[int]] = []
    for i, preds in enumerate(candidates):
        earlier: list[int] = []
        for pred in preds:
            if pred < i:
                earlier.append(pred)
            else:
                logger.warning("depends_on: forward ref %d on step %d; dropping", pred + 1, i + 1)
        normalized.append(earlier)
    return normalized


def build_fanout_graph(
    session: Session,
    assignments: list[TaskAssignment],
    roles: dict[str, Branch],
    *,
    synthesis_role: str | None = None,
) -> tuple[Graph, list[str]]:
    """Wire assignments into a parallel fanout graph with optional synthesis; pure, does not execute."""
    graph = Graph()
    worker_ids: list[str] = []
    workers: list[Operation] = []

    for ta in assignments:
        template = roles.get(ta.assignee)
        if template is None:
            logger.warning(
                "fanout: no role branch for assignee %r; skipping task %r",
                ta.assignee,
                ta.task[:60],
            )
            continue
        worker_branch = template.clone(sender=session.id)
        session.include_branches(worker_branch)

        node = create_operation("operate", parameters={"instruction": ta.task})
        node.branch_id = worker_branch.id
        graph.add_node(node)
        workers.append(node)
        worker_ids.append(node.id)

    if not workers:
        raise ValueError("fanout: no assignments mapped to a known role")

    if synthesis_role and synthesis_role in roles:
        synth_branch = roles[synthesis_role].clone(sender=session.id)
        session.include_branches(synth_branch)
        synth = create_operation(
            "operate",
            parameters={"instruction": SYNTHESIS_INSTRUCTION},
        )
        synth.branch_id = synth_branch.id
        synth.metadata["aggregation"] = True
        synth.metadata["aggregation_sources"] = [str(w.id) for w in workers]
        synth.metadata["aggregation_count"] = len(workers)
        graph.add_node(synth)
        for w in workers:
            graph.add_edge(Edge(head=w.id, tail=synth.id, label=["aggregate"]))

    return graph, worker_ids


def build_dag_graph(
    session: Session,
    assignments: list[TaskAssignment],
    roles: dict[str, Branch],
) -> tuple[Graph, list[str | None]]:
    """Wire assignments into a dependency DAG honouring depends_on; pure, does not execute."""
    graph = Graph()
    deps = normalize_dep_indices(assignments)
    nodes: list[Operation | None] = []

    for ta in assignments:
        template = roles.get(ta.assignee)
        if template is None:
            logger.warning(
                "build_dag_graph: no role branch for assignee %r; skipping task %r",
                ta.assignee,
                ta.task[:60],
            )
            nodes.append(None)
            continue
        worker_branch = template.clone(sender=session.id)
        session.include_branches(worker_branch)
        node = create_operation("operate", parameters={"instruction": ta.task})
        node.branch_id = worker_branch.id
        graph.add_node(node)
        nodes.append(node)

    if not any(nodes):
        raise ValueError("build_dag_graph: no assignments mapped to a known role")

    for i, node in enumerate(nodes):
        if node is None:
            continue
        for j in deps[i]:
            pred = nodes[j]
            if pred is not None:
                graph.add_edge(Edge(head=pred.id, tail=node.id, label=["depends_on"]))

    return graph, [n.id if n is not None else None for n in nodes]


async def fanout(
    session: Session,
    assignments: list[TaskAssignment],
    roles: dict[str, Branch],
    *,
    synthesis_role: str | None = None,
    reactive: bool = False,
    max_concurrent: int | None = None,
    max_spawn: int = 50,
    verbose: bool = False,
) -> dict[str, Any]:
    """Run assignments in parallel on role branches; reactive=True allows mid-run DAG expansion."""
    graph, worker_ids = build_fanout_graph(
        session, assignments, roles, synthesis_role=synthesis_role
    )
    return await session.flow(
        graph,
        reactive=reactive,
        node_builder=role_node_builder(roles) if reactive else None,
        max_spawn=max_spawn,
        max_concurrent=max_concurrent or len(worker_ids),
        verbose=verbose,
    )
