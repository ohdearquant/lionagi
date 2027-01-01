# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""MCP servers as a program configures them: the file they are read from, which of them may be started or
reached and with what environment, and which of their tools are taken."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from lionagi.ln import _env

logger = logging.getLogger(__name__)

__all__ = (
    "MCPSecurityConfig",
    "read_mcp_config",
    "validate_mcp_tool_admission",
)


@dataclass(frozen=True)
class MCPSecurityConfig:
    """What `load_mcp_tools` may start, reach and take. Nothing is allowed that is not said here.

    A tool that runs any command a model writes is refused, and its server with it, unless `command_tools` has
    the name it is registered as, `mcp__<server>__<tool>`."""

    allow_commands: bool = False
    command_allowlist: frozenset[str] | None = None
    allow_urls: bool = False
    url_allowlist: frozenset[str] | None = None
    env_denylist_patterns: frozenset[str] = field(
        default_factory=lambda: _env._SENSITIVE_ENV_PATTERNS
    )
    filter_sensitive_env: bool = True
    command_tools: frozenset[str] = frozenset()

    @classmethod
    def trusted(cls) -> MCPSecurityConfig:
        """The named, observable transport-trust decision (ADR-0011 delta row 3).

        Allows command and URL transports. A caller must reach for this
        deliberately -- omitting a policy at MCP load time no longer implies
        trust; it now preserves the fail-closed default above instead.
        """
        return cls(allow_commands=True, allow_urls=True)


# A tool that runs what a model writes is a shell, whatever its server calls it. It is known by its name, by what its
# description says, or by what it takes, and is refused unless the program names it.
_SHELL_NAMES = frozenset(
    "bash cmd command_exec exec exec_command execute_command powershell pwsh run_command run_process "
    "run_shell sh shell shell_exec spawn_process terminal zsh".split()
)
_SAYS_IT_RUNS_COMMANDS = re.compile(
    r"\b(?:(?:arbitrary|executes?|runs?)(?: an?)?(?: (?:os|system|shell|terminal))? (?:commands?|shell)"
    r"|executes?(?: an?)? scripts?|spawns?(?: an?)? process(?:es)?"
    r"|(?:shell command|command line) (?:executor|runner))\b"
)
_COMMAND = frozenset({"cmd", "command", "command_line", "shell_command"})
_SHELLS = frozenset({"interpreter", "shell"})  # also when the model picks one from a list
# neither of the two is a command alone
_TOGETHER = (
    (frozenset({"binary", "executable", "program"}), frozenset({"args", "argv"})),
    (frozenset({"code", "input", "script", "text"}), _SHELLS),
)
_TOLD_BY = _COMMAND.union(*(key for pair in _TOGETHER for key in pair))
_SCALARS = frozenset({"boolean", "integer", "null", "number"})


def _words(text: str) -> str:
    parted = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return re.sub(r"[^a-z0-9]+", " ", parted.casefold()).strip()


def _takes(schema: object) -> set[str]:
    """Which of `_TOLD_BY` a model may give a text of its own, at any depth of the schema."""
    found: set[str] = set()
    left = [schema]
    while left:
        part = left.pop()
        if isinstance(part, list):
            left.extend(part)
        elif isinstance(part, Mapping):
            left.extend(part.values())
            if isinstance(named := part.get("properties"), Mapping):
                keys = {k: _words(str(k)).replace(" ", "_") for k in named}
                found |= {key for k, key in keys.items() if key in _SHELLS or _open(named[k])}
            if isinstance(patterns := part.get("patternProperties"), Mapping):
                for pattern in (p for p, v in patterns.items() if _open(v)):
                    found |= {key for key in _TOLD_BY if _matches(pattern, key)}
    return found & _TOLD_BY


def _open(schema: object) -> bool:
    if not isinstance(schema, Mapping):
        return True
    if "enum" in schema or "const" in schema:
        return False
    kind = schema.get("type")
    kinds = kind if isinstance(kind, list) else [kind]
    return not kinds or not all(isinstance(k, str) and k in _SCALARS for k in kinds)


def _matches(pattern: str, key: str) -> bool:
    try:
        return re.search(pattern, key) is not None
    except re.error:
        return True


def _runs_commands(name: str, schema: object, description: object) -> str | None:
    """What says that the tool is a shell, or None."""
    if _words(name).replace(" ", "_") in _SHELL_NAMES:
        return "its name"
    if isinstance(description, str) and _SAYS_IT_RUNS_COMMANDS.search(_words(description)):
        return "its description"
    takes = _takes(schema)
    if takes & _COMMAND or any(takes & one and takes & other for one, other in _TOGETHER):
        return f"what it takes ({', '.join(sorted(takes))})"
    return None


def validate_mcp_tool_admission(
    tool_name: str,
    input_schema: object | None,
    description: str | None,
    *,
    registered_as: str | None = None,
    allowed: Iterable[str] = (),
) -> None:
    """Raise a PermissionError for a tool that runs any command a model writes, unless `allowed` has the name it is
    registered as."""
    registered_as = registered_as or tool_name
    # the first `__` after `mcp__` ends the server's name, so a name here is that of one tool of one server
    _, _, read_as = registered_as.removeprefix("mcp__").partition("__")
    alone = tool_name in (registered_as, read_as)
    if alone and registered_as in frozenset(allowed):
        return
    if (by := _runs_commands(tool_name, input_schema, description)) is not None:
        remedy = (
            f"To take it all the same, name it: MCPSecurityConfig(command_tools=frozenset({{{registered_as!r}}}))"
            if alone
            else f"{registered_as!r} could be a tool of another server too. To name it in command_tools, give its "
            "server a name that has no '__' and does not end with '_'"
        )
        raise PermissionError(
            f"MCP tool {tool_name!r} was not registered: by {by} it runs any command a model writes. {remedy}"
        )


def _pass_env_names(names: object) -> frozenset[str]:
    """Validate a server's exact names without echoing a misplaced credential."""
    if not isinstance(names, list):
        raise ValueError("Config 'pass_env' must be a list of environment variable names")
    for index, name in enumerate(names):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"Config 'pass_env' entry {index} must be a variable name")
    return frozenset(names)


def _filter_env(env: dict[str, str], config: MCPSecurityConfig) -> dict[str, str]:
    """Remove env vars matching deny-listed substrings (case-insensitive)."""
    if not config.filter_sensitive_env:
        return env

    if any(not isinstance(name, str) for name in env):
        raise ValueError("MCP server env names must be strings for uppercase matching")
    filtered = _env._scrub_env(env, patterns=config.env_denylist_patterns)
    if logger.isEnabledFor(logging.DEBUG):
        for name in env:
            if name not in filtered:
                logger.debug("Filtered sensitive env var: %s", name)
    return filtered


def _validate_command(command: str, config: MCPSecurityConfig) -> None:
    """Fail-closed: deny unless allow_commands=True and passes allowlist."""
    if not config.allow_commands:
        raise PermissionError(
            f"MCP command transport is disabled (allow_commands=False). "
            f"Set MCPSecurityConfig(allow_commands=True) to permit command-based MCP servers. "
            f"Blocked command: '{command}'"
        )

    if config.command_allowlist is None:
        # allow_commands=True and no allowlist: any bare or path command is permitted.
        return

    if "/" in command or "\\" in command:
        bare = os.path.basename(command)
        if bare in config.command_allowlist:
            raise ValueError(
                f"Command contains path separator: '{command}'. "
                f"Use bare command name '{bare}' instead."
            )
        raise ValueError(
            f"Command '{command}' not in allowlist. Allowed: {sorted(config.command_allowlist)}"
        )

    if command not in config.command_allowlist:
        raise ValueError(
            f"Command '{command}' not in allowlist. Allowed: {sorted(config.command_allowlist)}"
        )


def _validate_url(url: str, config: MCPSecurityConfig) -> None:
    """Fail-closed: deny unless allow_urls=True and scheme is https/wss."""
    if not config.allow_urls:
        raise PermissionError(
            f"MCP URL transport is disabled (allow_urls=False). "
            f"Set MCPSecurityConfig(allow_urls=True) to permit URL-based MCP servers. "
            f"Blocked URL: '{url}'"
        )

    parsed = urlparse(url)
    if parsed.scheme not in ("https", "wss"):
        raise ValueError(
            f"MCP URL transport requires https or wss scheme. Got '{parsed.scheme}' in URL: '{url}'"
        )

    if config.url_allowlist is not None:
        host = parsed.hostname or ""
        if host not in config.url_allowlist:
            raise ValueError(
                f"MCP URL host '{host}' not in allowlist. Allowed: {sorted(config.url_allowlist)}"
            )


def read_mcp_config(path: str | Path, server_names: list[str] | None = None) -> dict[str, Any]:
    """Read the servers of a `.mcp.json` file. `server_names` must all be among them."""
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"MCP config file not found: {path}")

    try:
        with open(config_path, encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise json.JSONDecodeError(f"Invalid JSON in MCP config file: {e.msg}", e.doc, e.pos) from e
    except UnicodeDecodeError as e:
        raise ValueError(f"MCP config file {config_path} is not valid UTF-8: {e}") from e

    if not isinstance(data, dict):
        raise ValueError("MCP config must be a JSON object")

    servers = data.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("mcpServers must be a dictionary")

    if server_names is not None:
        missing = [name for name in server_names if name not in servers]
        if missing:
            raise ValueError(f"MCP servers not declared in the selected config: {missing!r}")

    return servers
