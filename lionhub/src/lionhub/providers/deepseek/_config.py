# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from enum import Enum

from lionagi.service.connections.provider_config import LazyType, ProviderConfig
from lionagi.service.connections.registry import EndpointType
from lionhub.providers._model_data import provider_models


class DeepSeekConfigs(ProviderConfig, Enum):
    CHAT = (
        "chat/completions",
        ["chat"],
        EndpointType.API,
        LazyType("lionhub.providers.deepseek.chat:DeepseekChatCompletionsRequest"),
        "https://api.deepseek.com/v1",
        "bearer",
    )


DeepSeekConfigs._PROVIDER = "deepseek"
DeepSeekConfigs._PROVIDER_ALIASES = []
DeepSeekConfigs._API_KEY_ENV = "DEEPSEEK_API_KEY"


# The windows are data in this package's models.yaml.
CONTEXT_WINDOWS: dict[str, int] = provider_models(__package__, "deepseek").context_windows()

__all__ = ("DeepSeekConfigs", "CONTEXT_WINDOWS")
