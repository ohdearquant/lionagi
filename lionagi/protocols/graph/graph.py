# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import threading
from collections import deque
from collections.abc import Iterable, Mapping
from typing import Any, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import (
    Field,
    PrivateAttr,
    field_serializer,
    field_validator,
    model_validator,
)
from typing_extensions import Self

from lionagi._errors import RelationError
from lionagi.ln._utils import quick_factory
from lionagi.ln._utils import synchronized as _graph_synchronized

from .._concepts import Relational
from ..generic.element import ID, Element
from .edge import Edge
from .node import Node

T = TypeVar("T", bound=Node)

_NETWORKX_AVAILABLE = None
_MATPLIB_AVAILABLE = None
__all__ = ("Graph",)


def _read_items(value: Any, kind: type[Element]) -> dict[UUID, Any]:
    """Nodes or edges by id, in order, from what a graph was given or saved with: a dict by id, the items or
    their dicts in order, or the saved form `{"collections": [...], "progression": {"order": [...]}}`, which
    lionagi 1.x wrote too."""
    order = None
    if isinstance(value, Mapping):
        if "collections" not in value and "progression" not in value and "order" not in value:
            items = list(value.values())
        else:
            items = list(value.get("collections") or ())
            order = value.get("order")
            if order is None and isinstance(progression := value.get("progression"), Mapping):
                order = progression.get("order")
    elif value is None:
        items = []
    elif isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise TypeError(f"{kind.__name__}s, or their saved form, not {type(value).__name__}")
    else:
        items = list(value)
    made = []
    for item in items:
        if isinstance(item, Mapping):
            item = kind.from_dict(dict(item))
        if not isinstance(item, kind):
            raise TypeError(f"a graph holds {kind.__name__}s, not {type(item).__name__}")
        made.append(item)
    by_id = {item.id: item for item in made}
    if len(by_id) != len(made):
        raise ValueError(f"two saved {kind.__name__}s have one id")
    if order is not None:
        ids = [ID.get_id(uid) for uid in order]
        if len(set(ids)) != len(ids) or set(ids) != set(by_id):
            raise ValueError(f"the saved order does not name the saved {kind.__name__}s, each once")
        by_id = {uid: by_id[uid] for uid in ids}
    return by_id


def _saved(items: dict[UUID, Any]) -> dict[str, Any]:
    return {
        "collections": [item.to_dict() for item in items.values()],
        "progression": {"order": [str(uid) for uid in items]},
    }


class Graph(Element, Relational, Generic[T]):
    """Directed graph of Nodes and Edges with adjacency mapping.

    `internal_nodes` and `internal_edges` are dicts by id, in the order they were added: a loop over one
    gives ids, and `.values()` gives the nodes or edges."""

    _lock: threading.RLock = PrivateAttr(default_factory=quick_factory(threading.RLock))
    _predecessor_cache: dict = PrivateAttr(default={})
    _successor_cache: dict = PrivateAttr(default={})

    internal_nodes: dict[UUID, Any] = Field(
        default_factory=dict,
        title="Internal Nodes",
        description="The nodes of the graph by id, in the order they were added.",
    )
    internal_edges: dict[UUID, Any] = Field(
        default_factory=dict,
        title="Internal Edges",
        description="The edges of the graph by id, in the order they were added.",
    )
    node_edge_mapping: dict = Field(default_factory=dict, exclude=True)

    @model_validator(mode="after")
    def _validate_node_mapping(self) -> Self:
        self.node_edge_mapping = {}
        self._predecessor_cache = {}
        self._successor_cache = {}
        for node_id in self.internal_nodes:
            self.node_edge_mapping[node_id] = {"in": {}, "out": {}}
        for edge in self.internal_edges.values():
            if edge.head not in self.internal_nodes or edge.tail not in self.internal_nodes:
                raise ValueError(f"edge {edge.id} joins a node the graph does not hold")
            self.node_edge_mapping[edge.head]["out"][edge.id] = edge.tail
            self.node_edge_mapping[edge.tail]["in"][edge.id] = edge.head
        return self

    @field_serializer("internal_nodes", "internal_edges")
    def _serialize_nodes_edges(self, value: dict[UUID, Any]) -> dict[str, Any]:
        return _saved(value)

    @field_validator("internal_nodes", mode="before")
    @classmethod
    def _deserialize_nodes(cls, value: Any) -> dict[UUID, Any]:
        return _read_items(value, Node)

    @field_validator("internal_edges", mode="before")
    @classmethod
    def _deserialize_edges(cls, value: Any) -> dict[UUID, Any]:
        return _read_items(value, Edge)

    @_graph_synchronized
    def _invalidate_adjacency(self, *node_ids: Any) -> None:
        """Drop cached predecessor/successor lists for the given node ids.

        Called from every mutator that changes node_edge_mapping so
        get_predecessors_cached()/get_successors_cached() never serve stale
        adjacency; add_node is exempt (a brand-new node has no edges yet).
        """
        predecessor_cache = self._predecessor_cache.copy()
        successor_cache = self._successor_cache.copy()
        for nid in node_ids:
            predecessor_cache.pop(nid, None)
            successor_cache.pop(nid, None)
        self._predecessor_cache = predecessor_cache
        self._successor_cache = successor_cache

    @_graph_synchronized
    def add_node(self, node: Node) -> None:
        if not isinstance(node, Node):
            raise RelationError("Failed to add node: Invalid node type: not a <Node> entity.")
        _id = ID.get_id(node)
        if _id in self.internal_nodes:
            raise RelationError(f"Error adding node: item {_id} already exists")
        self.internal_nodes[_id] = node
        self.node_edge_mapping[_id] = {"in": {}, "out": {}}

    @_graph_synchronized
    def add_edge(self, edge: Edge, /) -> None:
        if not isinstance(edge, Edge):
            raise RelationError("Failed to add edge: Invalid edge type.")
        if edge.head not in self.internal_nodes or edge.tail not in self.internal_nodes:
            raise RelationError(
                "Failed to add edge: Either edge head or tail node does not exist in the graph."
            )
        if edge.id in self.internal_edges:
            raise RelationError(f"Error adding edge: item {edge.id} already exists")
        self.internal_edges[edge.id] = edge
        self.node_edge_mapping[edge.head]["out"][edge.id] = edge.tail
        self.node_edge_mapping[edge.tail]["in"][edge.id] = edge.head
        self._invalidate_adjacency(edge.head, edge.tail)

    @_graph_synchronized
    def remove_node(self, node: ID[Node].Ref, /) -> None:
        _id = ID.get_id(node)
        if _id not in self.internal_nodes:
            raise RelationError(f"Node {node} not found in the graph nodes.")

        in_edges: dict = self.node_edge_mapping[_id]["in"]
        for edge_id, node_id in in_edges.items():
            self.node_edge_mapping[node_id]["out"].pop(edge_id)
            self.internal_edges.pop(edge_id)
            self._invalidate_adjacency(node_id)

        out_edges: dict = self.node_edge_mapping[_id]["out"]
        for edge_id, node_id in out_edges.items():
            self.node_edge_mapping[node_id]["in"].pop(edge_id)
            self.internal_edges.pop(edge_id)
            self._invalidate_adjacency(node_id)

        self._invalidate_adjacency(_id)
        self.node_edge_mapping.pop(_id)
        return self.internal_nodes.pop(_id)

    @_graph_synchronized
    def remove_edge(self, edge: Edge | str, /) -> None:
        _id = ID.get_id(edge)
        if _id not in self.internal_edges:
            raise RelationError(f"Edge {edge} not found in the graph edges.")

        edge = self.internal_edges[_id]
        self.node_edge_mapping[edge.head]["out"].pop(_id)
        self.node_edge_mapping[edge.tail]["in"].pop(_id)
        self._invalidate_adjacency(edge.head, edge.tail)

        return self.internal_edges.pop(_id)

    def find_node_edge(
        self,
        node: Any,
        /,
        direction: Literal["both", "in", "out"] = "both",
    ) -> tuple[Edge, ...]:
        if direction not in {"both", "in", "out"}:
            raise ValueError("The direction should be 'both', 'in', or 'out'.")

        _id = ID.get_id(node)
        if _id not in self.internal_nodes:
            raise RelationError(f"Node {node} not found in the graph nodes.")

        result = []
        if direction in {"both", "in"}:
            for edge_id in self.node_edge_mapping[_id]["in"]:
                result.append(self.internal_edges[edge_id])

        if direction in {"both", "out"}:
            for edge_id in self.node_edge_mapping[_id]["out"]:
                result.append(self.internal_edges[edge_id])

        return tuple(result)

    def get_heads(self) -> tuple[Node, ...]:
        result = []
        for node_id in self.node_edge_mapping.keys():
            if self.node_edge_mapping[node_id]["in"] == {}:
                result.append(self.internal_nodes[node_id])
        return tuple(result)

    def get_predecessors(self, node: Node, /) -> tuple[Node, ...]:
        edges = self.find_node_edge(node, direction="in")
        result = []
        for edge in edges:
            result.append(self.internal_nodes[edge.head])
        return tuple(result)

    def get_successors(self, node: Node, /) -> tuple[Node, ...]:
        edges = self.find_node_edge(node, direction="out")
        result = []
        for edge in edges:
            result.append(self.internal_nodes[edge.tail])
        return tuple(result)

    def predecessor_ids(self, node: Any, /) -> tuple[Any, ...]:
        """This node's predecessor node ids, insertion-ordered, as a plain tuple."""
        _id = ID.get_id(node)
        if _id not in self.internal_nodes:
            raise RelationError(f"Node {node} not found in the graph nodes.")
        return tuple(self.node_edge_mapping[_id]["in"].values())

    def successor_ids(self, node: Any, /) -> tuple[Any, ...]:
        """Symmetric with predecessor_ids, over node_edge_mapping[id]['out']."""
        _id = ID.get_id(node)
        if _id not in self.internal_nodes:
            raise RelationError(f"Node {node} not found in the graph nodes.")
        return tuple(self.node_edge_mapping[_id]["out"].values())

    def get_predecessors_cached(self, node: Any, /) -> tuple[Node, ...]:
        """Plain-tuple predecessor lookup, memoized until a mutator invalidates it.
        Semantically identical to get_predecessors() but skips the edge walk on
        repeat reads, and returns a tuple (not a list) so no caller's
        in-place edit can corrupt what other concurrent readers see. See
        docs/internals/core.md#graph-adjacency-cache for the cache/lock contract."""
        _id = ID.get_id(node)
        cached = self._predecessor_cache.get(_id)
        if cached is not None:
            return cached
        with self._lock:
            cached = self._predecessor_cache.get(_id)
            if cached is not None:
                return cached
            if _id not in self.internal_nodes:
                raise RelationError(f"Node {node} not found in the graph nodes.")
            result = tuple(
                self.internal_nodes[head_id]
                for head_id in self.node_edge_mapping[_id]["in"].values()
            )
            cache = self._predecessor_cache.copy()
            cache[_id] = result
            self._predecessor_cache = cache
            return result

    def get_successors_cached(self, node: Any, /) -> tuple[Node, ...]:
        """Symmetric with get_predecessors_cached()."""
        _id = ID.get_id(node)
        cached = self._successor_cache.get(_id)
        if cached is not None:
            return cached
        with self._lock:
            cached = self._successor_cache.get(_id)
            if cached is not None:
                return cached
            if _id not in self.internal_nodes:
                raise RelationError(f"Node {node} not found in the graph nodes.")
            result = tuple(
                self.internal_nodes[tail_id]
                for tail_id in self.node_edge_mapping[_id]["out"].values()
            )
            cache = self._successor_cache.copy()
            cache[_id] = result
            self._successor_cache = cache
            return result

    def to_networkx(self, **kwargs) -> Any:
        global _NETWORKX_AVAILABLE
        if _NETWORKX_AVAILABLE is None:
            from lionagi.ln import is_import_installed

            _NETWORKX_AVAILABLE = is_import_installed("networkx")

        if _NETWORKX_AVAILABLE is not True:
            raise ImportError(
                "The 'networkx' package is required for this feature. "
                "Please install `networkx` or `'lionagi[graph]'`."
            )

        from networkx import DiGraph  # type: ignore

        g = DiGraph(**kwargs)
        for node in self.internal_nodes.values():
            node_info = node.to_dict()
            node_info.pop("id")
            g.add_node(str(node.id), **node_info)

        for _edge in self.internal_edges.values():
            edge_info = _edge.to_dict()
            edge_info.pop("id")
            source_node_id = edge_info.pop("head")
            target_node_id = edge_info.pop("tail")
            g.add_edge(str(source_node_id), str(target_node_id), **edge_info)

        return g

    def display(
        self,
        node_label="lion_class",
        edge_label="label",
        draw_kwargs=None,
        **kwargs,
    ):
        if draw_kwargs is None:
            draw_kwargs = {}
        g = self.to_networkx(**kwargs)

        global _MATPLIB_AVAILABLE
        if _MATPLIB_AVAILABLE is None:
            from lionagi.ln import is_import_installed

            _MATPLIB_AVAILABLE = is_import_installed("matplotlib")

        if _MATPLIB_AVAILABLE is not True:
            raise ImportError(
                "The 'matplotlib' package is required for this feature. "
                "Please install `matplotlib`."
            )

        import matplotlib.pyplot as plt  # type: ignore
        import networkx as nx  # type: ignore

        pos = nx.spring_layout(g)
        nx.draw(
            g,
            pos,
            labels=nx.get_node_attributes(g, node_label),
            **draw_kwargs,
        )

        edge_labels = nx.get_edge_attributes(g, edge_label)
        if edge_labels:
            nx.draw_networkx_edge_labels(g, pos, edge_labels=edge_labels)

        plt.axis("off")
        plt.show()

    def is_acyclic(self) -> bool:
        node_ids = list(self.internal_nodes)
        check_deque = deque(node_ids)

        check_dict = {nid: 0 for nid in node_ids}

        def visit(nid):
            if check_dict[nid] == 2:
                return True
            elif check_dict[nid] == 1:
                return False

            check_dict[nid] = 1
            for edge_id in self.node_edge_mapping[nid]["out"]:
                edge: Edge = self.internal_edges[edge_id]
                if not visit(edge.tail):
                    return False
            check_dict[nid] = 2
            return True

        while check_deque:
            key = check_deque.pop()
            if not visit(key):
                return False
        return True

    def get_tails(self) -> tuple[Node, ...]:
        result = []
        for node_id in self.node_edge_mapping:
            if self.node_edge_mapping[node_id]["out"] == {}:
                result.append(self.internal_nodes[node_id])
        return tuple(result)

    def topological_sort(self) -> list[Node]:
        in_degree = {}
        for node_id in self.node_edge_mapping:
            in_degree[node_id] = len(self.node_edge_mapping[node_id]["in"])

        queue = deque([nid for nid, deg in in_degree.items() if deg == 0])
        result: list[Node] = []

        while queue:
            node_id = queue.popleft()
            result.append(self.internal_nodes[node_id])

            for edge_id in self.node_edge_mapping[node_id]["out"]:
                edge: Edge = self.internal_edges[edge_id]
                neighbor_id = edge.tail
                in_degree[neighbor_id] -= 1
                if in_degree[neighbor_id] == 0:
                    queue.append(neighbor_id)

        if len(result) != len(self.node_edge_mapping):
            raise ValueError("Cannot topologically sort graph with cycles")

        return result

    async def find_path(
        self,
        start: Any,
        end: Any,
        check_conditions: bool = False,
    ) -> list[Edge] | None:
        start_id = ID.get_id(start)
        end_id = ID.get_id(end)

        if start_id not in self.internal_nodes:
            raise RelationError(f"Start node {start_id} not found in graph")
        if end_id not in self.internal_nodes:
            raise RelationError(f"End node {end_id} not found in graph")

        if start_id == end_id:
            return []

        queue: deque = deque([start_id])
        parent: dict = {}  # node_id -> (parent_node_id, edge_id)
        visited = {start_id}

        while queue:
            current_id = queue.popleft()

            for edge_id in self.node_edge_mapping[current_id]["out"]:
                edge: Edge = self.internal_edges[edge_id]
                neighbor_id = edge.tail

                if neighbor_id not in visited:
                    if check_conditions and not await edge.check_condition():
                        continue
                    visited.add(neighbor_id)
                    parent[neighbor_id] = (current_id, edge_id)
                    queue.append(neighbor_id)

                    if neighbor_id == end_id:
                        path = []
                        node_id = end_id
                        while node_id in parent:
                            parent_id, eid = parent[node_id]
                            path.append(self.internal_edges[eid])
                            node_id = parent_id
                        return list(reversed(path))

        return None

    @_graph_synchronized
    def replace_node(self, old: Any, new_node: "Node") -> "Node":
        old_id = ID.get_id(old)
        if old_id not in self.internal_nodes:
            raise RelationError(f"Node {old_id} not found in graph")

        new_id = new_node.id
        if new_id in self.internal_nodes:
            raise RelationError(f"Replacement node {new_id} already in graph")

        self.internal_nodes[new_id] = new_node
        self.node_edge_mapping[new_id] = {"in": {}, "out": {}}

        mapping = self.node_edge_mapping[old_id]

        for edge_id, head_id in list(mapping["in"].items()):
            edge = self.internal_edges[edge_id]
            edge.tail = new_id
            self.node_edge_mapping[new_id]["in"][edge_id] = head_id
            self.node_edge_mapping[head_id]["out"][edge_id] = new_id
            self._invalidate_adjacency(head_id)

        for edge_id, tail_id in list(mapping["out"].items()):
            edge = self.internal_edges[edge_id]
            edge.head = new_id
            self.node_edge_mapping[new_id]["out"][edge_id] = tail_id
            self.node_edge_mapping[tail_id]["in"][edge_id] = new_id
            self._invalidate_adjacency(tail_id)

        self._invalidate_adjacency(old_id, new_id)
        self.node_edge_mapping.pop(old_id)
        return self.internal_nodes.pop(old_id)

    @_graph_synchronized
    def splice_after(self, anchor: Any, new_node: "Node") -> list[Edge]:
        anchor_id = ID.get_id(anchor)
        if anchor_id not in self.internal_nodes:
            raise RelationError(f"Node {anchor_id} not found in graph")

        new_id = new_node.id
        if new_id in self.internal_nodes:
            raise RelationError(f"Node {new_id} already in graph")

        self.internal_nodes[new_id] = new_node
        self.node_edge_mapping[new_id] = {"in": {}, "out": {}}

        out_edges = list(self.node_edge_mapping[anchor_id]["out"].items())

        new_edges: list[Edge] = []
        for edge_id, tail_id in out_edges:
            old_edge = self.internal_edges[edge_id]
            extra_properties = {
                k: v for k, v in old_edge.properties.items() if k not in {"condition", "label"}
            }

            replacement = Edge(
                head=new_id,
                tail=tail_id,
                condition=old_edge.condition,
                label=old_edge.label,
                **extra_properties,
            )
            self.internal_edges[replacement.id] = replacement
            self.node_edge_mapping[new_id]["out"][replacement.id] = tail_id
            self.node_edge_mapping[tail_id]["in"][replacement.id] = new_id

            self.node_edge_mapping[tail_id]["in"].pop(edge_id)
            self.node_edge_mapping[anchor_id]["out"].pop(edge_id)
            self.internal_edges.pop(edge_id)
            self._invalidate_adjacency(tail_id)

            new_edges.append(replacement)

        link = Edge(head=anchor_id, tail=new_id)
        self.internal_edges[link.id] = link
        self.node_edge_mapping[anchor_id]["out"][link.id] = new_id
        self.node_edge_mapping[new_id]["in"][link.id] = anchor_id

        new_edges.insert(0, link)
        self._invalidate_adjacency(anchor_id, new_id)
        return new_edges

    def __contains__(self, item: object) -> bool:
        """Whether a node or an edge of this graph is `item`, its id or the text of its id."""
        try:
            _id = ID.get_id(item)
        except ValueError:
            return False
        return _id in self.internal_nodes or _id in self.internal_edges


# File: lionagi/protocols/graph/graph.py
