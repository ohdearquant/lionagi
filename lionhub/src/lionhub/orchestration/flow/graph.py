# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A written graph of agent legs that a flow runs with no planner (ADR-0069 Amendment 4).

The file is UTF-8 JSON with one top-level key, ``nodes``: a list of objects with ``id``,
``agent``, ``prompt``, ``needs`` and, optionally, ``exit_criteria``. :func:`load_graph`
reads it once under ADR-0048 Amendment 1 H2 and checks its shape; :func:`check_graph`
applies the refusals of G3 that need no running flow; :func:`write_graph_copy` writes the
accepted bytes into a run's own directory, which is the only copy a run reads.

A file whose top level holds ``"version": 2`` is read under ADR-0069 Amendment 6 instead:
each node names its kind (``agent``, ``command`` or ``flow``), an agent node may set its own
``model``, ``effort`` and ``workload``, a command node names an ``argv`` and a
``deadline_seconds``, a flow node names another version 2 file to run once or once per item,
and the file may name its ``output`` node. :func:`check_graph_commands` matches each command
node to the host's approval (H3). A flow node's files are read with the file that names them,
and :meth:`GraphSource.expand` gives the expanded plan the run executes (H4).
:func:`check_graph_seeds` lists each directory a flow node names as its ``seed`` (H6). A flow
node's ``remediate`` runs its file as a check and, while the check rejects, a repair file and
the check again, at most ``max_attempts`` times (H5).

``flow.submit`` and ``li o flow --graph`` both call these functions, so one file gets one
answer on both paths.
"""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import os
import re
import shlex
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from graphlib import TopologicalSorter
from heapq import heappop, heappush
from pathlib import Path
from typing import Any

from lionhub.orchestration.json_file import read_json_file

__all__ = (
    "COMMAND_ASSIGNEE",
    "FLOW_ASSIGNEE",
    "GRAPH_COPY_FILENAME",
    "GRAPH_SOURCES_DIRNAME",
    "LOOP_ASSIGNEE",
    "MAX_GRAPH_BYTES",
    "MAX_GRAPH_NODES",
    "SELECTOR_ASSIGNEE",
    "SINGLE_RUN_ITEM",
    "FlowGraphError",
    "GraphItem",
    "GraphNode",
    "GraphRepair",
    "GraphSource",
    "PlannedNode",
    "check_graph",
    "check_graph_commands",
    "check_graph_models",
    "check_graph_seeds",
    "graph_flag_refusal",
    "load_graph",
    "load_graph_record",
    "write_graph_copy",
)

MAX_GRAPH_BYTES = 256 * 1024
# The planner path truncates a plan at this many assignments; a written graph is refused
# above it instead, since truncating a graph would drop nodes others may need.
MAX_GRAPH_NODES = 200
GRAPH_COPY_FILENAME = "graph.json"
# A version 2 run keeps each source it read here, named by the source's sha256 (H9).
GRAPH_SOURCES_DIRNAME = "sources"

_NODE_KEYS = frozenset({"id", "agent", "prompt", "needs", "exit_criteria"})
_REQUIRED_NODE_KEYS = ("id", "agent", "prompt", "needs")
_NODE_SETTING_KEYS = ("model", "effort", "workload")
_RECORD_KEYS = frozenset({"sha256", "path", "resolved"})

_V2_TOP_KEYS = frozenset({"version", "nodes", "output"})
_V2_KINDS = ("agent", "command", "flow")
_V2_COMMON_KEYS = frozenset({"id", "needs"})
# The keys each kind of node holds besides its kind key (ADR-0069 Amendment 6 H1-H6).
_V2_KIND_KEYS = {
    "agent": frozenset({"prompt", "exit_criteria", *_NODE_SETTING_KEYS}),
    "command": frozenset(),
    "flow": frozenset({"inputs", "items", "seed", "remediate"}),
}
_V2_KIND_NAMES = {"agent": "an agent node", "command": "a command node", "flow": "a flow node"}
# The kinds this release runs; a node of any other kind is refused at submit (H13).
_V2_BUILT_KINDS = frozenset({"agent", "command", "flow"})
# The keys of a flow node's ``remediate`` (H5), and the exit status that rejects when it
# names none.
_REMEDIATE_KEYS = frozenset({"flow", "max_attempts", "reject_exit_codes"})
_DEFAULT_REJECT_EXIT_CODES = (1,)
# The host setting that bounds a seed's bytes times the item workspaces it seeds (H6).
MAX_SEED_TOTAL_BYTES_KEY = "max_seed_total_bytes"
DEFAULT_MAX_SEED_TOTAL_BYTES = 8 * 1024**3
_ITEM_KEYS = frozenset({"id", "needs", "inputs"})
# A version 2 id is one segment of a qualified id, and a qualified id names directories of
# the run, so an id is held to this set: letters, digits, '_', '.' and '-', starting with a
# letter, a digit or '_' (so never '.' or '..'), at most 64 characters.
_ID_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
# A flow node's child files (Amendment 6 H4, H10 group 3).
MAX_FLOW_NESTING = 8
MAX_GRAPH_FILES = 200
MAX_GRAPH_FILES_BYTES = 4 * 1024 * 1024
# The item id of a flow node's single run, one with no items (H4).
SINGLE_RUN_ITEM = "_"
# The assignee a flow node's plan entry names: the scope controller that gathers its items.
FLOW_ASSIGNEE = "flow"
# The keys a command node's ``command`` object holds (H3).
_COMMAND_KEYS = ("argv", "deadline_seconds")
_MAX_COMMAND_DEADLINE_SECONDS = 3600
# The assignee a command node's plan entry names; no profile or worker stands behind it.
COMMAND_ASSIGNEE = "command"
# The assignees a repaired item's selectors and loop node name; no profile or worker stands
# behind either (H5).
SELECTOR_ASSIGNEE = "select"
LOOP_ASSIGNEE = "loop"
# The last id segment of a repaired item's loop node, which sits directly below the item.
_LOOP_NODE = "loop"
_V2_RECORD_KEYS = frozenset({"version", "sources"})
_HEX = frozenset("0123456789abcdef")


class FlowGraphError(ValueError):
    """A written graph is refused. ``rule`` names the rule it broke."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule


@dataclass(frozen=True)
class GraphItem:
    """One item of a flow node: its id, the ids of the items it waits for, and its inputs."""

    id: str
    needs: tuple[str, ...]
    inputs: dict[str, Any]


@dataclass(frozen=True)
class GraphRepair:
    """A flow node's ``remediate`` (H5): the absolute path of the file each repair runs, how
    many repairs one item may start, and the exit statuses of the check's output command
    that reject rather than fail."""

    flow: str
    max_attempts: int
    reject_exit_codes: tuple[int, ...] = _DEFAULT_REJECT_EXIT_CODES


@dataclass(frozen=True)
class GraphNode:
    """One node of a written graph.

    ``kind`` is ``agent``, ``command`` or ``flow``. A command node holds ``argv`` and
    ``deadline_seconds``, and its ``agent`` and ``prompt`` are empty. A flow node holds
    ``flow``, the absolute path of the file it runs, and either ``inputs`` for one run or
    ``items`` for one run per item; with neither it runs once with empty inputs. Its
    ``seed``, when it names one, is the absolute path of the directory copied into each of
    its item workspaces. Its ``remediate``, when it names one, makes each run a bounded
    repair loop: ``flow`` runs as the check and, while the check rejects, the repair file
    runs and the check again, at most ``max_attempts`` times (H5).
    """

    id: str
    agent: str
    prompt: str
    needs: tuple[str, ...]
    exit_criteria: str | None = None
    model: str | None = None
    effort: str | None = None
    workload: str | None = None
    kind: str = "agent"
    argv: tuple[str, ...] = ()
    deadline_seconds: int | None = None
    flow: str | None = None
    inputs: dict[str, Any] | None = None
    items: tuple[GraphItem, ...] | None = None
    seed: str | None = None
    remediate: GraphRepair | None = None

    def files(self) -> tuple[str, ...]:
        """The files a flow node runs: its own, then its repair file when that is another."""
        if self.flow is None:
            return ()
        if self.remediate is None:
            return (self.flow,)
        return tuple(dict.fromkeys((self.flow, self.remediate.flow)))

    def runs(self) -> tuple[GraphItem, ...]:
        """A flow node's runs: its items, or one run with id ``_`` and its inputs (H4)."""
        if self.items is not None:
            return self.items
        return (GraphItem(SINGLE_RUN_ITEM, (), dict(self.inputs or {})),)

    def settings(self) -> dict[str, str]:
        """The ``model``, ``effort`` and ``workload`` the node sets itself, and no others."""
        return {
            key: value for key in _NODE_SETTING_KEYS if (value := getattr(self, key)) is not None
        }


@dataclass(frozen=True)
class GraphSource:
    """The accepted bytes of a graph file, where they came from, and the nodes read from them.

    ``version`` is 2 for a file that declares it and None for a file without one, and
    ``output`` is the id a version 2 file names as its result, or None; it is checked here
    and first read by a flow node, which takes that node's result from the file it invokes
    (Amendment 6 H4), so a run of the file itself does not read it. ``availability``
    holds, by node id, what :func:`check_graph_models` was told about the model a node
    names, or that a node naming none was not checked. ``commands`` holds, by node id, the
    record :func:`check_graph_commands` made of each command node's approval, and ``seeds``
    the listing :func:`check_graph_seeds` took of each flow node's seed. ``children`` holds,
    by the path a flow node names, the file that node runs, read when this one was.
    """

    path: str
    resolved: str
    data: bytes
    sha256: str
    nodes: tuple[GraphNode, ...]
    version: int | None = None
    output: str | None = None
    availability: dict[str, dict[str, str]] = dataclasses.field(default_factory=dict, compare=False)
    commands: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict, compare=False)
    seeds: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict, compare=False)
    children: dict[str, GraphSource] = dataclasses.field(default_factory=dict, compare=False)

    def all_sources(self) -> Iterator[GraphSource]:
        """This file, then each file a flow node runs, each once by the path it is named by."""
        seen: set[str] = set()
        queue = [self]
        while queue:
            source = queue.pop(0)
            if source.path in seen:
                continue
            seen.add(source.path)
            yield source
            queue.extend(source.children.values())

    def record(self) -> dict[str, Any]:
        """The ``graph`` field a run's checkpoint config carries.

        A version 2 run names each source it copied into its directory (Amendment 6 H9): the
        graph file first, then each file a flow node runs, by the path it was named by.
        """
        if self.version == 2:
            return {"version": 2, "sources": [_source_entry(s) for s in self.all_sources()]}
        return _source_entry(self)

    def expand(self) -> tuple[PlannedNode, ...]:
        """The plan a run executes, every flow node expanded (Amendment 6 H4, H9).

        A node of this file keeps its id. A node of a file a flow node runs is named
        ``<flow node id>/<item id>/<its id>``, the item id being ``_`` for a single run, so
        every expanded node has one id, stable across runs of the same files. A node waits,
        as all-success prerequisites, for the nodes it names, whose results it receives, and,
        when it names none, for what its scope waits for: the flow node's own needs (its
        scope's, when it has none) and the output node of each item its item needs, whose
        results it does not receive. A flow node becomes its scope controller, planned after
        every node of its items, and :func:`plan` orders the nodes as the file does wherever
        their prerequisites allow.
        """
        planned: list[PlannedNode] = []
        _expand_into(self, prefix="", parent=None, inputs=None, scope_waits=(), out=planned)
        return _ordered(planned)

    def node_settings(self) -> list[dict[str, str]]:
        """Each node's :meth:`GraphNode.settings`, in the order :meth:`plan` gives the nodes."""
        return [planned.node.settings() for planned in self.expand()]

    def node_commands(self) -> list[dict[str, Any] | None]:
        """Each command node's approval record, and None for any other node, in plan order."""
        return [
            planned.source.commands.get(planned.node.id) if planned.node.kind == "command" else None
            for planned in self.expand()
        ]

    def node_availability(self) -> list[dict[str, str] | None]:
        """What :func:`check_graph_models` recorded for each node, or None, in plan order."""
        return [
            planned.source.availability.get(planned.node.id)
            if planned.node.kind == "agent"
            else None
            for planned in self.expand()
        ]

    def node_entries(self) -> list[dict[str, Any] | None]:
        """Each node's expansion record for its plan entry, in plan order, or None for every
        node of a graph with no flow node, whose plan is the file's own."""
        planned = self.expand()
        if not any(p.node.kind == "flow" for p in planned):
            return [None] * len(planned)
        return [p.entry() for p in planned]

    def plan(self) -> tuple[list[dict[str, Any]], list[str], list[list[int]]]:
        """The graph as a flow's plan: assignment fields, agent ids and dependency positions.

        Emit the earliest node in :meth:`expand` order whose dependencies have been emitted;
        for a file without flow nodes that is file order. Each node's dependencies name
        those plan positions: the nodes it names in declaration order, with repeats kept
        once, then what it waits for without receiving.
        """
        plan_position: dict[str, int] = {}
        fields: list[dict[str, Any]] = []
        dep_indices: list[list[int]] = []
        for planned in self.expand():
            plan_position[planned.id] = len(fields)
            node = planned.node
            if node.kind == "command":
                task, assignee, exit_criteria = shlex.join(node.argv), COMMAND_ASSIGNEE, None
            elif node.kind == "flow":
                runs = len(node.runs())
                task, assignee, exit_criteria = (
                    f"run {node.flow} ({runs} run(s))",
                    FLOW_ASSIGNEE,
                    None,
                )
            elif node.kind == "select":
                check = (planned.extra or {})["selector"]["check"]
                task = f"start {planned.identity['phase']} when {check} rejects"
                assignee, exit_criteria = SELECTOR_ASSIGNEE, None
            elif node.kind == "loop":
                attempts = (planned.extra or {})["loop"]["max_attempts"]
                task = f"report the repair loop of {planned.scope} ({attempts} attempt(s))"
                assignee, exit_criteria = LOOP_ASSIGNEE, None
            else:
                task, assignee, exit_criteria = node.prompt, node.agent, node.exit_criteria
            fields.append({"task": task, "assignee": assignee, "exit_criteria": exit_criteria})
            dep_indices.append(
                list(dict.fromkeys(plan_position[d] for d in (*planned.receives, *planned.after)))
            )
        return fields, list(plan_position), dep_indices


@dataclass(frozen=True)
class PlannedNode:
    """One node of a run's expanded plan (ADR-0069 Amendment 6 H4, H9).

    ``id`` is the node's qualified id and ``scope`` the qualified prefix of the scope it
    runs in (empty for the graph file's own nodes). ``identity`` is the node's stable
    identity: the scope holding the flow node that runs it, that flow node's id, the item
    id, the phase of a repaired item (``G<k>`` or ``R<k>``, else none) and its id in its
    file (none for a selector or a loop node). ``receives`` are
    the nodes it names, whose results it receives, and ``after`` the nodes it only waits
    for. ``inputs`` are its scope's inputs. A flow node's ``controller`` holds what its
    controller reports on: the file it runs, what the flow node waits for, and each item's
    needs, nodes and output node. ``extra`` holds what a node of a repaired item adds to
    its entry (H5): ``verdict`` on a check's output command, ``repair`` on a repair's
    nodes, ``selector`` on a selector and ``loop`` on the item's loop node.
    """

    id: str
    node: GraphNode
    source: GraphSource
    scope: str
    identity: dict[str, Any]
    receives: tuple[str, ...]
    after: tuple[str, ...]
    inputs: dict[str, Any] | None = None
    controller: dict[str, Any] | None = None
    extra: dict[str, Any] | None = None

    def entry(self) -> dict[str, Any]:
        """The record a run's plan entry carries for this node, which a resume replays."""
        # A controller receives no result; its needs are what it waits for.
        locals_by_qid = (
            {}
            if self.controller is not None
            else dict(zip(self.receives, dict.fromkeys(self.node.needs), strict=True))
        )
        entry: dict[str, Any] = {
            "identity": dict(self.identity),
            "scope": self.scope,
            "receives": locals_by_qid,
            "inputs": self.inputs,
        }
        if self.controller is not None:
            entry["controller"] = self.controller
        if self.extra:
            entry.update(self.extra)
        return entry


def _source_entry(source: GraphSource) -> dict[str, str]:
    return {"sha256": source.sha256, "path": source.path, "resolved": source.resolved}


def _qualified_id(prefix: str, local_id: str) -> str:
    """The qualified id of the node *local_id* in the scope whose prefix is *prefix*."""
    return f"{prefix}/{local_id}" if prefix else local_id


def _expand_into(
    source: GraphSource,
    *,
    prefix: str,
    parent: dict[str, Any] | None,
    inputs: dict[str, Any] | None,
    scope_waits: tuple[str, ...],
    out: list[PlannedNode],
    scope: str | None = None,
    phase: str | None = None,
    extra: dict[str, dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Append *source*'s nodes, named below *prefix*, to *out*; return their qualified ids
    by local id. *scope_waits* is what the scope's entry nodes wait for. A phase of a
    repaired item (H5) passes the item's *scope*, whose workspace its nodes share, its
    *phase*, and the *extra* entry fields of its file's nodes by local id."""
    qids = {node.id: _qualified_id(prefix, node.id) for node in source.nodes}
    workspace = prefix if scope is None else scope
    identity_base = parent or {"parent_scope": None, "flow_node": None, "item": None}
    for node in source.nodes:
        identity = {**identity_base, "phase": phase, "local_id": node.id}
        receives = tuple(dict.fromkeys(qids[need] for need in node.needs))
        waits = receives or scope_waits
        if node.kind != "flow":
            out.append(
                PlannedNode(
                    id=qids[node.id],
                    node=node,
                    source=source,
                    scope=workspace,
                    identity=identity,
                    receives=receives,
                    after=() if receives else scope_waits,
                    inputs=inputs,
                    extra=(extra or {}).get(node.id),
                )
            )
            continue
        child = source.children[node.flow]
        flow_qid = qids[node.id]
        assert child.output is not None  # a file a flow node runs declares its output (H1)
        # An item that needs a repaired item waits for its loop node, which completes only
        # when the loop did (H4, H5).
        outputs = {
            item.id: (
                f"{flow_qid}/{item.id}/{_LOOP_NODE}"
                if node.remediate is not None
                else _qualified_id(f"{flow_qid}/{item.id}", child.output)
            )
            for item in node.runs()
        }
        items: dict[str, dict[str, Any]] = {}
        for item in node.runs():
            item_prefix = f"{flow_qid}/{item.id}"
            # A scope names pairs of flow node and item (H6). A flow node of a phase runs
            # once per phase, so its items' scopes name the phase with the flow node.
            item_scope = (
                item_prefix if phase is None else f"{workspace}/{phase}.{node.id}/{item.id}"
            )
            item_waits = tuple(dict.fromkeys((*waits, *(outputs[n] for n in item.needs))))
            item_parent = {"parent_scope": prefix, "flow_node": node.id, "item": item.id}
            record: dict[str, Any] = {
                "scope": item_scope,
                "needs": list(item.needs),
                "waits": list(item_waits),
            }
            if node.remediate is not None:
                record.update(
                    _expand_loop(
                        node,
                        source,
                        item=item,
                        item_prefix=item_prefix,
                        item_scope=item_scope,
                        parent=item_parent,
                        item_waits=item_waits,
                        out=out,
                    )
                )
            else:
                child_qids = _expand_into(
                    child,
                    prefix=item_prefix,
                    parent=item_parent,
                    inputs=dict(item.inputs),
                    scope_waits=item_waits,
                    out=out,
                    scope=item_scope,
                )
                record.update(nodes=list(child_qids.values()), output=outputs[item.id])
            items[item.id] = record
        item_nodes = [qid for item in items.values() for qid in item["nodes"]]
        controller: dict[str, Any] = {"flow": node.flow, "waits": list(waits), "items": items}
        if node.id in source.seeds:
            from lionhub.orchestration.flow.workspace_files import seed_listing_record

            # The seed's path and the digest of the listing check_graph_seeds took, which the
            # run directory keeps: each item workspace is checked against that listing, and
            # the seed is never walked again (H6).
            controller["seed"] = seed_listing_record(source.seeds[node.id])
        out.append(
            PlannedNode(
                id=flow_qid,
                node=node,
                source=source,
                scope=workspace,
                identity=identity,
                receives=(),
                after=tuple(dict.fromkeys((*waits, *item_nodes))),
                inputs=inputs,
                controller=controller,
            )
        )
    return qids


def _expand_loop(
    node: GraphNode,
    source: GraphSource,
    *,
    item: GraphItem,
    item_prefix: str,
    item_scope: str,
    parent: dict[str, Any],
    item_waits: tuple[str, ...],
    out: list[PlannedNode],
) -> dict[str, Any]:
    """Append the repair loop of one item of the flow node *node* to *out* (H5), and return
    the item record's ``nodes``, ``output`` and ``loop``.

    The check G0 waits for what the item waits for. For k from 1 to N, the selector
    ``select-R<k>`` waits for G(k-1)'s output and rejects as ``not_selected`` when that
    check passed, so nothing after it runs; R<k> waits for the selector and G<k> for R<k>'s
    output. A phase's nodes are named ``<item>/<phase>/<id>`` and share the workspace of
    the item's scope *item_scope*. The selectors and the loop node sit directly below the
    item, where no node of a file can, since each of those sits below a phase segment, and
    no phase segment is a selector's or the loop node's id. The loop node waits for all of
    them on any outcome; it is the item's output, and what an item that needs this one
    waits for.
    """
    repair = node.remediate
    assert repair is not None and node.flow is not None
    check_file = source.children[node.flow]
    repair_file = source.children[repair.flow]
    assert check_file.output is not None and repair_file.output is not None
    attempts = repair.max_attempts
    codes = list(repair.reject_exit_codes)
    check_extra = {check_file.output: {"verdict": {"reject_exit_codes": codes}}}
    nodes: list[str] = []
    phases: list[dict[str, Any]] = []

    def run_phase(
        file: GraphSource,
        phase: str,
        waits: tuple[str, ...],
        inputs: dict[str, Any],
        extra: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        qids = _expand_into(
            file,
            prefix=f"{item_prefix}/{phase}",
            parent=parent,
            inputs=inputs,
            scope_waits=waits,
            out=out,
            scope=item_scope,
            phase=phase,
            extra=extra,
        )
        nodes.extend(qids.values())
        assert file.output is not None
        record = {"phase": phase, "nodes": list(qids.values()), "output": qids[file.output]}
        phases.append(record)
        return record

    check = run_phase(check_file, "G0", item_waits, dict(item.inputs), check_extra)
    for attempt in range(1, attempts + 1):
        selector = f"{item_prefix}/select-R{attempt}"
        out.append(
            PlannedNode(
                id=selector,
                node=GraphNode(
                    id=f"select-R{attempt}", agent="", prompt="", needs=(), kind="select"
                ),
                source=source,
                scope=item_scope,
                identity={**parent, "phase": f"R{attempt}", "local_id": None},
                receives=(),
                after=(check["output"],),
                extra={"selector": {"check": check["output"]}},
            )
        )
        nodes.append(selector)
        mark = {"attempt": attempt, "max_attempts": attempts, "check": check["output"]}
        repaired = run_phase(
            repair_file,
            f"R{attempt}",
            (selector,),
            {
                "item": dict(item.inputs),
                "attempt": attempt,
                "max_attempts": attempts,
                "check": None,
            },
            {each.id: {"repair": dict(mark)} for each in repair_file.nodes if each.kind != "flow"},
        )
        repaired.update(attempt=attempt, selector=selector)
        check = run_phase(
            check_file, f"G{attempt}", (repaired["output"],), dict(item.inputs), check_extra
        )
        check["attempt"] = attempt
    loop = f"{item_prefix}/{_LOOP_NODE}"
    out.append(
        PlannedNode(
            id=loop,
            node=GraphNode(id=_LOOP_NODE, agent="", prompt="", needs=(), kind="loop"),
            source=source,
            scope=item_scope,
            identity={**parent, "phase": None, "local_id": None},
            receives=(),
            after=tuple(dict.fromkeys((*item_waits, *nodes))),
            extra={
                "loop": {
                    "max_attempts": attempts,
                    "reject_exit_codes": codes,
                    "waits": list(item_waits),
                    "phases": phases,
                }
            },
        )
    )
    return {"nodes": [*nodes, loop], "output": loop, "loop": loop}


def _ordered(planned: list[PlannedNode]) -> tuple[PlannedNode, ...]:
    """*planned* in dependency order, the earliest in *planned* first wherever allowed."""
    rank = {p.id: i for i, p in enumerate(planned)}
    dependencies = TopologicalSorter({p.id: (*p.receives, *p.after) for p in planned})
    dependencies.prepare()
    ready: list[int] = []
    ordered: list[PlannedNode] = []
    while dependencies.is_active():
        for node_id in dependencies.get_ready():
            heappush(ready, rank[node_id])
        chosen = planned[heappop(ready)]
        ordered.append(chosen)
        dependencies.done(chosen.id)
    return tuple(ordered)


def _expanded_count(source: GraphSource) -> int:
    """How many nodes *source* expands to: each node once, and each flow node as its
    controller plus, for each of its runs, what :func:`_run_count` counts (H10 group 5)."""
    total = 0
    for node in source.nodes:
        total += 1
        if node.kind == "flow":
            total += len(node.runs()) * _run_count(node, source)
    return total


def _run_count(node: GraphNode, source: GraphSource) -> int:
    """How many nodes one run of the flow node *node* of *source* expands to: the nodes its
    file expands to, or, with ``remediate`` and N attempts, N + 1 checks, N repairs, N
    selectors and one loop node (H5, H10 group 5)."""
    assert node.flow is not None
    check = _expanded_count(source.children[node.flow])
    if node.remediate is None:
        return check
    attempts = node.remediate.max_attempts
    repair = _expanded_count(source.children[node.remediate.flow])
    return (attempts + 1) * check + attempts * repair + attempts + 1


def _label(path: str) -> str:
    return f"graph {path!r}"


def _node_name(node: dict[str, Any], index: int) -> str:
    node_id = node.get("id")
    if isinstance(node_id, str) and node_id:
        return f"node {node_id!r}"
    return f"node at position {index}"


def _refuse_confinement(raw: dict[str, Any], name: str, where: str) -> None:
    """Refuse a node that names ``confinement``.

    A worker is confined light when its agent profile's workload or its node's is light,
    and heavy otherwise, so a node narrows its worker's sandbox through ``workload`` and
    never widens the profile's.
    """
    if "confinement" in raw:
        raise FlowGraphError(
            "confinement",
            f"{where}: {name} sets 'confinement', which a node does not take: a worker is "
            "confined light when its agent profile's workload or the node's is light, and "
            "heavy otherwise",
        )


def _nodes_from(document: dict[str, Any], path: str) -> tuple[GraphNode, ...]:
    where = _label(path)
    extra = sorted(set(document) - {"nodes"})
    if extra:
        raise FlowGraphError(
            "schema", f"{where} has top-level key(s) a graph does not take: {', '.join(extra)}"
        )
    if "nodes" not in document:
        raise FlowGraphError("schema", f"{where} has no 'nodes' list")
    raw_nodes = document["nodes"]
    if not isinstance(raw_nodes, list):
        raise FlowGraphError("schema", f"{where}: 'nodes' must be a list")
    nodes: list[GraphNode] = []
    for index, raw in enumerate(raw_nodes):
        if not isinstance(raw, dict):
            raise FlowGraphError("schema", f"{where}: node at position {index} is not an object")
        name = _node_name(raw, index)
        _refuse_confinement(raw, name, where)
        unknown = sorted(set(raw) - _NODE_KEYS)
        if unknown:
            raise FlowGraphError(
                "schema", f"{where}: {name} has key(s) a node does not take: {', '.join(unknown)}"
            )
        nodes.append(_agent_node(raw, name, where))
    return tuple(nodes)


def _check_strings_and_needs(
    raw: dict[str, Any],
    name: str,
    where: str,
    *,
    required: tuple[str, ...],
    strings: tuple[str, ...],
) -> None:
    """Refuse a node missing one of *required*, or whose *strings* or ``needs`` are malformed."""
    missing = [key for key in required if key not in raw]
    if missing:
        raise FlowGraphError("schema", f"{where}: {name} has no {', '.join(missing)}")
    for key in strings:
        value = raw[key]
        if not isinstance(value, str) or not value.strip():
            raise FlowGraphError(
                "schema", f"{where}: {name} needs '{key}' to be a non-empty string"
            )
    needs = raw["needs"]
    if not isinstance(needs, list) or any(not isinstance(need, str) for need in needs):
        raise FlowGraphError("schema", f"{where}: {name} needs 'needs' to be a list of ids")


def _agent_node(raw: dict[str, Any], name: str, where: str) -> GraphNode:
    """The agent node *raw* holds, once its keys are known to be ones it may hold."""
    _check_strings_and_needs(
        raw, name, where, required=_REQUIRED_NODE_KEYS, strings=("id", "agent", "prompt")
    )
    needs = raw["needs"]
    exit_criteria = raw.get("exit_criteria")
    if exit_criteria is not None and not isinstance(exit_criteria, str):
        raise FlowGraphError(
            "schema", f"{where}: {name} needs 'exit_criteria' to be a string when given"
        )
    settings: dict[str, str] = {}
    for key in _NODE_SETTING_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        if not isinstance(value, str) or not value.strip():
            raise FlowGraphError(
                "schema", f"{where}: {name} needs '{key}' to be a non-empty string when given"
            )
        settings[key] = value
    return GraphNode(
        id=raw["id"],
        agent=raw["agent"],
        prompt=raw["prompt"],
        needs=tuple(needs),
        exit_criteria=exit_criteria,
        **settings,
    )


def _command_node(raw: dict[str, Any], name: str, where: str) -> GraphNode:
    """The command node *raw* holds, once its keys are known to be ones it may hold (H3)."""
    _check_strings_and_needs(raw, name, where, required=("id", "command", "needs"), strings=("id",))
    command = raw["command"]
    if not isinstance(command, dict):
        raise FlowGraphError(
            "schema",
            f"{where}: {name} needs 'command' to be an object with argv and deadline_seconds",
        )
    unknown = sorted(str(key) for key in command if key not in _COMMAND_KEYS)
    if unknown:
        raise FlowGraphError(
            "schema",
            f"{where}: {name} has key(s) a command does not take: {', '.join(unknown)}; a "
            "command has no shell, environment or working directory of its own",
        )
    argv = command.get("argv")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)
    ):
        raise FlowGraphError(
            "schema", f"{where}: {name} needs 'argv' to be a non-empty list of strings"
        )
    deadline = command.get("deadline_seconds")
    if type(deadline) is not int or not 1 <= deadline <= _MAX_COMMAND_DEADLINE_SECONDS:
        raise FlowGraphError(
            "command-deadline",
            f"{where}: {name} needs 'deadline_seconds' to be an integer from 1 to "
            f"{_MAX_COMMAND_DEADLINE_SECONDS}",
        )
    return GraphNode(
        id=raw["id"],
        agent="",
        prompt="",
        needs=tuple(raw["needs"]),
        kind="command",
        argv=tuple(argv),
        deadline_seconds=deadline,
    )


def _v2_node(raw: Any, index: int, where: str) -> GraphNode:
    """One node of a version 2 file: its kind, its keys, and then its fields (H1)."""
    if not isinstance(raw, dict):
        raise FlowGraphError("schema", f"{where}: node at position {index} is not an object")
    name = _node_name(raw, index)
    kinds = [kind for kind in _V2_KINDS if kind in raw]
    if len(kinds) != 1:
        held = " and ".join(repr(kind) for kind in kinds) if kinds else "none of them"
        raise FlowGraphError(
            "kind",
            f"{where}: {name} must hold exactly one of 'agent', 'command' or 'flow', "
            f"and holds {held}",
        )
    kind = kinds[0]
    _refuse_confinement(raw, name, where)
    foreign = sorted(set(raw) - _V2_COMMON_KEYS - {kind} - _V2_KIND_KEYS[kind])
    for key in foreign:
        owner = next((other for other in _V2_KINDS if key in _V2_KIND_KEYS[other]), None)
        if owner is not None:
            raise FlowGraphError(
                "other-kind-key",
                f"{where}: {name} is {_V2_KIND_NAMES[kind]} and holds {key!r}, which belongs "
                f"to {_V2_KIND_NAMES[owner]}",
            )
    if foreign:
        raise FlowGraphError(
            "schema", f"{where}: {name} has key(s) a node does not take: {', '.join(foreign)}"
        )
    if kind not in _V2_BUILT_KINDS:
        raise FlowGraphError(
            "not-built",
            f"{where}: {name} is {_V2_KIND_NAMES[kind]}, which this release does not run",
        )
    if kind == "command":
        return _command_node(raw, name, where)
    if kind == "flow":
        return _flow_node(raw, name, where)
    return _agent_node(raw, name, where)


def _flow_node(raw: dict[str, Any], name: str, where: str) -> GraphNode:
    """The flow node *raw* holds, once its keys are known to be ones it may hold (H4)."""
    _check_strings_and_needs(
        raw, name, where, required=("id", "flow", "needs"), strings=("id", "flow")
    )
    flow = raw["flow"]
    if not os.path.isabs(flow):
        raise FlowGraphError(
            "schema", f"{where}: {name} needs 'flow' to be the absolute path of a version 2 file"
        )
    if "inputs" in raw and "items" in raw:
        raise FlowGraphError(
            "schema",
            f"{where}: {name} holds both 'inputs' and 'items'; a flow node runs once with "
            "inputs or once per item",
        )
    inputs = raw.get("inputs")
    if "inputs" in raw and not isinstance(inputs, dict):
        raise FlowGraphError("inputs", f"{where}: {name} needs 'inputs' to be an object")
    items = _items(raw["items"], name, where) if "items" in raw else None
    seed = raw.get("seed")
    if "seed" in raw and (not isinstance(seed, str) or not os.path.isabs(seed)):
        raise FlowGraphError(
            "seed", f"{where}: {name} needs 'seed' to be the absolute path of a directory"
        )
    remediate = _remediate(raw["remediate"], name, where) if "remediate" in raw else None
    return GraphNode(
        id=raw["id"],
        agent="",
        prompt="",
        needs=tuple(raw["needs"]),
        kind="flow",
        flow=flow,
        inputs=inputs,
        items=items,
        seed=seed,
        remediate=remediate,
    )


def _remediate(raw: Any, name: str, where: str) -> GraphRepair:
    """A flow node's ``remediate``: its shape (H10 group 2), then ``max_attempts`` and
    ``reject_exit_codes`` (group 8)."""
    if not isinstance(raw, dict):
        raise FlowGraphError(
            "remediate",
            f"{where}: {name} needs 'remediate' to be an object with flow and max_attempts",
        )
    unknown = sorted(str(key) for key in raw if key not in _REMEDIATE_KEYS)
    if unknown:
        raise FlowGraphError(
            "remediate",
            f"{where}: {name}: 'remediate' has key(s) it does not take: {', '.join(unknown)}",
        )
    flow = raw.get("flow")
    if not isinstance(flow, str) or not os.path.isabs(flow):
        raise FlowGraphError(
            "remediate",
            f"{where}: {name} needs 'remediate.flow' to be the absolute path of a version 2 file",
        )
    attempts = raw.get("max_attempts")
    if type(attempts) is not int or attempts < 1:
        raise FlowGraphError(
            "repair-attempts",
            f"{where}: {name} needs 'remediate.max_attempts' to be a positive integer",
        )
    codes = raw.get("reject_exit_codes", list(_DEFAULT_REJECT_EXIT_CODES))
    if (
        not isinstance(codes, list)
        or not codes
        or not all(type(code) is int and 1 <= code <= 255 for code in codes)
    ):
        raise FlowGraphError(
            "repair-exit-codes",
            f"{where}: {name} needs 'remediate.reject_exit_codes' to be a non-empty list of "
            "integers from 1 to 255",
        )
    return GraphRepair(flow, attempts, tuple(dict.fromkeys(codes)))


_ID_RULE = (
    "must be letters, digits, '_', '.' or '-', start with a letter, a digit or '_' and be at "
    "most 64 characters, since it names a directory of the run"
)


def _items(raw_items: Any, name: str, where: str) -> tuple[GraphItem, ...]:
    """A flow node's ``items``: a list of objects with ``id``, ``needs`` and ``inputs``."""
    if not isinstance(raw_items, list):
        raise FlowGraphError("items", f"{where}: {name} needs 'items' to be a list of objects")
    items: list[GraphItem] = []
    for index, raw in enumerate(raw_items):
        at = f"{where}: {name}: the item at position {index}"
        if not isinstance(raw, dict):
            raise FlowGraphError("items", f"{at} is not an object")
        unknown = sorted(str(key) for key in raw if key not in _ITEM_KEYS)
        if unknown:
            raise FlowGraphError(
                "items", f"{at} has key(s) an item does not take: {', '.join(unknown)}"
            )
        item_id = raw.get("id")
        if not isinstance(item_id, str) or not _ID_SEGMENT.fullmatch(item_id):
            raise FlowGraphError("unsafe-id", f"{at}: its id {_ID_RULE}")
        needs = raw.get("needs")
        if not isinstance(needs, list) or any(not isinstance(need, str) for need in needs):
            raise FlowGraphError(
                "items", f"{where}: {name}: item {item_id!r} needs 'needs' to be a list of item ids"
            )
        inputs = raw.get("inputs", {})
        if not isinstance(inputs, dict):
            raise FlowGraphError(
                "inputs", f"{where}: {name}: item {item_id!r} needs 'inputs' to be an object"
            )
        items.append(GraphItem(item_id, tuple(needs), dict(inputs)))
    return tuple(items)


def _v2_from(document: dict[str, Any], path: str) -> tuple[str | None, tuple[GraphNode, ...]]:
    """The output id and the nodes of a file that declares ``version`` (Amendment 6 H1)."""
    where = _label(path)
    version = document["version"]
    if type(version) is not int or version != 2:
        raise FlowGraphError(
            "version",
            f"{where} declares version {version!r}; a graph declares the integer 2 or no version",
        )
    extra = sorted(set(document) - _V2_TOP_KEYS)
    if extra:
        raise FlowGraphError(
            "schema",
            f"{where} has top-level key(s) a version 2 graph does not take: {', '.join(extra)}",
        )
    if "nodes" not in document:
        raise FlowGraphError("schema", f"{where} has no 'nodes' list")
    raw_nodes = document["nodes"]
    if not isinstance(raw_nodes, list):
        raise FlowGraphError("schema", f"{where}: 'nodes' must be a list")
    output = document.get("output")
    if "output" in document and (not isinstance(output, str) or not output.strip()):
        raise FlowGraphError("output", f"{where}: 'output' must be the id of one node")
    nodes = tuple(_v2_node(raw, index, where) for index, raw in enumerate(raw_nodes))
    for index, node in enumerate(nodes):
        if not _ID_SEGMENT.fullmatch(node.id):
            raise FlowGraphError(
                "unsafe-id",
                f"{where}: the id {node.id!r} of the node at position {index} {_ID_RULE}",
            )
    return output, nodes


def load_graph(
    path: Any, *, given_path: str | None = None, resolved: str | None = None
) -> GraphSource:
    """Read the graph at *path* once and check its shape.

    *given_path* and *resolved*, when a run reads a copy written for it at submit, name the
    file the caller gave and where it resolved, so the run records those rather than the
    copy's own path. A version 2 file's flow nodes have their files read here too, each
    under the same rules and each once, into the source's ``children`` (Amendment 6 H4, H10
    group 3).
    """
    return _load_graph(path, given_path=given_path, resolved=resolved, reader=_read_child)


def _read_child(flow: str) -> GraphSource:
    """The file a flow node names, read as given; its own children are read by the caller."""
    return _load_graph(flow, given_path=flow, resolved=None, reader=None)


def _load_graph(
    path: Any,
    *,
    given_path: str | None,
    resolved: str | None,
    reader: Callable[[str], GraphSource] | None,
) -> GraphSource:
    """Read one graph file; with *reader*, also every file its flow nodes run."""
    read = read_json_file(path, label="graph", max_bytes=MAX_GRAPH_BYTES, error=FlowGraphError)
    label = given_path or read.path
    version: int | None = None
    output: str | None = None
    if "version" in read.document:
        output, nodes = _v2_from(read.document, label)
        version = 2
    else:
        nodes = _nodes_from(read.document, label)
    source = GraphSource(
        path=read.path,
        resolved=read.resolved_path,
        data=read.data,
        sha256=read.sha256,
        nodes=nodes,
        version=version,
        output=output,
    )
    if given_path is not None or resolved is not None:
        source = replace(
            source,
            path=given_path if given_path is not None else source.path,
            resolved=resolved if resolved is not None else source.resolved,
        )
    if source.version == 2 and reader is not None:
        source = _with_children(
            source,
            reader,
            stack=[source.resolved],
            files={source.resolved: len(source.data)},
            loaded={},
        )
    return source


def _height(source: GraphSource) -> int:
    """How many levels of flow nodes run below *source*."""
    return max((1 + _height(child) for child in source.children.values()), default=0)


def _with_children(
    source: GraphSource,
    reader: Callable[[str], GraphSource],
    *,
    stack: list[str],
    files: dict[str, int],
    loaded: dict[str, GraphSource],
) -> GraphSource:
    """*source* with the file of each of its flow nodes read through *reader* (H10 group 3).

    *stack* holds the resolved paths of the files above *source* and its own, so a file
    that includes itself, directly or through another, is refused; *files* counts every
    distinct file read and its bytes; *loaded* holds each file already read with its own
    children, by the path that named it, so a file two flow nodes name is read once.
    """
    where = _label(source.path)
    children: dict[str, GraphSource] = {}
    for node_id, flow in ((each.id, path) for each in source.nodes for path in each.files()):
        if flow in children:
            continue
        name = f"node {node_id!r} runs {flow!r}"
        child = loaded.get(flow)
        if child is None:
            child = reader(flow)
        if child.resolved in stack:
            chain = " -> ".join([*stack, child.resolved])
            raise FlowGraphError(
                "include-cycle", f"{where}: {name}, which includes itself: {chain}"
            )
        if flow not in loaded:
            if child.version != 2:
                raise FlowGraphError(
                    "child-version", f"{where}: {name}, which does not declare version 2"
                )
            if child.output is None:
                raise FlowGraphError(
                    "child-output",
                    f"{where}: {name}, which names no 'output'; a file a flow node runs names "
                    "the node whose result is its result",
                )
            if child.resolved not in files:
                files[child.resolved] = len(child.data)
                if len(files) > MAX_GRAPH_FILES:
                    raise FlowGraphError(
                        "too-many-files",
                        f"{where}: {name}, and the graph would read more than {MAX_GRAPH_FILES} "
                        "files",
                    )
                total = sum(files.values())
                if total > MAX_GRAPH_FILES_BYTES:
                    raise FlowGraphError(
                        "files-too-large",
                        f"{where}: {name}, and the graph's files would hold {total} bytes, more "
                        f"than {MAX_GRAPH_FILES_BYTES}",
                    )
            if len(stack) > MAX_FLOW_NESTING:
                raise FlowGraphError(
                    "nesting",
                    f"{where}: {name} at depth {len(stack)}; flow nodes nest at most "
                    f"{MAX_FLOW_NESTING} deep",
                )
            child = _with_children(
                child, reader, stack=[*stack, child.resolved], files=files, loaded=loaded
            )
            loaded[flow] = child
        if len(stack) + _height(child) > MAX_FLOW_NESTING:
            raise FlowGraphError(
                "nesting",
                f"{where}: {name}, which nests {_height(child)} more level(s) at depth "
                f"{len(stack)}; flow nodes nest at most {MAX_FLOW_NESTING} deep",
            )
        children[flow] = child
    return replace(source, children=children)


def _cycle(needs: dict[str, tuple[str, ...]]) -> list[str] | None:
    """The ids on one cycle of *needs*, in order, or None when it has none."""
    state: dict[str, int] = {}  # 1 = on the current path, 2 = finished
    for start in needs:
        if state.get(start):
            continue
        path: list[str] = []
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node_id, next_index = stack.pop()
            if next_index == 0:
                state[node_id] = 1
                path.append(node_id)
            successors = needs[node_id]
            if next_index < len(successors):
                stack.append((node_id, next_index + 1))
                successor = successors[next_index]
                seen = state.get(successor)
                if seen == 1:
                    return [*path[path.index(successor) :], successor]
                if not seen:
                    stack.append((successor, 0))
            else:
                state[node_id] = 2
                path.pop()
    return None


def check_graph(source: GraphSource, *, cwd: str | os.PathLike | None, max_ops: int = 0) -> None:
    """Refuse a graph under ADR-0069 Amendment 4 G3 rules 1 to 8.

    A version 2 file also gets Amendment 6 H10 groups 4 to 6, and so does each file its flow
    nodes run: its ``output`` must name a node, each flow node's items must name each other
    without a repeat, a self need or a cycle, every node of a file a flow node runs must be
    its output node or one that node depends on, and each agent node's profile and settings
    are checked (:func:`_check_agent_node`). The graph may expand to at most
    :data:`MAX_GRAPH_NODES` nodes and to no more than *max_ops*, every item and scope
    controller counted, and the refusal shows the multiplication. Its command nodes are
    checked by :func:`check_graph_commands`.
    A profile resolves from *cwd*, the directory the run starts in, as ``agent.submit``'s
    does; ``None`` is this process's working directory.
    """
    profile_cwd = None if cwd is None else Path(cwd).expanduser()
    if source.version != 2:
        _check_file(source, profile_cwd, max_ops=max_ops, invoked=False)
        return
    for index, each in enumerate(source.all_sources()):
        _check_file(each, profile_cwd, max_ops=0, invoked=index > 0)
    _check_expanded_size(source, max_ops)


def _check_expanded_size(source: GraphSource, max_ops: int) -> None:
    """Refuse a version 2 graph that expands past :data:`MAX_GRAPH_NODES` or *max_ops*."""
    total = _expanded_count(source)
    if total <= MAX_GRAPH_NODES and not (max_ops > 0 and total > max_ops):
        return
    terms: list[str] = []
    plain = sum(1 for node in source.nodes if node.kind != "flow")
    if plain:
        terms.append(f"{plain} node(s)")
    for node in source.nodes:
        if node.kind != "flow":
            continue
        check = _expanded_count(source.children[node.flow])
        each = f"{check} node(s) of {node.flow!r}"
        if node.remediate is not None:
            attempts = node.remediate.max_attempts
            repair = _expanded_count(source.children[node.remediate.flow])
            each = (
                f"(({attempts} + 1) * {each} + {attempts} * {repair} node(s) of "
                f"{node.remediate.flow!r} + {attempts} selector(s) + 1 loop node)"
            )
        terms.append(f"flow node {node.id!r}: 1 controller + {len(node.runs())} run(s) * {each}")
    shown = " + ".join(terms)
    where = _label(source.path)
    if total > MAX_GRAPH_NODES:
        raise FlowGraphError(
            "too-many-nodes",
            f"{where} expands to {total} nodes ({shown}); a graph may have at most "
            f"{MAX_GRAPH_NODES}, and a written graph is never truncated",
        )
    raise FlowGraphError(
        "max-ops", f"{where} expands to {total} nodes ({shown}), more than --max-ops {max_ops}"
    )


def _check_file(
    source: GraphSource, profile_cwd: Path | None, *, max_ops: int, invoked: bool
) -> None:
    """The G3 rules and H10 groups 4 and 6 for one file; *invoked* for a file a flow node
    runs, whose every node must be its output node or one that node depends on (H1)."""
    from lionagi.libs.path_safety import validate_path_component
    from lionhub.orchestration.spawn import (
        AgentProfileNotFoundError,
        AmbiguousProfileNameError,
        load_agent_profile,
    )

    where = _label(source.path)
    nodes = source.nodes
    if not nodes:
        raise FlowGraphError("empty", f"{where} has an empty 'nodes' list")
    if source.version != 2 and len(nodes) > MAX_GRAPH_NODES:
        raise FlowGraphError(
            "too-many-nodes",
            f"{where} has {len(nodes)} nodes; a graph may have at most {MAX_GRAPH_NODES}, "
            "and a written graph is never truncated",
        )
    if max_ops > 0 and len(nodes) > max_ops:
        raise FlowGraphError(
            "max-ops", f"{where} has {len(nodes)} nodes, more than --max-ops {max_ops}"
        )
    seen: set[str] = set()
    for node in nodes:
        if node.id in seen:
            raise FlowGraphError("repeated-id", f"{where}: node id {node.id!r} is repeated")
        seen.add(node.id)
    for index, node in enumerate(nodes):
        try:
            validate_path_component(node.id, label="id")
        except ValueError:
            raise FlowGraphError(
                "unsafe-id",
                f"{where}: the id of the node at position {index} is not a safe path "
                "component, and each id names that node's artifact directory",
            ) from None
    for node in nodes:
        for need in node.needs:
            if need == node.id:
                raise FlowGraphError("self-need", f"{where}: node {node.id!r} needs itself")
            if need not in seen:
                raise FlowGraphError(
                    "unknown-need",
                    f"{where}: node {node.id!r} needs {need!r}, which names no node",
                )
    cycle = _cycle({node.id: node.needs for node in nodes})
    if cycle is not None:
        raise FlowGraphError("cycle", f"{where} has a cycle: {' -> '.join(cycle)}")
    if source.output is not None and source.output not in seen:
        raise FlowGraphError(
            "output", f"{where}: 'output' is {source.output!r}, which names no node"
        )
    for node in nodes:
        if node.kind == "flow":
            _check_items(node, where)
            _check_repair(node, source, where)
    if invoked and source.output is not None:
        by_id = {node.id: node for node in nodes}
        reached = {source.output}
        pending = [source.output]
        while pending:
            for need in by_id[pending.pop()].needs:
                if need not in reached:
                    reached.add(need)
                    pending.append(need)
        stray = [node.id for node in nodes if node.id not in reached]
        if stray:
            raise FlowGraphError(
                "unreached",
                f"{where}: node(s) {', '.join(repr(i) for i in stray)} are neither its output "
                f"node {source.output!r} nor needed by it, so they would still run after the "
                "flow node takes its result",
            )
    for node in nodes:
        if node.kind != "agent":
            continue
        try:
            profile = load_agent_profile(node.agent, cwd=profile_cwd)
        except (AgentProfileNotFoundError, AmbiguousProfileNameError, ValueError) as exc:
            raise FlowGraphError(
                "unknown-agent",
                f"{where}: node {node.id!r} names agent {node.agent!r}, which resolves to no "
                f"profile: {exc}",
            ) from None
        if source.version == 2:
            _check_agent_node(node, profile, where)


def _check_items(node: GraphNode, where: str) -> None:
    """Refuse a flow node whose items repeat an id or need themselves, an unknown item or
    each other in a cycle (H10 group 4)."""
    items = node.items or ()
    ids: set[str] = set()
    for item in items:
        if item.id in ids:
            raise FlowGraphError(
                "repeated-id", f"{where}: node {node.id!r}: item id {item.id!r} is repeated"
            )
        ids.add(item.id)
    for item in items:
        for need in item.needs:
            if need == item.id:
                raise FlowGraphError(
                    "self-need", f"{where}: node {node.id!r}: item {item.id!r} needs itself"
                )
            if need not in ids:
                raise FlowGraphError(
                    "unknown-need",
                    f"{where}: node {node.id!r}: item {item.id!r} needs {need!r}, which names "
                    "no item",
                )
    cycle = _cycle({item.id: item.needs for item in items})
    if cycle is not None:
        raise FlowGraphError(
            "cycle", f"{where}: node {node.id!r}: its items have a cycle: {' -> '.join(cycle)}"
        )


def _check_repair(node: GraphNode, source: GraphSource, where: str) -> None:
    """Refuse a flow node whose ``remediate`` checks a file whose output node is not a
    command node, whose exit status is the verdict (H10 group 8). An output that names no
    node is refused by that file's own check (group 4)."""
    if node.remediate is None or node.flow is None:
        return
    checked = source.children[node.flow]
    output = next((each for each in checked.nodes if each.id == checked.output), None)
    if output is None or output.kind == "command":
        return
    raise FlowGraphError(
        "repair-check-output",
        f"{where}: node {node.id!r} repairs {node.flow!r}, whose output node {output.id!r} is "
        f"{_V2_KIND_NAMES[output.kind]}; the file a repair loop checks names a command node as "
        "its output, whose exit status is the verdict",
    )


def _check_agent_node(node: GraphNode, profile: Any, where: str) -> None:
    """Refuse an agent node of a version 2 file under Amendment 6 H10 group 6.

    A profile that declares ``read_roots``, ``read_only`` or ``no_access`` is refused here, where building
    its worker would refuse it later (H6). The node's own ``model`` must parse, its ``effort``
    must be a level lionagi knows and its ``workload`` a class lionagi knows, and when the
    node sets its own model each must be one that model's provider takes. A node that sets
    no model is not checked against one, since the run's worker routing, a pack or the
    profile then chooses it; the node's record shows what its worker sent. A node's workload
    sets only the admission class its worker counts against, so a node may raise or lower
    it: the worker's sandbox is the class the profile declares.
    """
    from lionagi.service.connections.registry import EndpointRegistry
    from lionagi.service.providers import EFFORT_LEVELS, normalize_effort
    from lionhub.providers._subagent_admission import WORKLOADS
    from lionhub.providers.model_spec import (
        CLI_PROVIDERS,
        PROVIDER_EFFORT_KWARG,
        PROVIDERS_EFFORT_VIA_MODEL_NAME,
        parse_model_spec,
    )

    name = f"node {node.id!r}"
    for field, declared in (
        ("read_roots", getattr(profile, "read_roots", None) is not None),
        ("read_only", bool(getattr(profile, "read_only", False))),
        ("no_access", bool(getattr(profile, "no_access", False))),
    ):
        if declared:
            raise FlowGraphError(
                "contained-profile",
                f"{where}: {name} names agent {node.agent!r}, whose profile declares {field}, "
                "which a flow's worker cannot hold",
            )
    # A node works in its scope's workspace and writes its output directory outside it (H6),
    # so a worker that can write only its working directory cannot be a node. A codex worker
    # confined light is one: its builder refuses it every other writable root. It is confined
    # light when its workload is light or its profile's is: a node that raises a light
    # profile's workload moves only the admission class. When neither the node nor the
    # profile names a model, building the worker refuses it.
    worker_model = node.model or getattr(profile, "model", None)
    worker_workload = node.workload or getattr(profile, "workload", None)
    worker_raw = worker_model.split("/", 1)[0] if worker_model and "/" in worker_model else ""
    if (
        "light" in (worker_workload, getattr(profile, "workload", None))
        and worker_raw
        and EndpointRegistry.canonical_provider(worker_raw) == "codex"
    ):
        held = (
            "at workload light" if worker_workload == "light" else "confined light by its profile"
        )
        raise FlowGraphError(
            "cwd-only-worker",
            f"{where}: {name} names agent {node.agent!r}, whose worker ({worker_model!r} "
            f"{held}) can write only its working directory; a node works in its "
            "scope's workspace and writes its output directory outside it",
        )
    if node.model is not None:
        try:
            parse_model_spec(node.model)
        except ValueError as exc:
            raise FlowGraphError(
                "model", f"{where}: {name} sets model {node.model!r}, which is refused: {exc}"
            ) from None
    if node.effort is not None:
        if normalize_effort(node.effort) not in EFFORT_LEVELS:
            raise FlowGraphError(
                "effort",
                f"{where}: {name} sets effort {node.effort!r}, which is not one of "
                f"{', '.join(sorted(EFFORT_LEVELS))}",
            )
    if node.workload is not None and node.workload not in WORKLOADS:
        raise FlowGraphError(
            "workload",
            f"{where}: {name} sets workload {node.workload!r}, which is not one of "
            f"{', '.join(WORKLOADS)}",
        )
    # Without a model of the node's own, the run's worker routing, a pack (the packaged
    # default included) or the profile chooses one, so no model here is known to serve it.
    model = node.model
    if model is None or (node.effort is None and node.workload is None):
        return
    # A flow's worker sends an effort only to a provider with an effort setting or one that
    # reads it from the model name, and a workload only to one that starts an agent process
    # (lionhub.orchestration.spawn.build_imodel_from_spec); a slashless name is an API model.
    raw = model.split("/", 1)[0] if "/" in model else ""
    provider = EndpointRegistry.canonical_provider(raw) if raw else ""
    served = f"served by {provider!r}" if provider else "not named with a provider"
    if node.effort is not None and not (
        {raw, provider} & (set(PROVIDER_EFFORT_KWARG) | PROVIDERS_EFFORT_VIA_MODEL_NAME)
    ):
        raise FlowGraphError(
            "effort",
            f"{where}: {name} sets effort {node.effort!r}, and model {model!r} is {served}, "
            "which takes no effort",
        )
    if node.workload is not None and not ({raw, provider} & CLI_PROVIDERS):
        raise FlowGraphError(
            "workload",
            f"{where}: {name} sets workload {node.workload!r}, and model {model!r} is {served}, "
            "which starts no agent process and takes no workload",
        )


def check_graph_commands(source: GraphSource) -> GraphSource:
    """Approve each command node of a version 2 graph under Amendment 6 H10 group 7.

    Run after :func:`check_graph`, only when the graph holds a command node. The host must be
    able to build the Seatbelt policy a command runs under. The global settings file's
    ``flow_commands`` is read and every entry checked, a malformed one named by its index and
    field. Each node's argv must equal one entry's, its deadline must not exceed that entry's
    maximum, and its executable must resolve to a regular file. The returned source holds, in
    ``commands``, each node's approval record
    (:func:`lionhub.orchestration.flow.command.approve_command`), which the plan carries and
    every launch uses. The command nodes of every file a flow node runs are approved the same
    way, each file's records kept by its own node ids. A graph without a command node is
    returned unchanged.
    """
    commands = [
        node for each in source.all_sources() for node in each.nodes if node.kind == "command"
    ]
    if not commands:
        return source
    from lionhub.orchestration.flow.command import (
        CommandApprovalError,
        approve_command,
        read_flow_commands,
    )
    from lionhub.tools._seatbelt import seatbelt_available

    where = _label(source.path)
    if not seatbelt_available():
        raise FlowGraphError(
            "command-sandbox",
            f"{where}: node {commands[0].id!r} is a command node, and this host cannot build "
            "the Seatbelt policy a command runs under, which only macOS provides",
        )
    try:
        entries = read_flow_commands()
    except CommandApprovalError as exc:
        raise FlowGraphError(exc.rule, f"{where}: {exc}") from None
    approved: dict[str, dict[str, dict[str, Any]]] = {}
    for each in source.all_sources():
        records: dict[str, dict[str, Any]] = {}
        for node in each.nodes:
            if node.kind != "command":
                continue
            assert node.deadline_seconds is not None  # set for every command node by the loader
            try:
                records[node.id] = approve_command(node.argv, node.deadline_seconds, entries)
            except CommandApprovalError as exc:
                raise FlowGraphError(
                    exc.rule, f"{_label(each.path)}: node {node.id!r}: {exc}"
                ) from None
        approved[each.path] = records
    return _rebuild(source, lambda each: replace(each, commands=approved[each.path]))


def _rebuild(
    source: GraphSource,
    change: Callable[[GraphSource], GraphSource],
    memo: dict[str, GraphSource] | None = None,
) -> GraphSource:
    """*source* and every file below it passed through *change*, each file once."""
    memo = {} if memo is None else memo
    if source.path not in memo:
        children = {path: _rebuild(child, change, memo) for path, child in source.children.items()}
        memo[source.path] = change(replace(source, children=children))
    return memo[source.path]


def check_graph_seeds(source: GraphSource) -> GraphSource:
    """List each flow node's ``seed`` under Amendment 6 H10 group 10.

    Run after :func:`check_graph`. Each seed is walked without following a link and refused
    unless every entry is a directory or a regular file with one link; it may hold at most
    16,384 files and 1 GiB (:func:`lionhub.orchestration.flow.workspace_files.list_seed`).
    Its bytes times the number of item workspaces it seeds, every run of a file that holds
    its flow node counted, may not exceed ``max_seed_total_bytes`` in the global settings
    file (default 8 GiB), since a run removes no workspace; the refusal shows the
    multiplication. The returned source holds, in ``seeds``, each seeding node's listing,
    which every run of the graph, a resume included, keeps in its own directory under the
    digest its plan entry carries: every item workspace is checked against it, and the seed
    is not walked again. The flow nodes of every file a flow node runs are listed the same
    way. A graph without a seed is returned unchanged.
    """
    seeded = [
        (each, node)
        for each in source.all_sources()
        for node in each.nodes
        if node.seed is not None
    ]
    if not seeded:
        return source
    from lionhub.orchestration.flow.workspace_files import WorkspaceFileError, list_seed

    limit = _max_seed_total_bytes()
    walked: dict[str, dict[str, Any]] = {}
    listed: dict[str, dict[str, dict[str, Any]]] = {}
    for each, node in seeded:
        seed = node.seed
        assert seed is not None  # selected above
        if seed not in walked:
            try:
                walked[seed] = list_seed(seed)
            except WorkspaceFileError as exc:
                raise FlowGraphError(
                    exc.rule, f"{_label(each.path)}: node {node.id!r}: {exc}"
                ) from None
            except OSError as exc:
                raise FlowGraphError(
                    "seed",
                    f"{_label(each.path)}: node {node.id!r}: its seed {seed!r} cannot be read: "
                    f"{exc.strerror or exc}",
                ) from None
        listed.setdefault(each.path, {})[node.id] = walked[seed]
    workspaces: dict[tuple[str, str], int] = {}
    for planned in source.expand():
        if planned.controller is not None and planned.node.seed is not None:
            key = (planned.source.path, planned.node.id)
            workspaces[key] = workspaces.get(key, 0) + len(planned.node.runs())
    for (path, node_id), count in workspaces.items():
        listing = listed[path][node_id]
        size = listing["bytes"]
        if size * count > limit:
            raise FlowGraphError(
                "seed-total",
                f"{_label(path)}: node {node_id!r}: its seed {listing['path']!r} holds {size} "
                f"bytes and seeds {count} item workspace(s): {size} * {count} = "
                f"{size * count} bytes, more than {MAX_SEED_TOTAL_BYTES_KEY} {limit} of "
                f"{_settings_label()}; a run removes no workspace",
            )
    return _rebuild(source, lambda each: replace(each, seeds=listed.get(each.path, {})))


def _settings_label() -> str:
    from lionhub.orchestration.flow.command import settings_label

    return settings_label()


def _max_seed_total_bytes() -> int:
    """``max_seed_total_bytes`` from the global settings file, never a project file, or
    :data:`DEFAULT_MAX_SEED_TOTAL_BYTES` when it is not set; anything but a positive integer
    is refused naming the file."""
    import yaml

    from lionagi._errors import ConfigurationError
    from lionagi.settings import load_global_settings_layer

    where = _settings_label()
    try:
        document = load_global_settings_layer()
    except (OSError, ValueError, yaml.YAMLError, ConfigurationError) as exc:
        raise FlowGraphError(
            "seed-settings", f"the settings file {where} cannot be read: {exc}"
        ) from None
    if not isinstance(document, dict):
        raise FlowGraphError("seed-settings", f"the settings file {where} does not hold a mapping")
    value = document.get(MAX_SEED_TOTAL_BYTES_KEY, DEFAULT_MAX_SEED_TOTAL_BYTES)
    if type(value) is not int or value < 1:
        raise FlowGraphError(
            "seed-settings",
            f"{where}: {MAX_SEED_TOTAL_BYTES_KEY} must be a positive integer, not {value!r}",
        )
    return value


def check_graph_models(source: GraphSource, *, cwd: str | os.PathLike | None) -> GraphSource:
    """Refuse a version 2 graph whose node names a model its account is known not to serve.

    The last of Amendment 6 H10 group 6, run after :func:`check_graph`. Only a model the node
    itself names is asked about, as :func:`_check_agent_node` checks effort and workload only
    against it: a node that names none runs on what the run's worker routing, a pack or its
    profile chooses when the worker is built, and its entry records that it was not checked. A
    model served through a provider's CLI is asked of that CLI for the account the node's
    profile names (``lionhub.providers.model_availability.check_model_availability``), once
    per model, account, node workload and profile workload, the probe confined as the worker
    will be. ``unavailable`` is refused; any other answer is
    returned in the source's ``availability`` under the node's id, so the run records it (H7).
    A model served over an API has no account list and gets no entry. The agent nodes of
    every file a flow node runs are asked about the same way. A file without ``version`` is
    returned unchanged.
    """
    if source.version != 2:
        return source
    from lionagi.ln.concurrency import run_async

    asked: dict[tuple[Any, ...], Any] = {}
    by_path: dict[str, dict[str, dict[str, str]]] = {}
    for each in source.all_sources():
        # The two submit points are synchronous, and the MCP one runs inside the server's loop.
        by_path[each.path] = run_async(_model_answers(each, cwd, asked))
    return _rebuild(source, lambda each: replace(each, availability=by_path[each.path]))


async def _model_answers(
    source: GraphSource, cwd: str | os.PathLike | None, asked: dict[tuple[Any, ...], Any]
) -> dict[str, dict[str, str]]:
    from lionagi._errors import ConfigurationError
    from lionhub.orchestration.spawn import load_agent_profile

    where = _label(source.path)
    profile_cwd = None if cwd is None else Path(cwd).expanduser()
    answers: dict[str, dict[str, str]] = {}
    for node in source.nodes:
        if node.kind != "agent":
            continue
        model = node.model
        if model is None:
            answers[node.id] = {
                "availability": "not_checked",
                "reason": "the node names no model; the run's worker routing, a pack or its "
                "profile chooses one when the worker is built",
            }
            continue
        profile = load_agent_profile(node.agent, cwd=profile_cwd)
        account, codex_home = profile.account, profile.codex_home
        key = (model, account, codex_home, node.workload, profile.workload)
        if key not in asked:
            try:
                asked[key] = await _ask_model(model, profile, workload=node.workload)
            except ConfigurationError as exc:
                raise FlowGraphError(
                    "model",
                    f"{where}: node {node.id!r} uses model {model!r}, and its account cannot "
                    f"be asked whether it serves it: {exc}",
                ) from None
        answer = asked[key]
        if answer is None:
            continue
        if answer.availability == "unavailable":
            if account is not None:
                holder = f"account {account!r}"
            elif codex_home is not None:
                holder = f"the codex home {codex_home}"
            else:
                holder = "this machine's own sign-in"
            raise FlowGraphError(
                "model-unavailable",
                f"{where}: node {node.id!r} uses model {answer.model!r}, which {holder} does "
                f"not serve: {answer.reason}",
            )
        answers[node.id] = {
            "model": answer.model,
            "availability": answer.availability,
            "reason": answer.reason,
        }
    return answers


async def _ask_model(model: str, profile: Any, *, workload: str | None) -> Any:
    """The CLI's answer for *model* on the account *profile* names, or None for an API model.

    The model is built as a flow's worker builds it (no user config, and a codex account's
    environment), and asked about as ``li agent`` asks before its child starts.
    """
    from lionagi.service.connections.registry import EndpointRegistry
    from lionhub.agent.subscription_accounts import account_provider, resolve_leg_account
    from lionhub.orchestration.spawn import build_imodel_from_spec
    from lionhub.providers._subagent_admission import DEFAULT_WORKLOAD
    from lionhub.providers.model_availability import (
        _codex_check_request,
        check_model_availability,
    )
    from lionhub.providers.model_spec import CLI_PROVIDERS, parse_model_spec

    provider = parse_model_spec(model).model.partition("/")[0]
    if not ({provider, EndpointRegistry.canonical_provider(provider)} & CLI_PROVIDERS):
        return None
    account, codex_home = profile.account, profile.codex_home
    env = None
    if (account is not None or codex_home is not None) and account_provider(provider) == "codex":
        env = resolve_leg_account(provider, account=account, codex_home=codex_home).env
    built = build_imodel_from_spec(model, ignore_user_config=True, env=env)
    if account is not None:
        requested: dict[str, Any] = {"account": account}
    elif codex_home is not None:
        requested = {"codex_home": codex_home}
    else:
        requested = {}
    # The sandbox is light when the profile or the node says light; it is named only where
    # it differs from the workload, which confines the probe otherwise.
    asked_workload = workload or profile.workload
    confinement = "light" if "light" in (workload, profile.workload) else DEFAULT_WORKLOAD
    if confinement != (asked_workload or DEFAULT_WORKLOAD):
        requested["confinement"] = confinement
    return await check_model_availability(
        provider,
        built.model_name,
        env=env,
        profile={
            **requested,
            # check_graph has refused a read_only profile, so the probe runs as a writer.
            "deny_read": tuple(profile.deny_read),
            "workload": asked_workload,
            "yolo": profile.yolo,
            "bypass": False,
        },
        codex_request=_codex_check_request(built.endpoint.config.kwargs),
    )


# Flags a written graph cannot be combined with, each with the reason a refusal gives.
_GRAPH_FLAG_REFUSALS = (
    ("playbook", "-p/--playbook", "a playbook's prompt asks the planner for a plan"),
    ("file", "-f/--file", "a spec file's prompt asks the planner for a plan"),
    ("resume", "--resume", "a resume reads its graph from the checkpoint it replays"),
    (
        "with_synthesis",
        "--with-synthesis",
        "a graph's result is each node's output; write a node for a summary",
    ),
    ("bare", "--bare", "each node runs under the profile it names"),
)


def graph_flag_refusal(
    *,
    playbook: Any = None,
    file: Any = None,
    reactive: Any = None,
    resume: Any = None,
    with_synthesis: Any = False,
    bare: Any = False,
) -> str | None:
    """Why ``--graph`` cannot be combined with the other options given, or None."""
    given = {
        "playbook": playbook,
        "file": file,
        "resume": resume,
        "with_synthesis": with_synthesis,
        "bare": bare,
    }
    for key, flag, reason in _GRAPH_FLAG_REFUSALS:
        if given[key]:
            return f"--graph cannot be combined with {flag}: {reason}"
    if reactive is not None and reactive != "off":
        return (
            f"--graph cannot be combined with --reactive {reactive}: a written graph's "
            "topology is fixed at submit, so reactive growth is off"
        )
    return None


def _sources_dir(directory: str | os.PathLike, *, create: bool) -> Path:
    """The run's ``sources`` directory, refused unless it is a real directory, not a link."""
    sources = Path(directory) / GRAPH_SOURCES_DIRNAME
    if create:
        try:
            sources.mkdir(mode=0o700)
        except FileExistsError:
            pass
    try:
        info = os.lstat(sources)
    except FileNotFoundError:
        raise FlowGraphError("copy", f"the run has no sources directory {str(sources)!r}") from None
    if not stat.S_ISDIR(info.st_mode):
        raise FlowGraphError("copy", f"{str(sources)!r} is not a directory")
    return sources


def _copy_path(directory: str | os.PathLike, source: GraphSource, *, create: bool) -> Path:
    """Where a run keeps its copy of *source*: ``graph.json`` for a file without a version,
    and ``sources/<sha256>.json`` for a version 2 file (Amendment 6 H9)."""
    if source.version == 2:
        return _sources_dir(directory, create=create) / f"{source.sha256}.json"
    return Path(directory) / GRAPH_COPY_FILENAME


def write_graph_copy(directory: str | os.PathLike, source: GraphSource) -> Path:
    """Write *source*'s accepted bytes into the run directory *directory*, owner-only.

    A file without a version is copied to ``graph.json``, and a version 2 file to
    ``sources/<sha256>.json``, with every file its flow nodes run beside it. Each file is
    created exclusively. A copy already there holding the same bytes (the same run directory
    written twice, or one file two flow nodes run) is kept; any other file there is refused.
    Returns the graph file's copy.
    """
    target = _write_one_copy(directory, source)
    if source.version == 2:
        for each in source.all_sources():
            _write_one_copy(directory, each)
    return target


def _write_one_copy(directory: str | os.PathLike, source: GraphSource) -> Path:
    target = _copy_path(directory, source, create=True)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(target, flags, 0o600)
    except FileExistsError:
        existing = _read_copy_bytes(target)
        if existing is not None and hashlib.sha256(existing).hexdigest() == source.sha256:
            return target
        raise FlowGraphError(
            "copy", f"{target} already exists and does not hold this graph"
        ) from None
    try:
        view = memoryview(source.data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)
    return target


def _read_copy_bytes(path: Path) -> bytes | None:
    """The bytes of a graph copy, read without following a link, or None when unreadable."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ELOOP, errno.EMLINK, errno.EACCES):
            return None
        raise
    try:
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_GRAPH_BYTES:
            chunk = os.read(fd, MAX_GRAPH_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def load_graph_record(record: Any, run_state_dir: str | os.PathLike) -> GraphSource:
    """Check a checkpoint's ``graph`` field against the copy in the run's directory.

    The copy is read with the same loader a submit uses; its digest must equal the
    recorded one, so an edit after submit reaches no resume. The returned source names the
    path and resolved path the record names.

    A version 2 record (``{"version": 2, "sources": [...]}``) names each source the run
    copied, the graph file first, and the copy read is ``sources/<sha256>.json``; the copy
    must still be a version 2 file. Each file a flow node runs is read from the copy of the
    source recorded under the path that node names, checked against its sha256 in turn. The
    original files are never read, so an edit to one changes nothing.
    """
    if isinstance(record, dict) and "version" in record:
        if (
            set(record) != _V2_RECORD_KEYS
            or type(record["version"]) is not int
            or record["version"] != 2
            or not isinstance(record["sources"], list)
            or not record["sources"]
        ):
            raise FlowGraphError("record", "the checkpoint's graph record is malformed")
        recorded: dict[str, Any] = {}
        first = record["sources"][0]
        for entry in record["sources"][1:]:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("path"), str)
                or entry["path"] in recorded
                or (isinstance(first, dict) and entry["path"] == first.get("path"))
            ):
                # A run names each file once (``all_sources``), so a repeat is no record
                # a run wrote.
                raise FlowGraphError("record", "the checkpoint's graph record is malformed")
            recorded[entry["path"]] = entry

        def read_copy(flow: str) -> GraphSource:
            if flow not in recorded:
                raise FlowGraphError(
                    "record", f"the checkpoint's graph record names no copy of {flow!r}"
                )
            return _load_recorded_copy(recorded[flow], run_state_dir, version=2, reader=None)

        source = _load_recorded_copy(
            record["sources"][0], run_state_dir, version=2, reader=read_copy
        )
        if source.version != 2:
            raise FlowGraphError("record", "the run's graph copy is not a version 2 graph")
        return source
    return _load_recorded_copy(record, run_state_dir, version=None, reader=None)


def _load_recorded_copy(
    record: Any,
    run_state_dir: str | os.PathLike,
    *,
    version: int | None,
    reader: Callable[[str], GraphSource] | None,
) -> GraphSource:
    """Read the copy one source entry names and check it against the entry's sha256."""
    if not isinstance(record, dict) or set(record) != _RECORD_KEYS:
        raise FlowGraphError("record", "the checkpoint's graph record is malformed")
    digest, given, resolved = record["sha256"], record["path"], record["resolved"]
    if not (isinstance(digest, str) and len(digest) == 64 and set(digest) <= _HEX):
        raise FlowGraphError("record", "the checkpoint's graph record has no valid sha256")
    for value in (given, resolved):
        if not (isinstance(value, str) and value and Path(value).is_absolute()):
            raise FlowGraphError("record", "the checkpoint's graph record has no absolute path")
    if version == 2:
        copy = _sources_dir(run_state_dir, create=False) / f"{digest}.json"
    else:
        copy = Path(run_state_dir) / GRAPH_COPY_FILENAME
    try:
        source = _load_graph(str(copy), given_path=given, resolved=resolved, reader=reader)
    except FlowGraphError as exc:
        raise FlowGraphError(
            "copy", f"the run's graph copy {str(copy)!r} cannot be read: {exc}"
        ) from None
    if source.sha256 != digest:
        raise FlowGraphError(
            "digest",
            f"the run's graph copy {str(copy)!r} does not match the digest its checkpoint "
            "recorded; it changed after the run was submitted",
        )
    return source
