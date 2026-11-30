# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Resolve, at submit time, the MCP servers a spawned leg should be given.

A CLI-backed agent otherwise discovers MCP servers by walking up from its own
working directory, making its tool surface depend on *where it was told to
work* rather than the submission. See docs/internals/cli.md for why the
config is snapshotted here (not passed as a path) and why "nothing configured"
and "something configured but unusable" are returned as distinct states.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lionagi._paths import is_account_home
from lionhub.serve.mcp._errors import SubmitInputError

__all__ = (
    "MCP_CONFIG_COPY_NAME",
    "MCP_CONFIG_FILENAME",
    "MCP_CONFIG_NAMED_KEY",
    "McpConfigError",
    "McpResolution",
    "SNAPSHOT_SEARCHED_FROM_KEY",
    "SNAPSHOT_SOURCE_KEY",
    "discover_mcp_config",
    "explicit_mcp_config_path",
    "resolve_spawn_mcp_servers",
    "servers_as_read",
    "write_mcp_config_copy",
)

MCP_CONFIG_FILENAME = ".mcp.json"

# Carried by a snapshot of a config that was found rather than named, naming
# the file it was taken from. Origin comes from the carrier, not this key.
SNAPSHOT_SOURCE_KEY = "lionagiSnapshotOf"
# Beside it, the directory that search began in. When the submission names a cwd
# other than that directory, the run reading the snapshot starts there, so its own
# directory cannot stand in for this one.
SNAPSHOT_SEARCHED_FROM_KEY = "lionagiSnapshotSearchedFrom"
# The copy of a named set a run writes into its own run directory, which its record points at
# so a resume replays the set the run was handed (ADR-0041 Amendment 8).
MCP_CONFIG_COPY_NAME = "mcp-config.json"
# Beside the copy, the absolute path the caller named, kept as provenance only.
MCP_CONFIG_NAMED_KEY = "mcp_config_named"


def _valid_recorded_mcp_path(path: object, is_absolute: Callable[[str], bool]) -> bool:
    return isinstance(path, str) and bool(path.strip()) and is_absolute(path)


def _valid_recorded_mcp_origin(
    origin: object,
    path: object,
    disabled: object,
    *,
    other_path: object = None,
    is_absolute: Callable[[str], bool] = os.path.isabs,
) -> bool:
    """Check the recorded file choice before applying the caller's provenance rules."""
    return (
        origin in ("explicit", "submit_snapshot")
        and disabled is False
        and other_path is None
        and _valid_recorded_mcp_path(path, is_absolute)
    )


class McpConfigError(SubmitInputError):
    """A named MCP config cannot be used. Its own type, so a caller can refuse
    the spawn on it without also catching every other ValueError raised on the
    way there."""


class LegacyMcpReplayError(McpConfigError):
    """A stored MCP path cannot be replayed with unambiguous authority."""


@dataclass(frozen=True)
class McpResolution:
    """What the submitting side resolved, and why it is what it is.

    ``servers`` is None whenever no server set could be produced; ``reason`` is
    then a short machine-readable token saying why, and is None only when the
    caller explicitly asked for no config at all.
    """

    servers: dict[str, Any] | None
    reason: str | None
    source: Path | None
    searched_from: Path
    # True only when the caller named the config file. A set found by walking up
    # from the launch directory reads identically once resolved, so consumers
    # that must tell "someone asked for these servers" from "these were lying
    # around" cannot recover the difference from ``servers`` or ``source``.
    explicit: bool = False
    # A marker in the same parsed file as ``servers`` can only restrict worker
    # access. It does not establish provenance or turn a named file ambient.
    snapshot_marker: bool = False
    # That marker's keys as the named file held them, so a copy of the set restricts its
    # workers as the file did.
    snapshot_keys: dict[str, str] | None = None

    @property
    def ok(self) -> bool:
        return self.servers is not None

    @property
    def declared_empty(self) -> bool:
        """Whether "no servers" is the caller's answer rather than a failure to find one.

        True for ``--no-mcp-config`` and for a named config that lists no
        servers. A search that found nothing, or found a config declaring none,
        is not a declaration: the leg is told it keeps whatever its own CLI
        discovers, so it must not have that suppressed.
        """
        if self.servers:
            return False
        if self.servers is not None:
            return True
        return self.reason is None

    @property
    def exclusive(self) -> bool:
        """Whether this set is the whole set a leg gets, its CLI's own servers left out: a
        config the caller named, or no servers declared (``declared_empty``). A set found by
        search joins what the CLI finds for itself."""
        return self.declared_empty or self.explicit


def discover_mcp_config(start: str | Path) -> Path | None:
    """Nearest ``.mcp.json`` at or above *start*, or None.

    Mirrors how a CLI agent finds its own config, so that resolving here from
    the submitting directory produces what the child would have found had it
    been started there.
    """
    current = Path(start).expanduser().resolve()
    for directory in (current, *current.parents):
        candidate = directory / MCP_CONFIG_FILENAME
        if candidate.is_file() and not is_account_home(directory):
            return candidate
    return None


def _reject_json_constant(token: str) -> Any:
    """Refuse ``NaN``/``Infinity``/``-Infinity``, which json.loads accepts by default.

    Those three are a Python extension, not JSON. Accepting one here turns it
    into a Python float that the snapshot handed to the child re-emits as the
    same non-standard token, so a config nothing else could parse propagates
    into a file the child's own reader has to parse. Refusing at the read names
    the config the operator actually wrote, and does it before anything is
    spawned; a refusal at the write would name a file this code generated.
    """
    raise ValueError(
        f"{token} is not JSON: it is a Python extension the standard library "
        "accepts on read, and no other reader of this config has to"
    )


def _read_servers(path: Path) -> dict[str, Any]:
    """Parse ``{"mcpServers": {...}}`` from *path*; raises ValueError on any
    shape this cannot hand to a provider."""
    return _read_config(path)["mcpServers"]


def _read_config(path: Path) -> dict[str, Any]:
    """The config object at *path*, its ``mcpServers`` checked as
    :func:`_read_servers` documents."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise McpConfigError(f"could not read {path}: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise McpConfigError(f"{path} is not valid UTF-8: {exc}") from exc
    try:
        data = json.loads(text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise McpConfigError(f"{path} is not valid JSON: {exc}") from exc
    except ValueError as exc:
        raise McpConfigError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise McpConfigError(f"{path} must contain a JSON object, got {type(data).__name__}")
    servers = data.get("mcpServers")
    if servers is None:
        raise McpConfigError(f"{path} has no 'mcpServers' key")
    if not isinstance(servers, dict):
        raise McpConfigError(
            f"{path}: 'mcpServers' must be an object, got {type(servers).__name__}"
        )
    return data


def explicit_mcp_config_path(explicit: str | Path, *, launch_dir: str | Path) -> Path:
    """The file a named config is read from: a relative name is taken from *launch_dir*."""
    path = Path(explicit).expanduser()
    if path.is_absolute():
        return path
    return (Path(launch_dir).expanduser().resolve() / path).resolve()


def _snapshot_path(data: dict[str, Any], key: str, path: Path) -> Path:
    """A path a snapshot records, which its writer always makes absolute."""
    value = data[key]
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise McpConfigError(f"{path}: {key!r} must be an absolute path, got {value!r}")
    return Path(value)


def _format_recorded_mcp_path(value: object) -> str:
    """Name a stored path without emitting controls or arbitrary stored objects."""
    if not isinstance(value, (str, Path)) or not str(value):
        return "<invalid path>"
    path = str(value)
    shown = json.dumps(path[:512], ensure_ascii=True)
    return shown + ("..." if len(path) > 512 else "")


def resolve_spawn_mcp_servers(
    explicit: str | Path | None = None,
    *,
    launch_dir: str | Path,
    disabled: bool = False,
    submit_snapshot: str | Path | None = None,
    reject_legacy_snapshot: bool = False,
) -> McpResolution:
    """Resolve the server set to hand a child spawned from *launch_dir*.

    *explicit* names a config file directly and is an error when it cannot be
    used — a caller who named a file is not asking for a silent fallback.
    Without one, the nearest config at or above *launch_dir* is used. *disabled*
    is the caller saying "no MCP servers", which is a choice and not a failure.
    """
    searched_from = Path(launch_dir).expanduser().resolve()

    if explicit is not None and submit_snapshot is not None:
        raise McpConfigError("--mcp-config cannot be combined with --mcp-submit-snapshot")

    if disabled:
        return McpResolution(None, None, None, searched_from)

    if reject_legacy_snapshot:
        # Old persisted paths do not record whether a file was named by the
        # caller or generated by submit. A marker is only a reason to refuse:
        # it cannot establish where that file came from or grant authority.
        message = (
            f"The recorded MCP configuration {_format_recorded_mcp_path(explicit)} "
            "is ambiguous or unreadable; start a fresh run."
        )
        if explicit is None or submit_snapshot is not None:
            raise LegacyMcpReplayError(message)
        try:
            path = explicit_mcp_config_path(explicit, launch_dir=searched_from)
            data = _read_config(path)
        except (McpConfigError, OSError, TypeError, ValueError, RuntimeError, RecursionError):
            raise LegacyMcpReplayError(message) from None
        if SNAPSHOT_SOURCE_KEY in data:
            raise LegacyMcpReplayError(message)
        return McpResolution(data["mcpServers"], None, path, searched_from, explicit=True)

    if explicit is not None or submit_snapshot is not None:
        selected = explicit if explicit is not None else submit_snapshot
        path = explicit_mcp_config_path(selected, launch_dir=searched_from)
        if not path.is_file():
            flag = "--mcp-config" if explicit is not None else "--mcp-submit-snapshot"
            raise McpConfigError(f"{flag} {str(selected)!r} is not a readable file ({path})")
        data = _read_config(path)
        if explicit is not None:
            marked = SNAPSHOT_SOURCE_KEY in data
            if marked:
                _snapshot_path(data, SNAPSHOT_SOURCE_KEY, path)
                if SNAPSHOT_SEARCHED_FROM_KEY in data:
                    _snapshot_path(data, SNAPSHOT_SEARCHED_FROM_KEY, path)
            return McpResolution(
                data["mcpServers"],
                None,
                path,
                searched_from,
                explicit=True,
                snapshot_marker=marked,
                snapshot_keys=(
                    {
                        key: data[key]
                        for key in (SNAPSHOT_SOURCE_KEY, SNAPSHOT_SEARCHED_FROM_KEY)
                        if key in data
                    }
                    if marked
                    else None
                ),
            )
        if SNAPSHOT_SOURCE_KEY not in data:
            return McpResolution(data["mcpServers"], None, path, searched_from)
        # A snapshot written before the search directory was recorded falls back to this one.
        return McpResolution(
            data["mcpServers"],
            None,
            _snapshot_path(data, SNAPSHOT_SOURCE_KEY, path),
            _snapshot_path(data, SNAPSHOT_SEARCHED_FROM_KEY, path)
            if SNAPSHOT_SEARCHED_FROM_KEY in data
            else searched_from,
        )

    found = discover_mcp_config(searched_from)
    if found is None:
        return McpResolution(None, "no_mcp_config_found", None, searched_from)
    try:
        servers = _read_servers(found)
    except McpConfigError as exc:
        return McpResolution(None, f"mcp_config_unusable:{exc}", found, searched_from)
    if not servers:
        return McpResolution(None, "mcp_config_declares_no_servers", found, searched_from)
    return McpResolution(servers, None, found, searched_from)


def servers_as_read(resolution: McpResolution) -> dict[str, Any] | None:
    """A copy of the servers *resolution* read, detached from anything that later changes it."""
    if resolution.servers is None:
        return None
    return json.loads(json.dumps(resolution.servers))


def write_mcp_config_copy(
    state_root: str | Path,
    servers: dict[str, Any] | None,
    *,
    snapshot_keys: dict[str, str] | None = None,
) -> Path:
    """Write the server set a named config handed a run into its run directory.

    The file is created, never replaced, and readable by its owner alone: a resume reads this
    copy rather than the named file, so the set it replays is the set this run was handed.
    *snapshot_keys* carries a named file's snapshot marker into the copy, so the copy limits
    the run's workers as the named file did.
    """
    path = Path(state_root) / MCP_CONFIG_COPY_NAME
    content = json.dumps({**(snapshot_keys or {}), "mcpServers": servers or {}}, indent=2) + "\n"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    except OSError as exc:
        raise McpConfigError(
            f"could not copy the named MCP config into the run directory ({path}): "
            f"{exc.strerror or type(exc).__name__}"
        ) from None
    return path
