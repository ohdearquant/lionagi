# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import TYPE_CHECKING

from . import ln as ln
from .ln._lazy_init import lazy_import
from .ln.types import DataClass, Operable, Params, Spec, Undefined, Unset
from .version import __version__

if TYPE_CHECKING:
    from pydantic import BaseModel, Field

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
    from .conversation import Branch, Session, iModel, load_mcp_tools
    from .ln import alcall, json_dumps, lcall, to_dict, to_list
    from .models.field_model import FieldModel
    from .models.operable_model import OperableModel
    from .operations.builder import OperationGraphBuilder as Builder
    from .operations.node import Operation
    from .protocols.action.mcp_config import MCPSecurityConfig
    from .protocols.context_providers import (
        ContextProvider,
        ContextProviderRegistry,
        ProviderReport,
    )
    from .protocols.generic.element import Element
    from .protocols.generic.event import Event
    from .protocols.generic.pile import Pile
    from .protocols.generic.progression import Progression
    from .protocols.graph.edge import Edge
    from .protocols.graph.graph import Graph
    from .protocols.graph.node import Node
    from .protocols.memory import InMemoryStore, MemoryItem, MemoryQuery, MemoryStore
    from .protocols.messages import Message

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_LAZY_MAP: dict[str, tuple[str, str | None]] = {
    "Session": ("conversation.session", "Session"),
    "Branch": ("conversation.branch", "Branch"),
    "iModel": ("conversation.model", "iModel"),
    "Builder": ("operations.builder", "OperationGraphBuilder"),
    "Operation": ("operations.node", "Operation"),
    "load_mcp_tools": ("conversation", "load_mcp_tools"),
    "MCPSecurityConfig": ("protocols.action.mcp_config", "MCPSecurityConfig"),
    "FieldModel": ("models.field_model", "FieldModel"),
    "OperableModel": ("models.operable_model", "OperableModel"),
    "Element": ("protocols.generic.element", "Element"),
    "Pile": ("protocols.generic.pile", "Pile"),
    "Progression": ("protocols.generic.progression", "Progression"),
    "Node": ("protocols.graph.node", "Node"),
    "Edge": ("protocols.graph.edge", "Edge"),
    "Graph": ("protocols.graph.graph", "Graph"),
    "Event": ("protocols.generic.event", "Event"),
    "Message": ("protocols.messages", "Message"),
    "MemoryItem": ("protocols.memory", "MemoryItem"),
    "MemoryQuery": ("protocols.memory", "MemoryQuery"),
    "MemoryStore": ("protocols.memory", "MemoryStore"),
    "InMemoryStore": ("protocols.memory", "InMemoryStore"),
    "ContextProvider": ("protocols.context_providers", "ContextProvider"),
    "ContextProviderRegistry": ("protocols.context_providers", "ContextProviderRegistry"),
    "ProviderReport": ("protocols.context_providers", "ProviderReport"),
    "alcall": ("ln", "alcall"),
    "lcall": ("ln", "lcall"),
    "to_list": ("ln", "to_list"),
    "to_dict": ("ln", "to_dict"),
    "json_dumps": ("ln", "json_dumps"),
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


def __getattr__(name: str):
    if name in ("BaseModel", "Field"):
        from pydantic import BaseModel, Field

        globals()["BaseModel"] = BaseModel
        globals()["Field"] = Field
        return BaseModel if name == "BaseModel" else Field
    return lazy_import(name, _LAZY_MAP, __name__, globals())


__all__ = (
    "__version__",
    "Adaptable",
    "AdapterError",
    "AdapterRegistry",
    "AsyncAdaptable",
    "AsyncAdapterRegistry",
    "BaseModel",
    "Branch",
    "Builder",
    "ContextProvider",
    "ContextProviderRegistry",
    "CsvAdapter",
    "DataClass",
    "Edge",
    "Element",
    "Event",
    "Field",
    "FieldModel",
    "Graph",
    "InMemoryStore",
    "JsonAdapter",
    "MCPSecurityConfig",
    "MemoryItem",
    "MemoryQuery",
    "MemoryStore",
    "Message",
    "Node",
    "Operable",
    "OperableModel",
    "Operation",
    "Params",
    "Pile",
    "Progression",
    "ProviderReport",
    "Session",
    "Spec",
    "TomlAdapter",
    "Undefined",
    "Unset",
    "alcall",
    "iModel",
    "json_dumps",
    "lcall",
    "ln",
    "load_mcp_tools",
    "logger",
    "to_dict",
    "to_list",
)
