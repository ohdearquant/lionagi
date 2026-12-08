# SPDX-License-Identifier: Apache-2.0

"""Built-in provider manifest: the hub's providers as immutable declarations.

``get_provider_manifest()`` describes every built-in provider and endpoint as a
:class:`~lionagi.service.connections.provider_catalog.ProviderManifest`. Importing this module
loads no endpoint implementation, and neither does calling the function: it reads the
provider ``_config`` modules for settings and context-window tables, and every endpoint is
represented by a factory. A factory imports its implementation module only when it is called,
and returns the endpoint class.

The module-level declaration table below is the one explicit, ordered statement of which
endpoints exist. For each provider it states the key and aliases, and for each endpoint the
key, aliases and kind, together with the ``_config`` enum member and the implementation class.
Loading a provider's configuration checks the row's identities against its enum and reads the
settings and context windows. The row supplies the same identities when the configuration is
unavailable. Providers appear in the order they first register,
and endpoints within a provider in their registration order, so a provider's default endpoint
is its first one.

A provider whose ``_config`` raises ``ImportError`` does not fail the manifest. Its fragment is
built from its row alone, with no context windows and no settings, and each of its endpoint
factories raises ``ProviderActivationError`` chained from that ``ImportError`` and imports
nothing. Any other exception from a ``_config`` propagates.

The manifest also declares ``context_window_order``, the order in which a catalog composed
from it scans the providers' context-window tables. It is not registration order: where two
tables match the same model name, the provider named first in it decides the window.
"""

from __future__ import annotations

import importlib
from functools import cache, partial
from typing import Any, NamedTuple, NoReturn

from lionagi._provider_errors import ProviderActivationError
from lionagi.service.connections.provider_catalog import (
    DependencyRequirement,
    EndpointDeclaration,
    ProviderFragment,
    ProviderManifest,
)
from lionagi.service.connections.registry import EndpointType

__all__ = ("get_provider_manifest",)

_PROVIDERS = "lionhub.providers"
_SOURCE = "lionhub.providers"
_CONTRACT_VERSION = 1

# The order an unhinted context-window lookup scans the providers' tables in: the first
# provider whose table matches the model wins, so where two tables hold the same model name
# this order, not registration order, decides which window is returned.
_CONTEXT_WINDOW_ORDER = (
    "openai",
    "anthropic",
    "claude_code",
    "codex",
    "deepseek",
    "nvidia_nim",
    "perplexity",
    "gemini_code",
    "pi",
    "groq",
    "gemini",
    "openrouter",
)

_OLLAMA = (
    DependencyRequirement(
        distribution="ollama",
        import_roots=("ollama",),
        version_constraint=">=0.6.1",
        install_hint="pip install lionagi[ollama]",
    ),
)
_AG2 = (
    DependencyRequirement(
        distribution="ag2",
        import_roots=("autogen",),
        version_constraint=">=0.13.0",
        install_hint="pip install lionagi[ag2]",
    ),
)


class _Endpoint(NamedTuple):
    """Names and implementation of an endpoint, even when its config is unavailable."""

    member: str
    key: str
    target: str
    aliases: tuple[str, ...] = ()
    kind: EndpointType = EndpointType.API
    requirements: tuple[DependencyRequirement, ...] = ()


class _Provider(NamedTuple):
    """Ordered endpoint declarations and the configuration that supplies their settings."""

    key: str
    configs: str
    endpoints: tuple[_Endpoint, ...]
    aliases: tuple[str, ...] = ()
    windows: str | None = None
    config_package: str | None = None

    @property
    def package(self) -> str:
        return self.config_package or self.key


# Order matters: providers by first registration, endpoints by registration within a provider.
# Each ``target`` is a module under ``lionhub.providers`` and its implementation class.
_DECLARATIONS: tuple[_Provider, ...] = (
    _Provider(
        key="openai",
        configs="OpenAIConfigs",
        windows="CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CHAT",
                key="chat/completions",
                aliases=("chat",),
                target="openai.chat:OpenaiChatEndpoint",
            ),
            _Endpoint(
                member="AUDIO_SPEECH",
                key="audio/speech",
                aliases=("tts",),
                target="openai.audio:OpenaiAudioSpeechEndpoint",
            ),
            _Endpoint(
                member="AUDIO_TRANSCRIPTION",
                key="audio/transcriptions",
                aliases=("stt", "whisper"),
                target="openai.audio:OpenaiAudioTranscriptionEndpoint",
            ),
            _Endpoint(
                member="BATCH",
                key="batches",
                aliases=("batch",),
                target="openai.batch:OpenaiBatchEndpoint",
            ),
            _Endpoint(
                member="IMAGE_GENERATION",
                key="images/generations",
                aliases=("dalle", "image"),
                target="openai.images:OpenaiImageGenerationEndpoint",
            ),
            _Endpoint(
                member="IMAGE_EDIT",
                key="images/edits",
                aliases=("image_edit",),
                target="openai.images:OpenaiImageEditEndpoint",
            ),
            _Endpoint(
                member="EMBED",
                key="embeddings",
                aliases=("embed",),
                target="openai.embed:OpenaiEmbedEndpoint",
            ),
            _Endpoint(
                member="RESPONSE",
                key="responses",
                aliases=("response",),
                target="openai.response:OpenaiResponseEndpoint",
            ),
        ),
    ),
    _Provider(
        key="codex",
        configs="CodexConfigs",
        config_package="openai",
        aliases=("openai-codex",),
        windows="CODEX_CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CLI",
                key="query_cli",
                aliases=("cli", "code"),
                kind=EndpointType.AGENTIC,
                target="openai.codex:CodexCLIEndpoint",
            ),
        ),
    ),
    _Provider(
        key="anthropic",
        configs="AnthropicConfigs",
        windows="ANTHROPIC_CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="MESSAGES",
                key="messages",
                aliases=("chat",),
                target="anthropic.messages:AnthropicMessagesEndpoint",
            ),
        ),
    ),
    _Provider(
        key="claude_code",
        configs="ClaudeCodeConfigs",
        config_package="anthropic",
        aliases=("claude-code", "claude"),
        windows="CLAUDE_CODE_CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CLI",
                key="query_cli",
                aliases=("cli", "code"),
                kind=EndpointType.AGENTIC,
                target="anthropic.claude_code:ClaudeCodeCLIEndpoint",
            ),
        ),
    ),
    _Provider(
        key="ollama",
        configs="OllamaConfigs",
        endpoints=(
            _Endpoint(
                member="CHAT",
                key="chat/completions",
                aliases=("chat",),
                target="ollama.chat:OllamaChatEndpoint",
                requirements=_OLLAMA,
            ),
            _Endpoint(
                member="EMBED",
                key="embeddings",
                aliases=("embed",),
                target="ollama.embed:OllamaEmbedEndpoint",
                requirements=_OLLAMA,
            ),
            _Endpoint(
                member="GENERATE",
                key="generate",
                aliases=("generate", "completion"),
                target="ollama.generate:OllamaGenerateEndpoint",
                requirements=_OLLAMA,
            ),
        ),
    ),
    _Provider(
        key="lattice",
        configs="LatticeConfigs",
        endpoints=(
            _Endpoint(
                member="CHAT",
                key="chat/completions",
                aliases=("chat",),
                target="lattice.chat:LatticeChatEndpoint",
            ),
            _Endpoint(
                member="EMBED",
                key="embeddings",
                aliases=("embed",),
                target="lattice.embed:LatticeEmbedEndpoint",
            ),
        ),
    ),
    _Provider(
        key="tavily",
        configs="TavilyConfigs",
        endpoints=(
            _Endpoint(member="SEARCH", key="search", target="tavily.search:TavilySearchEndpoint"),
            _Endpoint(
                member="EXTRACT", key="extract", target="tavily.search:TavilyExtractEndpoint"
            ),
        ),
    ),
    _Provider(
        key="exa",
        configs="ExaConfigs",
        endpoints=(
            _Endpoint(member="SEARCH", key="search", target="exa.search:ExaSearchEndpoint"),
            _Endpoint(
                member="CONTENTS",
                key="contents",
                aliases=("get_contents",),
                target="exa.contents:ExaContentsEndpoint",
            ),
            _Endpoint(
                member="FIND_SIMILAR",
                key="findSimilar",
                aliases=("similar", "find_similar"),
                target="exa.find_similar:ExaFindSimilarEndpoint",
            ),
        ),
    ),
    _Provider(
        key="context_dev",
        configs="ContextDevConfigs",
        endpoints=(
            _Endpoint(
                member="SEARCH",
                key="web/search",
                aliases=("search",),
                target="context_dev.search:ContextSearchEndpoint",
            ),
        ),
    ),
    _Provider(
        key="firecrawl",
        configs="FirecrawlConfigs",
        endpoints=(
            _Endpoint(
                member="SCRAPE",
                key="v1/scrape",
                aliases=("scrape",),
                target="firecrawl.scrape:FirecrawlScrapeEndpoint",
            ),
            _Endpoint(
                member="MAP",
                key="v1/map",
                aliases=("map",),
                target="firecrawl.map:FirecrawlMapEndpoint",
            ),
            _Endpoint(
                member="CRAWL",
                key="v1/crawl",
                aliases=("crawl",),
                target="firecrawl.crawl:FirecrawlCrawlEndpoint",
            ),
        ),
    ),
    _Provider(
        key="perplexity",
        configs="PerplexityConfigs",
        windows="CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CHAT",
                key="chat/completions",
                aliases=("chat",),
                target="perplexity.chat:PerplexityChatEndpoint",
            ),
        ),
    ),
    _Provider(
        key="nvidia_nim",
        configs="NvidiaNimConfigs",
        aliases=("nvidia", "nim"),
        windows="CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CHAT",
                key="chat/completions",
                aliases=("chat",),
                target="nvidia_nim.chat:NvidiaNimChatEndpoint",
            ),
            _Endpoint(
                member="EMBED",
                key="embeddings",
                aliases=("embed",),
                target="nvidia_nim.embed:NvidiaNimEmbedEndpoint",
            ),
        ),
    ),
    _Provider(
        key="deepseek",
        configs="DeepSeekConfigs",
        windows="CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CHAT",
                key="chat/completions",
                aliases=("chat",),
                target="deepseek.chat:DeepseekChatEndpoint",
            ),
        ),
    ),
    _Provider(
        key="gemini",
        configs="GeminiChatConfigs",
        config_package="google",
        aliases=("gemini-api",),
        windows="GEMINI_CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CHAT",
                key="chat/completions",
                aliases=("chat",),
                target="google.chat:GeminiChatEndpoint",
            ),
        ),
    ),
    _Provider(
        key="gemini_code",
        configs="GeminiCodeConfigs",
        config_package="google",
        aliases=("gemini-code", "gemini_cli", "gemini-cli"),
        windows="GEMINI_CODE_CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CLI",
                key="query_cli",
                aliases=("cli",),
                kind=EndpointType.AGENTIC,
                target="google.gemini_code:GeminiCLIEndpoint",
            ),
        ),
    ),
    _Provider(
        key="groq",
        configs="GroqConfigs",
        windows="CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CHAT",
                key="chat/completions",
                aliases=("chat",),
                target="groq.chat:GroqChatEndpoint",
            ),
            _Endpoint(
                member="AUDIO_TRANSCRIPTION",
                key="audio/transcriptions",
                aliases=("whisper", "stt"),
                target="groq.audio_transcription:GroqAudioTranscriptionEndpoint",
            ),
        ),
    ),
    _Provider(
        key="pi",
        configs="PiConfigs",
        aliases=("pi-code", "pi_code"),
        windows="CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CLI",
                key="query_cli",
                aliases=("cli", "code"),
                kind=EndpointType.AGENTIC,
                target="pi.cli:PiCLIEndpoint",
            ),
        ),
    ),
    _Provider(
        key="openrouter",
        configs="OpenRouterConfigs",
        aliases=("open-router",),
        windows="CONTEXT_WINDOWS",
        endpoints=(
            _Endpoint(
                member="CHAT",
                key="chat/completions",
                aliases=("chat", "chat/completions"),
                target="openrouter.chat:OpenRouterEndpoint",
            ),
        ),
    ),
    _Provider(
        key="ag2",
        configs="AG2Configs",
        aliases=("autogen",),
        endpoints=(
            _Endpoint(
                member="GROUP_CHAT",
                key="group_chat",
                aliases=("groupchat", "chat"),
                kind=EndpointType.AGENTIC,
                target="ag2.groupchat:AG2GroupChatEndpoint",
                requirements=_AG2,
            ),
            _Endpoint(
                member="AGENT",
                key="agent",
                aliases=("beta", "ask"),
                kind=EndpointType.AGENTIC,
                target="ag2.agent:AG2BetaEndpoint",
                requirements=_AG2,
            ),
            _Endpoint(
                member="NLIP",
                key="nlip",
                aliases=("nlip_remote", "remote"),
                kind=EndpointType.AGENTIC,
                target="ag2.nlip:AG2NlipEndpoint",
            ),
        ),
    ),
)


def _load_endpoint_class(target: str) -> Any:
    """Import the module of a ``"module:Class"`` target and return the class."""
    module_name, _, class_name = target.partition(":")
    return getattr(importlib.import_module(module_name), class_name)


def _load_config(package: str) -> Any:
    """Import one provider package's ``_config`` module, which loads no implementation."""
    return importlib.import_module(f"{_PROVIDERS}.{package}._config")


def _raise_activation_failed(provider: str, endpoint: str, error: ImportError) -> NoReturn:
    """Factory of an endpoint whose provider's ``_config`` failed to import; imports nothing."""
    raise ProviderActivationError(
        provider=provider,
        endpoint=endpoint,
        source=_SOURCE,
        reason="activation_failed",
    ) from error


def _declare_endpoint(row: _Provider, endpoint: _Endpoint, configs: Any) -> EndpointDeclaration:
    target = f"{_PROVIDERS}.{endpoint.target}"
    if isinstance(configs, ImportError):
        settings = {}
        factory = partial(_raise_activation_failed, row.key, endpoint.key, configs)
    else:
        member = configs[endpoint.member]
        expected = (member.endpoint_path, tuple(member.aliases), member.endpoint_type)
        declared = (endpoint.key, endpoint.aliases, endpoint.kind)
        if declared != expected:
            raise ValueError(
                f"{row.configs}.{endpoint.member} declares {expected!r}, row has {declared!r}"
            )
        settings = {
            "base_url": member.base_url,
            "auth_type": member.auth_type,
            "content_type": member.content_type,
            "api_key_env": member.api_key_env,
            # Keep the raw option type or LazyType; resolving it imports the implementation.
            "request_options": member.value[3],
        }
        factory = partial(_load_endpoint_class, target)
    return EndpointDeclaration(
        key=endpoint.key,
        aliases=endpoint.aliases,
        kind=endpoint.kind.value,
        factory=factory,
        requirements=endpoint.requirements,
        settings=settings,
        diagnostic_id=target,
    )


def _declare_provider(row: _Provider) -> ProviderFragment:
    try:
        config = _load_config(row.package)
    except ImportError as error:
        configs = error
        windows = None
    else:
        configs = getattr(config, row.configs)
        first = configs[row.endpoints[0].member]
        expected = (first.provider, tuple(first.provider_aliases))
        declared = (row.key, row.aliases)
        if declared != expected:
            raise ValueError(f"{row.configs} declares {expected!r}, row has {declared!r}")
        windows = getattr(config, row.windows) if row.windows is not None else None

    endpoints = tuple(_declare_endpoint(row, endpoint, configs) for endpoint in row.endpoints)
    return ProviderFragment(
        contract_version=_CONTRACT_VERSION,
        key=row.key,
        aliases=row.aliases,
        endpoints=endpoints,
        default_endpoint=endpoints[0].key,
        context_windows=windows,
    )


@cache
def get_provider_manifest() -> ProviderManifest:
    """Return the built-in provider manifest, built once; loads no endpoint implementation."""
    return ProviderManifest(
        contract_version=_CONTRACT_VERSION,
        source=_SOURCE,
        fragments=tuple(_declare_provider(row) for row in _DECLARATIONS),
        context_window_order=_CONTEXT_WINDOW_ORDER,
    )
