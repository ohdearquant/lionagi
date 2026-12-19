# SPDX-License-Identifier: Apache-2.0

from enum import Enum

from lionagi.service.connections.provider_config import LazyType, ProviderConfig
from lionagi.service.connections.registry import EndpointType


class ContextDevConfigs(ProviderConfig, Enum):
    SEARCH = (
        "web/search",
        ["search"],
        EndpointType.API,
        LazyType("lionhub.providers.context_dev.search:ContextSearchRequest"),
        "https://api.context.dev/v1",
        "bearer",
    )


ContextDevConfigs._PROVIDER = "context_dev"
ContextDevConfigs._PROVIDER_ALIASES = []
ContextDevConfigs._API_KEY_ENV = "CONTEXT_DEV_API_KEY"

__all__ = ("ContextDevConfigs",)
