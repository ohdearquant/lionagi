# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for lionhub.orchestration.patterns — the thin glue over flow.

Graph construction and role wiring are exercised directly; execution itself
is covered by tests/operations/test_reactive_flow.py (no LLM needed).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from lionagi.ln.types import Spec
from lionagi.models import FieldModel
from lionagi.operations.operate.step import Step
from lionagi.session.branch import Branch
from lionagi.session.session import Session
from lionhub.agent.casts.emission import SpawnRequest, TaskAssignment
from lionhub.orchestration import (
    build_dag_graph,
    build_fanout_graph,
    grant_spawn,
    plan,
    role_node_builder,
    spawn_roles,
)
from lionhub.orchestration.patterns import normalize_dep_indices


def _roles(*names: str) -> tuple[Session, dict[str, Branch]]:
    session = Session()
    roles: dict[str, Branch] = {}
    for n in names:
        b = Branch(name=n)
        session.include_branches(b)
        roles[n] = b
    return session, roles


class TestRoleNodeBuilder:
    def test_maps_assignee_to_branch(self):
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        node = nb(SpawnRequest(instruction="dig", assignee="researcher"), None)
        assert node.operation == "operate"
        assert node.branch_id == roles["researcher"].id

    def test_no_assignee_leaves_branch_unset(self):
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        node = nb(SpawnRequest(instruction="x"), None)
        assert node.branch_id is None

    def test_maps_assignee_stamps_metadata(self):
        """The spawned node's role must be recoverable after branch_id is later
        overwritten by the executor's per-spawn clone — flow.py's post-run
        artifact-contract and DAG-metadata surfaces read this back."""
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        node = nb(SpawnRequest(instruction="dig", assignee="researcher"), None)
        assert node.metadata.get("assignee") == "researcher"

    def test_no_assignee_leaves_metadata_unset(self):
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        node = nb(SpawnRequest(instruction="x"), None)
        assert node.metadata.get("assignee") is None

    def test_unknown_assignee_raises(self):
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        with pytest.raises(ValueError, match="not a recognized role"):
            nb(SpawnRequest(instruction="x", assignee="ghost"), None)

    def test_advertised_instance_routes_to_first_role_branch(self):
        session, roles = _roles("writer")
        later = Branch(name="writer-2")
        session.include_branches(later)
        decorated: list[str | None] = []

        def decorate(req: SpawnRequest, _spawn_id: str) -> str:
            decorated.append(req.assignee)
            return req.instruction

        nb = role_node_builder(
            roles,
            decorate_instruction=decorate,
            role_aliases={"writer-2": "writer"},
        )

        node = nb(SpawnRequest(instruction="x", assignee="writer-2"), None)

        assert node.branch_id == roles["writer"].id
        assert node.branch_id != later.id
        assert node.metadata["assignee"] == "writer"
        assert decorated == ["writer"]

    def test_unadvertised_instance_remains_rejected(self):
        session, roles = _roles("writer")
        nb = role_node_builder(roles, role_aliases={"writer-2": "writer"})

        with pytest.raises(ValueError, match="not a recognized role"):
            nb(SpawnRequest(instruction="x", assignee="writer-3"), None)

    def test_rejected_spawn_is_visible_in_run_state(self, monkeypatch):
        from lionhub.serve.cli.orchestrate import flow as flow_mod

        emitted: list[str] = []
        env = SimpleNamespace()
        dropped = [
            {
                "reason": "builder_error",
                "assignee": "missing",
                "error": "not a recognized role",
            }
        ]
        monkeypatch.setattr(flow_mod, "progress", emitted.append)

        flow_mod._surface_dropped_spawns(env, dropped)

        assert env._failed_operation_evidence == [
            {"kind": "unroutable_spawn", "id": "missing", "label": "not a recognized role"}
        ]
        assert any("SPAWN REJECTED" in line and "missing" in line for line in emitted)

    def test_spawn_refused_by_capacity_is_visible_as_degraded_evidence(self, monkeypatch):
        """A cap refusal is requested work the executor did not perform.

        It must not be folded into the builder-error failure path, but it must
        leave structured evidence for the run's status/terminal reason rather
        than surviving only as the executor's warning line.
        """
        from lionhub.serve.cli.orchestrate import flow as flow_mod

        emitted: list[str] = []
        env = SimpleNamespace()
        dropped = [
            {
                "reason": "max_spawn_exceeded",
                "assignee": "reviewer",
                "emitter_id": "parent-op",
                "op_id": "refused-child",
            }
        ]
        monkeypatch.setattr(flow_mod, "progress", emitted.append)

        flow_mod._surface_dropped_spawns(env, dropped)

        assert env._spawn_refusal_evidence == [
            {
                "kind": "refused_spawn",
                "id": "parent-op",
                "label": "reviewer (max_spawn_exceeded)",
            }
        ]
        assert not getattr(env, "_failed_operation_evidence", None)
        assert any("SPAWN REFUSED" in line and "parent-op" in line for line in emitted)

    def test_custom_operation_preserved(self):
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        node = nb(
            SpawnRequest(instruction="x", operation="ReAct", assignee="researcher"),
            None,
        )
        assert node.operation == "ReAct"

    def test_stamps_stable_spawn_id_and_reference_id(self):
        """Builder-time identity: spawn_id (and reference_id, the executor's
        display-path key) must be allocated at construction, not left for a
        completion-order-derived id downstream."""
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        node = nb(SpawnRequest(instruction="dig", assignee="researcher"), None)
        assert node.metadata.get("spawn_id") == "spawn-1"
        assert node.metadata.get("reference_id") == "spawn-1"

    def test_spawn_id_stamped_even_without_assignee(self):
        """A spawn_id is allocated regardless of whether the request carries
        an assignee — only the metadata["assignee"]/branch_id routing is
        conditional on that."""
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        node = nb(SpawnRequest(instruction="x"), None)
        assert node.metadata.get("spawn_id") == "spawn-1"

    def test_spawn_id_monotonic_across_calls_from_one_closure(self):
        """Multiple SpawnRequests routed through the SAME role_node_builder
        closure get distinct, increasing ids — the closure-scoped sequence is
        the only correct source of the id (completion order is not spawn
        order)."""
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        n1 = nb(SpawnRequest(instruction="a", assignee="researcher"), None)
        n2 = nb(SpawnRequest(instruction="b", assignee="researcher"), None)
        n3 = nb(SpawnRequest(instruction="c", assignee="researcher"), None)
        assert [n.metadata["spawn_id"] for n in (n1, n2, n3)] == [
            "spawn-1",
            "spawn-2",
            "spawn-3",
        ]

    def test_unknown_assignee_does_not_consume_a_sequence_number(self):
        """A rejected (unknown-assignee) request must not burn an id — the
        next successfully built node still gets spawn-1, not spawn-2."""
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        with pytest.raises(ValueError, match="not a recognized role"):
            nb(SpawnRequest(instruction="x", assignee="ghost"), None)
        node = nb(SpawnRequest(instruction="ok", assignee="researcher"), None)
        assert node.metadata["spawn_id"] == "spawn-1"

    def test_decorate_instruction_receives_request_and_spawn_id(self):
        """decorate_instruction is called with (req, spawn_id) and its return
        value becomes the child operation's instruction — the seam the CLI
        uses to inject the artifact-directory + REQUIRED text."""
        session, roles = _roles("researcher")
        seen: list[tuple[str, str]] = []

        def decorate(req: SpawnRequest, spawn_id: str) -> str:
            seen.append((req.instruction, spawn_id))
            return f"{req.instruction}\n\nWrite to {spawn_id}/."

        nb = role_node_builder(roles, decorate_instruction=decorate)
        node = nb(SpawnRequest(instruction="dig deeper", assignee="researcher"), None)
        assert seen == [("dig deeper", "spawn-1")]
        assert node.parameters["instruction"] == "dig deeper\n\nWrite to spawn-1/."

    def test_no_decorate_instruction_keeps_plain_instruction(self):
        """Library/engine callers that pass nothing keep the bare instruction
        — no artifact prose leaks into non-CLI callers."""
        session, roles = _roles("researcher")
        nb = role_node_builder(roles)
        node = nb(SpawnRequest(instruction="dig deeper", assignee="researcher"), None)
        assert node.parameters["instruction"] == "dig deeper"


class TestBuildFanoutGraph:
    def test_parallel_workers_are_independent(self):
        session, roles = _roles("researcher", "architect")
        assignments = [
            TaskAssignment(task="survey", assignee="researcher"),
            TaskAssignment(task="design", assignee="architect"),
        ]
        graph, worker_ids = build_fanout_graph(session, assignments, roles)

        assert len(worker_ids) == 2
        # two nodes, NO edges (independent parallel workers)
        assert len(graph.internal_nodes) == 2
        assert len(graph.internal_edges) == 0
        assert graph.is_acyclic()

    def test_synthesis_aggregates_workers(self):
        session, roles = _roles("researcher", "architect", "synthesizer")
        assignments = [
            TaskAssignment(task="survey", assignee="researcher"),
            TaskAssignment(task="design", assignee="architect"),
        ]
        graph, worker_ids = build_fanout_graph(
            session, assignments, roles, synthesis_role="synthesizer"
        )
        # 2 workers + 1 synthesis node
        assert len(graph.internal_nodes) == 3
        # 2 aggregate edges (each worker -> synthesis)
        assert len(graph.internal_edges) == 2
        assert graph.is_acyclic()

    def test_workers_run_on_clones_not_templates(self):
        session, roles = _roles("researcher")
        assignments = [TaskAssignment(task="t", assignee="researcher")]
        graph, worker_ids = build_fanout_graph(session, assignments, roles)
        node = graph.internal_nodes[worker_ids[0]]
        # the worker's branch is a clone, distinct from the role template
        assert node.branch_id != roles["researcher"].id
        assert node.branch_id in session.branches

    def test_unknown_assignee_skipped(self):
        session, roles = _roles("researcher")
        assignments = [
            TaskAssignment(task="ok", assignee="researcher"),
            TaskAssignment(task="orphan", assignee="nobody"),
        ]
        graph, worker_ids = build_fanout_graph(session, assignments, roles)
        assert len(worker_ids) == 1

    def test_no_valid_assignments_raises(self):
        session, roles = _roles("researcher")
        assignments = [TaskAssignment(task="x", assignee="ghost")]
        with pytest.raises(ValueError, match="no assignments"):
            build_fanout_graph(session, assignments, roles)


class TestBuildDagGraph:
    def test_linear_chain_wires_edges(self):
        session, roles = _roles("researcher", "implementer")
        assignments = [
            TaskAssignment(task="research", assignee="researcher"),
            TaskAssignment(task="build on 1", assignee="implementer", depends_on=["1"]),
            TaskAssignment(task="review 2", assignee="researcher", depends_on=["2"]),
        ]
        graph, ids = build_dag_graph(session, assignments, roles)
        assert len(ids) == 3 and all(ids)
        assert len(graph.internal_nodes) == 3
        assert len(graph.internal_edges) == 2  # 1->2, 2->3
        assert graph.is_acyclic()

    def test_independent_assignments_have_no_edges(self):
        session, roles = _roles("researcher")
        assignments = [
            TaskAssignment(task="a", assignee="researcher"),
            TaskAssignment(task="b", assignee="researcher"),
        ]
        graph, ids = build_dag_graph(session, assignments, roles)
        assert len(graph.internal_edges) == 0

    def test_diamond_dependencies(self):
        session, roles = _roles("researcher")
        assignments = [
            TaskAssignment(task="root", assignee="researcher"),
            TaskAssignment(task="left", assignee="researcher", depends_on=["1"]),
            TaskAssignment(task="right", assignee="researcher", depends_on=["1"]),
            TaskAssignment(task="join", assignee="researcher", depends_on=["2", "3"]),
        ]
        graph, ids = build_dag_graph(session, assignments, roles)
        assert len(graph.internal_edges) == 4
        assert graph.is_acyclic()

    def test_out_of_range_and_self_deps_dropped(self):
        session, roles = _roles("researcher")
        assignments = [
            TaskAssignment(task="a", assignee="researcher", depends_on=["1"]),  # self
            TaskAssignment(task="b", assignee="researcher", depends_on=["9", "x"]),  # bad
        ]
        graph, ids = build_dag_graph(session, assignments, roles)
        assert len(graph.internal_edges) == 0  # all dropped, no crash

    def test_forward_dependencies_are_dropped(self):
        session, roles = _roles("researcher")
        assignments = [
            TaskAssignment(task="a", assignee="researcher", depends_on=["2"]),
            TaskAssignment(task="b", assignee="researcher"),
        ]
        graph, _ = build_dag_graph(session, assignments, roles)
        assert len(graph.internal_edges) == 0

    def test_dependency_cycle_is_rejected_during_construction(self):
        session, roles = _roles("researcher")
        assignments = [
            TaskAssignment(task="a", assignee="researcher", depends_on=["2"]),
            TaskAssignment(task="b", assignee="researcher", depends_on=["1"]),
        ]
        with pytest.raises(ValueError, match="cycle"):
            build_dag_graph(session, assignments, roles)

    def test_unknown_assignee_becomes_none_and_skips_edges(self):
        session, roles = _roles("researcher")
        assignments = [
            TaskAssignment(task="ok", assignee="researcher"),
            TaskAssignment(task="ghost", assignee="nobody", depends_on=["1"]),
        ]
        graph, ids = build_dag_graph(session, assignments, roles)
        assert ids[0] is not None and ids[1] is None
        assert len(graph.internal_nodes) == 1
        assert len(graph.internal_edges) == 0

    def test_workers_run_on_clones(self):
        session, roles = _roles("researcher")
        assignments = [TaskAssignment(task="t", assignee="researcher")]
        graph, ids = build_dag_graph(session, assignments, roles)
        node = graph.internal_nodes[ids[0]]
        assert node.branch_id != roles["researcher"].id
        assert node.branch_id in session.branches

    def test_return_annotation_allows_none_in_node_ids(self):
        """Return annotation must be list[str | None] to match runtime."""
        import types
        import typing

        import lionhub.orchestration.patterns as _mod

        # Session/Branch are TYPE_CHECKING-only; inject them so
        # get_type_hints can resolve the full signature.
        ns = dict(vars(_mod))
        ns.setdefault("Session", Session)
        ns.setdefault("Branch", Branch)
        hints = typing.get_type_hints(build_dag_graph, globalns=ns, include_extras=True)
        ret = hints["return"]
        # tuple[Graph, list[str | None]]
        assert typing.get_origin(ret) is tuple
        _, list_type = typing.get_args(ret)
        assert typing.get_origin(list_type) is list
        (elem_type,) = typing.get_args(list_type)
        assert typing.get_origin(elem_type) is types.UnionType
        assert set(typing.get_args(elem_type)) == {str, type(None)}

        # Verify runtime: a dropped assignee produces None in the list
        session, roles = _roles("researcher")
        assignments = [
            TaskAssignment(task="ok", assignee="researcher"),
            TaskAssignment(task="ghost", assignee="nobody"),
        ]
        _, ids = build_dag_graph(session, assignments, roles)
        assert ids[0] is not None
        assert ids[1] is None


class _FakeOrc:
    """Stand-in orchestrator branch: returns scripted assignments from operate()."""

    def __init__(self, assignments: list[TaskAssignment]):
        self._assignments = assignments
        self.calls: list[dict] = []

    async def operate(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(assignments=self._assignments)


class TestNormalizeDepIndices:
    def test_self_non_integer_and_out_of_range_refs_are_dropped(self):
        assignments = [
            TaskAssignment(task="a", assignee="researcher", depends_on=["1"]),
            TaskAssignment(task="b", assignee="researcher", depends_on=["x", "9"]),
        ]
        assert normalize_dep_indices(assignments) == [[], []]

    def test_valid_earlier_refs_are_retained(self):
        assignments = [
            TaskAssignment(task="a", assignee="researcher"),
            TaskAssignment(task="b", assignee="researcher", depends_on=["1"]),
        ]
        assert normalize_dep_indices(assignments) == [[], [0]]


class TestPlan:
    @pytest.mark.asyncio
    async def test_returns_valid_assignments(self):
        orc = _FakeOrc(
            [
                TaskAssignment(task="a", assignee="researcher"),
                TaskAssignment(task="b", assignee="implementer"),
            ]
        )
        out = await plan(orc, "task", roles={"researcher", "implementer"})
        assert [a.task for a in out] == ["a", "b"]
        (field,) = orc.calls[0]["field_models"]
        legacy = FieldModel(list[TaskAssignment], name="assignments").to_spec()
        assert isinstance(field, Spec)
        assert field == legacy

        model = Step.request_operative(field_models=[field]).create_request_model()
        previous = Step.request_operative(field_models=[legacy]).create_request_model()
        assert model.model_json_schema() == previous.model_json_schema()
        assert model.model_fields["assignments"].is_required()
        assert (
            model.model_validate({"assignments": [item.model_dump() for item in out]}).assignments
            == out
        )

    @pytest.mark.asyncio
    async def test_drops_unknown_assignees(self):
        orc = _FakeOrc(
            [
                TaskAssignment(task="ok", assignee="researcher"),
                TaskAssignment(task="bad", assignee="ghost"),
            ]
        )
        out = await plan(orc, "task", roles={"researcher"})
        assert [a.assignee for a in out] == ["researcher"]

    @pytest.mark.asyncio
    async def test_over_limit_plan_raises_instead_of_truncating(self):
        """A plan that still exceeds max_tasks after the orchestrator was told
        the cap must fail loudly, not silently drop the overflow (coverage
        loss must never read as a clean run)."""
        orc = _FakeOrc([TaskAssignment(task=str(i), assignee="researcher") for i in range(5)])
        with pytest.raises(ValueError, match=r"5 assignments.*max_tasks=2"):
            await plan(orc, "task", roles={"researcher"}, max_tasks=2)

    @pytest.mark.asyncio
    async def test_within_limit_plan_passes_through(self):
        orc = _FakeOrc([TaskAssignment(task=str(i), assignee="researcher") for i in range(2)])
        out = await plan(orc, "task", roles={"researcher"}, max_tasks=2)
        assert len(out) == 2

    @pytest.mark.asyncio
    async def test_guidance_states_cap_when_max_tasks_set(self):
        orc = _FakeOrc([])
        await plan(orc, "task", roles={"researcher"}, max_tasks=8)
        assert "8" in orc.calls[0]["guidance"]
        assert "HARD CAP" in orc.calls[0]["guidance"]

    @pytest.mark.asyncio
    async def test_guidance_omits_cap_when_max_tasks_unset(self):
        orc = _FakeOrc([])
        await plan(orc, "task", roles={"researcher"})
        assert "HARD CAP" not in orc.calls[0]["guidance"]

    @pytest.mark.asyncio
    async def test_dag_vs_fanout_instruction(self):
        orc = _FakeOrc([])
        await plan(orc, "t", roles=set(), dag=True)
        await plan(orc, "t", roles=set(), dag=False)
        assert "DAG" in orc.calls[0]["instruction"]
        assert "parallel" in orc.calls[1]["instruction"]


class TestGrantSpawn:
    def test_grant_spawn_sets_capabilities(self):
        session, roles = _roles("architect")
        branch = roles["architect"]
        assert branch.capabilities is None
        grant_spawn(branch, prompt=False)
        assert branch.capabilities is not None
        names = [s.name for s in branch.capabilities.__op_fields__]
        assert "spawn_request" in names


class TestSpawnRoles:
    @pytest.mark.asyncio
    async def test_spawn_roles_builds_branches(self):
        session = Session()
        roles = await spawn_roles(
            session,
            {"researcher": "researcher", "architect": "architect"},
        )
        assert set(roles) == {"researcher", "architect"}
        # role bodies are composed into the system message
        msg = roles["researcher"].system.content.system_message
        assert "hypothesis" in msg.lower() or "research" in msg.lower()

    @pytest.mark.asyncio
    async def test_spawners_get_spawn_capability(self):
        session = Session()
        roles = await spawn_roles(
            session,
            {"researcher": "researcher", "architect": "architect"},
            spawners=["architect"],
        )
        assert roles["architect"].capabilities is not None
        arch_caps = [s.name for s in roles["architect"].capabilities.__op_fields__]
        assert "spawn_request" in arch_caps


class TestPlanAssigneeSpelling:
    """'-' and '_' are interchangeable in a role name, so an assignment written
    with the other separator names a listed role rather than an unknown one."""

    @pytest.mark.asyncio
    async def test_other_separator_resolves_to_the_listed_role(self):
        orc = _FakeOrc([TaskAssignment(task="a", assignee="postmortem_lead")])
        out = await plan(orc, "task", roles=["postmortem-lead"])
        assert [a.assignee for a in out] == ["postmortem-lead"]

    @pytest.mark.asyncio
    async def test_resolution_runs_in_both_directions(self):
        orc = _FakeOrc([TaskAssignment(task="a", assignee="deck-hand")])
        out = await plan(orc, "task", roles=["deck_hand"])
        assert [a.assignee for a in out] == ["deck_hand"]

    @pytest.mark.asyncio
    async def test_exact_match_is_left_alone(self):
        orc = _FakeOrc([TaskAssignment(task="a", assignee="deck_hand")])
        out = await plan(orc, "task", roles=["deck-hand", "deck_hand"])
        assert [a.assignee for a in out] == ["deck_hand"]

    @pytest.mark.asyncio
    async def test_a_spelling_matching_two_listed_roles_is_dropped(self):
        """Two listed roles can differ only in where each separator falls. A
        third spelling matching both is not resolved by picking one."""
        orc = _FakeOrc([TaskAssignment(task="a", assignee="deck-hand-two")])
        out = await plan(orc, "task", roles=["deck-hand_two", "deck_hand-two"])
        assert out == []

    @pytest.mark.asyncio
    async def test_an_unrelated_name_is_still_dropped(self):
        orc = _FakeOrc([TaskAssignment(task="a", assignee="ghost_writer")])
        out = await plan(orc, "task", roles=["deck_hand"])
        assert out == []
