# SPDX-License-Identifier: Apache-2.0

"""The deprecation warning on a context window read from the bundled provider catalog.

With no ``provider_catalog``, ``lookup_context_window`` reads the bundled provider catalog, which
lionagi 2.0.0 no longer loads on its own. The lookup warns at the first line on the call stack
outside lionagi and pydantic, as automatic endpoint selection does, so Python's default filter
shows it once per call site. A model built from an ``Endpoint`` instance cannot carry a catalog,
so its token budget reaches this lookup; a ``context_window`` on the endpoint's config and a
supplied catalog stay silent, as does a model no table of the bundled catalog matches.

The bundled catalog is lionhub's, so these tests are skipped when lionhub cannot be imported.
"""

from __future__ import annotations

import warnings

import pytest

from lionagi._deprecation import REMOVAL_RELEASE
from lionagi.service.connections import Endpoint, EndpointConfig, compose_provider_catalog
from lionagi.service.imodel import iModel
from lionagi.service.token_budget import get_context_window, lookup_context_window
from lionagi.session.branch import Branch

try:
    from lionhub.providers import get_provider_manifest
except ImportError:
    get_provider_manifest = None

pytestmark = pytest.mark.skipif(
    get_provider_manifest is None, reason="reads the bundled catalog, which lionhub ships"
)


def _message(model_name: str) -> str:
    return (
        f"The context window of {model_name!r} was read from the bundled provider catalog "
        f"because no provider_catalog was passed. lionagi {REMOVAL_RELEASE} removes this "
        "automatic lookup: set context_window on the endpoint's config, or pass "
        "provider_catalog=compose_provider_catalog(get_provider_manifest()) "
        "(from lionagi.service.connections and lionhub.providers) to the lookup or to an "
        "iModel built from a provider name."
    )


def _endpoint(**config) -> Endpoint:
    return Endpoint(
        EndpointConfig(
            provider="my-server",
            endpoint="chat/completions",
            name="my_server_chat",
            base_url="https://h.test/v1",
            api_key="test-key",
            kwargs={"model": "gpt-4.1"},
            **config,
        )
    )


def _deprecations(record):
    return [w for w in record if issubclass(w.category, DeprecationWarning)]


def test_a_branch_on_an_endpoint_instance_warns_once_at_the_line_that_asks():
    model = iModel(provider="my-server", endpoint=_endpoint())
    branch = Branch(chat_model=model)

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        window = get_context_window(branch)

    [warning] = _deprecations(record)
    assert str(warning.message) == _message("gpt-4.1")
    assert warning.filename == __file__
    catalog = compose_provider_catalog(get_provider_manifest())
    assert window == lookup_context_window("gpt-4.1", provider_catalog=catalog)


def test_a_lookup_without_a_catalog_warns_at_the_line_that_calls_it():
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        lookup_context_window("gpt-4.1")

    [warning] = _deprecations(record)
    assert str(warning.message) == _message("gpt-4.1")
    assert warning.filename == __file__


def test_the_default_filter_shows_one_warning_per_call_site():
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("default")
        for _ in range(3):
            lookup_context_window("gpt-4.1")

    assert len(_deprecations(record)) == 1


def test_a_supplied_catalog_is_silent():
    catalog = compose_provider_catalog(get_provider_manifest())
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        lookup_context_window("gpt-4.1", provider_catalog=catalog)


def test_a_model_no_table_matches_gets_the_estimate_without_a_warning():
    model_name = "zz-unlisted-9"
    catalog = compose_provider_catalog(get_provider_manifest())
    assert catalog.context_window(model_name, None) is None

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert lookup_context_window(model_name) == 128_000


def test_a_context_window_on_the_endpoint_config_is_silent():
    model = iModel(provider="my-server", endpoint=_endpoint(context_window=4096))
    branch = Branch(chat_model=model)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert get_context_window(branch) == 4096
