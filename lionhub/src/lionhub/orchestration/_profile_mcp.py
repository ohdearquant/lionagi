# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The MCP choice a profile makes and the launch record its descendants inherit."""

from __future__ import annotations

from pathlib import Path
from typing import Any

MCP_NONE = "none"
PROFILE_SOURCE = "profile"
MCP_LAUNCH_KEY = "mcp_launch"


def recorded_choice() -> dict[str, Any]:
    """The choice shared by branch metadata and the flow checkpoint's config."""
    return {"no_mcp_config": True, "no_mcp_config_source": PROFILE_SOURCE}


def launch_record(launch_dir: str | Path) -> dict[str, Any]:
    return {"mcp_config": None, **recorded_choice(), "launch_dir": str(launch_dir)}


def record_on_branch(branch: Any, launch_dir: str | None) -> None:
    directory = Path(launch_dir).resolve() if launch_dir else Path.cwd().resolve()
    branch.metadata[MCP_LAUNCH_KEY] = launch_record(directory)


def branch_disables_mcp(branch: Any) -> bool:
    metadata = getattr(branch, "metadata", None)
    launch = metadata.get(MCP_LAUNCH_KEY) if isinstance(metadata, dict) else None
    return (
        isinstance(launch, dict)
        and launch.get("no_mcp_config") is True
        and launch.get("no_mcp_config_source") == PROFILE_SOURCE
    )


class ProfileMcpConflictError(Exception):
    """An explicit configuration conflicts with a profile's MCP choice."""

    field = "mcp_config"


def check_explicit_config(
    explicit: bool, name: str | None = None, *, recorded: bool = False
) -> None:
    if not explicit:
        return
    if name is None:
        raise ProfileMcpConflictError(
            "The profile mcp: none choice cannot be combined with --mcp-config."
        )
    source = "Recorded restriction from profile" if recorded else "Agent profile"
    raise ProfileMcpConflictError(
        f"{source} {name!r} declares mcp: none and cannot be combined with --mcp-config."
    )


def check_config_for(
    error_type: type[Exception],
    explicit: bool,
    name: str | None = None,
    *,
    recorded: bool = False,
    action: str | None = None,
) -> None:
    """Report the shared conflict in the caller's established exception class."""
    try:
        check_explicit_config(explicit, name, recorded=recorded)
    except ProfileMcpConflictError as exc:
        message = f"{action} refused: {exc}" if action else str(exc)
        raise error_type(message) from exc
