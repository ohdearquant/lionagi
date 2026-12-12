# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from enum import Enum

from lionagi.service.connections.provider_config import LazyType, ProviderConfig
from lionagi.service.connections.registry import EndpointType
from lionhub.providers._model_data import provider_models


class AnthropicConfigs(ProviderConfig, Enum):
    MESSAGES = (
        "messages",
        ["chat"],
        EndpointType.API,
        LazyType("lionhub.providers.anthropic.messages:CreateMessageRequest"),
        "https://api.anthropic.com/v1",
        "x-api-key",
    )


AnthropicConfigs._PROVIDER = "anthropic"
AnthropicConfigs._PROVIDER_ALIASES = []
AnthropicConfigs._API_KEY_ENV = "ANTHROPIC_API_KEY"


class ClaudeCodeConfigs(ProviderConfig, Enum):
    CLI = (
        "query_cli",
        ["cli", "code"],
        EndpointType.AGENTIC,
        LazyType("lionhub.providers.anthropic.claude_code:ClaudeCodeRequest"),
    )


ClaudeCodeConfigs._PROVIDER = "claude_code"
ClaudeCodeConfigs._PROVIDER_ALIASES = ["claude-code", "claude"]


# The windows are data in this package's models.yaml.
ANTHROPIC_CONTEXT_WINDOWS: dict[str, int] = provider_models(
    __package__, "anthropic"
).context_windows()


CLAUDE_CODE_CONTEXT_WINDOWS: dict[str, int] = provider_models(
    __package__, "claude_code"
).context_windows()

__all__ = (
    "AnthropicConfigs",
    "ClaudeCodeConfigs",
    "ANTHROPIC_CONTEXT_WINDOWS",
    "CLAUDE_CODE_CONTEXT_WINDOWS",
)
