# SPDX-License-Identifier: Apache-2.0

"""Endpoint selection from an explicitly supplied provider catalog.

``EndpointRegistry.match`` and ``match_endpoint`` accept ``provider_catalog=``. A supplied
catalog is the only source of declarations: automatic loading, plugin providers and the
process registry are bypassed, and an empty catalog is distinct from omitting the argument.
Selection follows the rules the automatic path applies to registered entries, with the
catalog's declarations, in declaration order, in their place. The one difference is a provider
the catalog declares: where the automatic path hands an endpoint the provider does not expose
to the generic endpoint, a supplied catalog refuses it.
"""

from __future__ import annotations

import contextlib
import gc
import warnings
from unittest.mock import Mock

import pytest

from lionagi.service.connections import _provider_compat
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.connections.match_endpoint import match_endpoint
from lionagi.service.connections.provider_catalog import (
    EndpointDeclaration,
    ProviderFragment,
    compose_provider_catalog,
)
from lionagi.service.connections.registry import (
    EndpointRegistry,
    ProviderNotFoundError,
    register_endpoint,
)
from lionhub.providers.manifest import get_provider_manifest
from tests.service.connections._registry_fixtures import (
    _isolate_endpoint_registry as _isolate_endpoint_registry,
)


@pytest.fixture(scope="module")
def manifest_catalog():
    """The built-in provider manifest composed into a catalog; loads no implementation."""
    return compose_provider_catalog(get_provider_manifest())


@pytest.fixture
def no_plugin_providers(monkeypatch):
    """Keep the automatic path from consulting installed plugins on a registry miss."""
    monkeypatch.setattr(
        EndpointRegistry, "_consult_plugin_providers", classmethod(lambda cls: False)
    )


@pytest.fixture
def generic_endpoints(monkeypatch):
    """The list of generic ``Endpoint`` objects built during a test; empty when none was."""
    built = []
    original = Endpoint.__init__

    def record(self, *args, **kwargs):
        built.append(self)
        original(self, *args, **kwargs)

    monkeypatch.setattr(Endpoint, "__init__", record)
    return built


@pytest.fixture
def automatic_source_forbidden(monkeypatch):
    """Make every entry point of the automatic source raise when it is reached."""

    def refuse(*args, **kwargs):
        raise AssertionError("a supplied catalog must not reach the automatic source")

    monkeypatch.setattr(EndpointRegistry, "_ensure_loaded", classmethod(refuse))
    monkeypatch.setattr(EndpointRegistry, "_consult_plugin_providers", classmethod(refuse))
    monkeypatch.setattr(_provider_compat, "default_provider_catalog", refuse)


class _ChatEndpoint:
    """Endpoint stand-in that records how the catalog path constructs it."""

    def __init__(self, config, **kwargs):
        self.config = config
        self.kwargs = kwargs


class _EmbedEndpoint(_ChatEndpoint):
    pass


class _OnlyEndpoint(_ChatEndpoint):
    pass


def _declaration(key, factory, aliases=()):
    return EndpointDeclaration(
        key=key,
        aliases=aliases,
        kind="api",
        factory=factory,
        requirements=(),
        settings={},
        diagnostic_id=f"test.{key}",
    )


def _fragment(key, endpoints, default_endpoint, aliases=()):
    return ProviderFragment(
        contract_version=1,
        key=key,
        aliases=aliases,
        endpoints=tuple(endpoints),
        default_endpoint=default_endpoint,
        context_windows=None,
    )


def _acme_catalog():
    """One provider with two endpoints; the declared default is the second one."""
    return compose_provider_catalog(
        [
            _fragment(
                "acme",
                [
                    _declaration("chat", lambda: _ChatEndpoint, aliases=("c",)),
                    _declaration("embed", lambda: _EmbedEndpoint),
                ],
                "embed",
                aliases=("acme-ai",),
            )
        ],
        source="catalog-one",
    )


def _solo_catalog():
    """One provider with exactly one endpoint."""
    return compose_provider_catalog(
        [_fragment("solo", [_declaration("only", lambda: _OnlyEndpoint)], "only")],
        source="catalog-two",
    )


def _unimportable():
    raise ImportError("declared implementation is not importable")


def _broken_catalog():
    """A provider whose default endpoint cannot be imported but whose second one can."""
    return compose_provider_catalog(
        [
            _fragment(
                "broken",
                [
                    _declaration("chat", _unimportable),
                    _declaration("embed", lambda: _EmbedEndpoint),
                ],
                "chat",
            )
        ],
        source="catalog-three",
    )


@contextlib.contextmanager
def _collection_held():
    """Collect pending garbage with its warnings discarded, then keep automatic collection off.

    Collecting garbage runs the finalizers of objects earlier tests left behind; a coroutine
    that was never awaited warns as it is collected. While collection is off nothing is
    collected automatically, so nothing of that kind warns until the block ends. Inside a
    block that already holds collection off there is nothing to drain again.
    """
    if not gc.isenabled():
        yield
        return
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


@contextlib.contextmanager
def _recorded_warnings():
    """Record every warning raised inside the block, and none a garbage collection emits."""
    with _collection_held(), warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        yield caught


def _outcome(provider, endpoint="", **kwargs):
    """What one ``EndpointRegistry.match`` call yields, as a comparable tuple.

    ``("selected", class, provider, endpoint, categories)`` carries the routing of the
    selected endpoint (set for the generic endpoint); ``("raises", exception type, None,
    None, categories)`` records a raised exception. ``categories`` is the tuple of warning
    categories the call emitted, leaving out the deprecation of selecting without a provider
    catalog: only the automatic path emits it, and test_automatic_selection_warning.py pins it.
    """
    with _recorded_warnings() as caught:
        try:
            selected = EndpointRegistry.match(provider, endpoint, **kwargs)
        except Exception as error:
            result = ("raises", type(error), None, None)
        else:
            config = getattr(selected, "config", None)
            result = (
                "selected",
                type(selected),
                getattr(config, "provider", None),
                getattr(config, "endpoint", None),
            )
    return (
        *result,
        tuple(
            warning.category
            for warning in caught
            if "because no provider_catalog was passed" not in str(warning.message)
        ),
    )


def _combinations(catalog):
    """Provider names crossed with endpoint names, for every provider the catalog declares.

    A provider name is its key or an alias, written as declared and upper-cased; the name
    padded with spaces is tried with the empty endpoint. An endpoint name is each declared
    endpoint key and alias, the empty endpoint, ``"chat"`` and a name nothing declares.
    """
    combos = []
    for fragment in catalog.providers:
        endpoints = ["", "chat", "no-such-endpoint"]
        for declaration in fragment.endpoints:
            endpoints.extend((declaration.key, *declaration.aliases))
        endpoints = list(dict.fromkeys(endpoints))
        for name in (fragment.key, *fragment.aliases):
            for provider in (name, name.upper()):
                combos.extend((provider, endpoint) for endpoint in endpoints)
            combos.append((f" {name} ", ""))
    return combos


def test_explicit_selection_matches_the_automatic_path(manifest_catalog, no_plugin_providers):
    combos = _combinations(manifest_catalog)
    # One drain for the whole sweep: with collection held off between the calls, draining
    # again before each call would find nothing new to collect.
    with _collection_held():
        automatic = {combo: _outcome(*combo) for combo in combos}
    assert any(outcome[0] == "selected" for outcome in automatic.values())

    # From here the process registry is empty: the explicit path must not read it.
    EndpointRegistry._entries = []
    EndpointRegistry._alias_owners = {}
    EndpointRegistry._alias_sources = {}
    with _collection_held():
        explicit = {combo: _outcome(*combo, provider_catalog=manifest_catalog) for combo in combos}

    # A declared provider asked for an endpoint it does not declare is the one place the two
    # paths part: the automatic path builds the generic endpoint, the catalog refuses.
    refused = {
        combo
        for combo in combos
        if manifest_catalog.fragment(combo[0]) is not None
        and manifest_catalog.endpoint(*combo) is None
    }
    assert refused
    not_refused = {
        combo: explicit[combo]
        for combo in refused
        if explicit[combo][:2] != ("raises", ProviderNotFoundError)
    }
    assert not not_refused, f"first: {next(iter(not_refused.items()))}"

    differing = {
        combo: (automatic[combo], explicit[combo])
        for combo in automatic
        if combo not in refused and automatic[combo] != explicit[combo]
    }
    assert not differing, (
        f"{len(differing)} of {len(automatic)} selections differ; "
        f"first: {next(iter(differing.items()))}"
    )


def test_a_recorded_call_keeps_its_own_warnings_and_none_from_collected_garbage(
    monkeypatch, no_plugin_providers
):
    """A collection inside the call adds no warning from another test's garbage.

    The garbage is a reference cycle holding a coroutine that was never awaited; collecting it
    emits a RuntimeWarning. The wrapped ``match`` collects before it selects, which is what an
    automatic collection triggered by the call's own allocations does. The DeprecationWarning
    is the call's own and must still be recorded.
    """
    match = EndpointRegistry.match

    def collecting_match(cls, *args, **kwargs):
        gc.collect()
        return match(*args, **kwargs)

    monkeypatch.setattr(EndpointRegistry, "match", classmethod(collecting_match))

    async def never_awaited():
        pass

    cycle = {"coroutine": never_awaited()}
    cycle["self"] = cycle
    del cycle

    outcome = _outcome("no-such-provider", "chat", base_url="http://localhost:9")

    assert outcome[:2] == ("selected", Endpoint)
    assert DeprecationWarning in outcome[4]
    assert RuntimeWarning not in outcome[4], outcome[4]


@pytest.mark.parametrize(
    ("options", "kind", "result_type", "warns"),
    [
        ({"openai_compatible": True}, "selected", Endpoint, False),
        ({"base_url": "http://localhost:9"}, "selected", Endpoint, True),
        ({}, "raises", ProviderNotFoundError, False),
    ],
    ids=["openai-compatible", "base-url", "neither"],
)
def test_undeclared_provider_follows_the_automatic_path(
    manifest_catalog, no_plugin_providers, options, kind, result_type, warns
):
    automatic = _outcome("no-such-provider", "chat", **options)
    explicit = _outcome("no-such-provider", "chat", provider_catalog=manifest_catalog, **options)

    assert explicit == automatic
    assert explicit[:2] == (kind, result_type)
    assert (DeprecationWarning in explicit[4]) is warns


def test_manifest_catalog_selects_without_the_automatic_source(
    manifest_catalog, automatic_source_forbidden
):
    for provider, endpoint in (("openai", "chat"), ("openai", ""), ("anthropic", "")):
        declaration = manifest_catalog.endpoint(provider, endpoint)
        assert declaration is not None
        selected = EndpointRegistry.match(provider, endpoint, provider_catalog=manifest_catalog)
        assert type(selected) is declaration.factory()


def test_empty_catalog_is_not_omission(automatic_source_forbidden):
    empty = compose_provider_catalog((), source="catalog-empty")
    with pytest.raises(ProviderNotFoundError, match="catalog-empty"):
        EndpointRegistry.match("openai", "chat", provider_catalog=empty)


def test_omitted_catalog_keeps_the_automatic_selection(manifest_catalog):
    expected = manifest_catalog.endpoint("openai", "chat").factory()

    assert type(EndpointRegistry.match("openai", "chat")) is expected
    assert type(EndpointRegistry.match("openai", "chat", provider_catalog=None)) is expected


def test_registered_provider_absent_from_the_catalog_is_not_selected():
    @register_endpoint(provider="registry-only", endpoint="chat")
    class _RegistryOnly(Endpoint):
        pass

    assert "registry-only" in EndpointRegistry._alias_owners
    with pytest.raises(ProviderNotFoundError, match="catalog-one"):
        EndpointRegistry.match("registry-only", "chat", provider_catalog=_acme_catalog())


@pytest.mark.parametrize(
    ("provider", "endpoint", "expected"),
    [
        ("acme", "chat", _ChatEndpoint),
        ("acme", "c", _ChatEndpoint),
        ("acme-ai", "embed", _EmbedEndpoint),
        ("ACME-AI", "c", _ChatEndpoint),
        ("acme", "", _EmbedEndpoint),
    ],
    ids=["key", "endpoint-alias", "provider-alias", "provider-case", "declared-default"],
)
def test_selects_a_declared_endpoint_and_passes_kwargs(provider, endpoint, expected):
    selected = EndpointRegistry.match(
        provider, endpoint, provider_catalog=_acme_catalog(), model="m", timeout=3
    )

    assert type(selected) is expected
    assert selected.config is None
    assert selected.kwargs == {"model": "m", "timeout": 3}


@pytest.mark.parametrize("endpoint", ["", "only", "anything-else"])
def test_single_endpoint_provider_is_selected_whatever_endpoint_is_named(endpoint):
    selected = EndpointRegistry.match("solo", endpoint, provider_catalog=_solo_catalog())

    assert type(selected) is _OnlyEndpoint


_URL = "https://example.invalid/v1"
_FLAG_OPTIONS = pytest.mark.parametrize(
    "options",
    [
        {},
        {"openai_compatible": True},
        {"base_url": _URL},
        {"openai_compatible": True, "base_url": _URL},
    ],
    ids=["no-flags", "openai-compatible", "base-url", "both"],
)


def _match_recording_warnings(*args, **kwargs):
    """``EndpointRegistry.match`` and the warning categories it emitted; an error propagates."""
    with _recorded_warnings() as caught:
        selected = EndpointRegistry.match(*args, **kwargs)
    return selected, [warning.category for warning in caught]


@_FLAG_OPTIONS
@pytest.mark.parametrize("provider", ["acme", "acme-ai"])
def test_declared_provider_with_an_undeclared_endpoint_is_refused(
    provider, options, generic_endpoints
):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(ProviderNotFoundError) as raised:
            EndpointRegistry.match(
                provider, "nonesuch", provider_catalog=_acme_catalog(), **options
            )

    assert generic_endpoints == []
    assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]
    message = str(raised.value)
    assert repr(provider) in message
    assert "'nonesuch'" in message
    assert "'catalog-one'" in message
    assert "declared endpoints: chat, embed" in message
    assert "supplied explicitly" in message
    assert "not extended by the generic" in message
    assert "regist" not in message.lower()
    assert "install" not in message.lower()


def test_refusal_without_a_named_endpoint_says_none_was_named(generic_endpoints):
    with pytest.raises(ProviderNotFoundError) as raised:
        EndpointRegistry._generic_endpoint("acme", "", True, {}, _acme_catalog())

    assert generic_endpoints == []
    message = str(raised.value)
    assert "'acme'" in message
    assert "names no endpoint" in message
    assert "'catalog-one'" in message
    assert "declared endpoints: chat, embed" in message


@_FLAG_OPTIONS
def test_declared_provider_with_no_endpoint_named_selects_its_default(options, generic_endpoints):
    selected, categories = _match_recording_warnings(
        "acme", "", provider_catalog=_acme_catalog(), **options
    )

    assert type(selected) is _EmbedEndpoint
    assert generic_endpoints == []
    assert DeprecationWarning not in categories


@_FLAG_OPTIONS
def test_declared_endpoint_is_built_whatever_the_flags_say(options, generic_endpoints):
    selected, categories = _match_recording_warnings(
        "acme", "chat", provider_catalog=_acme_catalog(), **options
    )

    assert type(selected) is _ChatEndpoint
    assert generic_endpoints == []
    assert DeprecationWarning not in categories


@_FLAG_OPTIONS
def test_single_endpoint_provider_takes_an_undeclared_endpoint_name(options, generic_endpoints):
    selected, categories = _match_recording_warnings(
        "solo", "nonesuch", provider_catalog=_solo_catalog(), **options
    )

    assert type(selected) is _OnlyEndpoint
    assert generic_endpoints == []
    assert DeprecationWarning not in categories


def test_undeclared_provider_with_openai_compatible_builds_the_generic_endpoint(generic_endpoints):
    selected, categories = _match_recording_warnings(
        "nonesuch", "chat", openai_compatible=True, provider_catalog=_acme_catalog()
    )

    assert type(selected) is Endpoint
    assert generic_endpoints == [selected]
    assert selected.config.provider == "nonesuch"
    assert selected.config.endpoint == "chat/completions"
    assert DeprecationWarning not in categories


def test_undeclared_provider_with_base_url_alone_warns_and_builds_the_generic_endpoint(
    generic_endpoints,
):
    selected, categories = _match_recording_warnings(
        "nonesuch", "chat", base_url=_URL, provider_catalog=_acme_catalog()
    )

    assert type(selected) is Endpoint
    assert generic_endpoints == [selected]
    assert selected.config.provider == "nonesuch"
    assert DeprecationWarning in categories


def test_undeclared_provider_with_no_flags_is_refused_naming_the_catalog(generic_endpoints):
    with pytest.raises(ProviderNotFoundError, match="catalog-one"):
        EndpointRegistry.match("nonesuch", "chat", provider_catalog=_acme_catalog())

    assert generic_endpoints == []


def test_undeclared_provider_error_names_the_catalog():
    with pytest.raises(ProviderNotFoundError) as raised:
        EndpointRegistry.match("nonesuch", "chat", provider_catalog=_acme_catalog())

    message = str(raised.value)
    assert "catalog-one" in message
    assert "acme" in message
    assert "supplied explicitly" in message
    assert "regist" not in message.lower()
    assert "install" not in message.lower()


@pytest.mark.parametrize("endpoint", ["chat", ""])
def test_import_error_from_the_selected_factory_propagates(endpoint):
    catalog = _broken_catalog()

    with pytest.raises(ImportError, match="not importable"):
        EndpointRegistry.match("broken", endpoint, provider_catalog=catalog)
    selected = EndpointRegistry.match("broken", "embed", provider_catalog=catalog)
    assert type(selected) is _EmbedEndpoint


def test_match_endpoint_passes_the_catalog_through():
    selected = match_endpoint("acme", "embed", provider_catalog=_acme_catalog(), model="m")

    assert type(selected) is _EmbedEndpoint
    assert selected.kwargs == {"model": "m"}
    with pytest.raises(ProviderNotFoundError, match="catalog-one"):
        match_endpoint("nonesuch", "chat", provider_catalog=_acme_catalog())
    with pytest.raises(ProviderNotFoundError, match="declared endpoints: chat, embed"):
        match_endpoint("acme", "nonesuch", openai_compatible=True, provider_catalog=_acme_catalog())


def _activation_catalog(factory):
    return compose_provider_catalog(
        [
            _fragment(
                "acme",
                [
                    _declaration("chat", factory, aliases=("c",)),
                    _declaration("embed", lambda: _EmbedEndpoint),
                ],
                "chat",
                aliases=("acme-ai",),
            )
        ],
        source="explicit",
    )


def test_one_activation_shares_only_the_class_across_aliases(automatic_source_forbidden):
    factory = Mock(return_value=_ChatEndpoint)
    catalog = _activation_catalog(factory)
    assert (
        EndpointRegistry.declared_endpoint_class("acme", provider_catalog=catalog) is _ChatEndpoint
    )
    first = EndpointRegistry.match("ACME-AI", "c", provider_catalog=catalog, model="one")
    second = EndpointRegistry.match("acme", "chat", provider_catalog=catalog, model="two")
    assert first is not second
    assert first.kwargs == {"model": "one"} and second.kwargs == {"model": "two"}
    factory.assert_called_once_with()


def test_activation_is_per_provider_even_with_equal_declarations(automatic_source_forbidden):
    factory = Mock(side_effect=[_ChatEndpoint, _OnlyEndpoint, _ChatEndpoint])
    catalog = compose_provider_catalog(
        [_fragment(key, [_declaration("chat", factory)], "chat") for key in ("a", "b")],
        source="explicit",
    )
    for key, cls in [("a", _ChatEndpoint), ("b", _OnlyEndpoint), ("a", _ChatEndpoint)]:
        assert type(EndpointRegistry.match(key, provider_catalog=catalog)) is cls
    assert factory.call_count == 2


@pytest.mark.parametrize("probe_first", [False, True])
def test_activation_failure_is_stable_only_in_one_composition(
    automatic_source_forbidden, probe_first
):
    factory = Mock(side_effect=ImportError("not importable"))
    first = _activation_catalog(factory)
    other = compose_provider_catalog(first.providers, source=first.source)
    assert other == first and other is not first
    assert other.endpoint("acme") is first.endpoint("acme")
    if probe_first:
        assert EndpointRegistry.declared_endpoint_class("acme", provider_catalog=first) is None
    with pytest.raises(ImportError, match="not importable"):
        EndpointRegistry.match("ACME-AI", "c", provider_catalog=first)
    factory.side_effect = None
    factory.return_value = _ChatEndpoint
    if probe_first:
        assert (
            EndpointRegistry.declared_endpoint_class("acme", provider_catalog=other)
            is _ChatEndpoint
        )
    assert EndpointRegistry.declared_endpoint_class("acme", provider_catalog=first) is None
    with pytest.raises(ImportError, match="not importable"):
        EndpointRegistry.match("acme", "chat", provider_catalog=first)
    assert type(EndpointRegistry.match("acme", "embed", provider_catalog=first)) is _EmbedEndpoint
    assert EndpointRegistry.declared_endpoint_class("acme", provider_catalog=other) is _ChatEndpoint
    assert type(EndpointRegistry.match("acme", provider_catalog=other)) is _ChatEndpoint
    assert factory.call_count == 2
    assert first == other
    assert not first._activation.automatic_failures
    assert not other._activation.automatic_failures


def test_new_explicit_composition_retries_an_identical_declaration(automatic_source_forbidden):
    factory = Mock(side_effect=[ImportError("first load"), _ChatEndpoint])
    old = _activation_catalog(factory)
    fresh = compose_provider_catalog(old.providers, source=old.source)
    assert old.endpoint("acme") is fresh.endpoint("acme")
    with pytest.raises(ImportError, match="first load"):
        EndpointRegistry.match("acme", provider_catalog=old)
    assert type(EndpointRegistry.match("acme", provider_catalog=fresh)) is _ChatEndpoint
    with pytest.raises(ImportError, match="first load"):
        EndpointRegistry.match("acme", provider_catalog=old)
    assert factory.call_count == 2


def test_explicit_failure_never_populates_the_default_failure_table(
    automatic_source_forbidden,
):
    catalog = _activation_catalog(Mock(side_effect=ValueError("bad declaration")))
    assert EndpointRegistry.declared_endpoint_class("acme", provider_catalog=catalog) is None
    assert not catalog._activation.automatic_failures
    with pytest.raises(ValueError, match="bad declaration"):
        EndpointRegistry.match("acme", provider_catalog=catalog)
    assert not catalog._activation.automatic_failures


def test_activation_retries_an_interrupt_and_keeps_constructor_errors_local(
    automatic_source_forbidden,
):
    class Interrupted(BaseException):
        pass

    class Rejecting(_ChatEndpoint):
        def __init__(self, config, **kwargs):
            if kwargs.get("invalid"):
                raise ValueError("bad option")
            super().__init__(config, **kwargs)

    factory = Mock(side_effect=[Interrupted(), Rejecting, Rejecting])
    catalog = _activation_catalog(factory)
    with pytest.raises(Interrupted):
        EndpointRegistry.match("acme", provider_catalog=catalog)
    with pytest.raises(ValueError, match="bad option"):
        EndpointRegistry.match("acme", provider_catalog=catalog, invalid=True)
    assert type(EndpointRegistry.match("acme", provider_catalog=catalog)) is Rejecting
    assert factory.call_count == 2


@pytest.mark.parametrize("fails", [False, True])
def test_concurrent_selection_shares_one_activation(automatic_source_forbidden, fails):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, another, release = Event(), Event(), Event()

    def load():
        entered.set()
        assert release.wait(5)
        if fails:
            raise ImportError("missing implementation")
        return _ChatEndpoint

    factory = Mock(side_effect=load)
    catalog = _activation_catalog(factory)

    def select(name, key):
        if key == "c":
            another.set()
        return EndpointRegistry.match(name, key, provider_catalog=catalog, model=name)

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(select, "acme", "chat")
            assert entered.wait(5)
            second = pool.submit(select, "acme-ai", "c")
            assert another.wait(5)
        finally:
            release.set()
        if fails:
            for result in (first, second):
                with pytest.raises(ImportError, match="missing implementation"):
                    result.result(timeout=5)
        else:
            one, two = first.result(timeout=5), second.result(timeout=5)
            assert type(one) is type(two) is _ChatEndpoint and one is not two
            assert one.kwargs == {"model": "acme"}
            assert two.kwargs == {"model": "acme-ai"}
    factory.assert_called_once_with()


@pytest.mark.parametrize("indirect", [False, True])
def test_recursive_activation_reports_a_cycle(automatic_source_forbidden, indirect):
    from lionagi._provider_errors import ProviderActivationError

    calls = []

    def chat():
        calls.append("chat")
        if calls.count("chat") > 1:
            pytest.fail("a recursive lookup entered the same factory twice")
        return EndpointRegistry.match(
            "acme", "embed" if indirect else "c", provider_catalog=catalog
        )

    def embed():
        calls.append("embed")
        return EndpointRegistry.match("acme", "chat", provider_catalog=catalog)

    endpoints = [_declaration("chat", chat, aliases=("c",)), _declaration("embed", embed)]
    catalog = compose_provider_catalog([_fragment("acme", endpoints, "chat")], source="explicit")
    for _ in range(2):
        with pytest.raises(ProviderActivationError) as error:
            EndpointRegistry.match("acme", provider_catalog=catalog)
        assert error.value.reason == "cycle"
        assert (error.value.provider, error.value.endpoint, error.value.source) == (
            "acme",
            "chat",
            "explicit",
        )
    assert calls == (["chat", "embed"] if indirect else ["chat"])
