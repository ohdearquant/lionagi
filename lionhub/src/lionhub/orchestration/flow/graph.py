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
``deadline_seconds``, and the file may name its ``output`` node. :func:`check_graph_commands`
matches each command node to the host's approval (H3). This release runs agent and command
nodes, and refuses a flow node at submit (H13).

``flow.submit`` and ``li o flow --graph`` both call these functions, so one file gets one
answer on both paths.
"""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import os
import shlex
import stat
from dataclasses import dataclass, replace
from graphlib import TopologicalSorter
from heapq import heappop, heappush
from pathlib import Path
from typing import Any

from lionhub.orchestration.json_file import read_json_file

__all__ = (
    "COMMAND_ASSIGNEE",
    "GRAPH_COPY_FILENAME",
    "GRAPH_SOURCES_DIRNAME",
    "MAX_GRAPH_BYTES",
    "MAX_GRAPH_NODES",
    "FlowGraphError",
    "GraphNode",
    "GraphSource",
    "check_graph",
    "check_graph_commands",
    "check_graph_models",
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
_V2_BUILT_KINDS = frozenset({"agent", "command"})
# The keys a command node's ``command`` object holds (H3).
_COMMAND_KEYS = ("argv", "deadline_seconds")
_MAX_COMMAND_DEADLINE_SECONDS = 3600
# The assignee a command node's plan entry names; no profile or worker stands behind it.
COMMAND_ASSIGNEE = "command"
_V2_RECORD_KEYS = frozenset({"version", "sources"})
_HEX = frozenset("0123456789abcdef")


class FlowGraphError(ValueError):
    """A written graph is refused. ``rule`` names the rule it broke."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule


@dataclass(frozen=True)
class GraphNode:
    """One node of a written graph.

    ``kind`` is ``agent`` or ``command``. A command node holds ``argv`` and
    ``deadline_seconds``, and its ``agent`` and ``prompt`` are empty.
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
    record :func:`check_graph_commands` made of each command node's approval.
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

    def record(self) -> dict[str, Any]:
        """The ``graph`` field a run's checkpoint config carries.

        A version 2 run names each source it copied into its directory (Amendment 6 H9);
        this release reads one source per run, the graph file itself.
        """
        entry = {"sha256": self.sha256, "path": self.path, "resolved": self.resolved}
        if self.version == 2:
            return {"version": 2, "sources": [entry]}
        return entry

    def node_settings(self) -> list[dict[str, str]]:
        """Each node's :meth:`GraphNode.settings`, in the order :meth:`plan` gives the nodes."""
        by_id = {node.id: node for node in self.nodes}
        return [by_id[node_id].settings() for node_id in self.plan()[1]]

    def node_commands(self) -> list[dict[str, Any] | None]:
        """Each command node's approval record, and None for an agent node, in plan order."""
        return [self.commands.get(node_id) for node_id in self.plan()[1]]

    def plan(self) -> tuple[list[dict[str, Any]], list[str], list[list[int]]]:
        """The graph as a flow's plan: assignment fields, agent ids and dependency positions.

        Emit the earliest node in file order whose dependencies have been emitted. Each
        node's ``needs`` name those plan positions in declaration order, with repeats kept once.
        """
        dependencies = TopologicalSorter({node.id: node.needs for node in self.nodes})
        dependencies.prepare()
        file_position = {node.id: i for i, node in enumerate(self.nodes)}
        ready: list[int] = []
        plan_position: dict[str, int] = {}
        fields: list[dict[str, Any]] = []
        dep_indices: list[list[int]] = []
        while dependencies.is_active():
            for node_id in dependencies.get_ready():
                heappush(ready, file_position[node_id])
            node = self.nodes[heappop(ready)]
            plan_position[node.id] = len(fields)
            if node.kind == "command":
                fields.append(
                    {
                        "task": shlex.join(node.argv),
                        "assignee": COMMAND_ASSIGNEE,
                        "exit_criteria": None,
                    }
                )
            else:
                fields.append(
                    {
                        "task": node.prompt,
                        "assignee": node.agent,
                        "exit_criteria": node.exit_criteria,
                    }
                )
            dep_indices.append(list(dict.fromkeys(plan_position[need] for need in node.needs)))
            dependencies.done(node.id)
        return fields, list(plan_position), dep_indices


def _label(path: str) -> str:
    return f"graph {path!r}"


def _node_name(node: dict[str, Any], index: int) -> str:
    node_id = node.get("id")
    if isinstance(node_id, str) and node_id:
        return f"node {node_id!r}"
    return f"node at position {index}"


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
    return _agent_node(raw, name, where)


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
    return output, tuple(_v2_node(raw, index, where) for index, raw in enumerate(raw_nodes))


def load_graph(
    path: Any, *, given_path: str | None = None, resolved: str | None = None
) -> GraphSource:
    """Read the graph at *path* once and check its shape.

    *given_path* and *resolved*, when a run reads a copy written for it at submit, name the
    file the caller gave and where it resolved, so the run records those rather than the
    copy's own path.
    """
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
    return source


def _cycle(nodes: tuple[GraphNode, ...]) -> list[str] | None:
    """The ids on one cycle, in order, or None when the graph has none."""
    needs = {node.id: node.needs for node in nodes}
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

    A version 2 file also gets Amendment 6 H10 groups 4 to 6: its ``output`` must name a
    node, and each agent node's profile and settings are checked (:func:`_check_agent_node`).
    Its command nodes are checked by :func:`check_graph_commands`.
    A profile resolves from *cwd*, the directory the run starts in, as ``agent.submit``'s
    does; ``None`` is this process's working directory.
    """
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
    if len(nodes) > MAX_GRAPH_NODES:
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
    cycle = _cycle(nodes)
    if cycle is not None:
        raise FlowGraphError("cycle", f"{where} has a cycle: {' -> '.join(cycle)}")
    if source.output is not None and source.output not in seen:
        raise FlowGraphError(
            "output", f"{where}: 'output' is {source.output!r}, which names no node"
        )
    profile_cwd = None if cwd is None else Path(cwd).expanduser()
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


def _check_agent_node(node: GraphNode, profile: Any, where: str) -> None:
    """Refuse an agent node of a version 2 file under Amendment 6 H10 group 6.

    A profile that declares ``read_roots`` or ``read_only`` is refused here, where building
    its worker would refuse it later (H6). The node's own ``model`` must parse, its ``effort``
    must be a level lionagi knows and its ``workload`` a class lionagi knows, and when the
    node sets its own model each must be one that model's provider takes. A node that sets
    no model is not checked against one, since the run's worker routing, a pack or the
    profile then chooses it; the node's record shows what its worker sent. A node may lower
    its profile's workload and may not raise a profile whose workload is light, since light
    also sets that worker's sandbox.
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
    ):
        if declared:
            raise FlowGraphError(
                "contained-profile",
                f"{where}: {name} names agent {node.agent!r}, whose profile declares {field}, "
                "which a flow's worker cannot hold",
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
    # The codex and agy builders read light as a sandbox too, so a node that raised a light
    # profile would widen that profile's sandbox. Separating the two is #5423.
    if node.workload not in (None, "light") and getattr(profile, "workload", None) == "light":
        raise FlowGraphError(
            "workload-widens",
            f"{where}: {name} sets workload {node.workload!r}, and agent {node.agent!r} names a "
            "profile whose workload is light, which also sets that worker's sandbox; a node may "
            "lower a profile's workload, never raise it",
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
    every launch uses. A graph without a command node is returned unchanged.
    """
    commands = [node for node in source.nodes if node.kind == "command"]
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
    records: dict[str, dict[str, Any]] = {}
    for node in commands:
        assert node.deadline_seconds is not None  # set for every command node by the loader
        try:
            records[node.id] = approve_command(node.argv, node.deadline_seconds, entries)
        except CommandApprovalError as exc:
            raise FlowGraphError(exc.rule, f"{where}: node {node.id!r}: {exc}") from None
    return replace(source, commands=records)


def check_graph_models(source: GraphSource, *, cwd: str | os.PathLike | None) -> GraphSource:
    """Refuse a version 2 graph whose node names a model its account is known not to serve.

    The last of Amendment 6 H10 group 6, run after :func:`check_graph`. Only a model the node
    itself names is asked about, as :func:`_check_agent_node` checks effort and workload only
    against it: a node that names none runs on what the run's worker routing, a pack or its
    profile chooses when the worker is built, and its entry records that it was not checked. A
    model served through a provider's CLI is asked of that CLI for the account the node's
    profile names (``lionhub.providers.model_availability.check_model_availability``), once
    per model, account and node workload. ``unavailable`` is refused; any other answer is
    returned in the source's ``availability`` under the node's id, so the run records it (H7).
    A model served over an API has no account list and gets no entry. A file without
    ``version`` is returned unchanged.
    """
    if source.version != 2:
        return source
    from lionagi.ln.concurrency import run_async

    # The two submit points are synchronous, and the MCP one runs inside the server's loop.
    return replace(source, availability=run_async(_model_answers(source, cwd)))


async def _model_answers(
    source: GraphSource, cwd: str | os.PathLike | None
) -> dict[str, dict[str, str]]:
    from lionagi._errors import ConfigurationError
    from lionhub.orchestration.spawn import load_agent_profile

    where = _label(source.path)
    profile_cwd = None if cwd is None else Path(cwd).expanduser()
    asked: dict[tuple[Any, ...], Any] = {}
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
        key = (model, account, codex_home, node.workload)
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
    return await check_model_availability(
        provider,
        built.model_name,
        env=env,
        profile={
            **requested,
            # check_graph has refused a read_only profile, so the probe runs as a writer.
            "deny_read": tuple(profile.deny_read),
            "workload": workload or profile.workload,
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
    ``sources/<sha256>.json``. The file is created exclusively. A copy already there holding
    the same bytes (the same run directory written twice) is kept; any other file there is
    refused.
    """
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
    copied, and the copy read is ``sources/<sha256>.json``; the copy must still be a version
    2 file. The original file is never read, so an edit to it changes nothing.
    """
    if isinstance(record, dict) and "version" in record:
        if (
            set(record) != _V2_RECORD_KEYS
            or type(record["version"]) is not int
            or record["version"] != 2
            or not isinstance(record["sources"], list)
            or len(record["sources"]) != 1
        ):
            raise FlowGraphError("record", "the checkpoint's graph record is malformed")
        source = _load_recorded_copy(record["sources"][0], run_state_dir, version=2)
        if source.version != 2:
            raise FlowGraphError("record", "the run's graph copy is not a version 2 graph")
        return source
    return _load_recorded_copy(record, run_state_dir, version=None)


def _load_recorded_copy(
    record: Any, run_state_dir: str | os.PathLike, *, version: int | None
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
        source = load_graph(str(copy), given_path=given, resolved=resolved)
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
