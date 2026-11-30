# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from enum import Enum

from lionagi.service.connections.provider_config import LazyType, ProviderConfig
from lionagi.service.connections.registry import EndpointType
from lionhub.providers._model_data import provider_models


class NvidiaNimConfigs(ProviderConfig, Enum):
    CHAT = (
        "chat/completions",
        ["chat"],
        EndpointType.API,
        LazyType("lionagi.service.connections._chat_schemas:OpenAIChatCompletionsRequest"),
        "https://integrate.api.nvidia.com/v1",
        "bearer",
    )
    EMBED = (
        "embeddings",
        ["embed"],
        EndpointType.API,
        LazyType("lionhub.providers.nvidia_nim.embed:NvidiaNimEmbeddingRequest"),
        "https://integrate.api.nvidia.com/v1",
        "bearer",
    )


NvidiaNimConfigs._PROVIDER = "nvidia_nim"
NvidiaNimConfigs._PROVIDER_ALIASES = ["nvidia", "nim"]
NvidiaNimConfigs._API_KEY_ENV = "NVIDIA_NIM_API_KEY"


# The windows are data in this package's models.yaml.
CONTEXT_WINDOWS: dict[str, int] = provider_models(__package__, "nvidia_nim").context_windows()

__all__ = ("NvidiaNimConfigs", "CONTEXT_WINDOWS")
