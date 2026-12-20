"""Backend integrations: the programs that run a model for the runtime (lionagi ADR-0157).

A chat-completion backend takes the view in and gives the model's text out, and the runtime
does everything else.
"""

from .anthropic import Anthropic, AnthropicError
from .openrouter import OpenRouter, OpenRouterError

__all__ = (
    "Anthropic",
    "AnthropicError",
    "OpenRouter",
    "OpenRouterError",
)
