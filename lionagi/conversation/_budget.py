"""How much of its model's context window a Branch takes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lionagi.backends.catalog import CATALOG
from lionagi.runtime.record import IMAGE_TOKENS

if TYPE_CHECKING:
    from .branch import Branch

__all__ = ("TokenBudget", "context_window", "token_budget")

_UNKNOWN = 128_000  # the window taken for a model no table names
# the entry of the catalog that names a provider's models, where that is another one
_SAME_MODELS = {"openai": "openai_responses", "codex": "openai_responses"}
# what the catalog does not hold, since it checks no request against these: an agent's own short names, and
# the providers it has no table for
_WINDOWS: dict[str, dict[str, int]] = {
    "openai_responses": {"codex-mini": 200_000},
    "claude_code": {
        "fable": 1_000_000,
        "mythos-5-1": 1_000_000,
        "opus": 1_000_000,
        "sonnet": 1_000_000,
        "sonnet-4-5": 200_000,
        "haiku": 200_000,
        "haiku-5-5": 1_000_000,
    },
    "deepseek": {
        "deepseek-v4": 1_000_000,
        "deepseek-chat": 1_000_000,
        "deepseek-reasoner": 1_000_000,
        "deepseek-coder-v2": 128_000,
        "deepseek-v3": 128_000,
        "deepseek-r1": 64_000,
    },
    "nvidia_nim": {
        "nemotron-ultra": 131_072,
        "nemotron-super": 131_072,
        "llama-4-scout": 10_485_760,
        "llama-4-maverick": 1_048_576,
    },
    "perplexity": {"sonar-pro": 200_000},
    "groq": {"mixtral-8x7b-32768": 32_768, "gemma2-9b-it": 8_192},
    "gemini_code": {
        "argon": 1_048_576,
        "gemini neon": 1_048_576,
        "gemini carbon": 1_048_576,
        "gemini hydrogen": 1_048_576,
        "gemini helium": 1_048_576,
        "gemini-helium": 1_048_576,
    },
    "gemini": {"gemini-4": 1_048_576, "gemini-3": 1_048_576},
}
# where a model its own provider's table does not name is looked for, as OpenRouter's many are
_ORDER = (
    "openai_responses",
    "anthropic",
    "claude_code",
    "deepseek",
    "nvidia_nim",
    "perplexity",
    "gemini_code",
    "groq",
    "gemini",
    "openrouter",
)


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
    """Counts the messages a chat would show, as text, with `o200k_base`. A picture counts for a fixed size.
    The tokenizer's file is fetched the first time a machine needs it."""
    import tiktoken

    encoding = tiktoken.get_encoding("o200k_base")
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
        used += len(encoding.encode(text, disallowed_special=()))
    model = branch.chat_model
    return TokenBudget(used, context_window(model), _text(model, "model"))


def context_window(model: Any) -> int:
    """The input ceiling the model was given, the window a table names for it, or 128,000 tokens."""
    if ceiling := getattr(model, "max_input_tokens", None):
        return ceiling
    name, provider = _text(model, "model"), _text(model, "provider")
    if name is None:
        return _UNKNOWN
    own = _SAME_MODELS.get(provider or "", provider)
    # an agent's own table says what its short names stand for, and goes before the others too
    for key in (own, *_ORDER):
        table = _table(key)
        if held := [part for part in table if part in name.lower()]:
            return table[max(held, key=len)]
    return _UNKNOWN


def _table(key: str | None) -> Mapping[str, int]:
    held = next((row.models for row in CATALOG.providers if row.key == key), {})
    named = {name: facts.context_window for name, facts in held.items() if facts.context_window}
    return {**named, **_WINDOWS.get(key or "", {})}


def _text(model: Any, name: str) -> str | None:
    value = getattr(model, name, None)
    return value if isinstance(value, str) else None
