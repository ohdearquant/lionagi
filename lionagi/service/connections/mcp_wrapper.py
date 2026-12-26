# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
import threading
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from lionagi._removed import warn_removed, warn_removed_name
from lionagi.ln import _env
from lionagi.ln._hash import compute_hash
from lionagi.ln._proc import env_without_state_db_url
from lionagi.ln.concurrency import CancelScope, Lock, move_on_after
from lionagi.ln.concurrency.errors import shield_quietly
from lionagi.protocols.action.mcp_config import (
    AdmissionReason,  # noqa: F401
    _filter_env,
    _pass_env_names,
    _validate_command,
    _validate_url,
    read_mcp_config,
    validate_mcp_tool_admission,
)
from lionagi.protocols.action.mcp_config import (
    MCPSecurityConfig as _MCPSecurityConfig,
)

if TYPE_CHECKING:
    from lionagi.protocols.action.mcp_config import MCPSecurityConfig

# Suppress MCP server logging by default
logging.getLogger("mcp").setLevel(logging.WARNING)
logging.getLogger("fastmcp").setLevel(logging.WARNING)
logging.getLogger("mcp.server").setLevel(logging.WARNING)
logging.getLogger("mcp.server.lowlevel").setLevel(logging.WARNING)
logging.getLogger("mcp.server.lowlevel.server").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

__all__ = (
    "MCPSecurityConfig",
    "MCPConnectionPool",
    "create_mcp_tool",
    "is_synthetic_mcp_wrapper_schema",
    "validate_mcp_tool_admission",
)


_MCP_TRANSPORT_PROBE_ATTR = "_lionagi_mcp_transport_probe"

# Servers started through package runners can take several seconds to come
# up, so the handshake bound is deliberately wider than the Studio check's
# 8-second probe. A server config's own ``timeout`` replaces this default.
_MCP_HANDSHAKE_TIMEOUT_SECONDS = 30.0
_MCP_HANDSHAKE_CLOSE_TIMEOUT_SECONDS = 5.0


def _attach_mcp_transport_probe(exc: BaseException, client: Any) -> None:
    """Carry the failing client's live ping to a higher error boundary.

    The MCP SDK uses the same ``McpError`` shape for a locally detected
    disconnect and a server-sent error reply. The client that observed the
    failure is the only layer that still owns the evidence needed to tell
    those cases apart, so preserve its ping without wrapping or replacing the
    original exception.
    """
    probe = getattr(client, "ping", None)
    if not callable(probe):
        return
    try:
        setattr(exc, _MCP_TRANSPORT_PROBE_ATTR, probe)
    except (AttributeError, TypeError):
        # Third-party exception types may disallow dynamic attributes. The
        # caller then retains the historical fail-loud/isolate classification.
        return


def _mcp_transport_probe(exc: BaseException) -> Any:
    """Return transport liveness evidence attached at the MCP client boundary."""
    return getattr(exc, _MCP_TRANSPORT_PROBE_ATTR, None)


# The code the MCP SDK raises when the server ends the connection
# (``mcp_types.CONNECTION_CLOSED``; the same value on mcp 1.x).
_MCP_CONNECTION_CLOSED = -32000
_MCP_STDIO_HANDSHAKE_MODES = ("auto", "legacy")


class _HandshakeDeadlineError(TimeoutError):
    """The pool stopped waiting for the client to enter its handshake."""


def _closed_during_handshake(exc: BaseException) -> bool:
    """True when every failure in ``exc`` is the SDK's closed-connection error."""
    nested = getattr(exc, "exceptions", None)
    if isinstance(nested, tuple):
        return bool(nested) and all(_closed_during_handshake(e) for e in nested)
    return getattr(getattr(exc, "error", None), "code", None) == _MCP_CONNECTION_CLOSED


class _MCPRecoveryCapability:
    """Opaque, unforgeable proof that a proxy is authorized to recover the
    security policy it was created under.

    Minted once per authorization (`MCPConnectionPool._mint_capability`) and
    checked by IDENTITY, never by content -- an equal-content instance is not
    accepted. Only the closure `create_mcp_tool` builds holds a reference;
    it is never assigned into `Tool.mcp_config`, returned by `to_dict()`, or
    otherwise persisted, so it cannot survive serialization or be forged from
    a config dict.
    """

    __slots__ = ("security", "_transport", "_server_name")

    def __init__(
        self,
        security: MCPSecurityConfig,
        *,
        transport: dict[str, Any] | None = None,
        server_name: str | None = None,
    ) -> None:
        from lionagi.ln import copy

        self.security = security
        self._transport = copy(transport)
        self._server_name = server_name


# create_mcp_tool() wraps every tool in async def mcp_callable(**kwargs);
# this is that wrapper's own deterministic reflected schema, not remote
# descriptor metadata. See docs/internals/runtime.md.
_SYNTHETIC_MCP_WRAPPER_PARAMETERS = {
    "type": "object",
    "properties": {"kwargs": {"type": "string", "description": None}},
    "required": ["kwargs"],
}


def is_synthetic_mcp_wrapper_schema(
    mcp_tool_name: str,
    advertised_name: object,
    input_schema: object,
    description: object,
) -> bool:
    """True when a prebuilt Tool's schema is the auto-generated **kwargs
    wrapper (see the module comment above `_SYNTHETIC_MCP_WRAPPER_PARAMETERS`)."""
    return (
        advertised_name == mcp_tool_name
        and description == f"MCP tool: {mcp_tool_name}"
        and input_schema == _SYNTHETIC_MCP_WRAPPER_PARAMETERS
    )


def __getattr__(name: str) -> Any:
    if name == "MCPSecurityConfig":
        warn_removed_name("mcp-policy", module=__name__)
        return _MCPSecurityConfig
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class MCPConnectionPool:
    """Connection pool for MCP clients with fail-closed security."""

    _clients: dict[str, Any] = {}
    _configs: dict[str, dict] = {}
    _lock: Lock | None = None
    _lock_guard: threading.Lock = threading.Lock()
    _creation_locks: dict[str, Lock] = {}
    _security: MCPSecurityConfig | None = None

    @staticmethod
    def _policy_key(config: dict[str, Any], server_name: str | None = None) -> str:
        """Content fingerprint of a resolved transport config, folded into
        the client-cache key so two distinct transports never collide there.

        Callers MUST pass an already-*resolved* transport config (see
        `_resolve_config`) -- never a bare `{"server": name}` reference. This
        is NOT a security/authorization key: it is derived purely from the
        (forgeable, serializable) config, so it must never gate recovery --
        see `_MCPRecoveryCapability` for the actual recovery authority.
        """

        def typed(value, active):
            kind = type(value)
            if value is None:
                return ["none"]
            if kind in (bool, int, str):
                return [kind.__name__, value]
            if kind is float:
                return ["float", value.hex()]
            if kind not in (dict, list, tuple):
                raise ValueError(
                    f"MCP transport config contains unsupported value type {kind.__name__}"
                )
            if id(value) in active:
                raise ValueError(f"MCP transport config contains a cyclic {kind.__name__} value")
            active.add(id(value))
            try:
                if kind is dict:
                    pairs = [(typed(k, active), typed(v, active)) for k, v in value.items()]
                    pairs.sort(key=lambda pair: json.dumps(pair[0], ensure_ascii=True))
                    return ["dict", pairs]
                return [kind.__name__, [typed(item, active) for item in value]]
            finally:
                active.remove(id(value))

        material = {k: v for k, v in config.items() if not k.startswith("_")}
        blob = json.dumps(typed(material, set()), ensure_ascii=True, separators=(",", ":"))
        content_hash = compute_hash(blob)
        if server_name is not None:
            return f"{server_name}:{content_hash}"
        return content_hash

    @staticmethod
    def _security_fingerprint(security: MCPSecurityConfig) -> str:
        """Content fingerprint of an effective security decision, folded
        into the client-cache key so a trusted client and a fail-closed
        client for the same transport are never the same cache entry."""
        material = {
            "allow_commands": security.allow_commands,
            "command_allowlist": sorted(security.command_allowlist)
            if security.command_allowlist is not None
            else None,
            "allow_urls": security.allow_urls,
            "url_allowlist": sorted(security.url_allowlist)
            if security.url_allowlist is not None
            else None,
            "env_denylist_patterns": sorted(security.env_denylist_patterns),
            "filter_sensitive_env": security.filter_sensitive_env,
            "max_connections_per_server": security.max_connections_per_server,
        }
        blob = json.dumps(material, sort_keys=True, default=str)
        return compute_hash(blob)

    @classmethod
    def _effective_security(cls, security: MCPSecurityConfig | None) -> MCPSecurityConfig:
        """Precedence: explicit > process-global (`set_security_config`) >
        fail-closed default. Same precedence `_create_client` validates
        against; callers use this to derive cache keys and capabilities
        BEFORE `_create_client` runs, so a cache hit can only ever return a
        client whose key already encodes this same effective security."""
        if security is not None:
            return security
        if cls._security is not None:
            return cls._security
        return _MCPSecurityConfig()

    @classmethod
    def _mint_capability(
        cls,
        security: MCPSecurityConfig | None,
        *,
        transport: dict[str, Any] | None = None,
        server_name: str | None = None,
    ) -> _MCPRecoveryCapability:
        """Mint the recovery authorization for a newly authorized proxy,
        bound to the effective security in force at authorization time."""
        return _MCPRecoveryCapability(
            cls._effective_security(security), transport=transport, server_name=server_name
        )

    @classmethod
    def _resolve_config(cls, server_config: dict[str, Any]) -> dict[str, Any]:
        """Resolve a `{"server": name}` reference to its concrete transport
        config (command/args/env or url), loading `.mcp.json` first if the
        name hasn't been loaded yet. Inline configs pass through unchanged.

        Policy and cached-client identity must always be derived from the
        RESOLVED config returned here, never from the bare server name.
        """
        if "server" in server_config:
            server_name = server_config["server"]
            if server_name not in cls._configs:
                from lionagi.ln import copy

                snapshot = cls._load_config_snapshot(".mcp.json", [server_name])
                cls._configs.update(copy(snapshot))
            if server_name not in cls._configs:
                raise ValueError(f"Unknown MCP server: {server_name}")
            return cls._configs[server_name]
        return server_config

    @classmethod
    def _get_lock(cls) -> Lock:
        # Lazy creation avoids binding to an event loop at import time (3.10-3.11).
        if cls._lock is None:
            with cls._lock_guard:
                if cls._lock is None:
                    cls._lock = Lock()
        return cls._lock

    @classmethod
    async def _get_creation_lock(cls, cache_key: str) -> Lock:
        """The per-server guard for one cache identity. The class-wide lock
        protects only the map of guards, never a handshake."""
        async with cls._get_lock():
            lock = cls._creation_locks.get(cache_key)
            if lock is None:
                lock = Lock()
                cls._creation_locks[cache_key] = lock
            return lock

    @classmethod
    async def _cached_client(cls, cache_key: str) -> Any | None:
        async with cls._get_lock():
            client = cls._clients.get(cache_key)
            if client is None:
                return None
            if hasattr(client, "is_connected") and client.is_connected():
                return client
            del cls._clients[cache_key]
            return None

    @classmethod
    def _handshake_timeout(cls, config: dict[str, Any]) -> float:
        bound = config.get("timeout")
        if bound is None:
            return _MCP_HANDSHAKE_TIMEOUT_SECONDS
        if isinstance(bound, bool) or not isinstance(bound, (int, float)) or not bound > 0:
            # The pool ignored this key before it bounded the handshake, so a value that
            # is not a positive number of seconds falls back rather than failing a connect.
            logger.warning(
                "MCP server %r: timeout %r is not a positive number of seconds; "
                "bounding its handshake at %gs",
                cls._server_label(config),
                bound,
                _MCP_HANDSHAKE_TIMEOUT_SECONDS,
            )
            return _MCP_HANDSHAKE_TIMEOUT_SECONDS
        return float(bound)

    @staticmethod
    def _server_label(config: dict[str, Any]) -> str:
        # The host only: a server URL can carry credentials in its user info or query.
        url = config.get("url")
        if url:
            return urlparse(str(url)).hostname or "<url>"
        return str(config.get("command") or "<unknown>")

    @classmethod
    def _stdio_handshake_mode(cls, client_cls: Any, config: dict[str, Any]) -> str | None:
        # A client that negotiates the protocol era (FastMCP 4 on mcp 2.2+) opens with
        # server/discover and falls back to initialize when the server answers with an
        # error. A server config can pin "legacy" (initialize only). None: the installed
        # client takes no mode and always opens with initialize.
        mode = config.get("handshake", "auto")
        if mode not in _MCP_STDIO_HANDSHAKE_MODES:
            raise ValueError(
                f"MCP server config 'handshake' must be 'auto' or 'legacy', got {mode!r}"
            )
        try:
            takes_mode = "mode" in inspect.signature(client_cls).parameters
        except (TypeError, ValueError):
            takes_mode = False
        return mode if takes_mode else None

    @classmethod
    def _stdio_client(
        cls, client_cls: Any, transport: Any, config: dict[str, Any], mode: str | None
    ) -> Any:
        if mode is None:
            return client_cls(transport)
        logger.info("MCP server %r: stdio handshake mode %s", cls._server_label(config), mode)
        return client_cls(transport, mode=mode)

    @classmethod
    def set_security_config(cls, config: MCPSecurityConfig) -> None:
        """Set the process-global default security policy for new connections.
        Existing connected clients are unaffected; every later omitted-policy
        `get_client()`/`_create_client()` call uses this instead of the
        fail-closed default. See docs/internals/core.md#mcpconnectionpool-trust-model."""
        warn_removed("mcp-pool", name="MCPConnectionPool.set_security_config")
        cls._security = config

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.cleanup()

    @classmethod
    def load_config(cls, path: str = ".mcp.json") -> list[str]:
        """Load MCP server configurations from a .mcp.json file; returns
        only the server names declared in THIS file (see docs/internals/runtime.md
        for the _configs accumulation gotcha)."""
        from lionagi.ln import copy

        warn_removed("mcp-pool", name="MCPConnectionPool.load_config")
        snapshot = cls._load_config_snapshot(path)
        # Cache keys include transport and security fingerprints. Retain old
        # clients: an existing tool may still hold that transport, and cleanup
        # must keep the handle needed to close it.
        cls._configs.update(copy(snapshot))
        return list(snapshot)

    @classmethod
    def _load_config_snapshot(
        cls, path: str, server_names: list[str] | None = None
    ) -> dict[str, Any]:
        """Load a file once, independent of the shared name registry."""
        return read_mcp_config(path, server_names)

    @staticmethod
    def _cache_key(
        policy_key: str, security_fp: str, *, server_name: str | None, is_server: bool
    ) -> str:
        """Combine transport identity and the effective security policy."""
        if is_server:
            return f"server:{server_name}:{policy_key}:sec:{security_fp}"
        return f"inline:{policy_key}:sec:{security_fp}"

    @classmethod
    def _resolve_identity(
        cls,
        server_config: dict[str, Any],
        security: MCPSecurityConfig | None = None,
    ) -> tuple[dict[str, Any], str, str]:
        """Resolve a server config to `(config, policy_key, cache_key)`. `cache_key`
        folds in both the resolved transport and the effective-security fingerprint,
        so a trusted call and a later omitted-policy call to the same server can never
        share a cache entry. See docs/internals/core.md#mcpconnectionpool-trust-model."""
        from lionagi.ln import copy

        effective_security = cls._effective_security(security)
        security_fp = cls._security_fingerprint(effective_security)
        is_server = "server" in server_config
        if is_server:
            server_name = server_config["server"]
            config = cls._resolve_config(server_config)
            policy_key = cls._policy_key(config, server_name=server_name)
        else:
            server_name = None
            config = copy(server_config)
            policy_key = cls._policy_key(config)
        cache_key = cls._cache_key(
            policy_key, security_fp, server_name=server_name, is_server=is_server
        )
        return config, policy_key, cache_key

    @classmethod
    async def _get_or_create_client(
        cls,
        config: dict[str, Any],
        cache_key: str,
        security: MCPSecurityConfig | None,
    ) -> Any:
        cached = await cls._cached_client(cache_key)
        if cached is not None:
            return cached

        async with await cls._get_creation_lock(cache_key):
            # Another connect to the same server may have finished while this
            # one waited for its guard.
            cached = await cls._cached_client(cache_key)
            if cached is not None:
                return cached
            client = await cls._create_client(config, security=security)
            async with cls._get_lock():
                cls._clients[cache_key] = client
            return client

    @classmethod
    async def get_client(
        cls,
        server_config: dict[str, Any],
        security: MCPSecurityConfig | None = None,
        *,
        _bound_transport: dict[str, Any] | None = None,
    ) -> Any:
        """Get or create a pooled MCP client. `security=None` means the caller made
        no trust decision and never recovers a policy another caller authorized for
        this identity (see `_get_reconnect_client` for the capability-gated path).
        See docs/internals/core.md#mcpconnectionpool-trust-model."""
        warn_removed("mcp-pool", name="MCPConnectionPool.get_client")
        if security is not None and not isinstance(security, _MCPSecurityConfig):
            raise TypeError(
                "MCPConnectionPool.get_client(security=...) accepts only an "
                "MCPSecurityConfig or None; recovering a remembered policy "
                "is not available through this parameter"
            )

        if _bound_transport is not None:
            return await cls._get_bound_client(
                _bound_transport, server_config.get("server"), security
            )
        config, _policy_key, cache_key = cls._resolve_identity(server_config, security)
        return await cls._get_or_create_client(config, cache_key, security)

    @classmethod
    async def _get_bound_client(
        cls, config: dict[str, Any], server_name: str | None, security: MCPSecurityConfig | None
    ) -> Any:
        """Connect using the selected transport without resolving its alias again."""
        from lionagi.ln import copy

        if security is not None and not isinstance(security, _MCPSecurityConfig):
            raise TypeError("security must be an MCPSecurityConfig or None")
        security_fp = cls._security_fingerprint(cls._effective_security(security))
        policy_key = cls._policy_key(config, server_name=server_name)
        cache_key = cls._cache_key(
            policy_key, security_fp, server_name=server_name, is_server=server_name is not None
        )
        return await cls._get_or_create_client(copy(config), cache_key, security)

    @classmethod
    async def _get_reconnect_client(
        cls,
        server_config: dict[str, Any],
        capability: _MCPRecoveryCapability | None = None,
    ) -> Any:
        """Capability-gated reconnect: re-enters a transport under the policy a proxy
        was minted for at authorization time. Requires the exact `_MCPRecoveryCapability`
        instance minted for that proxy (identity, not content) — anything else fails
        closed. See docs/internals/core.md#mcpconnectionpool-trust-model."""
        if not isinstance(capability, _MCPRecoveryCapability):
            raise PermissionError(
                "MCP client recovery requires the authorization capability "
                "minted for this proxy at registration time; none was "
                "presented, so no policy can be recovered."
            )
        if capability._transport is not None:
            return await cls._get_bound_client(
                capability._transport, capability._server_name, capability.security
            )
        config, _policy_key, cache_key = cls._resolve_identity(server_config, capability.security)
        return await cls._get_or_create_client(config, cache_key, capability.security)

    @classmethod
    async def _create_client(
        cls,
        config: dict[str, Any],
        security: MCPSecurityConfig | None = None,
    ) -> Any:
        """Create a new MCP client from config (fail-closed)."""
        if not isinstance(config, dict):
            raise ValueError("Config must be a dictionary")

        if not any(k in config for k in ["url", "command"]):
            raise ValueError("Config must have either 'url' or 'command' key")

        effective_security = cls._effective_security(security)

        # Validate BEFORE any import or transport construction.
        pass_env: frozenset[str] = frozenset()
        if "url" in config:
            _validate_url(config["url"], effective_security)
        elif "command" in config:
            _validate_command(config["command"], effective_security)
            pass_env = _pass_env_names(config.get("pass_env", []))

        try:
            from fastmcp import Client as FastMCPClient
        except ImportError as exc:
            raise ImportError(
                "FastMCP could not be imported. Install LionAGI with the `mcp` extra "
                "(`pip install 'lionagi[mcp]'`) if it is absent; the chained exception "
                "contains the actual import failure."
            ) from exc

        transport = None
        mode = None
        if "url" in config:
            # how fastmcp tells the two ways of speaking HTTP apart
            if re.search(r"/sse(/|$)", urlparse(config["url"]).path):
                warn_removed("mcp-sse", passed_on=True)
            client = FastMCPClient(config["url"])
        elif "command" in config:
            command = config["command"]
            args = config.get("args", [])
            if not isinstance(args, list):
                raise ValueError("Config 'args' must be a list")
            # The directory the server starts in; without one it starts in this process's.
            cwd = config.get("cwd")
            if cwd is not None and not isinstance(cwd, str):
                raise ValueError("Config 'cwd' must be a string")

            # A configured server is any program; it names its own store if it needs one.
            parent = env_without_state_db_url()
            for name in sorted(pass_env):
                if name not in parent:
                    logger.debug("MCP pass_env name absent: %s", name)
            env = _env._mcp_server_env(parent, granted=pass_env)
            env.update(config.get("env", {}))

            env = _filter_env(env, effective_security)

            if not (
                config.get("debug", False) or os.environ.get("MCP_DEBUG", "").lower() == "true"
            ):
                env.setdefault("LOG_LEVEL", "ERROR")
                env.setdefault("PYTHONWARNINGS", "ignore")
                env.setdefault("FASTMCP_QUIET", "true")
                env.setdefault("MCP_QUIET", "true")

            from fastmcp.client.transports import StdioTransport

            def open_stdio(mode: str | None) -> tuple[Any, Any]:
                stdio = StdioTransport(command=command, args=args, env=env, cwd=cwd)
                return stdio, cls._stdio_client(FastMCPClient, stdio, config, mode)

            mode = cls._stdio_handshake_mode(FastMCPClient, config)
            transport, client = open_stdio(mode)
        else:
            raise ValueError("Config must have 'url' or 'command'")

        timeout = cls._handshake_timeout(config)
        try:
            await cls._enter_bounded(client, transport, config, timeout)
        except BaseException as exc:
            if mode != "auto":
                raise
            if isinstance(exc, _HandshakeDeadlineError):
                reason = "timed out"
            elif _closed_during_handshake(exc):
                reason = "closed the connection"
            else:
                raise
            logger.warning(
                "MCP server %r %s during the default handshake; "
                'retrying once with initialize ("handshake": "legacy" in its config '
                "skips the first attempt)",
                cls._server_label(config),
                reason,
            )
            transport, client = open_stdio("legacy")
            await cls._enter_bounded(client, transport, config, timeout)
        return client

    @classmethod
    async def _enter_bounded(
        cls, client: Any, transport: Any, config: dict[str, Any], timeout: float
    ) -> None:
        # FastMCP owns asyncio tasks. Do not cancel its enter task before closing
        # stdio: its cancellation cleanup can cut the SDK's process kill short.
        entering = asyncio.create_task(client.__aenter__())
        try:
            with move_on_after(timeout) as handshake:
                await shield_quietly(entering)
            if handshake.cancelled_caught:
                raise _HandshakeDeadlineError(
                    f"MCP server {cls._server_label(config)!r} did not complete its "
                    f"handshake within {timeout:g}s"
                )
        except BaseException:
            closing = asyncio.create_task(cls._close_failed_handshake(client, transport, entering))
            cancelled = None
            # Shield both AnyIO scope cancellation and repeated native Task.cancel().
            # Propagate cancellation only after the bounded cleanup finishes.
            with CancelScope(shield=True):
                while not closing.done():
                    try:
                        await shield_quietly(closing)
                    except asyncio.CancelledError as exc:
                        cancelled = exc
                closing.result()
            if cancelled is not None:
                raise cancelled from None
            raise

    @staticmethod
    async def _close_failed_handshake(client: Any, transport: Any, entering: asyncio.Task) -> None:
        with CancelScope(shield=True), move_on_after(_MCP_HANDSHAKE_CLOSE_TIMEOUT_SECONDS):
            try:
                if transport is not None:
                    # The SDK gets 2s for EOF, then 2s after SIGTERM before SIGKILL;
                    # the remaining second permits stream closure and process reap.
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await transport.close()
            finally:
                entering.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await entering
                with contextlib.suppress(Exception):
                    await client.__aexit__(None, None, None)

    @classmethod
    async def cleanup(cls):
        warn_removed("mcp-pool", name="MCPConnectionPool.cleanup")
        async with cls._get_lock():
            for cache_key, client in cls._clients.items():
                try:
                    await client.__aexit__(None, None, None)
                except Exception as e:
                    logging.debug(f"Error cleaning up MCP client {cache_key}: {e}")
            cls._clients.clear()


def create_mcp_tool(
    mcp_config: dict[str, Any],
    tool_name: str,
    capability: _MCPRecoveryCapability | None = None,
) -> Any:
    """Create an async callable wrapping MCP tool execution.

    `capability` is the recovery authorization minted for this specific
    proxy at registration time (`MCPConnectionPool._mint_capability`). It is
    captured only in this closure -- never assigned to a `Tool` field that
    gets serialized -- so a proxy rehydrated from persisted `mcp_config` has
    no capability and its calls fail closed instead of recovering a prior
    policy. Omitting it (the default) means this proxy was never authorized
    and can never recover a policy either.
    """
    warn_removed("mcp-pool", name="create_mcp_tool")

    async def mcp_callable(**kwargs):
        actual_tool_name = mcp_config.get("_original_tool_name", tool_name)

        config_for_client = {k: v for k, v in mcp_config.items() if not k.startswith("_")}

        # This is the proxy re-entering a transport it already holds (the
        # metadata stripped above is the only thing distinguishing this call
        # from a fresh load) -- recover whatever policy that transport was
        # already authorized under, via the capability-gated reconnect path.
        # This is not reachable through the public `get_client` API, and not
        # reachable at all without the capability this closure holds.
        client = await MCPConnectionPool._get_reconnect_client(config_for_client, capability)

        try:
            result = await client.call_tool(actual_tool_name, kwargs)
        except Exception as exc:
            _attach_mcp_transport_probe(exc, client)
            raise

        if hasattr(result, "content"):
            content = result.content
            if isinstance(content, list) and len(content) == 1:
                item = content[0]
                if hasattr(item, "text"):
                    return item.text
                elif isinstance(item, dict) and item.get("type") == "text":
                    return item.get("text", "")
            return content
        elif isinstance(result, list) and len(result) == 1:
            item = result[0]
            if isinstance(item, dict) and item.get("type") == "text":
                return item.get("text", "")

        return result

    mcp_callable.__name__ = tool_name
    mcp_callable.__doc__ = f"MCP tool: {tool_name}"

    return mcp_callable
