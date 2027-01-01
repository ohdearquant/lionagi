"""How much of its model's context window a Branch takes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lionagi.backends import catalog
from lionagi.ln._tokens import count_tokens
from lionagi.runtime.record import IMAGE_TOKENS

if TYPE_CHECKING:
    from .branch import Branch

__all__ = ("TokenBudget", "context_window", "token_budget")

_UNKNOWN = 128_000  # the window taken for a model no table names


@dataclass(frozen=True)
class TokenBudget:
    """The tokens `used` of the `limit` a model reads at once."""

    used: int
    limit: int
    model: str | None = None

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def usage_pct(self) -> float:
        return self.used / self.limit if self.limit > 0 else 0.0

    @property
    def is_warning(self) -> bool:
        return self.usage_pct >= 0.7

    @property
    def is_critical(self) -> bool:
        return self.usage_pct >= 0.9


def token_budget(branch: Branch) -> TokenBudget:
    """Counts the messages a chat would show, as text. A picture counts for a fixed size."""
    used, messages = 0, branch.msgs
    for uid in branch.progression:
        if uid not in messages:
            continue
        message = messages.get(uid)
        if images := getattr(message.content, "images", None):
            used += IMAGE_TOKENS * len(images)
            text = message.content._format_text_content()
        else:
            text = message.rendered
        used += count_tokens(text)
    model = branch.chat_model
    return TokenBudget(used, context_window(model), _text(model, "model"))


def context_window(model: Any) -> int:
    """The input ceiling the model was given, the window a table names for it, or 128,000 tokens."""
    if ceiling := getattr(model, "max_input_tokens", None):
        return ceiling
    name = _text(model, "model")
    return (name and catalog.context_window(name, _text(model, "provider"))) or _UNKNOWN


def _text(model: Any, name: str) -> str | None:
    value = getattr(model, name, None)
    return value if isinstance(value, str) else None
