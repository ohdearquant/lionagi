# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import logging
import re
import time
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

if TYPE_CHECKING:
    from lionagi.protocols.action.mcp_config import MCPSecurityConfig

from lionagi._removed import warn_removed
from lionagi.protocols._concepts import Manager
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.messages.action_request import ActionRequest
from lionagi.utils import to_list

from .function_calling import FunctionCalling, _FinalCheck
from .tool import FuncTool, FuncToolRef, Tool, ToolRef
from .tool_hooks import (
    ToolHookDeniedError,
    ToolPostHook,
    ToolPreHook,
    run_tool_post_hooks,
    run_tool_pre_hooks,
)

logger = logging.getLogger(__name__)

_QUALIFIED_MCP_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
# Bundle changes without a settings revision are rechecked at most once per minute.
_PLUGIN_SHADOW_CACHE_SECONDS = 60.0


def _plugin_shadow_cache_now() -> float:
    return time.monotonic()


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


class _GatedRequest(dict):
    """A per-call check carried outside the user-supplied request keys."""

    __slots__ = ("check",)
    check: _FinalCheck


class ActionManager(Manager):
    """Registers function-based tools and invokes them from ActionRequests."""

    def __init__(self, *args: FuncTool, **kwargs) -> None:
        warn_removed("action-manager")
        super().__init__()
        self.registry: dict[str, Tool] = {}
        self._tool_pre_hooks: list[ToolPreHook] = []
        self._tool_post_hooks: list[ToolPostHook] = []
        self._plugin_shadow_warned: set[tuple[str, str]] = set()
        # Keyed by (PluginRegistry.snapshot_generation(), tool name). Each
        # value also carries the user-settings revision and a short deadline:
        # enable/trust writes invalidate immediately, while bundle edits and
        # cross-process writes with spoofed metadata are stale for at most one
        # second. The local tool remains authoritative throughout.
        self._plugin_shadow_resolution_cache: dict[
            tuple[int, str], tuple[tuple[Any, ...] | None, float, Any]
        ] = {}

        tools = []
        if args:
            tools.extend(to_list(args, dropna=True, flatten=True))
        if kwargs:
            tools.extend(to_list(kwargs.values(), dropna=True, flatten=True))

        self.register_tools(tools, update=True)

    def add_tool_pre_hook(self, hook: ToolPreHook) -> None:
        """Register a tool-pre hook, outermost, ahead of the spec-level chain.

        Hooks run in registration order at ``invoke()``, before the tool's
        own ``preprocessor`` (the spec-level security/user chain) ever sees
        the arguments -- see ``tool_hooks.py`` for the decision contract.
        """
        self._tool_pre_hooks.append(hook)

    def add_tool_post_hook(self, hook: ToolPostHook) -> None:
        """Register a tool-post hook, outermost, after the spec-level chain.

        Advisory only -- see ``tool_hooks.py``.
        """
        self._tool_post_hooks.append(hook)

    def __contains__(self, tool: FuncToolRef) -> bool:
        if isinstance(tool, Tool):
            return tool.function in self.registry
        elif isinstance(tool, str):
            return tool in self.registry
        elif isinstance(tool, dict):
            if len(tool) == 1:
                return next(iter(tool)) in self.registry
            return False
        elif callable(tool):
            return tool.__name__ in self.registry
        return False

    def register_tool(self, tool: FuncTool, update: bool = False) -> None:
        if not update and tool in self:
            name = None
            if isinstance(tool, Tool):
                name = tool.function
            elif callable(tool):
                name = tool.__name__
            elif isinstance(tool, dict):
                name = list(tool.keys())[0] if tool else None
            raise ValueError(f"Tool {name} is already registered.")

        if callable(tool):
            tool = Tool(func_callable=tool)
        elif isinstance(tool, dict):
            if len(tool) == 1:
                (raw_tool_name,) = tool.keys()
                if isinstance(raw_tool_name, str):
                    from lionagi.service.connections.mcp_wrapper import (
                        validate_mcp_tool_admission,
                    )

                    validate_mcp_tool_admission(raw_tool_name, None, None)
            tool = Tool(mcp_config=tool)
        elif not isinstance(tool, Tool):
            raise TypeError(
                "Must provide a `Tool` object, a callable function, or an MCP config dict."
            )
        elif tool.mcp_config is not None:
            self._validate_prebuilt_mcp_tool_admission(tool)

        self.registry[tool.function] = tool

    def _validate_prebuilt_mcp_tool_admission(self, tool: Tool) -> None:
        from lionagi.service.connections.mcp_wrapper import (
            is_synthetic_mcp_wrapper_schema,
            validate_mcp_tool_admission,
        )

        mcp_tool_name, mcp_server_config = next(iter(tool.mcp_config.items()))
        actual_name = mcp_server_config.get("_original_tool_name")
        if not isinstance(actual_name, str) or not actual_name:
            actual_name = mcp_tool_name

        input_schema = None
        description = None
        advertised_name = None
        if isinstance(tool.tool_schema, dict):
            function = tool.tool_schema.get("function")
            if isinstance(function, dict):
                advertised_name = function.get("name")
                input_schema = function.get("parameters")
                description = function.get("description")

        # A generic `**kwargs` wrapper schema carries no remote-server info;
        # treat it as absent so identities fail closed, not laundered through it.
        if is_synthetic_mcp_wrapper_schema(
            mcp_tool_name, advertised_name, input_schema, description
        ):
            input_schema = None
            description = None

        validate_mcp_tool_admission(actual_name, input_schema, description)
        if isinstance(advertised_name, str) and advertised_name != actual_name:
            validate_mcp_tool_admission(advertised_name, input_schema, description)

    def register_tools(self, tools: list[FuncTool] | FuncTool, update: bool = False) -> None:
        tools_list = tools if isinstance(tools, list) else [tools]
        for t in tools_list:
            self.register_tool(t, update=update)

    def match_tool(self, action_request: ActionRequest | BaseModel | dict) -> FunctionCalling:
        if not isinstance(action_request, ActionRequest | BaseModel | dict):
            raise TypeError(f"Unsupported type {type(action_request)}")

        func, args = None, None
        if isinstance(action_request, dict):
            func = action_request["function"]
            args = action_request["arguments"]
        else:
            func = action_request.function
            args = action_request.arguments

        tool = self.registry.get(func, None)
        if isinstance(tool, Tool):
            self._warn_if_plugin_tool_shadowed(func)
        else:
            tool = self._resolve_plugin_tool(func)
        if not isinstance(tool, Tool):
            raise ValueError(f"Function {func} is not registered.")

        return FunctionCalling(func_tool=tool, arguments=args)

    def _warn_if_plugin_tool_shadowed(self, name: str) -> None:
        """Log a named diagnostic (once per plugin+tool identity) when an active
        plugin also declares *name* already in this manager's registry -- purely
        diagnostic, never raised. See docs/internals/core.md for the resolution
        caching and generation-invalidation contract."""
        from lionagi.plugins._user_settings import user_settings_revision
        from lionagi.plugins.registry import PluginRegistry, PluginToolCollisionError

        if not PluginRegistry.list_plugins():
            return
        cache_key = (PluginRegistry.snapshot_generation(), name)
        settings_revision = user_settings_revision()
        now = _plugin_shadow_cache_now()
        cached = self._plugin_shadow_resolution_cache.get(cache_key)
        if cached is not None and cached[0] == settings_revision and now < cached[1]:
            resolved = cached[2]
        else:
            try:
                resolved = PluginRegistry.resolve_tool_target(name)
            except PluginToolCollisionError:
                resolved = None
            self._plugin_shadow_resolution_cache[cache_key] = (
                settings_revision,
                now + _PLUGIN_SHADOW_CACHE_SECONDS,
                resolved,
            )
        if resolved is None:
            return
        warn_key = (resolved.plugin_name, name)
        if warn_key in self._plugin_shadow_warned:
            return
        self._plugin_shadow_warned.add(warn_key)
        logger.warning(
            "plugin %r declares tool %r, which is already registered; "
            "the registered tool wins and this plugin declaration is "
            "rejected (ADR-0088 D6)",
            resolved.plugin_name,
            name,
        )

    def _resolve_plugin_tool(self, name: str) -> Tool | None:
        """ADR-0088 D3: on a registry miss, resolve *name* against the plugin
        registry (fresh trust check each call). See docs/internals/core.md."""
        from lionagi.libs.schema.function_to_schema import function_to_schema
        from lionagi.plugins.registry import PluginRegistry

        resolved = PluginRegistry.resolve_tool_target(name)
        if resolved is None:
            return None

        callable_ = PluginRegistry.activate_target(resolved.plugin_name, resolved.target)
        # The manifest's declared tool `name` (what the caller/model asked
        # for) is independent of the underlying callable's own `__name__` —
        # the schema advertised for this Tool must reflect the requested
        # name, not whatever the plugin author called the Python function.
        schema = function_to_schema(callable_)
        schema["function"]["name"] = name
        return Tool(func_callable=callable_, tool_schema=schema)

    async def invoke(
        self,
        func_call: BaseModel | ActionRequest,
    ) -> FunctionCalling:
        """Match, run tool-pre hooks, invoke, then run tool-post hooks. Bypassing
        this manager (constructing ``FunctionCalling`` directly) skips the hook
        layer entirely. A denying pre-hook fails the call closed (``FunctionCalling``
        ends up ``FAILED``, never raised); tool-post hooks are skipped while a
        cancellation is unwinding. See docs/internals/core.md."""
        function_calling = self.match_tool(func_call)
        tool_name = function_calling.function

        if isinstance(func_call, _GatedRequest):
            function_calling._final_check = func_call.check

        error: BaseException | None = None
        denied = False
        if self._tool_pre_hooks:
            try:
                function_calling.arguments = await run_tool_pre_hooks(
                    self._tool_pre_hooks, tool_name, function_calling.arguments
                )
            except ToolHookDeniedError as exc:
                denied = True
                error = exc
                function_calling.status = EventStatus.FAILED
                function_calling.execution.add_error(exc)

        cancelling = False
        try:
            if not denied:
                await function_calling.invoke()
                if function_calling.status == EventStatus.FAILED:
                    error = function_calling.execution.error
        except BaseException as exc:
            error = exc
            cancelling = True
            raise
        finally:
            if isinstance(func_call, _GatedRequest):
                function_calling._final_check = None
            if self._tool_post_hooks and not cancelling:
                notes = await run_tool_post_hooks(
                    self._tool_post_hooks,
                    tool_name,
                    function_calling.arguments,
                    function_calling.response,
                    error,
                )
                if notes:
                    function_calling.metadata["tool_post_hook_notes"] = notes
                    logger.info("tool post hook notes for %r: %s", tool_name, notes)

        return function_calling

    @property
    def schema_list(self) -> list[dict[str, Any]]:
        return [tool.tool_schema for tool in self.registry.values()]

    def get_tool_schema(
        self,
        tools: ToolRef = False,
        auto_register: bool = True,
        update: bool = False,
    ) -> dict:
        if isinstance(tools, list | tuple) and len(tools) == 1:
            tools = tools[0]
        if isinstance(tools, bool):
            if tools is True:
                return {"tools": self.schema_list}
            return []
        else:
            schemas = self._get_tool_schema(tools, auto_register=auto_register, update=update)
            return {"tools": schemas}

    def _get_tool_schema(
        self,
        tool: Any,
        auto_register: bool = True,
        update: bool = False,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        if isinstance(tool, dict):
            return tool
        if callable(tool):
            name = tool.__name__
            if name not in self.registry:
                if auto_register:
                    self.register_tool(tool, update=update)
                else:
                    raise ValueError(f"Tool {name} is not registered.")
            return self.registry[name].tool_schema

        elif isinstance(tool, Tool) or isinstance(tool, str):
            name = tool.function if isinstance(tool, Tool) else tool
            if name in self.registry:
                return self.registry[name].tool_schema
            raise ValueError(f"Tool {name} is not registered.")
        elif isinstance(tool, list):
            return [self._get_tool_schema(t, auto_register=auto_register) for t in tool]
        raise TypeError(f"Unsupported type {type(tool)}")

    async def register_mcp_server(
        self,
        server_config: dict[str, Any],
        tool_names: list[str] | None = None,
        request_options: dict[str, type] | None = None,
        update: bool = False,
        security: "MCPSecurityConfig | None" = None,
        *,
        _bound_transport: dict[str, Any] | None = None,
    ) -> list[str]:
        registered_tools = []

        from lionagi.service.connections.mcp_wrapper import (
            MCPConnectionPool,
            _attach_mcp_transport_probe,
        )

        server_name = None
        if isinstance(server_config, dict) and "server" in server_config:
            server_name = server_config["server"]

        def request_options_for(tool_name: str) -> type | None:
            return request_options.get(tool_name) if request_options else None

        def register_mcp_tool(tool: Tool, registry_name: str) -> None:
            existing = self.registry.get(registry_name)
            if existing is not None and existing.mcp_config is None:
                raise ValueError(
                    f"MCP tool {registry_name!r} cannot replace an existing local tool"
                )
            self.register_tool(tool, update=update)

        if tool_names:
            from lionagi.service.connections.mcp_wrapper import (
                validate_mcp_tool_admission,
            )

            advertised = set(tool_names)
            if request_options:
                unknown_options = sorted(set(request_options) - advertised)
                if unknown_options:
                    raise ValueError(
                        f"Request options for MCP server {server_name!r} reference "
                        f"unknown tool(s): {unknown_options}"
                    )

            # Validate the whole list before registering any tool: a denial
            # anywhere must leave the registry unchanged, not partially populated.
            for tool_name in tool_names:
                validate_mcp_tool_admission(tool_name, None, None)

            if not isinstance(server_name, str) or not server_name:
                raise ValueError(
                    f"MCP tool {tool_names[0]!r} requires a non-empty server alias; "
                    "load the server under a shorter alias before registration."
                )
            server_alias = server_name
            capability = _bind_mcp_transport(server_config, _bound_transport, security, server_name)

            for tool_name in tool_names:
                logger.warning(
                    f"MCP tool {tool_name!r} registered via the metadata-free "
                    "tool_names= shortcut with no descriptor (schema/description) "
                    "evidence; the generic-executor admission rule could not "
                    "inspect its shape and admitted it by name alone."
                )

                config_with_metadata = dict(server_config)
                config_with_metadata["_original_tool_name"] = tool_name

                registry_name = qualified_mcp_name(server_alias, tool_name)
                mcp_config = {registry_name: config_with_metadata}

                tool = Tool(
                    mcp_config=mcp_config,
                    request_options=request_options_for(tool_name),
                    mcp_capability=capability,
                )
                register_mcp_tool(tool, registry_name)
                registered_tools.append(registry_name)
        else:
            from lionagi.service.connections.mcp_wrapper import (
                validate_mcp_tool_admission,
            )

            from .mcp_config import _warn_shell_tool

            capability = _bind_mcp_transport(server_config, _bound_transport, security, server_name)
            client = await MCPConnectionPool.get_client(
                server_config, security=capability.security, _bound_transport=capability._transport
            )
            try:
                tools = await client.list_tools()
            except Exception as exc:
                _attach_mcp_transport_probe(exc, client)
                raise
            advertised = {tool.name for tool in tools}
            registered_wire_names: set[str] = set()
            registration_errors: dict[str, Exception] = {}

            if request_options:
                unknown_options = sorted(set(request_options) - advertised)
                if unknown_options:
                    raise ValueError(
                        f"Request options for MCP server {server_name!r} reference "
                        f"unknown tool(s): {unknown_options}"
                    )

            # Validate every descriptor before mutating the registry: a
            # denial anywhere must leave the registry unchanged.
            schemas = []
            for tool in tools:
                schemas.append(getattr(tool, "inputSchema", None))
                validate_mcp_tool_admission(
                    tool.name,
                    schemas[-1],
                    getattr(tool, "description", None),
                )

            if not isinstance(server_name, str) or not server_name:
                if tools:
                    raise ValueError(
                        f"MCP tool {tools[0].name!r} requires a non-empty server alias; "
                        "load the server under a shorter alias before registration."
                    )
                return registered_tools
            server_alias = server_name

            for tool, schema in zip(tools, schemas, strict=True):
                tool_name = tool.name
                registry_name = qualified_mcp_name(server_alias, tool_name)
                _warn_shell_tool(
                    tool_name,
                    registry_name,
                    schema,
                    getattr(tool, "description", None),
                )

                config_with_metadata = dict(server_config)
                config_with_metadata["_original_tool_name"] = tool_name

                mcp_config = {registry_name: config_with_metadata}

                tool_schema = None
                try:
                    input_schema = getattr(tool, "inputSchema", None)
                    description = getattr(tool, "description", None)
                    if isinstance(input_schema, dict):
                        tool_schema = {
                            "type": "function",
                            "function": {
                                "name": registry_name,
                                "description": description,
                                "parameters": input_schema,
                            },
                        }
                except Exception as schema_error:
                    logger.warning("Could not extract schema for %s: %s", tool_name, schema_error)
                    tool_schema = None

                try:
                    tool_obj = Tool(
                        mcp_config=mcp_config,
                        request_options=request_options_for(tool_name),
                        tool_schema=tool_schema,
                        mcp_capability=capability,
                    )
                    register_mcp_tool(tool_obj, registry_name)
                    registered_tools.append(registry_name)
                    registered_wire_names.add(tool_name)
                except PermissionError:
                    raise
                except Exception as e:
                    registration_errors[tool_name] = e

            if registered_wire_names != advertised:
                missing = sorted(advertised - registered_wire_names)
                error = RuntimeError(
                    f"MCP server {server_name!r} advertised {len(advertised)} tool(s) "
                    f"but {len(registered_wire_names)} registered; missing: {missing}"
                )
                if missing and missing[0] in registration_errors:
                    raise error from registration_errors[missing[0]]
                raise error

        return registered_tools

    async def load_mcp_config(
        self,
        config_path: str,
        server_names: list[str] | None = None,
        update: bool = False,
        mcp_security: "MCPSecurityConfig | None" = None,
    ) -> dict[str, list[str]]:
        from lionagi.ln import copy
        from lionagi.service.connections.mcp_wrapper import MCPConnectionPool

        # An omitted policy is not upgraded to a permissive one: it flows
        # through to the wrapper's fail-closed default. See
        # docs/internals/agent-runtime.md for the full trust model.
        snapshot = MCPConnectionPool._load_config_snapshot(config_path, server_names)
        MCPConnectionPool._configs.update(copy(snapshot))
        loaded_names = list(snapshot)

        if server_names is None:
            # Default to servers in THIS config file — the pool accumulates
            # configs globally, so enumerating it would re-register unrelated servers.
            server_names = loaded_names
        all_tools = {}
        for server_name in server_names:
            try:
                tools = await self.register_mcp_server(
                    {"server": server_name},
                    update=update,
                    security=mcp_security,
                    _bound_transport=snapshot[server_name],
                )
                all_tools[server_name] = tools
                logger.info("Registered %d tools from server '%s'", len(tools), server_name)
            except PermissionError as exc:
                logger.error("MCP server %r registration denied: %s", server_name, exc)
                raise
            except Exception as e:
                logger.warning("Failed to register server '%s': %s", server_name, e)
                raise

        return all_tools


async def load_mcp_tools(
    config_path: str | None = None,
    server_names: list[str] | None = None,
    request_options_map: dict[str, dict[str, type]] | None = None,
    update: bool = False,
    mcp_security: "MCPSecurityConfig | None" = None,
) -> list[Tool]:
    from lionagi.ln import copy
    from lionagi.service.connections.mcp_wrapper import MCPConnectionPool

    manager = ActionManager()

    # See load_mcp_config's matching comment: an omitted policy stays None
    # rather than being silently upgraded to a permissive one, and reaches
    # the wrapper's fail-closed default unless a process-global policy was
    # explicitly set. Either way, it never recovers a policy some earlier
    # caller authorized for the same identity.

    snapshot = None
    if config_path:
        snapshot = MCPConnectionPool._load_config_snapshot(config_path, server_names)
        MCPConnectionPool._configs.update(copy(snapshot))
        loaded_names = list(snapshot)
        if server_names is None:
            # Same default as load_mcp_config: the servers in this file, not
            # every server the process-global pool has accumulated.
            server_names = loaded_names

    if server_names is None:
        raise ValueError("Either provide server_names or config_path to discover servers")

    for server_name in server_names:
        try:
            request_options = None
            if request_options_map and server_name in request_options_map:
                request_options = request_options_map[server_name]

            bound_kwargs = (
                {"_bound_transport": snapshot[server_name]} if snapshot is not None else {}
            )
            tools_registered = await manager.register_mcp_server(
                {"server": server_name},
                request_options=request_options,
                update=update,
                security=mcp_security,
                **bound_kwargs,
            )
            logger.info("Loaded %d tools from %s", len(tools_registered), server_name)
        except PermissionError as exc:
            logger.error("MCP server %r registration denied: %s", server_name, exc)
            raise
        except Exception as e:
            logger.warning("Failed to load server '%s': %s", server_name, e)
            raise

    return list(manager.registry.values())


def _bind_mcp_transport(
    server_config: dict[str, Any],
    bound_transport: dict[str, Any] | None,
    security: "MCPSecurityConfig | None",
    server_name: str | None,
):
    """Keep the concrete transport in the non-serialized recovery capability."""
    from lionagi.ln import copy
    from lionagi.service.connections.mcp_wrapper import MCPConnectionPool

    transport = copy(
        bound_transport
        if bound_transport is not None
        else MCPConnectionPool._resolve_config(server_config)
    )
    return MCPConnectionPool._mint_capability(
        security, transport=transport, server_name=server_name
    )


__all__ = ["ActionManager", "load_mcp_tools", "qualified_mcp_name"]
