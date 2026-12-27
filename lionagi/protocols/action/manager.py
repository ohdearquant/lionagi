# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import logging
import re
import time
from typing import Any

from pydantic import BaseModel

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

        Hooks run in registration order at ``invoke()``; see ``tool_hooks.py`` for
        the decision contract.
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
            raise ValueError(f"Tool {name} is already registered.")

        if callable(tool):
            tool = Tool(func_callable=tool)
        elif not isinstance(tool, Tool):
            raise TypeError("Must provide a `Tool` object or a callable function.")

        self.registry[tool.function] = tool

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


def __getattr__(name: str) -> Any:
    if name == "load_mcp_tools":  # which lionagi.conversation defines, over this module
        from lionagi.conversation import load_mcp_tools

        return load_mcp_tools
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["ActionManager", "load_mcp_tools", "qualified_mcp_name"]  # noqa: F822 -- by __getattr__
