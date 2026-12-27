# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Gate-reject short-circuit: a gate node's REJECT verdict must stop its
dependent subtree from running against the rejected baseline, without
touching independent siblings or non-gate flows."""

from __future__ import annotations

import pytest

from lionagi.operations import flow
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.session.session import Session


def _session_with_ops(**ops):
    """A Session whose default branch resolves the given named operations."""
    from lionagi.session.branch import Branch

    session = Session()
    branch = Branch(name="root")
    session.include_branches(branch)
    session.default_branch = branch
    for name, fn in ops.items():
        session.register_operation(name, fn)
    return session


def _build_gate_graph(builder: OperationGraphBuilder) -> dict[str, str]:
    """producer -> gate(is_gate) -> dep1 -> dep2, plus an unrelated
    sibling -> sibling_child chain that never touches the gate."""
    producer_id = builder.add_operation("producer", depends_on=[])
    gate_id = builder.add_operation("gate", node_id="gate", depends_on=[producer_id], is_gate=True)
    dep1_id = builder.add_operation("dep1", depends_on=[gate_id])
    dep2_id = builder.add_operation("dep2", depends_on=[dep1_id])
    sibling_id = builder.add_operation("sibling", depends_on=[])
    sibling_child_id = builder.add_operation("sibling_child", depends_on=[sibling_id])
    return {
        "producer": producer_id,
        "gate": gate_id,
        "dep1": dep1_id,
        "dep2": dep2_id,
        "sibling": sibling_id,
        "sibling_child": sibling_child_id,
    }


def _make_ops(executed: list[str], *, verdict: str = "reject"):
    async def producer(**kw):
        executed.append("producer")
        return {"baseline": "v1"}

    async def gate(**kw):
        executed.append("gate")
        return {"gate_verdict": verdict, "findings": "design flaw at step 10"}

    async def dep1(**kw):
        executed.append("dep1")
        return "dep1 ran against the baseline"

    async def dep2(**kw):
        executed.append("dep2")
        return "dep2 ran against the baseline"

    async def sibling(**kw):
        executed.append("sibling")
        return "sibling ran"

    async def sibling_child(**kw):
        executed.append("sibling_child")
        return "sibling_child ran"

    return {
        "producer": producer,
        "gate": gate,
        "dep1": dep1,
        "dep2": dep2,
        "sibling": sibling,
        "sibling_child": sibling_child,
    }


@pytest.mark.asyncio
async def test_gate_reject_short_circuits_dependents_not_siblings():
    """(i) downstream nodes never execute, (ii) they carry the skip reason,
    (iii) independent siblings still execute."""
    executed: list[str] = []
    session = _session_with_ops(**_make_ops(executed))
    builder = OperationGraphBuilder()
    ids = _build_gate_graph(builder)
    graph = builder.get_graph()

    result = await flow(session, graph, parallel=False, verbose=False)

    # (i) never executed
    assert "dep1" not in executed
    assert "dep2" not in executed
    assert ids["dep1"] not in result["completed_operations"]
    assert ids["dep2"] not in result["completed_operations"]
    assert ids["dep1"] in result["skipped_operations"]
    assert ids["dep2"] in result["skipped_operations"]

    # the gate itself ran and produced its verdict
    assert "producer" in executed
    assert "gate" in executed
    assert ids["gate"] in result["completed_operations"]
    assert result["gate_rejected_operations"] == [str(ids["gate"])]
    assert sorted(result["gate_short_circuited_operations"]) == sorted(
        [str(ids["dep1"]), str(ids["dep2"])]
    )

    # (ii) skip reason surfaces on both the metadata and the result entry,
    # and the transitively-skipped dep2 still points at the ORIGINAL gate.
    for dep_key in ("dep1", "dep2"):
        node = graph.internal_nodes[ids[dep_key]]
        assert node.metadata["skip_reason_code"] == "upstream_gate_reject"
        assert node.metadata["skip_reason_gate_id"] == str(ids["gate"])
        assert node.metadata["skip_reason_gate_name"] == "gate"

        res_entry = result["operation_results"][ids[dep_key]]
        assert res_entry["skipped"] is True
        assert res_entry["reason_code"] == "upstream_gate_reject"
        assert res_entry["gate_id"] == str(ids["gate"])

    # (iii) independent siblings unaffected
    assert "sibling" in executed
    assert "sibling_child" in executed
    assert ids["sibling"] in result["completed_operations"]
    assert ids["sibling_child"] in result["completed_operations"]


@pytest.mark.asyncio
async def test_gate_reject_short_circuits_reactive_executor():
    """Same short-circuit behavior under the reactive (self-expanding) executor."""
    executed: list[str] = []
    session = _session_with_ops(**_make_ops(executed))
    builder = OperationGraphBuilder()
    ids = _build_gate_graph(builder)
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=True, verbose=False)

    assert "dep1" not in executed
    assert "dep2" not in executed
    assert ids["dep1"] in result["skipped_operations"]
    assert ids["dep2"] in result["skipped_operations"]
    assert result["gate_rejected_operations"] == [str(ids["gate"])]

    assert "sibling" in executed
    assert "sibling_child" in executed


@pytest.mark.asyncio
async def test_gate_reject_is_case_insensitive():
    """The contract's reject marker tolerates case/whitespace variance."""
    executed: list[str] = []
    session = _session_with_ops(**_make_ops(executed, verdict="  REJECT  "))
    builder = OperationGraphBuilder()
    ids = _build_gate_graph(builder)
    graph = builder.get_graph()

    result = await flow(session, graph, parallel=False, verbose=False)

    assert "dep1" not in executed
    assert ids["dep1"] in result["skipped_operations"]


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("not_selected", "not_selected"),
        ("  not_selected ", "not_selected"),
        ("", "upstream_gate_reject"),
        ("   ", "upstream_gate_reject"),
        (7, "upstream_gate_reject"),
    ],
)
@pytest.mark.asyncio
async def test_a_rejecting_gate_names_the_reason_code_its_dependents_carry(reason, code):
    """A gate's ``gate_reason_code`` replaces ``upstream_gate_reject`` on every skip it
    causes; a blank or non-string one leaves the default."""
    executed: list[str] = []
    ops = _make_ops(executed)

    async def gate(**kw):
        executed.append("gate")
        return {"gate_verdict": "reject", "gate_reason_code": reason}

    session = _session_with_ops(**{**ops, "gate": gate})
    builder = OperationGraphBuilder()
    ids = _build_gate_graph(builder)
    graph = builder.get_graph()

    result = await flow(session, graph, parallel=False, verbose=False)

    assert "dep1" not in executed and "dep2" not in executed
    for dep_key in ("dep1", "dep2"):
        node = graph.internal_nodes[ids[dep_key]]
        assert node.metadata["skip_reason_code"] == code
        assert node.metadata["skip_reason_gate_id"] == str(ids["gate"])
        assert result["operation_results"][ids[dep_key]]["reason_code"] == code
    assert result["gate_rejected_operations"] == [str(ids["gate"])]


@pytest.mark.asyncio
async def test_a_node_restored_skipped_by_a_gate_keeps_the_code_it_recorded():
    """A resumed flow restores a gate's dependent already SKIPPED; the dependent after it
    carries the code the first run recorded, the default included."""
    from lionagi.protocols.types import EventStatus

    for recorded in ("not_selected", "upstream_gate_reject"):
        executed: list[str] = []
        session = _session_with_ops(**_make_ops(executed))
        builder = OperationGraphBuilder()
        ids = _build_gate_graph(builder)
        graph = builder.get_graph()
        for key, response in (
            ("producer", {"baseline": "v1"}),
            ("gate", {"gate_verdict": "reject", "gate_reason_code": recorded}),
        ):
            node = graph.internal_nodes[ids[key]]
            node.execution.status = EventStatus.COMPLETED
            node.execution.response = response
        dep1 = graph.internal_nodes[ids["dep1"]]
        dep1.execution.status = EventStatus.SKIPPED
        dep1.metadata.update(
            skip_reason_code=recorded,
            skip_reason_gate_id=str(ids["gate"]),
            skip_reason_gate_name="gate",
        )

        result = await flow(session, graph, parallel=False, verbose=False)

        assert "dep2" not in executed
        dep2 = graph.internal_nodes[ids["dep2"]]
        assert dep2.metadata["skip_reason_code"] == recorded
        assert result["operation_results"][ids["dep2"]]["reason_code"] == recorded


@pytest.mark.asyncio
async def test_a_node_restored_skipped_for_a_failure_names_no_gate():
    """A node skipped because a predecessor failed carries no gate id, so a resume
    never reads its skip as a gate's."""
    from lionagi.protocols.types import EventStatus

    executed: list[str] = []
    session = _session_with_ops(**_make_ops(executed, verdict="approve"))
    builder = OperationGraphBuilder()
    ids = _build_gate_graph(builder)
    graph = builder.get_graph()
    for key, response in (("producer", {"baseline": "v1"}), ("gate", {"gate_verdict": "ok"})):
        node = graph.internal_nodes[ids[key]]
        node.execution.status = EventStatus.COMPLETED
        node.execution.response = response
    dep1 = graph.internal_nodes[ids["dep1"]]
    dep1.execution.status = EventStatus.SKIPPED
    dep1.metadata.update(skip_reason_code="upstream_failed", skip_reason_failed_operations=[])

    result = await flow(session, graph, parallel=False, verbose=False)

    assert "skip_reason_gate_id" not in graph.internal_nodes[ids["dep2"]].metadata
    assert result["gate_short_circuited_operations"] == []


@pytest.mark.asyncio
async def test_non_reject_gate_verdict_changes_nothing():
    """A gate that approves (or any verdict != 'reject') must not skip anything."""
    executed: list[str] = []
    session = _session_with_ops(**_make_ops(executed, verdict="approve"))
    builder = OperationGraphBuilder()
    ids = _build_gate_graph(builder)
    graph = builder.get_graph()

    result = await flow(session, graph, parallel=False, verbose=False)

    assert "dep1" in executed
    assert "dep2" in executed
    assert result["skipped_operations"] == []
    assert result["gate_rejected_operations"] == []
    assert result["gate_short_circuited_operations"] == []


@pytest.mark.asyncio
async def test_gate_without_verdict_field_changes_nothing():
    """Design constraint #2: a gate whose result has no gate_verdict key at
    all (missing field, not just a non-reject value) leaves the flow untouched."""
    executed: list[str] = []

    async def gate_no_verdict(**kw):
        executed.append("gate")
        return {"summary": "looks fine, no structured verdict emitted"}

    ops = _make_ops(executed)
    ops["gate"] = gate_no_verdict
    session = _session_with_ops(**ops)
    builder = OperationGraphBuilder()
    ids = _build_gate_graph(builder)
    graph = builder.get_graph()

    result = await flow(session, graph, parallel=False, verbose=False)

    assert "dep1" in executed
    assert "dep2" in executed
    assert result["skipped_operations"] == []
    assert result["gate_rejected_operations"] == []


@pytest.mark.asyncio
async def test_unmarked_node_with_reject_shaped_result_is_not_a_gate():
    """A node that is NOT flagged is_gate must not trigger short-circuiting
    even if its result happens to contain a gate_verdict='reject' key --
    detection is the explicit is_gate flag, never string-sniffing the result."""
    executed: list[str] = []

    async def producer(**kw):
        executed.append("producer")
        # Coincidentally shaped like a gate reject, but this node was never
        # marked is_gate, so it must not be treated as one.
        return {"gate_verdict": "reject", "baseline": "v1"}

    async def dep1(**kw):
        executed.append("dep1")
        return "dep1 ran"

    session = _session_with_ops(producer=producer, dep1=dep1)
    builder = OperationGraphBuilder()
    producer_id = builder.add_operation("producer", depends_on=[])
    dep1_id = builder.add_operation("dep1", depends_on=[producer_id])  # NOT is_gate
    graph = builder.get_graph()

    result = await flow(session, graph, parallel=False, verbose=False)

    assert "dep1" in executed
    assert dep1_id in result["completed_operations"]
    assert result["skipped_operations"] == []
    assert result["gate_rejected_operations"] == []


@pytest.mark.asyncio
async def test_flow_with_no_gate_nodes_is_unaffected():
    """A flow with no is_gate nodes at all behaves exactly as before: the new
    result keys are present but empty, nothing is skipped."""
    executed: list[str] = []

    async def step_a(**kw):
        executed.append("a")
        return "a"

    async def step_b(**kw):
        executed.append("b")
        return "b"

    session = _session_with_ops(step_a=step_a, step_b=step_b)
    builder = OperationGraphBuilder()
    a_id = builder.add_operation("step_a", depends_on=[])
    b_id = builder.add_operation("step_b", depends_on=[a_id])
    graph = builder.get_graph()

    result = await flow(session, graph, parallel=False, verbose=False)

    assert executed == ["a", "b"]
    assert sorted(result["completed_operations"]) == sorted([a_id, b_id])
    assert result["skipped_operations"] == []
    assert result["gate_rejected_operations"] == []
    assert result["gate_short_circuited_operations"] == []


@pytest.mark.asyncio
async def test_reject_vetoes_diamond_even_when_another_path_is_valid():
    """A diamond graph where one incoming edge traces to a rejected gate and
    the other doesn't: the veto wins over the otherwise-valid path."""
    executed: list[str] = []

    async def root(**_kw):
        executed.append("root")
        return "root"

    async def gate(**_kw):
        executed.append("gate")
        return {"gate_verdict": "reject"}

    async def around(**_kw):
        executed.append("around")
        return "around"

    async def join(**_kw):
        executed.append("join")
        return "join"

    session = _session_with_ops(root=root, gate=gate, around=around, join=join)
    builder = OperationGraphBuilder()
    root_id = builder.add_operation("root", depends_on=[])
    gate_id = builder.add_operation("gate", depends_on=[root_id], is_gate=True)
    around_id = builder.add_operation("around", depends_on=[root_id])
    join_id = builder.add_operation("join", depends_on=[gate_id, around_id])

    result = await flow(session, builder.get_graph(), parallel=True)

    assert executed == ["root", "gate", "around"]
    assert join_id in result["skipped_operations"]
    assert result["operation_results"][join_id]["gate_id"] == str(gate_id)


@pytest.mark.asyncio
async def test_reject_vetoes_diamond_when_valid_path_is_listed_first():
    """Same diamond as above with the incoming edges built in the opposite
    order: the veto must not depend on incoming-edge insertion/scan order --
    the executor must scan every incoming edge before honoring a valid one."""
    executed: list[str] = []

    async def root(**_kw):
        executed.append("root")
        return "root"

    async def gate(**_kw):
        executed.append("gate")
        return {"gate_verdict": "reject"}

    async def around(**_kw):
        executed.append("around")
        return "around"

    async def join(**_kw):
        executed.append("join")
        return "join"

    session = _session_with_ops(root=root, gate=gate, around=around, join=join)
    builder = OperationGraphBuilder()
    root_id = builder.add_operation("root", depends_on=[])
    gate_id = builder.add_operation("gate", depends_on=[root_id], is_gate=True)
    around_id = builder.add_operation("around", depends_on=[root_id])
    join_id = builder.add_operation("join", depends_on=[around_id, gate_id])

    result = await flow(session, builder.get_graph(), parallel=True)

    assert "join" not in executed
    assert join_id in result["skipped_operations"]


@pytest.mark.asyncio
async def test_reject_is_recorded_before_dependents_can_pass_the_barrier():
    """A dependent must not be able to enter its body while the gate whose
    verdict it depends on is still running."""
    import anyio

    gate_started = anyio.Event()
    gate_finished = anyio.Event()
    executed: list[str] = []

    async def gate(**_kw):
        gate_started.set()
        await anyio.sleep(0.02)
        executed.append("gate")
        gate_finished.set()
        return {"gate_verdict": "reject"}

    async def dependent(**_kw):
        assert gate_finished.is_set()
        executed.append("dependent")
        return "must not run"

    session = _session_with_ops(gate=gate, dependent=dependent)
    builder = OperationGraphBuilder()
    gate_id = builder.add_operation("gate", depends_on=[], is_gate=True)
    dependent_id = builder.add_operation("dependent", depends_on=[gate_id])

    result = await flow(session, builder.get_graph(), parallel=True)

    assert gate_started.is_set()
    assert executed == ["gate"]
    assert dependent_id in result["skipped_operations"]


@pytest.mark.asyncio
async def test_reactive_spawn_attached_to_rejected_gate_is_skipped():
    """A SpawnRequest that a rejected gate emits as a dependent child inherits
    the gate veto instead of running against the rejected baseline."""
    from lionagi.operations import Operation
    from lionagi.operations.node import create_operation
    from lionagi.protocols.flow_requests import SpawnRequest

    executed: list[str] = []

    async def gate(**_kw):
        executed.append("gate")
        return {
            "gate_verdict": "reject",
            "spawn": SpawnRequest(instruction="follow-up", independent=False),
        }

    async def child(**_kw):
        executed.append("child")
        return "must not run"

    session = _session_with_ops(gate=gate, child=child)

    def node_builder(_req: SpawnRequest, _emitter: Operation) -> Operation:
        return create_operation("child", parameters={})

    builder = OperationGraphBuilder()
    gate_id = builder.add_operation("gate", depends_on=[], is_gate=True)

    result = await flow(
        session,
        builder.get_graph(),
        reactive=True,
        node_builder=node_builder,
    )

    assert executed == ["gate"]
    assert result["spawned_operations"] == 1
    assert len(result["gate_short_circuited_operations"]) == 1
    assert result["gate_short_circuited_operations"][0] != str(gate_id)


@pytest.mark.asyncio
async def test_multiple_gates_long_chain_and_gate_depending_on_gate():
    """Two independent rejecting gates, a gate that itself depends on a
    rejected gate, and a long dependent chain: rejection sources, a
    dependent gate, and deep transitive propagation all compose correctly."""
    executed: list[str] = []

    async def reject_a(**_kw):
        executed.append("reject_a")
        return {"gate_verdict": "reject"}

    async def reject_b(**_kw):
        executed.append("reject_b")
        return {"gate_verdict": "reject"}

    async def dependent_gate(**_kw):
        executed.append("dependent_gate")
        return {"gate_verdict": "reject"}

    async def work(**_kw):
        executed.append("work")
        return "must not run"

    session = _session_with_ops(
        reject_a=reject_a,
        reject_b=reject_b,
        dependent_gate=dependent_gate,
        work=work,
    )
    builder = OperationGraphBuilder()
    gate_a = builder.add_operation("reject_a", depends_on=[], is_gate=True)
    gate_b = builder.add_operation("reject_b", depends_on=[], is_gate=True)
    dependent = builder.add_operation("dependent_gate", depends_on=[gate_a], is_gate=True)
    join = builder.add_operation("work", depends_on=[gate_a, gate_b])
    tail = join
    for _ in range(20):
        tail = builder.add_operation("work", depends_on=[tail])

    result = await flow(session, builder.get_graph(), parallel=True)

    assert set(executed) == {"reject_a", "reject_b"}
    assert set(result["gate_rejected_operations"]) == {str(gate_a), str(gate_b)}
    assert dependent in result["skipped_operations"]
    skipped = {str(node_id) for node_id in result["skipped_operations"]}
    assert all(node_id in skipped for node_id in result["gate_short_circuited_operations"])
    assert tail in result["skipped_operations"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, TimeoutError])
async def test_failed_gate_vetoes_another_incoming_path_and_keeps_error(error_type):
    from lionagi.protocols.generic.event import EventStatus

    error = error_type("gate turn failed")
    executed = []

    async def gate(**_):
        raise error

    async def work(**_):
        executed.append("work")
        return "ok"

    session = _session_with_ops(gate=gate, work=work)
    builder = OperationGraphBuilder()
    other = builder.add_operation("work", depends_on=[])
    gate_id = builder.add_operation("gate", depends_on=[], is_gate=True)
    child = builder.add_operation("work", depends_on=[other, gate_id])
    grandchild = builder.add_operation("work", depends_on=[child])
    result = await session.flow(builder.graph)
    node = builder.graph.internal_nodes[gate_id]
    assert node.execution.status == EventStatus.FAILED
    assert node.execution.error is error
    assert result["operation_results"][gate_id] == {"error": str(error)}
    assert executed == ["work"]
    for skipped in (child, grandchild):
        assert result["operation_results"][skipped]["reason_code"] == "upstream_gate_reject"


@pytest.mark.asyncio
async def test_cancelled_gate_propagates_and_vetoes_another_incoming_path():
    import asyncio

    from lionagi.ln.concurrency import CapacityLimiter
    from lionagi.operations.flow import DependencyAwareExecutor
    from lionagi.protocols.generic.event import EventStatus

    started = asyncio.Event()
    executed = []

    async def gate(**_):
        started.set()
        await asyncio.Event().wait()

    async def work(**_):
        executed.append("work")
        return "ok"

    session = _session_with_ops(gate=gate, work=work)
    builder = OperationGraphBuilder()
    other = builder.add_operation("work", depends_on=[])
    gate_id = builder.add_operation("gate", depends_on=[], is_gate=True)
    child = builder.add_operation("work", depends_on=[other, gate_id])
    executor = DependencyAwareExecutor(session, builder.graph)
    limiter = CapacityLimiter(2)
    lookup = builder.graph.internal_nodes
    await executor._execute_operation(lookup[other], limiter)
    task = asyncio.create_task(executor._execute_operation(lookup[gate_id], limiter))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await task
    assert lookup[gate_id].execution.status == EventStatus.CANCELLED
    assert lookup[gate_id].execution.error is cancelled.value
    await executor._execute_operation(lookup[child], limiter)
    assert executed == ["work"]
    assert executor.results[lookup[child].id]["reason_code"] == "upstream_gate_reject"
