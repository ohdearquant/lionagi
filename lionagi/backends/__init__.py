"""Backend integrations: the programs that run a model for the runtime (lionagi ADR-0157).

A chat-completion backend takes the view in and gives the model's text out, and the runtime
does everything else.
"""

from .anthropic import Anthropic, AnthropicError
from .catalog import CATALOG, Catalog, CatalogError, Model, Provider, Resolved
from .openrouter import ChatCompletions, ChatCompletionsError, OpenRouter, OpenRouterError

__all__ = (
    "CATALOG",
    "Anthropic",
    "AnthropicError",
    "Catalog",
    "CatalogError",
    "ChatCompletions",
    "ChatCompletionsError",
    "Model",
    "OpenRouter",
    "OpenRouterError",
    "Provider",
    "Resolved",
)
