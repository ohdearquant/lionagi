# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import TYPE_CHECKING

from . import ln as ln
from ._moved import install as _install_moved
from .ln._lazy_init import lazy_import
from .ln.types import DataClass, Params, Undefined, Unset
from .version import __version__

_install_moved()

if TYPE_CHECKING:
    from pydantic import BaseModel, Field

    from . import _types as types
    from .adapters import (
        Adaptable,
        AdapterError,
        AdapterRegistry,
        AsyncAdaptable,
        AsyncAdapterRegistry,
        CsvAdapter,
        JsonAdapter,
        TomlAdapter,
    )
    from .ln import alcall, json_dumps, lcall, to_dict, to_list
    from .models.field_model import FieldModel
    from .models.operable_model import OperableModel
    from .operations.builder import OperationGraphBuilder as Builder
    from .operations.node import Operation
    from .protocols.action.lion_tool import LionTool
    from .protocols.action.manager import load_mcp_tools
    from .protocols.action.mcp_config import MCPSecurityConfig
    from .protocols.action.tool import Tool
    from .protocols.action.tool_hooks import ActionGovernanceDeniedError
    from .protocols.context_providers import (
        ContextProvider,
        ContextProviderRegistry,
        ProviderReport,
    )
    from .protocols.flow_requests import EscalationRequest, SpawnRequest
    from .protocols.memory import InMemoryStore, MemoryItem, MemoryQuery, MemoryStore
    from .protocols.messages import (
        ActionRequest,
        ActionResponse,
        AssistantResponse,
        Instruction,
        Message,
        System,
        create_message,
    )
    from .protocols.types import Edge, Element, Event, Graph, Node, Pile, Progression
    from .service.broadcaster import Broadcaster
    from .service.hooks import HookedEvent, HookRegistry
    from .service.imodel import iModel
    from .session.branch import Branch
    from .session.session import Session

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_LAZY_MAP: dict[str, tuple[str, str | None]] = {
    "Session": ("session.session", "Session"),
    "Branch": ("session.branch", "Branch"),
    "iModel": ("service.imodel", "iModel"),
    "Builder": ("operations.builder", "OperationGraphBuilder"),
    "Operation": ("operations.node", "Operation"),
    "load_mcp_tools": ("protocols.action.manager", "load_mcp_tools"),
    "MCPSecurityConfig": ("protocols.action.mcp_config", "MCPSecurityConfig"),
    "FieldModel": ("models.field_model", "FieldModel"),
    "OperableModel": ("models.operable_model", "OperableModel"),
    "Operable": ("ln.types", "Operable"),
    "Spec": ("ln.types", "Spec"),
    "Element": ("protocols.generic.element", "Element"),
    "Pile": ("protocols.generic.pile", "Pile"),
    "Progression": ("protocols.generic.progression", "Progression"),
    "Node": ("protocols.graph.node", "Node"),
    "Edge": ("protocols.graph.edge", "Edge"),
    "Graph": ("protocols.graph.graph", "Graph"),
    "Event": ("protocols.generic.event", "Event"),
    "Message": ("protocols.messages", "Message"),
    "System": ("protocols.messages", "System"),
    "Instruction": ("protocols.messages", "Instruction"),
    "AssistantResponse": ("protocols.messages", "AssistantResponse"),
    "ActionRequest": ("protocols.messages", "ActionRequest"),
    "ActionResponse": ("protocols.messages", "ActionResponse"),
    "Tool": ("protocols.action.tool", "Tool"),
    "LionTool": ("protocols.action.lion_tool", "LionTool"),
    "ActionGovernanceDeniedError": ("protocols.action.tool_hooks", "ActionGovernanceDeniedError"),
    "SpawnRequest": ("protocols.flow_requests", "SpawnRequest"),
    "EscalationRequest": ("protocols.flow_requests", "EscalationRequest"),
    "MemoryItem": ("protocols.memory", "MemoryItem"),
    "MemoryQuery": ("protocols.memory", "MemoryQuery"),
    "MemoryStore": ("protocols.memory", "MemoryStore"),
    "InMemoryStore": ("protocols.memory", "InMemoryStore"),
    "ContextProvider": ("protocols.context_providers", "ContextProvider"),
    "ContextProviderRegistry": ("protocols.context_providers", "ContextProviderRegistry"),
    "ProviderReport": ("protocols.context_providers", "ProviderReport"),
    "create_message": ("protocols.messages.manager", "create_message"),
    "HookRegistry": ("service.hooks.hook_registry", "HookRegistry"),
    "HookedEvent": ("service.hooks.hooked_event", "HookedEvent"),
    "Broadcaster": ("service.broadcaster", "Broadcaster"),
    "alcall": ("ln", "alcall"),
    "lcall": ("ln", "lcall"),
    "to_list": ("ln", "to_list"),
    "to_dict": ("ln", "to_dict"),
    "json_dumps": ("ln", "json_dumps"),
    # lndl — Lion Notation Definition Language
    "LNDLOutput": ("lndl", "LNDLOutput"),
    "LNDLError": ("lndl", "LNDLError"),
    "MissingLvarError": ("lndl", "MissingLvarError"),
    "MissingFieldError": ("lndl", "MissingFieldError"),
    "TypeMismatchError": ("lndl", "TypeMismatchError"),
    "InvalidConstructorError": ("lndl", "InvalidConstructorError"),
    "get_lndl_system_prompt": ("lndl", "get_lndl_system_prompt"),
    "extract_lndl_blocks": ("lndl", "extract_lndl_blocks"),
    "normalize_lndl_text": ("lndl", "normalize_lndl_text"),
    # adapters — inlined adapter stack
    "AdapterRegistry": ("adapters", "AdapterRegistry"),
    "AsyncAdapterRegistry": ("adapters", "AsyncAdapterRegistry"),
    "Adaptable": ("adapters", "Adaptable"),
    "AsyncAdaptable": ("adapters", "AsyncAdaptable"),
    "AdapterError": ("adapters", "AdapterError"),
    "JsonAdapter": ("adapters", "JsonAdapter"),
    "CsvAdapter": ("adapters", "CsvAdapter"),
    "TomlAdapter": ("adapters", "TomlAdapter"),
}

_LNDL_ROOT_NAMES = frozenset(name for name, (module, _) in _LAZY_MAP.items() if module == "lndl")


def _lndl_root_name(name: str):
    """Return a root LNDL name from the package it moved to, warning by that name.

    The destination and removal release come from the move table row for ``lionagi.lndl``.
    The destination is imported directly, so the module-level move warning does not stand in
    for this name's own warning.
    """
    import importlib
    import warnings

    from ._moved import HUB_STAYS, _row

    row = _row(f"{__name__}.lndl")
    try:
        module = importlib.import_module(row.new)
    except ImportError:
        # Without the hub, the old path reports the missing installation as it always has.
        return lazy_import(name, _LAZY_MAP, __name__, globals())
    value = getattr(module, name)
    warnings.warn(
        f"lionagi.{name} is deprecated and will be removed in lionagi {row.removed_in}; "
        f"import {name} from {row.new} instead. {HUB_STAYS}",
        DeprecationWarning,
        stacklevel=3,
    )
    globals()[name] = value
    return value


def __getattr__(name: str):
    if name in ("BaseModel", "Field"):
        from pydantic import BaseModel, Field

        globals()["BaseModel"] = BaseModel
        globals()["Field"] = Field
        return BaseModel if name == "BaseModel" else Field
    if name == "types":
        from . import _types as types

        globals()["types"] = types
        return types
    if name == "create_message":
        # Its own function, so the warning names this spelling.
        from .protocols.messages.manager import _deprecated_create_message

        value = globals()[name] = _deprecated_create_message("lionagi.create_message")
        return value
    if name in _LNDL_ROOT_NAMES:
        return _lndl_root_name(name)
    if name in ("Broadcaster", "HookRegistry", "HookedEvent"):
        from ._removed import warn_removed_name

        warn_removed_name("root-name", name=name)
        # Not kept in the module, so each line that takes the name is told.
        return lazy_import(name, _LAZY_MAP, __name__, {"__package__": __name__})
    if name in _LAZY_MAP:
        from ._removed import LEFT, warn_removed_name

        if instead := LEFT[__name__].get(name):
            warn_removed_name("name", name=name, module=__name__, instead=instead)
            return lazy_import(name, _LAZY_MAP, __name__, {"__package__": __name__})
    return lazy_import(name, _LAZY_MAP, __name__, globals())


__all__ = (
    "__version__",
    "ActionGovernanceDeniedError",
    "ActionRequest",
    "ActionResponse",
    "Adaptable",
    "AdapterError",
    "AdapterRegistry",
    "AssistantResponse",
    "AsyncAdaptable",
    "AsyncAdapterRegistry",
    "BaseModel",
    "Branch",
    "Broadcaster",
    "Builder",
    "ContextProvider",
    "ContextProviderRegistry",
    "CsvAdapter",
    "DataClass",
    "Edge",
    "Element",
    "EscalationRequest",
    "Event",
    "Field",
    "FieldModel",
    "Graph",
    "HookRegistry",
    "HookedEvent",
    "InMemoryStore",
    "Instruction",
    "InvalidConstructorError",
    "JsonAdapter",
    "LNDLError",
    "LNDLOutput",
    "LionTool",
    "MCPSecurityConfig",
    "MemoryItem",
    "MemoryQuery",
    "MemoryStore",
    "Message",
    "MissingFieldError",
    "MissingLvarError",
    "Node",
    "Operable",
    "OperableModel",
    "Operation",
    "Params",
    "Pile",
    "Progression",
    "ProviderReport",
    "Session",
    "SpawnRequest",
    "Spec",
    "System",
    "TomlAdapter",
    "Tool",
    "TypeMismatchError",
    "Undefined",
    "Unset",
    "alcall",
    "create_message",
    "extract_lndl_blocks",
    "get_lndl_system_prompt",
    "iModel",
    "json_dumps",
    "lcall",
    "ln",
    "load_mcp_tools",
    "logger",
    "normalize_lndl_text",
    "to_dict",
    "to_list",
    "types",
)
