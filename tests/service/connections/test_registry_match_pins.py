# SPDX-License-Identifier: Apache-2.0

"""Pin how ``EndpointRegistry.match`` resolves every built-in provider.

``ROWS`` is a literal table of the built-in endpoints: provider, provider
aliases, endpoint key, endpoint aliases, the endpoint class as
``module:qualname`` and whether it is the provider's default endpoint, the one
an empty endpoint resolves to. The resolution tests go through the public
``match_endpoint`` and compare against that table. With no endpoint named, a
provider the bundled catalog declares resolves to its declared default whatever
the process imported before the registry loaded; a provider the catalog does not
declare, such as the scripted test endpoint, resolves to the first entry
registered for it. The table's absolute defaults are also pinned in a fresh
interpreter, and a second fresh-interpreter test imports a provider module ahead
of the registry to show that the default does not move. Further tests pin the
catalog route against a stub catalog and the fall-back to the registry scan when
the catalog cannot load. A separate group of tests checks the table against what
is registered, so a stale table fails loudly. Order across providers is not
significant; order inside one provider matters only for a provider the catalog
does not declare.
"""

import importlib
import json
import os
import subprocess
import sys
import warnings
from typing import NamedTuple

import pytest

from lionagi._feature_errors import MissingFeatureError
from lionagi._provider_errors import ProviderActivationError, ProviderContractVersionError
from lionagi.service.connections import _provider_compat
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.connections.match_endpoint import match_endpoint
from lionagi.service.connections.provider_catalog import _ActivationState
from lionagi.service.connections.registry import (
    _NO_CATALOG_REASON,
    EndpointRegistry,
    ProviderAliasCollisionError,
    ProviderNotFoundError,
)
from tests._core_imports import ROOT


class Row(NamedTuple):
    """One built-in endpoint."""

    provider: str
    provider_aliases: tuple[str, ...]
    endpoint: str
    aliases: tuple[str, ...]
    cls: str
    default: bool


# fmt: off
ROWS: tuple[Row, ...] = (
    Row("openai", (), "chat/completions", ("chat",),
        "lionhub.providers.openai.chat:OpenaiChatEndpoint", True),
    Row("openai", (), "responses", ("response",),
        "lionhub.providers.openai.response:OpenaiResponseEndpoint", False),
    Row("openai", (), "embeddings", ("embed",),
        "lionhub.providers.openai.embed:OpenaiEmbedEndpoint", False),
    Row("openai", (), "audio/speech", ("tts",),
        "lionhub.providers.openai.audio:OpenaiAudioSpeechEndpoint", False),
    Row("openai", (), "audio/transcriptions", ("stt", "whisper"),
        "lionhub.providers.openai.audio:OpenaiAudioTranscriptionEndpoint", False),
    Row("openai", (), "images/generations", ("dalle", "image"),
        "lionhub.providers.openai.images:OpenaiImageGenerationEndpoint", False),
    Row("openai", (), "images/edits", ("image_edit",),
        "lionhub.providers.openai.images:OpenaiImageEditEndpoint", False),
    Row("openai", (), "batches", ("batch",),
        "lionhub.providers.openai.batch:OpenaiBatchEndpoint", False),
    Row("codex", ("openai-codex",), "query_cli", ("cli", "code"),
        "lionhub.providers.openai.codex:CodexCLIEndpoint", True),
    Row("anthropic", (), "messages", ("chat",),
        "lionhub.providers.anthropic.messages:AnthropicMessagesEndpoint", True),
    Row("claude_code", ("claude-code", "claude"), "query_cli", ("cli", "code"),
        "lionhub.providers.anthropic.claude_code:ClaudeCodeCLIEndpoint", True),
    Row("ollama", (), "chat/completions", ("chat",),
        "lionhub.providers.ollama.chat:OllamaChatEndpoint", True),
    Row("ollama", (), "embeddings", ("embed",),
        "lionhub.providers.ollama.embed:OllamaEmbedEndpoint", False),
    Row("ollama", (), "generate", ("generate", "completion"),
        "lionhub.providers.ollama.generate:OllamaGenerateEndpoint", False),
    Row("lattice", (), "chat/completions", ("chat",),
        "lionhub.providers.lattice.chat:LatticeChatEndpoint", True),
    Row("lattice", (), "embeddings", ("embed",),
        "lionhub.providers.lattice.embed:LatticeEmbedEndpoint", False),
    Row("tavily", (), "search", (),
        "lionhub.providers.tavily.search:TavilySearchEndpoint", True),
    Row("tavily", (), "extract", (),
        "lionhub.providers.tavily.search:TavilyExtractEndpoint", False),
    Row("exa", (), "search", (),
        "lionhub.providers.exa.search:ExaSearchEndpoint", True),
    Row("exa", (), "contents", ("get_contents",),
        "lionhub.providers.exa.contents:ExaContentsEndpoint", False),
    Row("exa", (), "findSimilar", ("similar", "find_similar"),
        "lionhub.providers.exa.find_similar:ExaFindSimilarEndpoint", False),
    Row("context_dev", (), "web/search", ("search",),
        "lionhub.providers.context_dev.search:ContextSearchEndpoint", True),
    Row("firecrawl", (), "v1/scrape", ("scrape",),
        "lionhub.providers.firecrawl.scrape:FirecrawlScrapeEndpoint", True),
    Row("firecrawl", (), "v1/map", ("map",),
        "lionhub.providers.firecrawl.map:FirecrawlMapEndpoint", False),
    Row("firecrawl", (), "v1/crawl", ("crawl",),
        "lionhub.providers.firecrawl.crawl:FirecrawlCrawlEndpoint", False),
    Row("perplexity", (), "chat/completions", ("chat",),
        "lionhub.providers.perplexity.chat:PerplexityChatEndpoint", True),
    Row("nvidia_nim", ("nvidia", "nim"), "chat/completions", ("chat",),
        "lionhub.providers.nvidia_nim.chat:NvidiaNimChatEndpoint", True),
    Row("nvidia_nim", ("nvidia", "nim"), "embeddings", ("embed",),
        "lionhub.providers.nvidia_nim.embed:NvidiaNimEmbedEndpoint", False),
    Row("deepseek", (), "chat/completions", ("chat",),
        "lionhub.providers.deepseek.chat:DeepseekChatEndpoint", True),
    Row("gemini", ("gemini-api",), "chat/completions", ("chat",),
        "lionhub.providers.google.chat:GeminiChatEndpoint", True),
    Row("gemini_code", ("gemini-code", "gemini_cli", "gemini-cli"), "query_cli", ("cli",),
        "lionhub.providers.google.gemini_code:GeminiCLIEndpoint", True),
    Row("groq", (), "chat/completions", ("chat",),
        "lionhub.providers.groq.chat:GroqChatEndpoint", True),
    Row("groq", (), "audio/transcriptions", ("whisper", "stt"),
        "lionhub.providers.groq.audio_transcription:GroqAudioTranscriptionEndpoint", False),
    Row("pi", ("pi-code", "pi_code"), "query_cli", ("cli", "code"),
        "lionhub.providers.pi.cli:PiCLIEndpoint", True),
    Row("openrouter", ("open-router",), "chat/completions", ("chat", "chat/completions"),
        "lionhub.providers.openrouter.chat:OpenRouterEndpoint", True),
    Row("ag2", ("autogen",), "group_chat", ("groupchat", "chat"),
        "lionhub.providers.ag2.groupchat:AG2GroupChatEndpoint", True),
    Row("ag2", ("autogen",), "agent", ("beta", "ask"),
        "lionhub.providers.ag2.agent:AG2BetaEndpoint", False),
    Row("ag2", ("autogen",), "nlip", ("nlip_remote", "remote"),
        "lionhub.providers.ag2.nlip:AG2NlipEndpoint", False),
    Row("scripted", (), "chat/completions", ("chat", "query_cli", "cli"),
        "lionagi.testing._endpoint:ScriptedEndpoint", True),
)
# fmt: on

UNLISTED_ENDPOINT = "unlisted/endpoint"
UNKNOWN_PROVIDER = "no_such_provider"
CUSTOM_BASE_URL = "https://custom.example.com/v1"
BUILTIN_MODULES = ("lionhub.providers.", "lionagi.testing._endpoint")

BY_PROVIDER: dict[str, list[Row]] = {}
for _row in ROWS:
    BY_PROVIDER.setdefault(_row.provider, []).append(_row)


def _class_of(row: Row) -> type:
    """Import and return the class a table row names."""
    module, _, name = row.cls.partition(":")
    return getattr(importlib.import_module(module), name)


def _spellings(*names: str) -> list[str]:
    """The distinct names, in the order given."""
    return list(dict.fromkeys(names))


def _mixed_case(name: str) -> str:
    """Alternate upper and lower case letter by letter, starting upper."""
    return "".join(c.upper() if i % 2 == 0 else c.lower() for i, c in enumerate(name))


def _resolve(provider: str, endpoint: str, **kwargs):
    """Call ``match_endpoint`` and return the result with every warning raised, leaving out
    the deprecation of selecting without a provider catalog, which
    test_automatic_selection_warning.py pins."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = match_endpoint(provider=provider, endpoint=endpoint, **kwargs)
    return result, [warning for warning in caught if _NO_CATALOG_REASON not in str(warning.message)]


# This checkout and its lionhub package, put first on each child's path so a fresh
# interpreter reads the providers in this tree and not an installed copy.
_CHILD_PATH = (str(ROOT), str(ROOT / "lionhub" / "src"))


def _run_child(code, *args):
    """Run ``code`` in a fresh interpreter and return the JSON object it printed last."""
    env = dict(os.environ)
    inherited = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.pathsep.join([*_CHILD_PATH, *([inherited] if inherited else [])])
    proc = subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=env,
        timeout=240,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _builtin_entries():
    """Registry entries contributed by the built-in providers, in registration order."""
    return [e for e in EndpointRegistry._entries if e.cls.__module__.startswith(BUILTIN_MODULES)]


def _first_registered_class(name: str) -> type:
    """The class of the first registered entry whose provider or provider alias is
    ``name``, read from the registry now."""
    for entry in EndpointRegistry._entries:
        if name == entry.meta.provider or name in entry.meta.provider_aliases:
            return entry.cls
    raise AssertionError(f"no registered entry for provider {name!r}")


KEY_CASES = [pytest.param(r, id=f"{r.provider}/{r.endpoint}") for r in ROWS]

ENDPOINT_ALIAS_CASES = [
    pytest.param(r, alias, id=f"{r.provider}/{alias}")
    for r in ROWS
    for alias in _spellings(*r.aliases)
    if alias != r.endpoint
]

PROVIDER_ALIAS_CASES = [
    pytest.param(r, alias, id=f"{alias}/{r.endpoint}") for r in ROWS for alias in r.provider_aliases
]

CASE_VARIANT_CASES = [
    pytest.param(r, variant, id=f"{variant}/{r.endpoint}")
    for r in ROWS
    for name in (r.provider, *r.provider_aliases)
    for variant in _spellings(name.upper(), _mixed_case(name))
]

# Every provider name and provider alias, mapped to its table default class.
DEFAULT_CLASS = {
    name: r.cls for r in ROWS if r.default for name in (r.provider, *r.provider_aliases)
}


def _default_class(name: str) -> type:
    """Import and return the class the table names as the default for ``name``,
    a provider name or provider alias."""
    module, _, qualname = DEFAULT_CLASS[name].partition(":")
    return getattr(importlib.import_module(module), qualname)


SINGLE_ENTRY_CASES = [
    pytest.param(rows[0], name, id=name)
    for rows in BY_PROVIDER.values()
    if len(rows) == 1
    for name in (rows[0].provider, *rows[0].provider_aliases)
]

MULTI_ENTRY_CASES = [
    pytest.param(name, id=name)
    for provider, rows in BY_PROVIDER.items()
    if len(rows) > 1
    for name in (provider, *rows[0].provider_aliases)
]


@pytest.fixture(scope="module", autouse=True)
def _builtin_providers_loaded():
    """Make sure the registry has loaded the built-in providers before any test reads it.

    It does not decide which endpoint registers first for a provider: that follows
    import order, so a provider module another test module imported earlier in the
    same process can already have registered a different one first.
    """
    EndpointRegistry.list_providers()


# -- the table itself -------------------------------------------------------


def test_table_marks_one_default_and_shares_provider_aliases_per_provider():
    for provider, rows in BY_PROVIDER.items():
        assert sum(r.default for r in rows) == 1, provider
        assert {r.provider_aliases for r in rows} == {rows[0].provider_aliases}, provider


@pytest.mark.parametrize("row", KEY_CASES)
def test_table_row_matches_the_registered_entry(row):
    entries = {(e.meta.provider, e.meta.endpoint): e for e in _builtin_entries()}
    entry = entries.get((row.provider, row.endpoint))
    assert entry is not None, f"{row.provider}/{row.endpoint} is not registered"
    assert f"{entry.cls.__module__}:{entry.cls.__qualname__}" == row.cls
    assert tuple(entry.meta.aliases) == row.aliases
    assert tuple(entry.meta.provider_aliases) == row.provider_aliases


def test_table_lists_every_built_in_entry():
    table = {(r.provider, r.endpoint) for r in ROWS}
    registered = {(e.meta.provider, e.meta.endpoint) for e in _builtin_entries()}
    assert registered == table


@pytest.mark.parametrize("provider", list(BY_PROVIDER))
def test_table_default_is_one_of_the_registered_entries(provider):
    default = next(r for r in BY_PROVIDER[provider] if r.default)
    registered = {e.meta.endpoint for e in _builtin_entries() if e.meta.provider == provider}
    assert default.endpoint in registered


# -- 1. every pair resolves by key, endpoint alias and provider alias -------


@pytest.mark.parametrize("row", KEY_CASES)
def test_endpoint_key_resolves_to_its_class(row):
    result = match_endpoint(provider=row.provider, endpoint=row.endpoint)
    assert type(result) is _class_of(row)


@pytest.mark.parametrize(("row", "alias"), ENDPOINT_ALIAS_CASES)
def test_endpoint_alias_resolves_to_its_class(row, alias):
    result = match_endpoint(provider=row.provider, endpoint=alias)
    assert type(result) is _class_of(row)


@pytest.mark.parametrize(("row", "alias"), PROVIDER_ALIAS_CASES)
def test_provider_alias_resolves_to_its_class(row, alias):
    result = match_endpoint(provider=alias, endpoint=row.endpoint)
    assert type(result) is _class_of(row)


# -- 2. provider case and padding -------------------------------------------


@pytest.mark.parametrize(("row", "provider"), CASE_VARIANT_CASES)
def test_provider_letter_case_does_not_change_the_result(row, provider):
    result = match_endpoint(provider=provider, endpoint=row.endpoint)
    assert type(result) is _class_of(row)


@pytest.mark.parametrize("provider", [" openai", "openai ", " openai ", "\topenai"])
def test_padded_provider_is_not_found(provider):
    with pytest.raises(ProviderNotFoundError) as excinfo:
        match_endpoint(provider=provider, endpoint="chat/completions")
    assert f"provider {provider!r};" in str(excinfo.value)


def test_padded_provider_with_base_url_warns_and_routes_generic():
    with pytest.warns(DeprecationWarning, match="provider ' openai' is not registered"):
        result = match_endpoint(
            provider=" openai", endpoint="chat/completions", base_url=CUSTOM_BASE_URL
        )
    assert type(result) is Endpoint
    # The registry lookup keeps the padding, so the name is unregistered; the
    # endpoint config then strips and lower-cases the name it stores.
    assert result.config.provider == "openai"


# -- 3. no endpoint named: the provider's default ---------------------------


@pytest.mark.parametrize("provider", list(DEFAULT_CLASS))
def test_no_endpoint_named_resolves_to_the_declared_default(provider):
    result = match_endpoint(provider=provider, endpoint="")
    assert type(result) is _default_class(provider)


_DEFAULTS_CHILD = r"""
import json
import sys

from lionagi.service.connections.match_endpoint import match_endpoint

classes = {}
for name in sys.argv[1:]:
    cls = type(match_endpoint(provider=name, endpoint=""))
    classes[name] = f"{cls.__module__}:{cls.__qualname__}"
print(json.dumps(classes))
"""

_AUDIO_FIRST_CHILD = r"""
import json

import lionhub.providers.openai.audio
from lionagi.service.connections.match_endpoint import match_endpoint
from lionagi.service.connections.registry import EndpointRegistry

loaded_before_match = EndpointRegistry._loaded
cls = type(match_endpoint(provider="openai", endpoint=""))
print(
    json.dumps(
        {
            "loaded_before_match": loaded_before_match,
            "cls": f"{cls.__module__}:{cls.__qualname__}",
        }
    )
)
"""


_RUNTIME_REGISTRATION_CHILD = r"""
import importlib
import json
import sys

from lionagi.service.connections.match_endpoint import match_endpoint
from lionagi.service.connections.registry import EndpointRegistry, ProviderAliasCollisionError


class RuntimeEndpoint:
    def __init__(self, config=None, **kwargs):
        self.config = config
        self.kwargs = kwargs


refused = False
for step in sys.argv[1:]:
    if step == "register":
        try:
            EndpointRegistry.register(provider="openai", endpoint="pin-runtime-key")(
                RuntimeEndpoint
            )
        except ProviderAliasCollisionError:
            refused = True
    else:
        importlib.import_module(step)

loaded_before_match = EndpointRegistry._loaded
cls = type(match_endpoint(provider="openai", endpoint=""))
print(
    json.dumps(
        {
            "loaded_before_match": loaded_before_match,
            "refused": refused,
            "cls": f"{cls.__module__}:{cls.__qualname__}",
        }
    )
)
"""


def test_default_endpoint_in_a_fresh_interpreter_is_the_table_default():
    classes = _run_child(_DEFAULTS_CHILD, *DEFAULT_CLASS)
    assert classes == DEFAULT_CLASS


def test_default_endpoint_ignores_import_order():
    # A provider module imported before the registry loads registers its endpoints
    # first, but an empty endpoint still resolves to the provider's declared default.
    result = _run_child(_AUDIO_FIRST_CHILD)
    assert result["loaded_before_match"] is False
    assert result["cls"] == DEFAULT_CLASS["openai"]


_AUDIO_MODULE = "lionhub.providers.openai.audio"


def test_endpoint_registered_before_the_built_ins_load_is_refused():
    # The bundled catalog declares "openai", so a class registered under that name before
    # anything loads the registry is refused and an empty endpoint still resolves to the
    # declared default.
    result = _run_child(_RUNTIME_REGISTRATION_CHILD, "register")
    assert result["loaded_before_match"] is False
    assert result["refused"] is True
    assert result["cls"] == DEFAULT_CLASS["openai"]


def test_endpoint_registered_after_a_built_in_module_is_refused():
    # The registration is refused after a built-in module registered too, and the declared
    # default stays.
    result = _run_child(_RUNTIME_REGISTRATION_CHILD, _AUDIO_MODULE, "register")
    assert result["loaded_before_match"] is False
    assert result["refused"] is True
    assert result["cls"] == DEFAULT_CLASS["openai"]


def test_endpoint_registered_before_a_built_in_module_is_refused():
    # The built-in module still registers after the refusal and the declared default stays.
    result = _run_child(_RUNTIME_REGISTRATION_CHILD, "register", _AUDIO_MODULE)
    assert result["loaded_before_match"] is False
    assert result["refused"] is True
    assert result["cls"] == DEFAULT_CLASS["openai"]


# -- 3b. no endpoint named: the catalog route and its fall-backs -------------


class _Recorder:
    """Stands in for an endpoint class; keeps what it was built with."""

    def __init__(self, config=None, **kwargs):
        self.config = config
        self.kwargs = kwargs


class _StubDeclaration:
    """What ``match`` asks of a catalog's endpoint declaration: its factory, and its key and
    requirements when the factory fails."""

    key = "stub-endpoint"
    requirements = ()

    def __init__(self, cls):
        self._cls = cls

    def factory(self):
        return self._cls


class _StubFragment:
    """What ``match`` asks of a catalog's provider fragment: its declarations and its key."""

    def __init__(self, endpoints, key="stub-provider"):
        self.endpoints = endpoints
        self.key = key


class _StubCatalog:
    """The two catalog methods ``match`` uses, recording every call, and the source it names
    in a failure. A declared provider's fragment lists the stub's own declaration and the
    classes the registry already holds for that provider. The stub selects its declaration
    for every endpoint name except ``UNLISTED_ENDPOINT``, which it declares no endpoint for."""

    source = "a stub catalog"

    def __init__(self, declared):
        self._activation = _ActivationState()
        self._declared = {name: _StubDeclaration(cls) for name, cls in declared.items()}
        self.fragment_calls = []
        self.endpoint_calls = []

    def fragment(self, name):
        self.fragment_calls.append(name)
        lowered = name.lower()
        if lowered not in self._declared:
            return None
        registered = [
            _StubDeclaration(entry.cls)
            for entry in list(EndpointRegistry._entries)
            if lowered == entry.meta.provider or lowered in entry.meta.provider_aliases
        ]
        return _StubFragment([self._declared[lowered], *registered], key=lowered)

    def endpoint(self, provider, name=None):
        self.endpoint_calls.append((provider, name))
        if name == UNLISTED_ENDPOINT:
            return None
        return self._declared[provider.lower()]


def _install_catalog(monkeypatch, catalog):
    """Make ``default_provider_catalog`` return ``catalog`` for the rest of the test."""
    monkeypatch.setattr(_provider_compat, "default_provider_catalog", lambda: catalog)
    return catalog


def _throwaway(name):
    """A fresh endpoint class, so every registration owns its own."""
    return type(name, (_Recorder,), {})


@pytest.fixture
def register_throwaway():
    """Register throwaway endpoints and remove them again through the registry's own
    removal path, so later tests see the registry unchanged."""
    # Load the built-ins first, so the snapshot below is the whole registry and a later
    # lookup does not change it.
    EndpointRegistry.list_providers()
    entries_before = list(EndpointRegistry._entries)
    owners_before = set(EndpointRegistry._alias_owners)
    added = []

    def register(provider, endpoint):
        cls = _throwaway(f"Throwaway{len(added)}")
        EndpointRegistry.register(provider=provider, endpoint=endpoint)(cls)
        added.extend(e for e in EndpointRegistry._entries if e.cls is cls)
        return cls

    try:
        yield register
    finally:
        with EndpointRegistry._lock:
            EndpointRegistry._remove_entries(added)
    assert list(EndpointRegistry._entries) == entries_before
    assert set(EndpointRegistry._alias_owners) <= owners_before


@pytest.mark.parametrize("provider", ["openai", "OpenAI"])
def test_declared_provider_with_no_endpoint_builds_the_catalog_default(monkeypatch, provider):
    catalog = _install_catalog(monkeypatch, _StubCatalog({"openai": _Recorder}))
    result = match_endpoint(provider=provider, endpoint="", model="a-model")
    assert type(result) is _Recorder
    assert result.config is None
    assert result.kwargs == {"model": "a-model"}
    assert catalog.fragment_calls == [provider]
    assert catalog.endpoint_calls == [(provider, "")]


@pytest.mark.parametrize("row", KEY_CASES)
def test_a_named_endpoint_is_selected_from_the_catalog(monkeypatch, row):
    # A declared provider is answered by the catalog's declarations, named endpoint or not;
    # the registered classes are not consulted.
    catalog = _install_catalog(monkeypatch, _StubCatalog({row.provider: _Recorder}))
    result = match_endpoint(provider=row.provider, endpoint=row.endpoint)
    assert type(result) is _Recorder
    assert catalog.fragment_calls == [row.provider]
    assert catalog.endpoint_calls == [(row.provider, row.endpoint)]


def test_an_unlisted_endpoint_of_a_declared_provider_routes_generic(monkeypatch):
    # The catalog selects no endpoint for the request, so the provider's default declaration is
    # activated to show the provider is healthy, and the generic endpoint answers.
    catalog = _install_catalog(monkeypatch, _StubCatalog({"openai": _Recorder}))
    result = match_endpoint(provider="openai", endpoint=UNLISTED_ENDPOINT)
    assert type(result) is Endpoint
    assert catalog.fragment_calls == ["openai"]
    assert catalog.endpoint_calls == [("openai", UNLISTED_ENDPOINT), ("openai", None)]


def test_provider_the_catalog_does_not_declare_keeps_the_registry_scan(monkeypatch):
    catalog = _install_catalog(monkeypatch, _StubCatalog({}))
    result = match_endpoint(provider="scripted", endpoint="")
    assert type(result) is _first_registered_class("scripted")
    assert catalog.fragment_calls == ["scripted"]
    assert catalog.endpoint_calls == []


def test_new_runtime_provider_with_no_endpoint_resolves_to_its_first_entry(register_throwaway):
    first = register_throwaway("runtime-pin-provider", "alpha")
    second = register_throwaway("runtime-pin-provider", "beta")
    assert type(match_endpoint(provider="runtime-pin-provider", endpoint="")) is first
    assert type(match_endpoint(provider="runtime-pin-provider", endpoint="beta")) is second


def test_runtime_endpoint_under_a_built_in_provider_is_refused(register_throwaway):
    with pytest.raises(ProviderAliasCollisionError):
        register_throwaway("openai", "pin-runtime-key")
    assert type(match_endpoint(provider="openai", endpoint="pin-runtime-key")) is Endpoint
    assert type(match_endpoint(provider="openai", endpoint="")) is _default_class("openai")


def _missing_feature_error():
    return MissingFeatureError(
        feature="provider hub", missing_distribution="lionhub", install_hint="reinstall lionagi"
    )


def _activation_error():
    return ProviderActivationError(
        provider="openai", endpoint=None, source="a stub", reason="activation_failed"
    )


def _contract_version_error():
    return ProviderContractVersionError(source="a stub", expected=(1,), observed=99)


LOAD_FAILURES = [
    pytest.param(_missing_feature_error, id="missing-feature"),
    pytest.param(_activation_error, id="activation"),
    pytest.param(_contract_version_error, id="contract-version"),
]


@pytest.mark.parametrize("provider", ["openai", "scripted"])
@pytest.mark.parametrize("make_error", LOAD_FAILURES)
def test_catalog_load_failure_keeps_the_registry_scan(monkeypatch, make_error, provider):
    loads = []

    def cannot_load():
        loads.append(provider)
        raise make_error()

    monkeypatch.setattr(_provider_compat, "default_provider_catalog", cannot_load)
    result = match_endpoint(provider=provider, endpoint="")
    assert type(result) is _first_registered_class(provider)
    assert loads == [provider]


class _UnimportableDeclaration(_StubDeclaration):
    """A declaration whose implementation module fails to import."""

    def __init__(self):
        super().__init__(None)
        self.factory_calls = 0

    def factory(self):
        self.factory_calls += 1
        raise ImportError("No module named 'a_broken_provider_module'")


def test_declared_default_that_fails_to_import_raises_an_activation_error(monkeypatch):
    catalog = _install_catalog(monkeypatch, _StubCatalog({}))
    catalog._declared["openai"] = _UnimportableDeclaration()
    with pytest.raises(ProviderActivationError) as raised:
        match_endpoint(provider="openai", endpoint="")
    assert (raised.value.provider, raised.value.source, raised.value.reason) == (
        "openai",
        "a stub catalog",
        "activation_failed",
    )
    assert isinstance(raised.value.__cause__, ImportError)
    assert catalog.endpoint_calls == [("openai", "")]


def test_unimportable_declaration_beside_the_default_is_never_imported(
    register_throwaway, monkeypatch
):
    # The provider's declared default is selected and built. Another declaration of the
    # provider names an implementation module that fails to import: nothing calls its factory.
    first = register_throwaway("runtime-pin-provider", "alpha")
    catalog = _install_catalog(monkeypatch, _StubCatalog({"runtime-pin-provider": first}))
    declared = catalog._declared["runtime-pin-provider"]
    beside = _UnimportableDeclaration()
    fragment = _StubFragment([declared, beside], key="runtime-pin-provider")
    monkeypatch.setattr(catalog, "fragment", lambda name: fragment)
    result = match_endpoint(provider="runtime-pin-provider", endpoint="", model="a-model")
    assert type(result) is first
    assert result.config is None
    assert result.kwargs == {"model": "a-model"}
    assert catalog.endpoint_calls == [("runtime-pin-provider", "")]
    assert beside.factory_calls == 0


# -- 4. an endpoint the provider does not list ------------------------------


@pytest.mark.parametrize(("row", "provider"), SINGLE_ENTRY_CASES)
def test_single_entry_provider_accepts_an_unlisted_endpoint(row, provider):
    result = match_endpoint(provider=provider, endpoint=UNLISTED_ENDPOINT)
    assert type(result) is _class_of(row)


@pytest.mark.parametrize("provider", MULTI_ENTRY_CASES)
def test_multi_entry_provider_routes_an_unlisted_endpoint_generic(provider):
    result, caught = _resolve(provider, UNLISTED_ENDPOINT)
    assert type(result) is Endpoint
    assert result.config.provider == provider
    assert result.config.endpoint == UNLISTED_ENDPOINT
    assert result.config.openai_compatible is True
    assert caught == []


@pytest.mark.parametrize("endpoint", ["CHAT", " chat", "chat ", "Chat/Completions"])
def test_endpoint_is_compared_exactly(endpoint):
    result, caught = _resolve("openai", endpoint)
    assert type(result) is Endpoint
    assert result.config.endpoint == endpoint
    assert caught == []


# -- 5. a provider nothing registered ---------------------------------------


@pytest.mark.parametrize("endpoint", ["chat", ""])
def test_unknown_provider_with_base_url_warns_and_routes_generic(endpoint):
    with pytest.warns(
        DeprecationWarning, match=f"provider '{UNKNOWN_PROVIDER}' is not registered"
    ) as record:
        result = match_endpoint(
            provider=UNKNOWN_PROVIDER, endpoint=endpoint, base_url=CUSTOM_BASE_URL
        )
    assert len(record) == 1
    assert record[0].filename == __file__
    assert type(result) is Endpoint
    assert result.config.provider == UNKNOWN_PROVIDER
    assert result.config.endpoint == "chat/completions"
    assert result.config.base_url == CUSTOM_BASE_URL
    assert result.config.openai_compatible is True


@pytest.mark.parametrize("endpoint", ["chat", ""])
def test_unknown_provider_without_base_url_raises_naming_the_provider(endpoint):
    with pytest.raises(ProviderNotFoundError) as excinfo:
        match_endpoint(provider=UNKNOWN_PROVIDER, endpoint=endpoint)
    assert f"provider '{UNKNOWN_PROVIDER}';" in str(excinfo.value)


@pytest.mark.parametrize("extra", [{}, {"base_url": CUSTOM_BASE_URL}], ids=["bare", "base_url"])
def test_unknown_provider_with_openai_compatible_routes_generic_without_warning(extra):
    result, caught = _resolve(UNKNOWN_PROVIDER, "chat", openai_compatible=True, **extra)
    assert type(result) is Endpoint
    assert result.config.provider == UNKNOWN_PROVIDER
    assert result.config.endpoint == "chat/completions"
    assert result.config.openai_compatible is True
    assert caught == []


@pytest.mark.parametrize("row", KEY_CASES)
def test_registered_provider_with_openai_compatible_keeps_its_class(row):
    result = match_endpoint(provider=row.provider, endpoint=row.endpoint, openai_compatible=True)
    assert type(result) is _class_of(row)
