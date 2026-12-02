# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A second pass over a graph whose gate rejected keeps the veto. A node added after the
rejected gate, or after a node that gate skipped, is skipped naming the gate, even when
another predecessor completed."""

from __future__ import annotations

import pytest

from lionagi.operations import flow
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.protocols.types import EventStatus
from lionagi.session.branch import Branch
from lionagi.session.session import Session


def _session_with_ops(**ops):
    """A Session whose default branch resolves the given named operations."""
    session = Session()
    branch = Branch(name="root")
    session.include_branches(branch)
    session.default_branch = branch
    for name, fn in ops.items():
        session.register_operation(name, fn)
    return session


def _ops(executed: list[str]):
    def op(name, result):
        async def run(**_kw):
            executed.append(name)
            return result

        return run

    return {
        "producer": op("producer", {"baseline": "v1"}),
        "gate": op("gate", {"gate_verdict": "reject", "findings": "the baseline is wrong"}),
        "apply": op("apply", "applied"),
        "sibling": op("sibling", "sibling done"),
        "after": op("after", "after done"),
    }


async def _first_pass(reactive: bool):
    """producer -> gate (rejects) -> apply, beside an independent sibling."""
    executed: list[str] = []
    session = _session_with_ops(**_ops(executed))
    builder = OperationGraphBuilder()
    producer = builder.add_operation("producer", node_id="producer", depends_on=[])
    gate = builder.add_operation("gate", node_id="gate", depends_on=[producer], is_gate=True)
    apply = builder.add_operation("apply", node_id="apply", depends_on=[gate])
    sibling = builder.add_operation("sibling", node_id="sibling", depends_on=[])
    await flow(session, builder.get_graph(), reactive=reactive, verbose=False)
    assert sorted(executed) == ["gate", "producer", "sibling"]
    return executed, session, builder, {"gate": gate, "apply": apply, "sibling": sibling}


def _assert_vetoed(result, graph, node_id, gate_id):
    assert node_id in result["skipped_operations"]
    assert node_id not in result["completed_operations"]
    assert result["operation_results"][node_id] == {
        "skipped": True,
        "reason_code": "upstream_gate_reject",
        "gate_id": str(gate_id),
        "gate_name": "gate",
    }
    node = graph.internal_nodes[node_id]
    assert node.metadata["skip_reason_code"] == "upstream_gate_reject"
    assert node.metadata["skip_reason_gate_id"] == str(gate_id)


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_a_node_after_a_restored_gate_skip_is_skipped_naming_the_gate(reactive):
    executed, session, builder, ids = await _first_pass(reactive)
    after = builder.add_operation(
        "after", node_id="after", depends_on=[ids["apply"], ids["sibling"]]
    )
    graph = builder.get_graph()
    assert graph.internal_nodes[ids["apply"]].execution.status == EventStatus.SKIPPED

    result = await flow(session, graph, reactive=reactive, verbose=False)

    assert "after" not in executed, "a node after a restored gate skip ran"
    _assert_vetoed(result, graph, after, ids["gate"])


@pytest.mark.parametrize("reactive", [False, True])
@pytest.mark.asyncio
async def test_a_node_after_a_restored_rejected_gate_is_skipped_naming_it(reactive):
    executed, session, builder, ids = await _first_pass(reactive)
    after = builder.add_operation(
        "after", node_id="after", depends_on=[ids["gate"], ids["sibling"]]
    )
    graph = builder.get_graph()
    assert graph.internal_nodes[ids["gate"]].execution.status == EventStatus.COMPLETED

    result = await flow(session, graph, reactive=reactive, verbose=False)

    assert "after" not in executed, "a node after a restored rejected gate ran"
    _assert_vetoed(result, graph, after, ids["gate"])
    assert result["gate_rejected_operations"] == [str(ids["gate"])]
