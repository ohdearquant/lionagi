# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A graph saved with lionagi 1.x loads, its nodes and edges in their saved order.

1.x kept a graph's nodes and its edges each in a ``Pile``, which saved its items
beside a ``Progression`` that held their order. 2.0 has neither class and reads
that form (ADR-0162, Amendment 2).
"""

from uuid import uuid4

import pytest

from lionagi.protocols.generic.element import Element
from lionagi.protocols.graph.graph import Edge, Graph, Node

PILE = "lionagi.protocols.generic.pile.Pile"
PROGRESSION = "lionagi.protocols.generic.progression.Progression"


def _as_1x_pile(items: list) -> dict:
    """What a 1.x Pile of these items saved, written here with its items in the reverse of their order,
    so only the saved order can put them back."""
    return {
        "id": str(uuid4()),
        "created_at": 1798420947.613125,
        "metadata": {"lion_class": PILE},
        "collections": [item.to_dict() for item in reversed(items)],
        "progression": {
            "id": str(uuid4()),
            "created_at": 1798420947.611453,
            "metadata": {"lion_class": PROGRESSION},
            "order": [str(item.id) for item in items],
            "name": None,
        },
        "strict_type": False,
    }


def _chain() -> tuple[Graph, list[Node], list[Edge]]:
    graph = Graph()
    nodes = [Node(content=f"step {i}") for i in range(4)]
    for node in nodes:
        graph.add_node(node)
    edges = [Edge(head=a, tail=b) for a, b in zip(nodes, nodes[1:])]
    for edge in edges:
        graph.add_edge(edge)
    return graph, nodes, edges


def _saved_by_1x() -> tuple[dict, list[Node], list[Edge]]:
    graph, nodes, edges = _chain()
    saved = graph.to_dict()
    saved["internal_nodes"] = _as_1x_pile(nodes)
    saved["internal_edges"] = _as_1x_pile(edges)
    return saved, nodes, edges


def test_a_graph_saved_with_1x_loads_with_its_order():
    saved, nodes, edges = _saved_by_1x()

    loaded = Graph.from_dict(saved)

    assert list(loaded.internal_nodes) == [node.id for node in nodes]
    assert list(loaded.internal_edges) == [edge.id for edge in edges]
    assert [node.content for node in loaded.internal_nodes.values()] == [n.content for n in nodes]
    assert [node.id for node in loaded.topological_sort()] == [node.id for node in nodes]


def test_a_graph_saved_with_1x_loads_through_element_from_dict():
    saved, nodes, _edges = _saved_by_1x()

    loaded = Element.from_dict(saved)

    assert type(loaded) is Graph
    assert list(loaded.internal_nodes) == [node.id for node in nodes]


def test_a_loaded_1x_graph_saves_and_loads_again_in_the_same_order():
    saved, nodes, edges = _saved_by_1x()

    again = Graph.from_dict(Graph.from_dict(saved).to_dict())

    assert list(again.internal_nodes) == [node.id for node in nodes]
    assert list(again.internal_edges) == [edge.id for edge in edges]


@pytest.mark.parametrize(
    ("field", "kind"), [("internal_nodes", "Node"), ("internal_edges", "Edge")]
)
@pytest.mark.parametrize("form", ["1.x", "2.0", "list"])
def test_two_saved_items_with_one_id_are_refused(field, kind, form):
    if form == "1.x":
        saved, _nodes, _edges = _saved_by_1x()
    else:
        saved = _chain()[0].to_dict()
    items = saved[field]["collections"]
    items.append(dict(items[0]))
    if form == "list":
        saved[field] = items

    with pytest.raises(ValueError, match=f"two saved {kind}s have one id"):
        Graph.from_dict(saved)


@pytest.mark.parametrize("end", ["head", "tail"])
def test_a_saved_edge_that_joins_a_node_the_graph_does_not_hold_is_refused(end):
    graph, _nodes, edges = _chain()
    saved = graph.to_dict()
    saved["internal_edges"]["collections"][1][end] = str(uuid4())

    with pytest.raises(
        ValueError, match=f"edge {edges[1].id} joins a node the graph does not hold"
    ):
        Graph.from_dict(saved)


@pytest.mark.parametrize("field", ["internal_nodes", "internal_edges"])
@pytest.mark.parametrize(
    "wrong",
    [lambda order: [], lambda order: order[1:], lambda order: [order[1], *order[1:]]],
    ids=["empty", "one left out", "one twice"],
)
def test_a_saved_order_that_does_not_name_each_item_once_is_refused(field, wrong):
    saved, _nodes, _edges = _saved_by_1x()
    saved[field]["progression"]["order"] = wrong(saved[field]["progression"]["order"])

    with pytest.raises(ValueError, match="each once"):
        Graph.from_dict(saved)
