# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import warnings
from typing import TYPE_CHECKING

from lionagi._deprecation import KEPT_USE_REMOVAL_RELEASE

from .agentic_endpoint import AgenticEndpoint
from .api_calling import APICalling
from .endpoint import Endpoint
from .endpoint_config import EndpointConfig
from .header_factory import HeaderFactory
from .match_endpoint import match_endpoint
from .mcp_wrapper import MCPConnectionPool, create_mcp_tool
from .provider_config import LazyType, ProviderConfig
from .registry import (
    EndpointMeta,
    EndpointRegistry,
    EndpointType,
    ProviderAliasCollisionError,
    ProviderNotFoundError,
    register_endpoint,
)

__all__ = (
    "AgenticEndpoint",
    "APICalling",
    "CLIEndpoint",
    "Endpoint",
    "EndpointConfig",
    "HeaderFactory",
    "match_endpoint",
    "MCPConnectionPool",
    "MCPSecurityConfig",
    "create_mcp_tool",
    "EndpointMeta",
    "EndpointRegistry",
    "EndpointType",
    "LazyType",
    "ProviderAliasCollisionError",
    "ProviderConfig",
    "ProviderNotFoundError",
    "register_endpoint",
    "compose_provider_catalog",
)

if TYPE_CHECKING:
    from lionagi.protocols.action.mcp_config import MCPSecurityConfig

    from .provider_catalog import compose_provider_catalog


def __getattr__(name: str):
    # Resolved on first use so that importing this package does not load the catalog module.
    if name == "compose_provider_catalog":
        from .provider_catalog import compose_provider_catalog

        return compose_provider_catalog
    if name == "MCPSecurityConfig":
        from lionagi._removed import warn_removed_name
        from lionagi.protocols.action.mcp_config import MCPSecurityConfig

        warn_removed_name("mcp-policy", module=__name__)
        return MCPSecurityConfig
    if name == "CLIEndpoint":
        warnings.warn(
            f"CLIEndpoint is deprecated and will be removed in lionagi {KEPT_USE_REMOVAL_RELEASE}. "
            "Use AgenticEndpoint from lionagi.service.connections instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        # Cache to prevent double-fire from importlib _handle_fromlist.
        import sys

        sys.modules[__name__].__dict__["CLIEndpoint"] = AgenticEndpoint
        return AgenticEndpoint
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
