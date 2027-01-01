"""The tools of MCP servers, as a Branch registers them (ADR-0159 D4 and Amendment 4)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from typing import Any, Self

from pydantic_core import to_jsonable_python

from lionagi.backends.mcp_client import MCPClient, MCPConnection, MCPError, handlers
from lionagi.ln._env import _mcp_server_env
from lionagi.protocols.action.mcp_config import (
    MCPSecurityConfig,
    _filter_env,
    _pass_env_names,
    _validate_command,
    _validate_url,
    read_mcp_config,
    validate_mcp_tool_admission,
)
from lionagi.protocols.action.tool import Tool

__all__ = ("MCPTools", "load_mcp_tools")

_QUALIFIED_MCP_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def qualified_mcp_name(server_name: str, tool_name: str) -> str:
    """Return the registry name for a tool discovered on an MCP server."""
    if not isinstance(server_name, str) or not server_name:
        raise ValueError(
            f"MCP tool {tool_name!r} requires a non-empty server alias; "
            "load the server under a shorter alias before registration."
        )

    qualified_name = f"mcp__{server_name}__{tool_name}"
    if _QUALIFIED_MCP_NAME_PATTERN.fullmatch(qualified_name):
        return qualified_name

    raise ValueError(
        f"Invalid qualified MCP tool name for server {server_name!r}, tool "
        f"{tool_name!r}: {qualified_name!r} has length {len(qualified_name)}; "
        "the name must match ^[a-zA-Z0-9_-]{1,64}$. Load the server under "
        "a shorter alias using only letters, digits, underscores, or hyphens."
    )


logger = logging.getLogger(__name__)

_TIMEOUT = 30.0  # how long a server has to start, and to list its tools, when its configuration does not say


class MCPTools(list[Tool]):
    """What `load_mcp_tools` returns: the tools, and the servers they call.

    The servers run until `close`, the end of an `async with`, or the end of the event loop they were started
    in. A server that ended by itself is started again by the next call of one of its tools."""

    def __init__(self, tools: Iterable[Tool] = (), servers: Iterable[_Server] = ()) -> None:
        super().__init__(tools)
        self._servers = tuple(servers)

    async def close(self) -> None:
        """Stop the servers and wait for them. A tool called after this fails."""
        await asyncio.gather(*(server.close() for server in self._servers))

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


async def load_mcp_tools(
    config_path: str | None = None,
    server_names: list[str] | None = None,
    request_options_map: dict[str, dict[str, type]] | None = None,
    update: bool = False,
    mcp_security: MCPSecurityConfig | None = None,
) -> MCPTools:
    """Start the servers a `.mcp.json` file declares and return their tools, for `Branch(tools=...)` or
    `register_tools`.

    `server_names` picks servers of the file, which is `.mcp.json` in the working directory when
    `config_path` is not given. `request_options_map` gives, by server and then by the server's own name for
    a tool, the pydantic model that tool's arguments are validated with. `update` lets a server be named
    twice. Without `mcp_security` no server is started or reached; `MCPSecurityConfig.trusted()` allows all
    of them.

    Every server is loaded, or none is left running and the first failure is raised."""
    if not config_path and server_names is None:
        raise ValueError("Either provide server_names or config_path to discover servers")
    declared = read_mcp_config(config_path or ".mcp.json", server_names)
    names = list(declared if server_names is None else server_names)
    if update:
        names = list(dict.fromkeys(names))
    elif len(set(names)) < len(names):
        raise ValueError(f"an MCP server is named twice in {names!r}")
    security = mcp_security if mcp_security is not None else MCPSecurityConfig()
    if not isinstance(security, MCPSecurityConfig):
        raise TypeError("mcp_security must be an MCPSecurityConfig or None")
    # each is allowed before any is started
    servers = [_Server(name, _connection(name, declared[name], security)) for name in names]
    options = request_options_map or {}
    loaded = MCPTools(servers=servers)
    failed: BaseException | None = None
    try:
        async with asyncio.TaskGroup() as group:
            loading = [
                group.create_task(_tools(s, options.get(s.name) or {}, security)) for s in servers
            ]
        for each in loading:
            loaded.extend(each.result())
    except BaseExceptionGroup as group_failed:
        failed = group_failed.exceptions[0]
    except BaseException as e:
        failed = e
    if failed is not None:
        await loaded.close()
        raise failed
    return loaded


class _Server(MCPConnection):
    """One server, started when it is first asked for something and again when it has ended since.

    A call under way when the server ends fails, since it may have run. Only the call after it reaches a new
    one."""

    structured = False  # a model reads what 1.x has it read, the tool's text

    def __init__(self, name: str, connect: Callable[[], MCPConnection]) -> None:
        super().__init__("server", timeout=_TIMEOUT, call_timeout=None)
        self.name = name  # as the file has it, which may be no name a connection takes
        self._connect = connect
        self._client: MCPConnection | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._starting = asyncio.Lock()
        self._holding: asyncio.Task[None] | None = None
        self._closed = False

    async def start(self) -> Self:
        await self._started()
        return self

    async def _started(self) -> MCPConnection:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:  # what was started in another ended with it
            self._loop, self._client, self._holding = loop, None, None
            self._starting = asyncio.Lock()
        async with self._starting:
            if self._closed:
                raise MCPError(f"server {self.name!r} was closed")
            if self._client is None or self._client.gone is not None:
                await self._let_go()
                client = self._connect()
                client.name = self.name
                self.timeout = client.timeout
                await client.start()
                self._client = client
                self._holding = asyncio.create_task(_held(client))
                await asyncio.sleep(0)  # it has begun, so a cancel of it stops the server
            return self._client

    async def _let_go(self) -> None:
        holding, self._holding = self._holding, None
        if holding is not None and self._loop is asyncio.get_running_loop():
            holding.cancel()
            await asyncio.wait({holding})

    async def close(self) -> None:
        self._closed = True
        async with self._starting:  # one being started is stopped once it has
            await self._let_go()

    async def request(self, method: str, params: Any = None, timeout: float | None = None) -> Any:
        return await (await self._started()).request(method, params, timeout)

    async def _send(self, message: dict[str, Any]) -> None:
        await (await self._started())._send(message)

    def _without(self, text: str) -> str:
        return text if self._client is None else self._client._without(text)


async def _held(client: MCPConnection) -> None:
    """Stop the server once this is cancelled, by `close` or by the end of the event loop."""
    try:
        await asyncio.get_running_loop().create_future()
    finally:
        await client.close()


def _connection(name: str, config: Any, security: MCPSecurityConfig) -> Callable[[], MCPConnection]:
    """How to connect to the server `config` describes, once `security` allows it."""
    if not isinstance(config, dict):
        raise ValueError("Config must be a dictionary")
    timeout = _seconds(name, config.get("timeout"))
    if "url" in config:
        _validate_url(config["url"], security)
        try:
            from lionagi.backends.mcp_http import MCPHTTPClient
        except ModuleNotFoundError as e:
            if e.name != "httpx":
                raise
            raise ImportError(
                f"server {name!r} is at an address, which needs httpx: pip install 'lionagi[mcp-http]'"
            ) from e

        headers = config.get("headers")
        return partial(MCPHTTPClient, "server", config["url"], headers=headers, timeout=timeout)
    if "command" not in config:
        raise ValueError("Config must have either 'url' or 'command' key")
    _validate_command(config["command"], security)
    args, cwd = config.get("args", []), config.get("cwd")
    if not isinstance(args, list):
        raise ValueError("Config 'args' must be a list")
    if cwd is not None and not isinstance(cwd, str):
        raise ValueError("Config 'cwd' must be a string")
    granted = _pass_env_names(config.get("pass_env", []))
    env = _mcp_server_env(os.environ, granted=granted)
    env = _filter_env({**env, **config.get("env", {})}, security)
    return partial(MCPClient, "server", config["command"], args, env=env, cwd=cwd, timeout=timeout)


def _seconds(name: str, timeout: Any) -> float:
    if timeout is None:
        return _TIMEOUT
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not timeout > 0:
        logger.warning(
            "MCP server %r: timeout %r is not a positive number of seconds; using %gs",
            name,
            timeout,
            _TIMEOUT,
        )
        return _TIMEOUT
    return float(timeout)


async def _tools(
    server: _Server, options: Mapping[str, type], security: MCPSecurityConfig
) -> list[Tool]:
    """The tools the server lists, each under the name 1.x gives it, or none when one of them is refused."""
    listed: dict[str, Mapping[str, Any]] = {}

    def named(tool: Mapping[str, Any]) -> str:
        name = qualified_mcp_name(server.name, tool["name"])
        validate_mcp_tool_admission(
            tool["name"],
            tool.get("inputSchema"),
            tool.get("description"),
            registered_as=name,
            allowed=security.command_tools,
        )
        listed[name] = tool
        return name

    await server.start()  # its own timeout is known from here, and bounds the listing
    made = await handlers(server, named=named)
    unknown = sorted(set(options) - {tool["name"] for tool in listed.values()})
    if unknown:
        raise ValueError(
            f"Request options for MCP server {server.name!r} reference unknown tool(s): {unknown}"
        )
    return [
        _tool(server, name, tool, handler.spec, options.get(tool["name"]))
        for (name, tool), handler in zip(listed.items(), made, strict=True)
    ]


def _tool(
    server: _Server, name: str, tool: Mapping[str, Any], spec: Any, options: type | None
) -> Tool:
    # a key Python could not hold as a name is held under another, with the key as its alias
    keys = {k: f.alias for k, f in spec.model_fields.items()}

    async def call(**arguments: Any) -> Any:
        sent = {keys.get(k, k): v for k, v in arguments.items()}
        return await server.call(tool["name"], to_jsonable_python(sent))

    call.__name__ = name
    function = {
        "name": name,
        "description": tool.get("description"),
        "parameters": tool["inputSchema"],
    }
    return Tool(
        func_callable=call,
        request_options=options or spec,
        tool_schema={"type": "function", "function": function},
    )
