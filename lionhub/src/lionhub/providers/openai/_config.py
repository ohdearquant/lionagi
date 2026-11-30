# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from enum import Enum

from lionagi.service.connections.provider_config import LazyType, ProviderConfig
from lionagi.service.connections.registry import EndpointType
from lionhub.providers._model_data import provider_models


class OpenAIConfigs(ProviderConfig, Enum):
    CHAT = (
        "chat/completions",
        ["chat"],
        EndpointType.API,
        LazyType("lionagi.service.connections._chat_schemas:OpenAIChatCompletionsRequest"),
        "https://api.openai.com/v1",
        "bearer",
    )
    RESPONSE = (
        "responses",
        ["response"],
        EndpointType.API,
        LazyType("lionhub.providers.openai.response:OpenAIResponsesRequest"),
        "https://api.openai.com/v1",
        "bearer",
    )
    EMBED = (
        "embeddings",
        ["embed"],
        EndpointType.API,
        LazyType("lionhub.providers.openai.embed:OpenAIEmbeddingRequest"),
        "https://api.openai.com/v1",
        "bearer",
    )
    AUDIO_SPEECH = (
        "audio/speech",
        ["tts"],
        EndpointType.API,
        LazyType("lionhub.providers.openai._audio_schemas:AudioSpeechRequest"),
        "https://api.openai.com/v1",
        "bearer",
    )
    AUDIO_TRANSCRIPTION = (
        "audio/transcriptions",
        ["stt", "whisper"],
        EndpointType.API,
        LazyType("lionhub.providers.openai._audio_schemas:AudioTranscriptionRequest"),
        "https://api.openai.com/v1",
        "bearer",
    )
    IMAGE_GENERATION = (
        "images/generations",
        ["dalle", "image"],
        EndpointType.API,
        LazyType("lionhub.providers.openai.images:ImageGenerationRequest"),
        "https://api.openai.com/v1",
        "bearer",
    )
    IMAGE_EDIT = (
        "images/edits",
        ["image_edit"],
        EndpointType.API,
        LazyType("lionhub.providers.openai.images:ImageEditRequest"),
        "https://api.openai.com/v1",
        "bearer",
    )
    BATCH = (
        "batches",
        ["batch"],
        EndpointType.API,
        LazyType("lionhub.providers.openai.batch:OpenAIBatchRequest"),
        "https://api.openai.com/v1",
        "bearer",
    )


OpenAIConfigs._PROVIDER = "openai"
OpenAIConfigs._PROVIDER_ALIASES = []
OpenAIConfigs._API_KEY_ENV = "OPENAI_API_KEY"


class CodexConfigs(ProviderConfig, Enum):
    CLI = (
        "query_cli",
        ["cli", "code"],
        EndpointType.AGENTIC,
        LazyType("lionhub.providers.openai.codex:CodexCodeRequest"),
    )


CodexConfigs._PROVIDER = "codex"
CodexConfigs._PROVIDER_ALIASES = ["openai-codex"]

# The windows are data in this package's models.yaml.
CONTEXT_WINDOWS: dict[str, int] = provider_models(__package__, "openai").context_windows()

CODEX_CONTEXT_WINDOWS: dict[str, int] = provider_models(__package__, "codex").context_windows()
