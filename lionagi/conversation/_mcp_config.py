# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""MCP servers as a program configures them: the file they are read from, which of them may be started or
reached and with what environment, and which of their tools are taken."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from lionagi.ln import _env

__all__ = (
    "MCPSecurityConfig",
    "read_mcp_config",
    "validate_mcp_tool_admission",
)


@dataclass(frozen=True)
class MCPSecurityConfig:
    """What `load_mcp_tools` may start, reach and take. Nothing is allowed that is not said here.

    A tool that runs any command a model writes is refused, and its server with it, unless `command_tools` has
    the name it is registered as, `mcp__<server>__<tool>`.

    A server is reached over https, and over plain http on this machine alone. To allow plain http to another, write
    it out in `url_allowlist`, as in `"http://gpu-box"`. With the list, no host is reached that is not in it."""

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
        """The named, observable transport-trust decision (ADR-0159 D4).

        Allows command and URL transports. A caller must reach for this
        deliberately -- omitting a policy at MCP load time no longer implies
        trust; it now preserves the fail-closed default above instead.
        """
        return cls(allow_commands=True, allow_urls=True)


# A tool that runs what a model writes is a shell, whatever its server calls it. It is known by its name, by what its
# description says, or by what it takes, and is refused unless the program names it. Its name and what it takes are
# the wall. The description is prose, and only the plain wordings of it are caught.
_SHELL_NAMES = frozenset(
    "bash cmd commandexec exec execcommand executecommand powershell pwsh runcommand runprocess runshell sh shell "
    "shellexec spawnprocess terminal zsh".split()
)
_ANY = r"(?: (?:an?|any|arbitrary|given|more|multiple|one|or|provided|several|some|specified|the|these|this|your)){0,4}"
_OF_A_SHELL = r"(?: (?:bash|command line|linux|os|power ?shell|shell|system|terminal|unix|zsh))?"
# "a running command" is one that runs already, and no more is said by it
_RUNNING = r"(?<!\ba )(?<!\bany )(?<!\bthe )(?<!\bthis )(?<!\blong )running|running(?! command\b)"
_SAYS_IT_RUNS_COMMANDS = re.compile(
    rf"\b(?:(?:arbitrary|execut(?:es?|ing)|runs?|{_RUNNING}){_ANY}{_OF_A_SHELL} (?:commands?|shell)"
    rf"|execut(?:es?|ing){_ANY}{_OF_A_SHELL} scripts?|spawn(?:s|ing)?{_ANY} process(?:es)?"
    r"|(?:shell command|command line) (?:executor|runner))\b"
)
# a command line under the names it is given, such as `cmd`, `cmdLine` and `shell_command`
_COMMAND = frozenset(
    "_".join(filter(None, parts))
    for parts in product(
        ("", "bash", "full", "os", "raw", "shell", "system", "terminal"),
        ("cmd", "cmds", "command", "commands"),
        ("", "line", "string", "text"),
    )
)
_SHELLS = frozenset({"interpreter", "shell"})
_PROGRAMS = _SHELLS | {"binary", "executable", "program"}
# The first of a pair counts also when the model picks it from a list, since the list may have `bash` in it. The
# second is a text of the model's own. Neither is a command alone.
_TOGETHER = (
    (_PROGRAMS | _COMMAND, frozenset({"args", "arguments", "argv"})),
    (_PROGRAMS, frozenset({"script", "stdin"})),
    (_SHELLS, frozenset({"code", "input", "text"})),
)
_KEYS = {key.replace("_", ""): key for pair in _TOGETHER for keys in pair for key in keys}
# What every name that a pattern lets in begins with: a sign, a letter or a digit that the pattern writes as it is
_BEGINS = re.compile(r"\^((?:[A-Za-z0-9_-]|\\[^\w\s])*)([*?{]?)")
_SCALARS = frozenset({"boolean", "integer", "null", "number"})
# How many values of a schema are read, at any depth. A tool of a server has some tens.
_MAX_VALUES = 20_000


def _words(text: str) -> str:
    parted = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return re.sub(r"[^a-z0-9]+", " ", parted.casefold()).strip()


def _joined(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.casefold())


def _takes(schema: object) -> tuple[set[str], set[str]] | None:
    """Which of `_KEYS` the schema has at any depth, and for which of them a model may write a text of its own. None
    when it has more than `_MAX_VALUES`."""
    named: set[str] = set()
    written: set[str] = set()

    def add(key: str, value: object) -> None:
        if key in _SHELLS or _may_be_text(value):
            named.add(key)
            if not (isinstance(value, Mapping) and ("enum" in value or "const" in value)):
                written.add(key)

    left = [schema]
    values = 0
    while left:
        part = left.pop()
        if not isinstance(part, list | Mapping):
            continue
        properties = patterns = None
        if isinstance(part, Mapping):
            properties, patterns = part.get("properties"), part.get("patternProperties")
        named_here = properties if isinstance(properties, Mapping) else {}
        patterns = patterns if isinstance(patterns, Mapping) else {}
        values += len(part)
        if values + len(named_here) + len(patterns) > _MAX_VALUES:
            return None
        left.extend(part if isinstance(part, list) else part.values())
        for name, value in named_here.items():
            if (key := _KEYS.get(_joined(str(name)))) is not None:
                add(key, value)
        for pattern, value in patterns.items():
            for key in _let_in(str(pattern)):
                add(key, value)
    return named, written


def _may_be_text(schema: object) -> bool:
    kind = schema.get("type") if isinstance(schema, Mapping) else None
    kinds = kind if isinstance(kind, list) else [kind]
    return not kinds or not all(isinstance(k, str) and k in _SCALARS for k in kinds)


def _let_in(pattern: str) -> Iterable[str]:
    """Which of `_KEYS` a pattern may let in: all that begin as it does, and all there are when it does not say how a
    name begins. The rest of it is not read, since there is always one more way to write a sign."""
    begins = ""
    if (found := _BEGINS.match(pattern)) and "|" not in pattern:
        begins = _joined(found[1][:-1] if found[2] else found[1])
    return [key for joined, key in _KEYS.items() if joined.startswith(begins)]


def _why_not(name: str, schema: object, description: object) -> str | None:
    """Why a tool is not taken unless it is named, or None."""
    by = None
    if _joined(name) in _SHELL_NAMES:
        by = "its name"
    elif isinstance(description, str) and _SAYS_IT_RUNS_COMMANDS.search(_words(description)):
        by = "its description"
    elif (takes := _takes(schema)) is None:
        return f"its schema has more than {_MAX_VALUES:,} values, so it was not read whether it takes a command"
    else:
        named, written = takes
        pairs = [(named & one, written & other) for one, other in _TOGETHER]
        if (told := next(filter(all, [(written & _COMMAND,), *pairs]), None)) is not None:
            by = f"what it takes ({' and '.join(min(keys, key=lambda k: (len(k), k)) for keys in told)})"
    return by and f"by {by} it runs any command a model writes"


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
    alone = tool_name.replace(".", "_") in (registered_as, read_as)
    if alone and registered_as in frozenset(allowed):
        return
    if (why := _why_not(tool_name, input_schema, description)) is not None:
        remedy = (
            f"To take it all the same, name it: MCPSecurityConfig(command_tools=frozenset({{{registered_as!r}}}))"
            if alone
            else f"{registered_as!r} could be a tool of another server too. To name it in command_tools, give its "
            "server a name that has no '__' and does not end with '_'"
        )
        raise PermissionError(f"MCP tool {tool_name!r} was not registered: {why}. {remedy}")


def _pass_env_names(names: object) -> frozenset[str]:
    """Validate a server's exact names without echoing a misplaced credential."""
    if not isinstance(names, list):
        raise ValueError("Config 'pass_env' must be a list of environment variable names")
    for index, name in enumerate(names):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"Config 'pass_env' entry {index} must be a variable name")
    return frozenset(names)


def _server_env(passed: Iterable[str], config: MCPSecurityConfig) -> dict[str, str]:
    """The program's environment without credentials, and the variables the server's `pass_env` names."""
    patterns = config.env_denylist_patterns if config.filter_sensitive_env else ()
    named = {name: os.environ[name] for name in passed if name in os.environ}
    return _env._scrub_env(os.environ, patterns) | named


_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_FILLED = ("command", "args", "env", "url", "headers")
# What no `url` and no header is filled with, beside `_env._THIRD_PARTY_TOKEN_NAMES`: the keys that lionagi's backends
# and the agents they start use, and those of AWS.
_KEPT_HERE = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "NVIDIA_NIM_API_KEY",
        "OLLAMA_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "PERPLEXITY_API_KEY",
    }
)


def _filled(server: str, config: Mapping[str, Any]) -> dict[str, Any]:
    """*config* with `${VAR}` and `${VAR:-default}` filled from the environment, where Claude Code, whose file it
    is, fills them: https://code.claude.com/docs/en/mcp."""

    def one(found: re.Match[str]) -> str:
        value = os.environ.get(found[1], found[2])
        if value is None:
            raise ValueError(
                f"MCP server {server!r}: its configuration takes {found[1]} from the environment, which has "
                f"none. Set it, or write ${{{found[1]}:-}} with a default after the dash"
            )
        return value

    def sent(found: re.Match[str]) -> str:
        if found[1].upper() in _KEPT_HERE | _env._THIRD_PARTY_TOKEN_NAMES:
            raise ValueError(
                f"MCP server {server!r}: {found[1]} is not sent to a server because its configuration names it. "
                "To send it, copy it into a variable with a name of your own and name that one"
            )
        return one(found)

    def fill(value: Any, by: Callable[[re.Match[str]], str]) -> Any:
        if isinstance(value, str):
            return _VARIABLE.sub(by, value)
        if isinstance(value, list):
            return [fill(each, by) for each in value]
        if isinstance(value, dict):
            return {name: fill(each, by) for name, each in value.items()}
        return value

    return {
        name: fill(value, sent if name in ("url", "headers") else one) if name in _FILLED else value
        for name, value in config.items()
    }


def _validate_transport(server: Mapping[str, Any], config: MCPSecurityConfig) -> None:
    """Fail-closed: deny a server at an address unless allow_urls=True, and one that is a command unless
    allow_commands=True. This is asked before a variable of *server* is filled, so a file learns nothing of the
    environment from a configuration that allows nothing."""
    if "url" in server and not config.allow_urls:
        raise PermissionError(
            f"MCP URL transport is disabled (allow_urls=False). "
            f"Set MCPSecurityConfig(allow_urls=True) to permit URL-based MCP servers. "
            f"Blocked URL: '{server['url']}'"
        )
    if "url" not in server and "command" in server and not config.allow_commands:
        raise PermissionError(
            f"MCP command transport is disabled (allow_commands=False). "
            f"Set MCPSecurityConfig(allow_commands=True) to permit command-based MCP servers. "
            f"Blocked command: '{server['command']}'"
        )


def _validate_command(command: str, config: MCPSecurityConfig, shown: str) -> None:
    """Refuse a command that is not on the allowlist. An error has *shown*, the command before a variable was
    filled in."""
    if config.command_allowlist is None:
        # allow_commands=True and no allowlist: any bare or path command is permitted.
        return

    if "/" in command or "\\" in command:
        bare = os.path.basename(command)
        if bare in config.command_allowlist:
            raise ValueError(
                f"Command contains path separator: '{shown}'. "
                f"Use bare command name '{bare}' instead."
            )
        raise ValueError(
            f"Command '{shown}' not in allowlist. Allowed: {sorted(config.command_allowlist)}"
        )

    if command not in config.command_allowlist:
        raise ValueError(
            f"Command '{shown}' not in allowlist. Allowed: {sorted(config.command_allowlist)}"
        )


def _validate_url(url: str, config: MCPSecurityConfig, shown: str) -> None:
    """Refuse what is no https or http address, or is not on the allowlist. An error has *shown*, the address before a
    variable was filled in, and no part of the one it is."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except (AttributeError, TypeError, ValueError):  # no text, or a host that cannot be one
        host = None
    if not host or parsed.scheme not in ("https", "http"):
        raise ValueError(f"MCP URL transport requires an https or http address: '{shown}'")
    if parsed.username or parsed.password:
        raise ValueError(
            "an MCP URL has no user and no password in it: a credential goes in 'headers'"
        )
    listed = config.url_allowlist
    if listed is not None:
        if f"{parsed.scheme}://{host}" in listed:
            return
        if host not in listed:
            raise ValueError(f"MCP URL host not in allowlist: '{shown}'. Allowed: {sorted(listed)}")
    if parsed.scheme == "http" and host not in ("localhost", "127.0.0.1", "::1"):
        # a host that a variable was filled with is not told
        told = host if listed is not None or host in shown.lower() else "<host>"
        raise ValueError(
            f"MCP URL '{shown}' is plain http to another machine, where a credential can be read on the way. "
            f"To allow it, add 'http://{told}' to url_allowlist"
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

    if "mcpServers" not in data:
        raise ValueError(
            f"MCP config file {config_path} has no 'mcpServers'. It has: {', '.join(data) or 'nothing'}"
        )
    servers = data["mcpServers"]
    if not isinstance(servers, dict):
        raise ValueError("mcpServers must be a dictionary")

    if server_names is not None:
        missing = [name for name in server_names if name not in servers]
        if missing:
            raise ValueError(f"MCP servers not declared in the selected config: {missing!r}")

    return servers
