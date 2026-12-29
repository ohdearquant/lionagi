# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Invariant/property tests for two core primitives: Element and Graph.

These primitives sit on every hot path (message history, the DAG executor) and keep attracting performance cleanups -- a linear scan
swapped for a dict lookup, a computed view cached, a lock acquisition
batched -- that look behavior-preserving in isolation. The actual contracts
here (insertion-order iteration, exact
serialization round-tripping, adjacency-mapping consistency under mutation)
are enforced by convention across many call sites, not a single invariant
check, so a cleanup that quietly breaks one ships green and is only caught
downstream.

Every assertion pins CURRENT, empirically observed behavior, including
footguns like RuntimeError on iterate-while-mutate -- it is not aspirational.
Update the test and this docstring together if a contract deliberately
changes.
"""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError as PydanticValidationError

from lionagi._class_registry import LION_CLASS_REGISTRY
from lionagi._errors import ItemNotFoundError, RelationError
from lionagi.protocols.generic.element import Element
from lionagi.protocols.graph.graph import Edge, Graph, Node


class Item(Element):
    value: int = 0


class MyNode(Node):
    """Named Node subclass so it self-registers in LION_CLASS_REGISTRY,
    letting the polymorphic-dispatch test resolve by registry lookup instead
    of depending on the test module's own import path."""


# 1. Element.to_dict / from_dict roundtrips


class TestElementToDictRoundtrip:
    @pytest.mark.parametrize("mode", ["python", "json", "db"])
    def test_roundtrip_preserves_identity_fields(self, mode):
        el = Item(value=42, metadata={"tag": "x"})
        dumped = el.to_dict(mode=mode)
        restored = Item.from_dict(dumped)
        assert restored.id == el.id
        assert restored.created_at == pytest.approx(el.created_at)
        assert restored.value == el.value
        assert restored.metadata.get("tag") == "x"

    def test_json_mode_is_json_dumps_able(self):
        el = Item(value=7)
        dumped = el.to_dict(mode="json")
        s = json.dumps(dumped)  # must survive the stdlib encoder, no custom default needed
        assert json.loads(s)["value"] == 7

    def test_db_mode_renames_metadata_key(self):
        el = Item(value=1, metadata={"a": 1})
        dumped = el.to_dict(mode="db")
        assert "metadata" not in dumped
        assert "node_metadata" in dumped
        assert dumped["node_metadata"]["a"] == 1

        restored = Item.from_dict(dumped)
        assert restored.metadata["a"] == 1
        assert restored.id == el.id

    def test_unsupported_mode_raises_value_error(self):
        el = Item()
        with pytest.raises(ValueError):
            el.to_dict(mode="xml")

    def test_unknown_field_rejected_extra_forbid(self):
        """Element.model_config sets extra='forbid' — a payload carrying a
        field the model doesn't declare must fail validation, not silently
        drop the field."""
        el = Item(value=1)
        dumped = el.to_dict(mode="python")
        dumped["totally_unexpected_field"] = "nope"
        with pytest.raises(PydanticValidationError):
            Item.from_dict(dumped)

    def test_element_from_dict_dispatches_to_the_concrete_subclass(self):
        """Element.from_dict (called on the BASE class) resolves the
        `lion_class` recorded in metadata via LION_CLASS_REGISTRY and
        delegates to the concrete subclass's own from_dict/model_validate —
        it does not just construct a bare Element."""
        node = MyNode(content={"a": 1})
        assert MyNode.class_name(full=True) in LION_CLASS_REGISTRY

        dumped = node.to_dict(mode="python")
        restored = Element.from_dict(dumped)

        assert type(restored) is MyNode
        assert restored.id == node.id
        assert restored.content == {"a": 1}

    def test_json_and_db_modes_reject_ints_outside_int64_range(self):
        """mode='python' serializes metadata via plain model_dump and
        tolerates arbitrary-precision Python ints. mode='json' and mode='db'
        both route through json_dumps, which only accepts 64-bit integers —
        a value one below int64-min raises TypeError in those two modes but
        not in 'python'. This asymmetry is a real, currently-shipping
        limitation of Element serialization worth pinning explicitly."""
        below_int64_min = -(2**63) - 1
        el = Item(value=1, metadata={"a": below_int64_min})

        dumped = el.to_dict(mode="python")
        assert dumped["metadata"]["a"] == below_int64_min

        with pytest.raises(TypeError):
            el.to_dict(mode="json")
        with pytest.raises(TypeError):
            el.to_dict(mode="db")

    @given(
        value=st.integers(min_value=-10_000, max_value=10_000),
        meta=st.dictionaries(
            st.text(
                min_size=1,
                max_size=8,
                alphabet=st.characters(whitelist_categories=("Ll", "Lu")),
            ),
            # bounded to the int64 range: mode="json"/"db" route through
            # json_dumps, which rejects wider ints (see
            # test_json_and_db_modes_reject_ints_outside_int64_range below).
            # An unbounded strategy here would fail on that orthogonal
            # limitation instead of exercising the roundtrip contract.
            st.integers(min_value=-(2**63), max_value=2**63 - 1),
            max_size=5,
        ),
    )
    @settings(max_examples=30)
    def test_roundtrip_property_arbitrary_values_and_metadata(self, value, meta):
        el = Item(value=value, metadata=dict(meta))
        for mode in ("python", "json", "db"):
            dumped = el.to_dict(mode=mode)
            restored = Item.from_dict(dumped)
            assert restored.id == el.id
            assert restored.value == value
            for k, v in meta.items():
                assert restored.metadata.get(k) == v


# 2. Graph adjacency consistency


class TestGraphAdjacencyConsistency:
    @staticmethod
    def _build_chain(n: int = 4):
        """n nodes in a straight chain: nodes[0] -> nodes[1] -> ... -> nodes[n-1]."""
        g = Graph()
        nodes = [Node() for _ in range(n)]
        for node in nodes:
            g.add_node(node)
        edges = [Edge(head=nodes[i], tail=nodes[i + 1]) for i in range(n - 1)]
        for e in edges:
            g.add_edge(e)
        return g, nodes, edges

    def test_add_node_populates_mapping_and_pile(self):
        g = Graph()
        node = Node()
        g.add_node(node)
        assert node.id in g.internal_nodes
        assert g.node_edge_mapping[node.id] == {"in": {}, "out": {}}

    def test_add_edge_updates_both_directions_of_mapping(self):
        g, nodes, edges = self._build_chain(3)
        e = edges[0]
        assert g.node_edge_mapping[e.head]["out"][e.id] == e.tail
        assert g.node_edge_mapping[e.tail]["in"][e.id] == e.head
        assert e.id in g.internal_edges

    def test_add_edge_rejects_dangling_endpoints(self):
        g = Graph()
        floating = Node()
        attached = Node()
        g.add_node(attached)
        with pytest.raises(RelationError):
            g.add_edge(Edge(head=floating, tail=attached))

    def test_remove_node_cascades_all_incident_edges(self):
        g, nodes, edges = self._build_chain(4)
        middle = nodes[1]
        g.remove_node(middle)

        for e in edges:
            if e.head == middle.id or e.tail == middle.id:
                assert e.id not in g.internal_edges
            else:
                assert e.id in g.internal_edges

        assert middle.id not in g.node_edge_mapping
        for e in edges:
            if e.head == middle.id:
                assert e.id not in g.node_edge_mapping[e.tail]["in"]
            if e.tail == middle.id:
                assert e.id not in g.node_edge_mapping[e.head]["out"]

    def test_remove_edge_updates_both_endpoints_without_touching_nodes(self):
        g, nodes, edges = self._build_chain(3)
        e = edges[0]
        g.remove_edge(e)
        assert e.id not in g.internal_edges
        assert e.id not in g.node_edge_mapping[e.head]["out"]
        assert e.id not in g.node_edge_mapping[e.tail]["in"]
        assert nodes[0].id in g.internal_nodes
        assert nodes[1].id in g.internal_nodes

    def test_get_predecessors_and_successors_match_mapping(self):
        g, nodes, edges = self._build_chain(4)
        for i in range(1, len(nodes) - 1):
            preds = {n.id for n in g.get_predecessors(nodes[i])}
            succs = {n.id for n in g.get_successors(nodes[i])}
            assert preds == {nodes[i - 1].id}
            assert succs == {nodes[i + 1].id}

    def test_predecessor_successor_are_fresh_snapshots_not_live_views(self):
        """get_successors/get_predecessors build a brand-new tuple on every
        call from the current node_edge_mapping. A tuple handed back before a
        mutation keeps its stale contents (it is a value, not a live view);
        calling the accessor again afterwards reflects the current state."""
        g, nodes, edges = self._build_chain(3)
        succ_before = g.get_successors(nodes[0])
        assert len(succ_before) == 1
        assert succ_before[0].id == nodes[1].id

        g.remove_node(nodes[1])

        # an already-returned tuple is unaffected by the later mutation
        assert len(succ_before) == 1
        assert succ_before[0].id == nodes[1].id

        # a fresh call reflects the current, post-mutation graph
        succ_after = g.get_successors(nodes[0])
        assert len(succ_after) == 0

    def test_removing_node_mid_iteration_over_internal_nodes_is_refused_by_the_dict(self):
        """internal_nodes is a dict by id, so removing a node while a loop over it
        runs raises the dict's own RuntimeError at the loop's next step, and no
        node is passed over without a word."""
        g, nodes, edges = self._build_chain(4)
        with pytest.raises(RuntimeError, match="changed size during iteration"):
            for i, _node in enumerate(g.internal_nodes):
                if i == 0:
                    g.remove_node(nodes[2])

    def test_topological_sort_consistent_with_chain_order(self):
        g, nodes, edges = self._build_chain(5)
        order = g.topological_sort()
        assert [n.id for n in order] == [n.id for n in nodes]

    def test_is_acyclic_true_for_chain_false_after_adding_cycle(self):
        g, nodes, _edges = self._build_chain(3)
        assert g.is_acyclic() is True
        g.add_edge(Edge(head=nodes[-1], tail=nodes[0]))
        assert g.is_acyclic() is False

    def test_contains_checks_both_node_and_edge_piles(self):
        g, nodes, edges = self._build_chain(2)
        assert nodes[0] in g
        assert edges[0] in g
        assert Node() not in g


# File: tests/protocols/test_primitive_invariants.py
