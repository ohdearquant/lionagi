# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from enum import Enum

from lionagi.service.connections.provider_config import LazyType, ProviderConfig
from lionagi.service.connections.registry import EndpointType
from lionhub.providers._model_data import provider_models


class GeminiChatConfigs(ProviderConfig, Enum):
    CHAT = (
        "chat/completions",
        ["chat"],
        EndpointType.API,
        LazyType("lionagi.service.connections._chat_schemas:OpenAIChatCompletionsRequest"),
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "bearer",
    )


GeminiChatConfigs._PROVIDER = "gemini"
GeminiChatConfigs._PROVIDER_ALIASES = ["gemini-api"]
GeminiChatConfigs._API_KEY_ENV = "GEMINI_API_KEY"


class GeminiCodeConfigs(ProviderConfig, Enum):
    CLI = (
        "query_cli",
        ["cli"],
        EndpointType.AGENTIC,
        LazyType("lionhub.providers.google.gemini_code:GeminiCodeRequest"),
    )


GeminiCodeConfigs._PROVIDER = "gemini_code"
GeminiCodeConfigs._PROVIDER_ALIASES = ["gemini-code", "gemini_cli", "gemini-cli"]


# The windows are data in this package's models.yaml.
GEMINI_CONTEXT_WINDOWS: dict[str, int] = provider_models(__package__, "gemini").context_windows()


GEMINI_CODE_CONTEXT_WINDOWS: dict[str, int] = provider_models(
    __package__, "gemini_code"
).context_windows()


__all__ = (
    "GeminiChatConfigs",
    "GeminiCodeConfigs",
    "GEMINI_CONTEXT_WINDOWS",
    "GEMINI_CODE_CONTEXT_WINDOWS",
)
