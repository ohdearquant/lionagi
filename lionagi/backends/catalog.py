"""The backend catalog: which provider a model name resolves to, and what is known about its models
(lionagi ADR-0157 D9: endpoint resolution lionagi ADR-0027, the validated catalog
lionagi ADR-0028, provider discovery ADR-0140, and the output limit ADR-0137).

A catalog is composed explicitly from its providers and validated whole when it is built: every
provider key and alias is canonical and none names two providers, every model key is lowercase, and
every fact is a positive token count. Resolution fails closed: a provider the catalog does not hold
is refused, naming the ones it does. A model a provider's table does not list is sent as written, and
the provider says whether it exists; its facts are unknown, never estimated.

The facts are a model's context window, the input tokens it accepts, which an application reads to
set a run's view budget, and its output ceiling, which is the limit a resolved backend sends.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from types import MappingProxyType
from typing import Any

from .anthropic import Anthropic
from .credentials import Environment
from .gemini import Gemini
from .openai_responses import OpenAIResponses
from .openrouter import ChatCompletions, OpenRouter

__all__ = (
    "CATALOG",
    "DEFAULT_MAX_TOKENS",
    "Catalog",
    "CatalogError",
    "Model",
    "Provider",
    "Resolved",
    "context_window",
)

# the output limit sent where the catalog names no ceiling for the model (ADR-0137 D1): a turn is a
# whole program, and at 8192 tokens turns writing 40 to 52 actions were cut mid-tag
DEFAULT_MAX_TOKENS = 32768

_KEY = re.compile(r"[a-z0-9][a-z0-9_.-]*")
_KEY_FORM = "lowercase letters, digits, '.', '_' and '-', starting with a letter or digit"


class CatalogError(ValueError):
    """A catalog that does not validate, or a name it does not hold."""


@dataclass(frozen=True)
class Model:
    """What the catalog knows about one model, in tokens: `context_window` is the input it accepts and
    `max_output` the output it can write. None is unknown."""

    context_window: int | None = None
    max_output: int | None = None

    def __post_init__(self):
        for name in ("context_window", "max_output"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                raise CatalogError(f"Model.{name} is a positive int or None, not {value!r}")


@dataclass(frozen=True)
class Provider:
    """One provider: the names it answers to, the factory that makes its backend for a model, and its
    table of models. The factory is called with `model=` and `max_tokens=`, with `max_input_tokens=`
    where an input ceiling is checked, and with the caller's options.

    A model name reads the entry it contains that is longest (ADR-0140 D5), so a dated release reads
    its family's row; two entries of that length both contained in it is refused, not guessed."""

    key: str
    factory: Callable[..., Any]
    aliases: tuple[str, ...] = ()
    models: Mapping[str, Model] = field(default_factory=dict)
    # whether the provider refuses a request that names no output limit
    limit_required: bool = False

    def __post_init__(self):
        if not callable(self.factory):
            raise CatalogError(f"provider {self.key!r}: the factory is not callable")
        aliases = tuple(self.aliases) if not isinstance(self.aliases, str) else (self.aliases,)
        object.__setattr__(self, "aliases", aliases)
        for name in (self.key, *aliases):
            if not isinstance(name, str) or not _KEY.fullmatch(name):
                raise CatalogError(
                    f"provider {self.key!r}: {name!r} is not a key, which is {_KEY_FORM}"
                )
        if len({self.key, *aliases}) != 1 + len(aliases):
            raise CatalogError(
                f"provider {self.key!r}: a name is given twice in {(self.key, *aliases)!r}"
            )
        models: dict[str, Model] = {}
        for name, model in dict(self.models).items():
            if not isinstance(name, str) or not name.strip() or name != name.lower():
                raise CatalogError(
                    f"provider {self.key!r}: model key {name!r} is not lowercase text"
                )
            if not isinstance(model, Model):
                raise CatalogError(
                    f"provider {self.key!r}: model {name!r} is a {type(model).__name__}, not a Model"
                )
            models[name] = model
        object.__setattr__(self, "models", MappingProxyType(models))

    def model(self, name: str) -> Model:
        """The facts of the longest entry `name` contains, or an unknown Model when none is."""
        low = name.lower()
        hits = [key for key in self.models if key in low]
        if not hits:
            return Model()
        longest = max(len(key) for key in hits)
        tied = sorted(key for key in hits if len(key) == longest)
        if len(tied) > 1:
            raise CatalogError(f"provider {self.key!r}: model {name!r} reads {tied!r} alike")
        return self.models[tied[0]]


@dataclass(frozen=True)
class Resolved:
    """A model name resolved: the provider's key, the model as sent, its facts, and its backend."""

    provider: str
    model: str
    facts: Model
    backend: Any


@dataclass(frozen=True)
class Catalog:
    """Providers composed explicitly (ADR-0140 D1) and validated whole when the catalog is built."""

    providers: tuple[Provider, ...]
    _names: Mapping[str, Provider] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        providers = tuple(self.providers)
        names: dict[str, Provider] = {}
        for provider in providers:
            if not isinstance(provider, Provider):
                raise CatalogError(f"a catalog holds Providers, not a {type(provider).__name__}")
            for name in (provider.key, *provider.aliases):
                if name in names:
                    raise CatalogError(
                        f"{name!r} names both {names[name].key!r} and {provider.key!r}"
                    )
                names[name] = provider
        object.__setattr__(self, "providers", providers)
        object.__setattr__(self, "_names", MappingProxyType(names))

    def provider(self, name: str) -> Provider:
        """The provider `name` is the key or an alias of; refused when the catalog holds none."""
        found = self._names.get(name.lower()) if isinstance(name, str) else None
        if found is None:
            held = ", ".join(sorted(p.key for p in self.providers)) or "none"
            raise CatalogError(f"no provider {name!r} in this catalog, which holds {held}")
        return found

    def resolve(self, name: str, model: str | None = None, **options: Any) -> Resolved:
        """A backend for `"provider/model"`, or for a provider and a model given apart.

        The name splits at its first '/', so a model that carries its own slash, as OpenRouter's
        `deepseek/deepseek-v4` does, is kept whole. The output limit sent is the model's ceiling where
        the catalog names one and DEFAULT_MAX_TOKENS where it does not; a `max_tokens` the caller
        passes is sent as asked, and refused when it is over the ceiling. `max_tokens=None` sends no
        limit, so the provider's own applies, except to a provider that requires one, which is sent
        the default (lionagi ADR-0158 D2). The input ceiling the backend refuses a request over is the
        model's context window, None where the catalog names none; a `max_input_tokens` the caller
        passes is used as asked, and refused when it is over the window, and `max_input_tokens=None`
        checks nothing (lionagi ADR-0130 D1). The ceiling bounds an estimate, `o200k_base` tokens times
        the provider's own count per token as learned from the requests it has answered, so a first
        request the provider counts higher can pass. Where the window holds the output as well as the
        input, a ceiling at the window leaves no room for the answer: a caller that wants that room
        passes a ceiling under the window by the output it expects."""
        if model is None:
            name, _, model = name.partition("/") if isinstance(name, str) else (name, "", "")
        if not isinstance(model, str) or not model.strip():
            raise CatalogError(f"{name!r}: no model named; write it as 'provider/model'")
        provider = self.provider(name)
        moved = sorted(k for k in ("url", "routing") if k in options)
        if moved:
            # the provider's credentials are read for its own server: an address given here would
            # carry them to another one. A server the catalog does not name is built directly
            raise CatalogError(
                f"{provider.key}: {', '.join(moved)} is the catalog's own; for another server, "
                "build ChatCompletions with its url and its credentials"
            )
        facts = provider.model(model)
        default = facts.max_output or DEFAULT_MAX_TOKENS
        limit = options.pop("max_tokens", default)
        if limit is None:
            limit = default if provider.limit_required else None
        elif type(limit) is not int or limit <= 0:
            raise CatalogError(f"max_tokens is a positive int or None, not {limit!r}")
        elif facts.max_output is not None and limit > facts.max_output:
            raise CatalogError(
                f"{provider.key}/{model}: max_tokens {limit} is over the model's ceiling of {facts.max_output}"
            )
        window = facts.context_window
        ceiling = options.pop("max_input_tokens", window)
        if ceiling is not None and (type(ceiling) is not int or ceiling <= 0):
            raise CatalogError(f"max_input_tokens is a positive int or None, not {ceiling!r}")
        if ceiling is not None and window is not None and ceiling > window:
            raise CatalogError(
                f"{provider.key}/{model}: max_input_tokens {ceiling} is over the model's context"
                f" window of {window}"
            )
        if ceiling is not None:
            # a factory written before the input ceiling takes `model` and `max_tokens` alone: it is
            # handed a ceiling only where one is checked, so it still resolves where none is
            options["max_input_tokens"] = ceiling
        backend = provider.factory(model=model, max_tokens=limit, **options)
        return Resolved(provider=provider.key, model=model, facts=facts, backend=backend)


# input tokens each model accepts, carried from lionagi 1.x's provider tables; a model none of these
# names is sent as written with its window unknown
_OPENROUTER_MODELS = {
    "google/gemini-3.8-flash": Model(context_window=1048576),
    "anthropic/claude-fable-5.1": Model(context_window=1000000),
    "anthropic/claude-opus-5.5": Model(context_window=1000000),
    "anthropic/claude-sonnet-5.5": Model(context_window=1000000),
    "anthropic/claude-haiku-5.5": Model(context_window=1000000),
    "openai/gpt-6.1-sol": Model(context_window=1050000),
    "openai/gpt-6.1-terra": Model(context_window=1050000),
    "openai/gpt-6-astra": Model(context_window=1050000),
    "openai/gpt-6-sol": Model(context_window=1050000),
    "openai/gpt-6-luna": Model(context_window=1050000),
    "google/gemini-2.5-flash": Model(context_window=1048576),
    "google/gemini-2.5-pro": Model(context_window=1048576),
    "anthropic/claude-opus-4-5": Model(context_window=200000),
    "anthropic/claude-sonnet-4-5": Model(context_window=200000),
    "openai/gpt-4.1": Model(context_window=1000000),
    "meta-llama/llama-3.3-70b-instruct": Model(context_window=128000),
}


# input tokens each model of the Messages endpoint accepts, carried from lionagi 1.x's table for that
# provider; a dated release reads its family's row
_ANTHROPIC_MODELS = {
    "claude-fable-5-1": Model(context_window=1000000),
    "claude-mythos-5-1": Model(context_window=1000000),
    "claude-opus-5-5": Model(context_window=1000000),
    "claude-sonnet-5-5": Model(context_window=1000000),
    "claude-haiku-5-5": Model(context_window=1000000),
    "claude-opus-4-7": Model(context_window=1000000),
    "claude-opus-4-6": Model(context_window=1000000),
    "claude-sonnet-4-6": Model(context_window=1000000),
    "claude-sonnet-4-5": Model(context_window=200000),
    "claude-haiku-4-5": Model(context_window=200000),
    "claude-3-5-sonnet": Model(context_window=200000),
    "claude-3-5-haiku": Model(context_window=200000),
    "claude-3-opus": Model(context_window=200000),
}


# input tokens each OpenAI model accepts, carried from lionagi 1.x's table for that provider
_OPENAI_MODELS = {
    "gpt-6.1-sol": Model(context_window=1050000),
    "gpt-6.1-terra": Model(context_window=1050000),
    "gpt-6-astra": Model(context_window=1050000),
    "gpt-6-sol": Model(context_window=1050000),
    "gpt-6-luna": Model(context_window=1050000),
    "gpt-5.5": Model(context_window=1000000),
    "gpt-5.4-mini": Model(context_window=1000000),
    "gpt-5.4": Model(context_window=1048576),
    "gpt-5": Model(context_window=1000000),
    "gpt-4.1-mini": Model(context_window=1000000),
    "gpt-4.1-nano": Model(context_window=1000000),
    "gpt-4.1": Model(context_window=1000000),
    "gpt-4o-mini": Model(context_window=128000),
    "gpt-4o": Model(context_window=128000),
    "gpt-4-turbo": Model(context_window=128000),
    "gpt-4": Model(context_window=128000),
    "codex-mini": Model(context_window=200000),
    "o4-mini": Model(context_window=200000),
    "o3-mini": Model(context_window=200000),
    "o3": Model(context_window=200000),
    "o1-pro": Model(context_window=200000),
    "o1-mini": Model(context_window=128000),
    "o1": Model(context_window=200000),
}


# input tokens each Gemini model accepts, carried from lionagi 1.x's table for that provider
_GEMINI_MODELS = {
    "gemini-4": Model(context_window=1048576),
    "gemini-3": Model(context_window=1048576),
    "gemini-2.5-flash": Model(context_window=1048576),
    "gemini-2.5-pro": Model(context_window=1048576),
    "gemini-2.0-flash": Model(context_window=1048576),
}


# the same for the providers that serve others' models at a chat-completions server
_DEEPSEEK_MODELS = {
    "deepseek-v4": Model(context_window=1000000),
    "deepseek-chat": Model(context_window=1000000),
    "deepseek-reasoner": Model(context_window=1000000),
    "deepseek-coder-v2": Model(context_window=128000),
    "deepseek-v3": Model(context_window=128000),
    "deepseek-r1": Model(context_window=64000),
}
_NVIDIA_MODELS = {
    "nemotron-ultra": Model(context_window=131072),
    "nemotron-super": Model(context_window=131072),
    "llama-4-scout": Model(context_window=10485760),
    "llama-4-maverick": Model(context_window=1048576),
}
_PERPLEXITY_MODELS = {"sonar-pro": Model(context_window=200000)}
_GROQ_MODELS = {
    "mixtral-8x7b-32768": Model(context_window=32768),
    "gemma2-9b-it": Model(context_window=8192),
}

# the command-line agents, which the catalog does not resolve: each runs its provider's models, and
# Claude Code names some of them by a word
_AGENTS = {
    "codex": _OPENAI_MODELS,
    "claude_code": {
        **_ANTHROPIC_MODELS,
        "fable": Model(context_window=1000000),
        "opus": Model(context_window=1000000),
        "sonnet": Model(context_window=1000000),
        "haiku": Model(context_window=200000),
    },
}


def _compatible(url: str, variable: str | None, **settings: Any) -> Callable[..., ChatCompletions]:
    """The OpenAI-compatible backend for one server: its endpoint, the variable its key is read from
    (None for a server that takes no key), and any setting it needs beyond the defaults."""
    credentials = Environment(variable) if variable else None
    return partial(ChatCompletions, url=url, routing=False, credentials=credentials, **settings)


# the backends offered (ADR-0157 D7, D9): Anthropic's Messages endpoint, OpenAI's Responses endpoint,
# Google's Gemini endpoint, and one chat-completions server per other provider, at the endpoint and key
# variable lionagi 1.x used for it
CATALOG = Catalog(
    providers=(
        Provider(
            key="openrouter",
            aliases=("open-router",),
            factory=OpenRouter,
            models=_OPENROUTER_MODELS,
        ),
        Provider(key="anthropic", factory=Anthropic, models=_ANTHROPIC_MODELS, limit_required=True),
        Provider(
            key="openai",
            # its newer models take the output limit only under this name
            factory=_compatible(
                "https://api.openai.com/v1/chat/completions",
                "OPENAI_API_KEY",
                limit_field="max_completion_tokens",
            ),
            models=_OPENAI_MODELS,
        ),
        Provider(key="openai_responses", factory=OpenAIResponses, models=_OPENAI_MODELS),
        Provider(key="gemini", aliases=("gemini-api",), factory=Gemini, models=_GEMINI_MODELS),
        Provider(
            key="deepseek",
            factory=_compatible("https://api.deepseek.com/v1/chat/completions", "DEEPSEEK_API_KEY"),
            models=_DEEPSEEK_MODELS,
        ),
        Provider(
            key="groq",
            factory=_compatible("https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY"),
            models=_GROQ_MODELS,
        ),
        Provider(
            key="nvidia_nim",
            aliases=("nvidia", "nim"),
            factory=_compatible(
                "https://integrate.api.nvidia.com/v1/chat/completions", "NVIDIA_NIM_API_KEY"
            ),
            models=_NVIDIA_MODELS,
        ),
        Provider(
            key="perplexity",
            factory=_compatible("https://api.perplexity.ai/chat/completions", "PERPLEXITY_API_KEY"),
            models=_PERPLEXITY_MODELS,
        ),
        Provider(
            key="ollama",
            # a server on this machine, which takes no key
            factory=_compatible("http://localhost:11434/v1/chat/completions", None),
        ),
    )
)


def context_window(model: str, provider: str | None = None) -> int | None:
    """The context window of a model by its name: the one its provider's table names, or else the one any
    provider's does, since OpenRouter and others serve the models of many. None where no table names it."""
    own = _AGENTS.get(provider or "") or next(
        (p.models for p in CATALOG.providers if p.key == provider), {}
    )
    everyones = {name: facts for p in CATALOG.providers for name, facts in p.models.items()}
    for table in (own, everyones):
        if held := [name for name in table if name in model.lower()]:
            return table[max(held, key=len)].context_window
    return None
