# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import TYPE_CHECKING

from . import ln as ln
from .ln._lazy_init import lazy_import
from .ln.types import DataClass, Params, Undefined, Unset
from .version import __version__

if TYPE_CHECKING:
    from pydantic import BaseModel, Field

    from ._errors import (
        ConfigurationError,
        EmptyOutgoingContentError,
        ExecutionError,
        InputTokenCapError,
        LionError,
        NotFoundError,
        OperationError,
        RequestRefusedError,
    )
    from .conversation import Branch, Session, iModel, load_mcp_tools
    from .ln import alcall, json_dumps, lcall, to_dict, to_list
    from .operations.builder import Builder
    from .operations.node import Operation
    from .protocols.action.mcp_config import MCPSecurityConfig
    from .protocols.context_providers import (
        ContextProvider,
        ContextProviderRegistry,
        ProviderReport,
    )
    from .protocols.generic.element import Element
    from .protocols.memory import InMemoryStore, MemoryItem, MemoryQuery, MemoryStore
    from .protocols.messages import Message

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_LAZY_MAP: dict[str, tuple[str, str | None]] = {
    "Session": ("conversation.session", "Session"),
    "Branch": ("conversation.branch", "Branch"),
    "iModel": ("conversation.model", "iModel"),
    "Builder": ("operations.builder", "Builder"),
    "Operation": ("operations.node", "Operation"),
    "load_mcp_tools": ("conversation", "load_mcp_tools"),
    "MCPSecurityConfig": ("protocols.action.mcp_config", "MCPSecurityConfig"),
    "Element": ("protocols.generic.element", "Element"),
    "Message": ("protocols.messages", "Message"),
    "MemoryItem": ("protocols.memory", "MemoryItem"),
    "MemoryQuery": ("protocols.memory", "MemoryQuery"),
    "MemoryStore": ("protocols.memory", "MemoryStore"),
    "InMemoryStore": ("protocols.memory", "InMemoryStore"),
    "ContextProvider": ("protocols.context_providers", "ContextProvider"),
    "ContextProviderRegistry": ("protocols.context_providers", "ContextProviderRegistry"),
    "ProviderReport": ("protocols.context_providers", "ProviderReport"),
    "ConfigurationError": ("_errors", "ConfigurationError"),
    "EmptyOutgoingContentError": ("_errors", "EmptyOutgoingContentError"),
    "ExecutionError": ("_errors", "ExecutionError"),
    "InputTokenCapError": ("_errors", "InputTokenCapError"),
    "LionError": ("_errors", "LionError"),
    "NotFoundError": ("_errors", "NotFoundError"),
    "OperationError": ("_errors", "OperationError"),
    "RequestRefusedError": ("_errors", "RequestRefusedError"),
    "alcall": ("ln", "alcall"),
    "lcall": ("ln", "lcall"),
    "to_list": ("ln", "to_list"),
    "to_dict": ("ln", "to_dict"),
    "json_dumps": ("ln", "json_dumps"),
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
    "BaseModel",
    "Branch",
    "Builder",
    "ConfigurationError",
    "ContextProvider",
    "ContextProviderRegistry",
    "DataClass",
    "Element",
    "EmptyOutgoingContentError",
    "ExecutionError",
    "Field",
    "InMemoryStore",
    "InputTokenCapError",
    "LionError",
    "MCPSecurityConfig",
    "MemoryItem",
    "MemoryQuery",
    "MemoryStore",
    "Message",
    "NotFoundError",
    "Operation",
    "OperationError",
    "Params",
    "ProviderReport",
    "RequestRefusedError",
    "Session",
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
