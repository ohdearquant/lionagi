# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import warnings
from importlib import resources
from typing import Any, Literal, Union

import yaml
from pydantic import BaseModel, Field, model_validator

from lionagi.ln.types import Enum

warnings.filterwarnings("ignore", category=UserWarning, module="pydantic")


# The OpenAI models lionagi knows by name are data, in openai_models.yaml beside this
# module. A model it does not list is still sent; the provider validates it.
_MODELS_FILE = "openai_models.yaml"


def _load_openai_models() -> dict[str, Any]:
    where = f"lionagi/service/connections/{_MODELS_FILE}"
    text = resources.files(__package__).joinpath(_MODELS_FILE).read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError(f"{where}: the top level must be a mapping")

    def names(value: object, key: str) -> tuple[str, ...]:
        if not isinstance(value, list) or not all(
            isinstance(name, str) and name.strip() for name in value
        ):
            raise ValueError(f"{where}: {key} must be a list of model names")
        return tuple(value)

    audio = data.get("audio_models")
    if not isinstance(audio, dict):
        raise ValueError(f"{where}: audio_models must map each audio kind to model names")
    return {
        "chat_models": names(data.get("chat_models"), "chat_models"),
        "reasoning_model_prefixes": names(
            data.get("reasoning_model_prefixes"), "reasoning_model_prefixes"
        ),
        "embedding_models": names(data.get("embedding_models"), "embedding_models"),
        "image_models": names(data.get("image_models"), "image_models"),
        "moderation_models": names(data.get("moderation_models"), "moderation_models"),
        "audio_models": {
            kind: list(names(models, f"audio_models.{kind}")) for kind, models in audio.items()
        },
    }


_OPENAI_MODELS = _load_openai_models()

CHAT_MODELS: tuple[str, ...] = _OPENAI_MODELS["chat_models"]

REASONING_MODELS = tuple(
    model for model in CHAT_MODELS if model.startswith(_OPENAI_MODELS["reasoning_model_prefixes"])
)

# Embedding models
EMBEDDING_MODELS: tuple[str, ...] = _OPENAI_MODELS["embedding_models"]

IMAGE_MODELS: tuple[str, ...] = _OPENAI_MODELS["image_models"]

MODERATION_MODELS: tuple[str, ...] = _OPENAI_MODELS["moderation_models"]


ChatModels = Literal[CHAT_MODELS]
ReasoningModels = Literal[REASONING_MODELS]
EmbeddingModels = Literal[EMBEDDING_MODELS]
ImageModels = Literal[IMAGE_MODELS]
ModerationModels = Literal[MODERATION_MODELS]


def _openai_model_name(model: object) -> str | None:
    """The bare, lower-case OpenAI model name a model id refers to, or None.

    A routing prefix (``openai/``, ``openrouter/openai/``) is dropped, and a
    fine-tuned id (``ft:<base-model>:<org>:<suffix>:<id>``) names its base model.
    """
    if not isinstance(model, str):
        return None
    name = model.rsplit("/", 1)[-1].lower()
    if name.startswith("ft:"):
        name = name.split(":", 2)[1]
    return name


def classify_openai_chat_model(
    model: object,
) -> Literal["reasoning", "non_reasoning", "unlisted"]:
    """Classify a model id against the known OpenAI chat models.

    ``reasoning`` models take ``reasoning_effort`` and refuse sampling parameters,
    ``non_reasoning`` models are the reverse, and ``unlisted`` names are not judged
    here: the provider validates them. The id is read as ``uses_developer_messages``
    reads it: a routing prefix is dropped, case is ignored and a fine-tuned id is
    judged by its base model. Every decision about which parameters a chat model
    carries should read this verdict rather than the model lists directly.
    """
    name = _openai_model_name(model)
    if name in REASONING_MODELS:
        return "reasoning"
    if name in CHAT_MODELS:
        return "non_reasoning"
    return "unlisted"


# Audio models
AUDIO_MODELS: dict[str, list[str]] = _OPENAI_MODELS["audio_models"]


# ---------- Roles & content parts ----------


class ChatRole(str, Enum):
    system = "system"
    developer = "developer"  # modern system-like role
    user = "user"
    assistant = "assistant"
    tool = "tool"  # for tool results sent back to the model


class TextPart(BaseModel):
    """Text content part for multimodal messages."""

    type: Literal["text"] = "text"
    text: str


class ImageURLObject(BaseModel):
    """Image URL object; 'detail' is optional and model-dependent."""

    url: str
    detail: Literal["auto", "low", "high"] | None = Field(
        default=None,
        description="Optional detail control for vision models (auto/low/high).",
    )


class ImageURLPart(BaseModel):
    """Image content part for multimodal messages."""

    type: Literal["image_url"] = "image_url"
    image_url: ImageURLObject


ContentPart = TextPart | ImageURLPart


# ---------- Tool-calling structures ----------


class FunctionDef(BaseModel):
    """JSON Schema function definition for tool-calling."""

    name: str
    description: str | None = None
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="JSON Schema describing function parameters.",
    )


class FunctionTool(BaseModel):
    type: Literal["function"] = "function"
    function: FunctionDef


class FunctionCall(BaseModel):
    """Legacy function_call field on assistant messages."""

    name: str
    arguments: str


class ToolCallFunction(BaseModel):
    name: str
    arguments: str


class ToolCall(BaseModel):
    """Assistant's tool call (modern)."""

    id: str
    type: Literal["function"] = "function"
    function: ToolCallFunction


class ToolChoiceFunction(BaseModel):
    """Explicit tool selection."""

    type: Literal["function"] = "function"
    function: dict[str, str]  # {"name": "<function_name>"}


ToolChoice = Union[Literal["auto", "none"], ToolChoiceFunction]


# ---------- Response format (structured outputs) ----------


class ResponseFormatText(BaseModel):
    type: Literal["text"] = "text"


class ResponseFormatJSONObject(BaseModel):
    type: Literal["json_object"] = "json_object"


class JSONSchemaFormat(BaseModel):
    name: str
    schema_: dict[str, Any] = Field(alias="schema", description="JSON Schema definition")
    strict: bool | None = Field(
        default=None,
        description="If true, disallow unspecified properties (strict schema).",
    )

    model_config = {"populate_by_name": True}


class ResponseFormatJSONSchema(BaseModel):
    type: Literal["json_schema"] = "json_schema"
    json_schema: JSONSchemaFormat


ResponseFormat = Union[
    ResponseFormatText,
    ResponseFormatJSONObject,
    ResponseFormatJSONSchema,
]


# ---------- Messages (discriminated by role) ----------


class SystemMessage(BaseModel):
    role: Literal[ChatRole.system] = ChatRole.system
    content: str | list[ContentPart]
    name: str | None = None  # optional per API


class DeveloperMessage(BaseModel):
    role: Literal[ChatRole.developer] = ChatRole.developer
    content: str | list[ContentPart]
    name: str | None = None


class UserMessage(BaseModel):
    role: Literal[ChatRole.user] = ChatRole.user
    content: str | list[ContentPart]
    name: str | None = None


class AssistantMessage(BaseModel):
    role: Literal[ChatRole.assistant] = ChatRole.assistant
    # Either textual content, or only tool_calls (when asking you to call tools)
    content: str | list[ContentPart] | None = None
    name: str | None = None
    tool_calls: list[ToolCall] | None = None  # modern tool-calling result
    function_call: FunctionCall | None = None  # legacy function-calling result


class ToolMessage(BaseModel):
    role: Literal[ChatRole.tool] = ChatRole.tool
    content: str  # tool output returned to the model
    tool_call_id: str  # must reference the assistant's tool_calls[i].id


ChatMessage = SystemMessage | DeveloperMessage | UserMessage | AssistantMessage | ToolMessage

# ---------- Stream options ----------


class StreamOptions(BaseModel):
    include_usage: bool | None = Field(
        default=None,
        description="If true, a final streamed chunk includes token usage.",
    )


# ---------- Main request model ----------


class OpenAIChatCompletionsRequest(BaseModel):
    """Request body for OpenAI Chat Completions (POST /v1/chat/completions)."""

    # Required
    model: str = Field(..., description="Model name, e.g., 'gpt-4o', 'gpt-4o-mini'.")  # type: ignore
    messages: list[ChatMessage] = Field(
        ...,
        description="Conversation so far, including system/developer context.",
    )

    # Sampling & penalties
    temperature: float | None = Field(
        default=None, ge=0.0, le=2.0, description="Higher is more random."
    )
    top_p: float | None = Field(default=None, ge=0.0, le=1.0, description="Nucleus sampling.")
    presence_penalty: float | None = Field(
        default=None,
        ge=-2.0,
        le=2.0,
        description="Encourages new topics; -2..2.",
    )
    frequency_penalty: float | None = Field(
        default=None,
        ge=-2.0,
        le=2.0,
        description="Penalizes repetition; -2..2.",
    )

    # Token limits
    max_completion_tokens: int | None = Field(
        default=None,
        description="Preferred cap on generated tokens (newer models).",
    )
    max_tokens: int | None = Field(
        default=None,
        description="Legacy completion cap (still accepted by many models).",
    )

    # Count, stop, logits
    n: int | None = Field(default=None, ge=1, description="# of choices to generate.")
    stop: str | list[str] | None = Field(default=None, description="Stop sequence(s).")
    logit_bias: dict[str, float] | None = Field(
        default=None,
        description="Map of token-id -> bias (-100..100).",
    )
    seed: int | None = Field(
        default=None,
        description="Optional reproducibility seed (model-dependent).",
    )
    logprobs: bool | None = None
    top_logprobs: int | None = Field(
        default=None,
        ge=0,
        description="When logprobs is true, how many top tokens to include.",
    )

    # Tool calling (modern)
    tools: list[FunctionTool] | None = None
    tool_choice: ToolChoice | None = Field(
        default=None,
        description="'auto' (default), 'none', or a function selection.",
    )
    parallel_tool_calls: bool | None = Field(
        default=None,
        description="Allow multiple tool calls in a single assistant turn.",
    )

    # Legacy function-calling (still supported)
    functions: list[FunctionDef] | None = None
    function_call: Literal["none", "auto"] | FunctionCall | None = None

    # Structured outputs
    response_format: ResponseFormat | None = None

    # Streaming
    stream: bool | None = None
    stream_options: StreamOptions | None = None

    # Routing / tiering
    service_tier: Literal["auto", "default", "flex", "scale", "priority"] | None = Field(
        default=None,
        description="Processing tier; requires account eligibility.",
    )

    # Misc
    user: str | None = Field(
        default=None,
        description="End-user identifier for abuse monitoring & analytics.",
    )
    store: bool | None = Field(
        default=None,
        description="Whether to store the response server-side (model-dependent).",
    )
    metadata: dict[str, Any] | None = None
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None = (
        Field(
            default=None,
            description="For reasoning models: trade-off between speed and accuracy.",
        )
    )

    @model_validator(mode="after")
    def _validate_reasoning_model_params(self):
        verdict = classify_openai_chat_model(self.model)
        if verdict == "reasoning":
            self.temperature = None
            self.top_p = None
            self.logprobs = None
            self.top_logprobs = None
            self.logit_bias = None
        elif verdict == "non_reasoning":
            self.reasoning_effort = None
        return self

    @property
    def is_reasoning_model(self) -> bool:
        return classify_openai_chat_model(self.model) == "reasoning"

    @property
    def is_openai_model(self) -> bool:
        return classify_openai_chat_model(self.model) != "unlisted"


def uses_developer_messages(model: object) -> bool:
    """Whether the given model expects `developer` in place of `system` messages;
    fails closed (keeps `system`) for unknown or missing models."""
    model_name = _openai_model_name(model)
    if model_name is None:
        return False
    return model_name.startswith(("o1", "o3", "o4", "gpt-5"))


__all__ = ("OpenAIChatCompletionsRequest", "uses_developer_messages")
