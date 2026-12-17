# SPDX-License-Identifier: Apache-2.0

"""The deprecation warning on automatic endpoint selection.

With no ``provider_catalog``, a selection made from the bundled provider catalog, a runtime
registration or a provider plugin warns that lionagi 2.0.0 removes it. The warning names the
line that called the public entry point (``iModel``, ``iModel.from_dict`` or
``match_endpoint``), so Python's default filter shows it once per call site. A supplied
catalog, a supplied ``Endpoint`` instance and the generic pair (``base_url`` with
``openai_compatible=True``) for a provider nothing declares stay silent.

The bundled catalog is lionhub's, so the tests that select from it are skipped when lionhub
cannot be imported; the runtime registration and the supplied endpoint need only the core.
"""

from __future__ import annotations

import warnings

import pytest

from lionagi._deprecation import REMOVAL_RELEASE
from lionagi.service.connections import (
    Endpoint,
    EndpointConfig,
    EndpointRegistry,
    compose_provider_catalog,
    match_endpoint,
    register_endpoint,
)
from lionagi.service.imodel import iModel
from tests.service.connections._registry_fixtures import (
    _isolate_endpoint_registry as _isolate_endpoint_registry,
)

try:
    from lionhub.providers import get_provider_manifest
except ImportError:
    get_provider_manifest = None

needs_hub = pytest.mark.skipif(
    get_provider_manifest is None, reason="selects from the bundled catalog, which lionhub ships"
)

BUNDLED = (
    "iModel(provider='openai') selected its endpoint from the bundled provider catalog "
    f"because no provider_catalog was passed. lionagi {REMOVAL_RELEASE} removes this automatic "
    "selection: pass provider_catalog=compose_provider_catalog(get_provider_manifest()) "
    "(from lionagi.service.connections and lionhub.providers), or an Endpoint instance for "
    "core alone; an OpenAI-compatible server can also be reached with base_url= and "
    "openai_compatible=True."
)

BUNDLED_GENERIC_PAIR = (
    "iModel(provider='openai') selected its endpoint from the bundled provider catalog "
    f"because no provider_catalog was passed. In lionagi {REMOVAL_RELEASE} this call, which "
    "passes base_url= and openai_compatible=True, builds the generic OpenAI-compatible "
    "endpoint instead; to keep the provider's own endpoint, pass "
    "provider_catalog=compose_provider_catalog(get_provider_manifest()) "
    "(from lionagi.service.connections and lionhub.providers)."
)

REGISTERED = (
    "iModel(provider='runtime-only') selected an endpoint registered at runtime or by a "
    f"provider plugin because no provider_catalog was passed. lionagi {REMOVAL_RELEASE} "
    "removes this automatic selection: pass a provider_catalog that declares this provider, "
    "or an Endpoint instance for core alone; an OpenAI-compatible server can also be reached "
    "with base_url= and openai_compatible=True."
)


@pytest.fixture
def manifest_catalog():
    return compose_provider_catalog(get_provider_manifest())


def _deprecations(record):
    return [w for w in record if issubclass(w.category, DeprecationWarning)]


@needs_hub
def test_imodel_warns_at_the_line_that_constructs_it():
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        iModel(provider="openai", model="gpt-4.1-mini", api_key="test-key")

    [warning] = _deprecations(record)
    assert str(warning.message) == BUNDLED
    assert warning.filename == __file__


@needs_hub
def test_match_endpoint_warns_at_the_line_that_calls_it():
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        match_endpoint("openai", "chat", api_key="test-key")

    [warning] = _deprecations(record)
    assert str(warning.message) == BUNDLED
    assert warning.filename == __file__


@needs_hub
def test_from_dict_warns_at_the_line_that_calls_it(manifest_catalog):
    stored = iModel(
        provider="openai",
        model="gpt-4.1-mini",
        api_key="test-key",
        provider_catalog=manifest_catalog,
    ).to_dict()

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        iModel.from_dict(stored)

    [warning] = _deprecations(record)
    assert str(warning.message) == BUNDLED
    assert warning.filename == __file__


@needs_hub
def test_the_default_filter_shows_one_warning_per_call_site():
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("default")
        for _ in range(3):
            iModel(provider="openai", model="gpt-4.1-mini", api_key="test-key")

    assert len(_deprecations(record)) == 1


@needs_hub
def test_a_known_provider_with_the_generic_pair_names_the_endpoint_it_gets_at_2_0():
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        model = iModel(
            provider="openai",
            model="m",
            api_key="test-key",
            base_url="https://h.test/v1",
            openai_compatible=True,
        )

    [warning] = _deprecations(record)
    assert str(warning.message) == BUNDLED_GENERIC_PAIR
    assert warning.filename == __file__
    assert type(model.endpoint) is not Endpoint


def test_a_runtime_registration_warns_with_its_own_replacement():
    @register_endpoint(provider="runtime-only", endpoint="chat")
    class _RuntimeOnly(Endpoint):
        pass

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        selected = EndpointRegistry.match("runtime-only", "chat")

    assert type(selected) is _RuntimeOnly
    [warning] = _deprecations(record)
    assert str(warning.message) == REGISTERED
    assert warning.filename == __file__


@needs_hub
def test_a_supplied_catalog_is_silent(manifest_catalog):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            provider_catalog=manifest_catalog,
        )
        match_endpoint("openai", "chat", api_key="test-key", provider_catalog=manifest_catalog)


def test_a_supplied_endpoint_instance_is_silent():
    endpoint = Endpoint(
        EndpointConfig(
            provider="my-server",
            endpoint="chat/completions",
            name="my_server_chat",
            base_url="https://h.test/v1",
            api_key="test-key",
        )
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        model = iModel(provider="my-server", model="m", endpoint=endpoint)

    assert model.endpoint is endpoint


@needs_hub
def test_the_generic_pair_for_an_undeclared_provider_is_silent():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        model = iModel(
            provider="my-server",
            model="m",
            api_key="test-key",
            base_url="https://h.test/v1",
            openai_compatible=True,
        )

    assert type(model.endpoint) is Endpoint


@needs_hub
def test_the_generic_pair_for_an_endpoint_the_bundled_catalog_does_not_declare_is_silent():
    # The bundled catalog declares the provider but no such endpoint, so the generic pair
    # reaches the generic endpoint now and at 2.0 alike.
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        model = iModel(
            provider="openai",
            endpoint="custom/path",
            model="m",
            api_key="test-key",
            base_url="https://h.test/v1",
            openai_compatible=True,
        )

    assert type(model.endpoint) is Endpoint
