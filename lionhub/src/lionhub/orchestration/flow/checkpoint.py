# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Checkpoint persistence and resolution for cross-process flow resume."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lionagi._errors import LionError
from lionagi._paths import RUNS_ROOT
from lionagi.ln._json_dump import raise_if_non_finite
from lionagi.ln.concurrency import CapacityLimiter, run_sync
from lionhub.orchestration.flow.checkpoint_version import (
    CHECKPOINT_VERSION,
    GRAPH_V2_CHECKPOINT_VERSION,
    UnsupportedCheckpointVersionError,
    _check_recovery_fields,
    checkpoint_version_for,
    load_legacy_checkpoint_json,
)
from lionhub.orchestration.job import AmbiguousIdError
from lionhub.orchestration.runs import PERSISTENCE_DEGRADED_REASON_FIELD, RunDir

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None

__all__ = (
    "CHECKPOINT_VERSION",
    "CHILD_FLOWS_FILENAME",
    "FILES_SHA256_KEY",
    "ITEMS_KEY",
    "ITEM_EVENTS_KEY",
    "MANIFEST_REVISION_KEY",
    "RESPONSE_SHA256_KEY",
    "RUN_LEASE_FILENAME",
    "SCOPE_WORKSPACES_KEY",
    "CheckpointWriter",
    "FlowResumeError",
    "RunLeaseHeldError",
    "UnsupportedFlowCheckpointVersionError",
    "hold_run_lease",
    "load_checkpoint",
    "resolve_checkpoint_target",
    "write_child_flows",
)

# The lock file in a run directory whose flock is the run's execution lease.
RUN_LEASE_FILENAME = "run.lease"

# The checkpoint config key holding, by scope, each item workspace a written graph's run
# made or failed to make (ADR-0069 Amendment 6 H6).
SCOPE_WORKSPACES_KEY = "scope_workspaces"

# The checkpoint keys holding, for a run whose flow nodes have items, each item's manifest
# row by scope, the item events written so far, and the manifest's revision (ADR-0069
# Amendment 6 H8). A checkpoint of a run without items has none of them.
ITEMS_KEY = "items"
ITEM_EVENTS_KEY = "item_events"
MANIFEST_REVISION_KEY = "manifest_revision"
# The run directory's view of those rows, rewritten after each change.
CHILD_FLOWS_FILENAME = "child-flows.json"
# The op entry keys holding the digest of the op's artifact directory, taken when it
# completed, and of the response file the run wrote there once the graph ended.
FILES_SHA256_KEY = "files_sha256"
RESPONSE_SHA256_KEY = "response_sha256"
_CHILD_FLOWS_SCHEMA_VERSION = 1

# Every checkpoint read uses this limit with run_sync, including future
# coherent base and journal capture and decoding.
CHECKPOINT_READ_LIMIT = CapacityLimiter(2)


class FlowResumeError(LionError):
    """Raised when a checkpoint cannot be resolved, loaded, or safely resumed."""


class UnsupportedFlowCheckpointVersionError(FlowResumeError):
    """A checkpoint has a version this reader cannot safely resume."""


class RunLeaseHeldError(FlowResumeError):
    """Another process holds a run's execution lease, so this one may not run it."""


@contextlib.contextmanager
def hold_run_lease(state_root: Path) -> Iterator[None]:
    """Hold the execution lease of the run whose directory is *state_root*.

    The lease is an exclusive, non-blocking ``flock`` on :data:`RUN_LEASE_FILENAME` in
    that directory (ADR-0069 Amendment 6 H9), taken as an engine checkpoint takes its
    lock (``lionhub.orchestration.engines.checkpoint.StageCheckpoint._take_lock``). A
    second holder is refused with :class:`RunLeaseHeldError`. The lease is released when
    the block ends, and by the operating system when the holding process ends however it
    ends, so a run that crashed leaves nothing to clear before its resume. The descriptor
    is not inherited by a child process.
    """
    state_root.mkdir(parents=True, exist_ok=True)
    lock_path = state_root / RUN_LEASE_FILENAME
    try:
        # A link planted at the lock path is refused, never followed.
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise FlowResumeError(
            f"Cannot take the execution lease {lock_path}: {exc.strerror or type(exc).__name__}."
        ) from exc
    try:
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            else:  # pragma: no cover - Windows
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise RunLeaseHeldError(
                    f"Run {state_root.name!r} is running in another process, which holds its "
                    f"execution lease {lock_path}; a second run or resume of it is refused "
                    "until that process ends."
                ) from None
            raise FlowResumeError(
                f"Cannot take the execution lease {lock_path}: "
                f"{exc.strerror or type(exc).__name__}."
            ) from exc
        yield
    finally:
        os.close(fd)


def _fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass
class CheckpointWriter:
    """Serializes checkpoint writes so concurrent op completions never tear the file on disk.

    Every write serializes the FULL current state to a unique temp name and
    renames it into place, so a reader only ever sees a complete file; a lock
    held across serialize-write-rename keeps renames in acquisition order.
    """

    path: Path
    session_id: str
    prompt: str
    plan: list[dict]
    config: dict[str, Any]
    max_spawn: int | None = None
    flow_context: dict[str, Any] = field(default_factory=dict)
    ops: dict[str, dict[str, Any]] = field(default_factory=dict)
    spawned: list[dict] = field(default_factory=list)
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    item_events: list[dict[str, Any]] = field(default_factory=list)
    manifest_revision: int = 0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    _seq: int = field(default=0, repr=False, compare=False)
    _deadline: Any = field(default=None, init=False, repr=False, compare=False)
    _confirmed: bool = field(default=False, init=False, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """The writer's committed checkpoint, refused when its recovery fields are unsafe."""
        checkpoint = self._snapshot()
        _check_recovery_fields(checkpoint)
        return checkpoint

    def _snapshot(
        self,
        *,
        plan: list[dict] | None = None,
        ops: dict[str, dict[str, Any]] | None = None,
        spawned: list[dict] | None = None,
        flow_context: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        items: dict[str, dict[str, Any]] | None = None,
        item_events: list[dict[str, Any]] | None = None,
        manifest_revision: int | None = None,
    ) -> dict[str, Any]:
        """Assemble a checkpoint from the writer's committed state with each given part in
        place of the writer's own. Nothing here validates the result; :meth:`to_dict` and
        :meth:`_write_locked` each check the checkpoint they hand out or write."""
        config = self.config if config is None else config
        # A written graph's run is the only writer of version 4 (ADR-0069 Amendment 4 G4),
        # and a version 2 graph's of version 5 (Amendment 6 H9); the config's ``graph``
        # record is what a resume checks the run's copies against. A run without one writes
        # this module's CHECKPOINT_VERSION as it reads now, under either import path.
        version = checkpoint_version_for(config, plain=CHECKPOINT_VERSION)
        checkpoint = {
            "version": version,
            "session_id": self.session_id,
            "prompt": self.prompt,
            "plan": self.plan if plan is None else plan,
            "flow_context": self.flow_context if flow_context is None else flow_context,
            "ops": self.ops if ops is None else ops,
            "spawned": self.spawned if spawned is None else spawned,
            "config": config,
        }
        if self.max_spawn is not None:
            checkpoint["max_spawn"] = self.max_spawn
        # The item rows, their events and the manifest revision are written together.
        if items is not None:
            checkpoint[ITEMS_KEY] = items
            checkpoint[ITEM_EVENTS_KEY] = item_events
            checkpoint[MANIFEST_REVISION_KEY] = manifest_revision
        elif self.items or self.item_events:
            checkpoint[ITEMS_KEY] = self.items
            checkpoint[ITEM_EVENTS_KEY] = self.item_events
            checkpoint[MANIFEST_REVISION_KEY] = self.manifest_revision
        return checkpoint

    async def record(
        self,
        agent_id: str,
        *,
        status: str,
        response: Any,
        flow_context: dict[str, Any] | None = None,
        artifact_dir: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        artifacts_complete: bool = True,
        files_sha256: str | None = None,
    ) -> None:
        """Record one planned op's outcome and persist the whole checkpoint atomically.

        flow_context, when given, replaces the writer's snapshot of the
        shared context workspace — latest wins, since it accumulates rather
        than being per-op data. artifact_dir is the directory the op wrote its
        files to; a resume hands it to the op's downstream workers, and carries
        the entry over unchanged, so a resume of a resume still names the run
        that holds the files. A call that passes no artifact_dir keeps the one
        the op's earlier entry recorded, so re-recording an op never drops the
        name of the run that holds its files. The execution number, settings and inputs a
        :meth:`started` call wrote, and the group :meth:`record_group` wrote, stay on the entry.
        *artifacts*, when given, is what the op left in the run's artifact store, and
        *artifacts_complete* is False when a limit stopped its collection (ADR-0069
        Amendment 6 H6); both are written on the entry.

        *files_sha256* is the digest of the op's artifact directory, taken when the op
        completed in the run that ran it (:func:`~lionhub.orchestration.flow.workspace_files.artifact_dir_digest`);
        a resume compares it before a worker reads that directory. A call that passes none
        keeps the digest the entry holds and the response file's beside it, so an op an
        earlier run completed is never digested again.
        """
        async with self._lock:
            entry: dict[str, Any] = {"agent_id": agent_id, "status": status, "response": response}
            if artifacts is not None:
                entry["artifacts"] = list(artifacts)
                entry["artifacts_complete"] = artifacts_complete
            if files_sha256 is not None:
                entry[FILES_SHA256_KEY] = files_sha256
            prior = self.ops.get(agent_id)
            if isinstance(prior, dict):
                if artifact_dir is None:
                    artifact_dir = prior.get("artifact_dir")
                for key in ("execution", "settings", "group", "inputs"):
                    if key in prior:
                        entry[key] = prior[key]
                if files_sha256 is None:
                    for key in (FILES_SHA256_KEY, RESPONSE_SHA256_KEY):
                        if key in prior:
                            entry[key] = prior[key]
            if artifact_dir is not None:
                entry["artifact_dir"] = artifact_dir
            await self._write_locked(ops={**self.ops, agent_id: entry}, flow_context=flow_context)

    async def record_response_digests(self, digests: dict[str, str]) -> None:
        """Write each sha256 in *digests* on its op's entry as the digest of the response
        file the run wrote into that op's artifact directory once the graph ended, and persist
        the checkpoint. An entry that is not completed, or holds no digest of its directory, is
        left as it is.
        """
        async with self._lock:
            ops = dict(self.ops)
            for agent_id, digest in digests.items():
                entry = ops.get(agent_id)
                if (
                    isinstance(entry, dict)
                    and entry.get("status") == "completed"
                    and FILES_SHA256_KEY in entry
                ):
                    ops[agent_id] = {**entry, RESPONSE_SHA256_KEY: digest}
            await self._write_locked(ops=ops)

    async def record_spawned(
        self,
        node_id: str,
        *,
        status: str,
        response: Any,
        flow_context: dict[str, Any] | None = None,
        operation: str | None = None,
        assignee: str | None = None,
        instruction: str | None = None,
        parent_id: str | None = None,
        spawn_id: str | None = None,
        context: Any | None = None,
        emitter_workload: str | None = None,
        emitter_confinement: str | None = None,
        emitter_contains_user_settings: bool = False,
        profile_mcp_disabled: bool = False,
    ) -> None:
        """Record one reactively spawned node's outcome, keyed by its own node id.

        Kept out of the `ops` keyspace so a spawned child's branch name can't
        collide with and silently overwrite a planned `agent_id` entry.
        `operation`/`assignee`/`instruction`/`parent_id`/`spawn_id`
        (CHECKPOINT_VERSION 2) are what resume needs to rebuild the node into
        a fresh graph; `spawn_id` must accompany `assignee` (the finalize-time
        scan raises if one appears without the other) — a checkpoint
        predating this field set has entries with no `operation`, and resume
        refuses only those nodes, not the whole run. `context` is the node's
        `parameters["context"]` (e.g. a team round's `prior_team_messages`),
        distinct from `instruction` (generic boilerplate for a team round);
        `None` when there's no context payload. `emitter_workload` is the class of
        the worker that asked for a node naming no assignee, when that class is not
        the default; resume reads it to refuse re-running such a node at another.
        `emitter_confinement` is that worker's sandbox class, recorded when it differs
        from its workload, and read by resume the same way.
        `emitter_contains_user_settings` is recorded the same way, when that worker
        ran with no settings files read.
        """
        await self._save_spawn(
            {
                "node_id": node_id,
                "status": status,
                "response": response,
                "operation": operation,
                "assignee": assignee,
                "instruction": instruction,
                "parent_id": parent_id,
                "spawn_id": spawn_id,
                "context": context,
                "emitter_workload": emitter_workload,
                "emitter_confinement": emitter_confinement,
                "emitter_contains_user_settings": emitter_contains_user_settings,
                "profile_mcp_disabled": profile_mcp_disabled,
            },
            flow_context,
        )

    async def _save_spawn(
        self,
        entry: dict[str, Any],
        flow_context: dict[str, Any] | None,
        *,
        planned_ids: list[str] | None = None,
    ) -> None:
        """Publish a retry and its planned identities in the same snapshot."""
        async with self._lock:
            spawned = list(self.spawned)
            index = next(
                (i for i, row in enumerate(spawned) if row["node_id"] == entry["node_id"]),
                len(spawned),
            )
            prior = spawned[index] if index < len(spawned) else {}
            if prior:
                # A whole-row outcome update must not discard a previous routing restriction,
                # nor replace the retry's placement anchor with its logical emitter.
                for key in (
                    "parent_id",
                    "escalated_from",
                    "assignee",
                    "spawn_id",
                    "actions",
                    "emitter_workload",
                    "emitter_confinement",
                    "emitter_contains_user_settings",
                    "profile_mcp_disabled",
                ):
                    # An independent spawn has an explicit null parent. A partial
                    # outcome with no spawn ID can still acquire its first edge.
                    if prior.get(key) or (
                        key == "parent_id" and prior.get("spawn_id") and key in prior
                    ):
                        entry[key] = prior[key]
            if entry["status"] != "pending" and "emitter_contains_user_settings" not in prior:
                for key in (
                    "emitter_workload",
                    "emitter_confinement",
                    "emitter_contains_user_settings",
                    "profile_mcp_disabled",
                ):
                    if entry.get(key) is None or entry.get(key) is False:
                        entry.pop(key, None)
            spawned[index : index + 1] = [entry]
            plan = None
            if planned_ids is not None:
                plan = [
                    {**row, "node_id": node_id}
                    for row, node_id in zip(self.plan, planned_ids, strict=True)
                ]
            await self._write_locked(plan=plan, spawned=spawned, flow_context=flow_context)

    async def started(
        self,
        agent_id: str,
        *,
        settings: dict[str, Any] | None = None,
        inputs: dict[str, Any] | None = None,
    ) -> int:
        """Record that one planned op is starting and persist it before the op runs.

        The op's entry becomes ``started`` with an execution number one past the number
        its entry held, or 1 when it held none, so an op a resume finds started and not
        ended runs again under a new number (ADR-0069 Amendment 6 H9). *settings* is the
        model, effort and workload its worker resolved (H7). *inputs* are the inputs filled
        for a repair when it starts (H5); an entry that already holds inputs keeps them, so
        a repair run again receives the bytes its first start received. :meth:`record`
        writes the op's end over this entry and keeps all three. Returns the execution
        number.
        """
        async with self._lock:
            prior = self.ops.get(agent_id)
            execution = 1
            if isinstance(prior, dict) and type(prior.get("execution")) is int:
                execution = prior["execution"] + 1
            entry: dict[str, Any] = {
                "agent_id": agent_id,
                "status": "started",
                "response": None,
                "execution": execution,
            }
            if settings is not None:
                entry["settings"] = settings
            if isinstance(prior, dict) and isinstance(prior.get("inputs"), dict):
                entry["inputs"] = prior["inputs"]
            elif inputs is not None:
                entry["inputs"] = inputs
            await self._write_locked(ops={**self.ops, agent_id: entry})
            run = self._deadline
            if run is not None and agent_id in run.commands:
                run.unlaunched[run.commands[agent_id]] = (agent_id, execution, entry, prior)
            return execution

    async def record_group(self, agent_id: str, group: dict[str, Any]) -> None:
        """Record the process group of a command op that has started, and persist it.

        *group* is the group id, the leader's pid and the leader's start time (ADR-0069
        Amendment 6 H3); a resume that finds the op started and not ended ends that group only
        when a live process still has that pid and start time. The entry stays ``started``.
        """
        async with self._lock:
            prior = self.ops.get(agent_id)
            if not isinstance(prior, dict) or prior.get("status") != "started":
                raise RuntimeError(f"op {agent_id!r} is not started, so it has no group to record")
            await self._write_locked(ops={**self.ops, agent_id: {**prior, "group": dict(group)}})

    async def record_workspace(self, scope: str, record: dict[str, Any]) -> None:
        """Record what the first node of the item *scope* to start found when it made the
        item's workspace, and persist it before that node runs (ADR-0069 Amendment 6 H6).

        *record* is the workspace's record, or the failure every node of the item then ends
        with; it is kept in the config's ``scope_workspaces`` by scope, so a resume finds
        the workspace it made and never makes a second one for the same item.
        """
        async with self._lock:
            workspaces = {**self.config.get(SCOPE_WORKSPACES_KEY, {}), scope: dict(record)}
            await self._write_locked(config={**self.config, SCOPE_WORKSPACES_KEY: workspaces})

    async def record_items(
        self, rows: dict[str, dict[str, Any]], events: list[dict[str, Any]] | None = None
    ) -> int:
        """Write each row of *rows* over its item's manifest row, keyed by scope, add
        *events* to the item event outbox, and persist both under the next manifest
        revision (ADR-0069 Amendment 6 H8).

        Each event's ``manifest_revision``, and its payload's ``item`` member's, is set to
        that revision. Returns the revision.
        """
        async with self._lock:
            revision = self.manifest_revision + 1
            stamped = []
            for event in events or ():
                payload = dict(event["payload"])
                payload["item"] = {**payload["item"], "manifest_revision": revision}
                stamped.append({**event, "manifest_revision": revision, "payload": payload})
            await self._write_locked(
                items={**self.items, **rows},
                item_events=[*self.item_events, *stamped],
                manifest_revision=revision,
            )
            return revision

    async def record_delivery(self, event_id: str, delivery: dict[str, Any]) -> None:
        """Write *delivery* over the delivery of the item event *event_id* in the outbox, and
        persist it (ADR-0069 Amendment 6 H8). The item rows and the manifest revision stay as
        they are.
        """
        async with self._lock:
            events = [
                {**event, "delivery": dict(delivery)} if event["event_id"] == event_id else event
                for event in self.item_events
            ]
            await self._write_locked(
                items=self.items, item_events=events, manifest_revision=self.manifest_revision
            )

    async def flush(self) -> None:
        """Persist the current state without changing any op entry."""
        async with self._lock:
            await self._write_locked()

    async def finish_deadline(self, run) -> None:
        """Withdraw only starts still owned here, under the run's execution lease."""
        async with self._lock:
            if self._deadline is not run:
                raise RuntimeError("The flow no longer owns its writer.")
            if not self._confirmed or run.phase == "first_checkpoint":
                run.report["checkpoint"] = "unconfirmed"
                return
            ops = self.ops.copy()
            for node, (agent, execution, entry, prior) in run.unlaunched.items():
                if (
                    run.commands.get(agent) != node
                    or ops.get(agent) is not entry
                    or entry.get("status") != "started"
                    or entry.get("agent_id") != agent
                    or entry.get("execution") != execution
                    or "group" in entry
                ):
                    # An unproven start stays subject to H9. Absence of a
                    # group is never the evidence that launch was withheld.
                    run.report.setdefault("uncertain_starts", []).append(str(node))
                    continue
                if prior is None:
                    del ops[agent]
                else:
                    ops[agent] = prior
            run.report["checkpoint"] = "confirmed"
            if run.stopped is not None or run.unlaunched:
                await self._write_locked(ops=ops, terminal=run)

    async def _write_locked(
        self,
        *,
        plan: list[dict] | None = None,
        ops: dict[str, dict[str, Any]] | None = None,
        spawned: list[dict] | None = None,
        flow_context: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        items: dict[str, dict[str, Any]] | None = None,
        item_events: list[dict[str, Any]] | None = None,
        manifest_revision: int | None = None,
        terminal: Any = None,
    ) -> None:
        """Write the whole checkpoint with each given part in place of the writer's own, and
        take each part only once the write has succeeded: a write that raises leaves the
        writer as it was, so no later write carries a transition whose own write failed
        (ADR-0069 Amendment 6 H9)."""
        run = self._deadline
        if run is not None and terminal is not run:
            run.check()
        state = self._snapshot(
            plan=plan,
            ops=ops,
            spawned=spawned,
            flow_context=flow_context,
            config=config,
            items=items,
            item_events=item_events,
            manifest_revision=manifest_revision,
        )
        if terminal is not None and terminal.stopped is not None:
            state["flow_deadline"] = terminal.report
        # The candidate is checked once, whole, before any of it reaches disk: a refused
        # write leaves the file on disk and the writer's committed parts as they were.
        _check_recovery_fields(state)
        self._seq += 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f"checkpoint.{self._seq}.tmp")
        # A non-finite float would be written as the token NaN/Infinity, which
        # Python reads back and strict readers reject; refuse it at the write.
        raise_if_non_finite(state, default=str)
        payload = json.dumps(state, default=str)
        if state["version"] != GRAPH_V2_CHECKPOINT_VERSION:
            tmp.write_text(payload)
        else:
            # A version 5 transition is on disk before the op or its dependent is released
            # (H9): the file's bytes, then the rename in its directory.
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        if run is not None and terminal is not run:
            try:
                run.check()
            except asyncio.CancelledError:
                tmp.unlink(missing_ok=True)
                raise
        self._confirmed = False
        os.replace(tmp, self.path)
        if state["version"] == GRAPH_V2_CHECKPOINT_VERSION:
            _fsync_directory(self.path.parent)
        if run is not None and terminal is not run:
            run.check()
        self._confirmed = True
        self.plan = state["plan"]
        self.ops = state["ops"]
        self.spawned = state["spawned"]
        self.flow_context = state["flow_context"]
        self.config = state["config"]
        self.items = state.get(ITEMS_KEY, {})
        self.item_events = state.get(ITEM_EVENTS_KEY, [])
        self.manifest_revision = state.get(MANIFEST_REVISION_KEY, 0)


def write_child_flows(state_root: Path, items: dict[str, dict[str, Any]], revision: int) -> None:
    """Write the run's ``child-flows.json``, the view of its item rows (ADR-0069 Amendment
    6 H8): ``schema_version`` 1, the manifest *revision*, and each item's row in plan order.

    The file is written owner-only under a temporary name and renamed into place, so a
    reader sees a whole revision or the one before. It is a view of the checkpoint: a
    write that fails raises, and the next write rebuilds the whole file from the rows.
    """
    path = state_root / CHILD_FLOWS_FILENAME
    tmp = path.with_name(f".{CHILD_FLOWS_FILENAME}.{revision}.tmp")
    payload = json.dumps(
        {
            "schema_version": _CHILD_FLOWS_SCHEMA_VERSION,
            "revision": revision,
            "items": list(items.values()),
        },
        default=str,
    )
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(payload)
    os.replace(tmp, path)


def load_checkpoint(path: Path) -> dict[str, Any]:
    try:
        return load_legacy_checkpoint_json(path.read_text())
    except UnsupportedCheckpointVersionError as exc:
        raise UnsupportedFlowCheckpointVersionError(str(exc)) from exc


def _find_run_dir_by_id(run_id: str) -> RunDir | None:
    """Resolve a run id, or an unambiguous prefix of one, to its directory.

    Taking the most recent of several prefix matches would answer a question
    the caller did not ask: they named a run, not "the newest run starting
    with this", and the commands built on this act on what comes back.
    """
    if not run_id or run_id in {".", ".."} or any(char in run_id for char in "/\\\0*?["):
        return None

    exact = RUNS_ROOT / run_id
    if exact.is_dir():
        return RunDir(run_id=run_id, state_root=exact, artifact_root=exact / "artifacts")
    if not RUNS_ROOT.exists():
        return None

    # startswith re-checks the glob: a case-insensitive filesystem matches
    # names the id does not actually prefix.
    matches = sorted(
        p for p in RUNS_ROOT.glob(f"{run_id}*") if p.is_dir() and p.name.startswith(run_id)
    )
    if len(matches) > 1:
        raise AmbiguousIdError(run_id, "run", [p.name for p in matches])
    if not matches:
        return None
    match = matches[0]
    return RunDir(run_id=match.name, state_root=match, artifact_root=match / "artifacts")


def _raise_if_persistence_degraded(run_dir: RunDir) -> None:
    """Explain a missing checkpoint using state that survived the failed database."""
    try:
        reason = run_dir.read_manifest().get(PERSISTENCE_DEGRADED_REASON_FIELD)
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
        return
    if isinstance(reason, str) and reason:
        raise FlowResumeError(
            f"Cannot resume run {run_dir.run_id!r}: persistence was disabled "
            f"for that run ({reason}); no checkpoint is available."
        )


def _load_checkpoint_for_run(target: str) -> tuple[RunDir, dict[str, Any]] | None:
    run_dir = _find_run_dir_by_id(target)
    if run_dir is None:
        return None
    if run_dir.checkpoint_path.exists():
        checkpoint = load_checkpoint(run_dir.checkpoint_path)
        if not isinstance(checkpoint, dict):
            return run_dir, checkpoint
        saved = checkpoint.get("flow_deadline")
        config = checkpoint.get("config")
        if saved is not None or (
            isinstance(config, dict) and config.get("deadline_grace") is not None
        ):
            try:
                reported = run_dir.read_manifest().get("flow_deadline")
            except (OSError, ValueError, AttributeError) as exc:
                raise FlowResumeError("Cannot verify the flow deadline decision.") from exc
            if (
                saved is not None
                or isinstance(reported, dict)
                and (reported.get("limit") == "B" or reported.get("checkpoint") == "unconfirmed")
            ):
                if (
                    not isinstance(saved, dict)
                    or saved.get("limit") != "B"
                    or saved.get("checkpoint") != "confirmed"
                    or saved != reported
                ):
                    raise FlowResumeError(
                        "Missing or conflicting deadline decision. Cannot resume."
                    )
        return run_dir, checkpoint
    _raise_if_persistence_degraded(run_dir)
    return None


async def resolve_checkpoint_target(target: str) -> tuple[RunDir, dict[str, Any]]:
    """Resolve a run_id, or a session/invocation/play id, to (RunDir, checkpoint dict).

    A run_id matches a directory under RUNS_ROOT directly, no DB lookup
    needed. Anything else is resolved as a session/invocation/play id (same
    resolution `li o ctl status` uses) to its backing session, whose
    node_metadata carries the run_id every flow run stamps at startup.
    """
    loaded = await run_sync(_load_checkpoint_for_run, target, limiter=CHECKPOINT_READ_LIMIT)
    if loaded is not None:
        return loaded

    from lionhub.orchestration.inspection import resolve_any_target, resolve_primary_session
    from lionhub.state.db import StateDB

    async with StateDB() as db:
        resolved = await resolve_any_target(db, target)
        if resolved is None:
            raise FlowResumeError(f"No run, session, invocation, or play found for {target!r}.")
        entity_type, row = resolved
        session_row = await resolve_primary_session(db, entity_type, row)
        if session_row is None:
            raise FlowResumeError(f"No backing session found for {target!r}.")
        node_meta = session_row.get("node_metadata") or {}
        run_id = node_meta.get("run_id")

    if not run_id:
        raise FlowResumeError(
            f"Session {session_row['id']} has no run_id on record "
            "(it predates checkpoint support, or never reached _build_dag)."
        )

    loaded = await run_sync(_load_checkpoint_for_run, run_id, limiter=CHECKPOINT_READ_LIMIT)
    if loaded is None:
        raise FlowResumeError(
            f"No checkpoint.json found for run {run_id!r} (resolved from {target!r})."
        )
    return loaded
