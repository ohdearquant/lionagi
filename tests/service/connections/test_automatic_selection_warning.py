# SPDX-License-Identifier: Apache-2.0

"""The deprecation warning on automatic endpoint selection.

With no ``provider_catalog``, a selection made from the bundled provider catalog, a runtime
registration or a provider plugin warns that lionagi 2.0.0 removes it. The warning names the
first line on the call stack outside lionagi and pydantic, which for ``iModel``,
``iModel.from_dict``, ``match_endpoint``, ``Branch``, ``Session`` and a user's own pydantic
model is the line that called them, so Python's default filter shows it once per call site. A
call with no frame outside still warns, naming the outermost frame. A selection lionhub makes
is not warned about, since its caller cannot change it. A supplied catalog, a supplied ``Endpoint`` instance and the generic pair (``base_url`` with
``openai_compatible=True``) for a provider nothing declares stay silent.

The bundled catalog is lionhub's, so the tests that select from it are skipped when lionhub
cannot be imported; the runtime registration and the supplied endpoint need only the core.
"""

from __future__ import annotations

import os
import subprocess
import sys
import warnings

import pytest
from pydantic import BaseModel, model_validator

from lionagi._deprecation import REMOVAL_RELEASE
from lionagi.service.connections import (
    Endpoint,
    EndpointConfig,
    EndpointRegistry,
    compose_provider_catalog,
    match_endpoint,
    register_endpoint,
    registry,
)
from lionagi.service.imodel import iModel
from lionagi.session.branch import Branch
from lionagi.session.session import Session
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


def _selection_warnings(record):
    return [w for w in record if "because no provider_catalog was passed" in str(w.message)]


def _warn_through(prefixes):
    warnings.warn("probe", DeprecationWarning, stacklevel=registry._stacklevel_outside(prefixes))


def _recorded(call):
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        call()
    [warning] = record
    return warning


def _outermost_frame():
    # warnings.warn does not count the frames of the import machinery, so neither does this.
    frame = sys._getframe()
    outermost = frame
    while frame is not None:
        name = frame.f_code.co_filename
        if not ("importlib" in name and "_bootstrap" in name):
            outermost = frame
        frame = frame.f_back
    return outermost


def test_the_walk_names_the_first_frame_outside_the_prefixes():
    caller = sys._getframe(1)
    # Every frame of this file is inside, so the first frame outside is the test's caller.
    warning = _recorded(lambda: _warn_through((__file__,)))

    assert (warning.filename, warning.lineno) == (caller.f_code.co_filename, caller.f_lineno)


def test_the_walk_returns_none_when_the_first_frame_outside_is_silent():
    # The caller is this test, which lies outside no looked-past prefix and in a silent one.
    assert registry._stacklevel_outside((), (__file__,)) is None
    # This file is looked past, so the first frame outside is the test's caller.
    caller = sys._getframe(1).f_code.co_filename
    assert registry._stacklevel_outside((__file__,), (caller,)) is None


def test_the_walk_names_its_caller_when_the_caller_is_outside():
    warning = _recorded(lambda: _warn_through(()))

    assert warning.filename == __file__
    assert warning.lineno == _warn_through.__code__.co_firstlineno + 1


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
def test_branch_warns_at_the_line_that_constructs_it():
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        Branch()

    [warning] = _selection_warnings(record)
    assert warning.filename == __file__


@needs_hub
def test_session_warns_at_the_line_that_constructs_it():
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        Session()

    [warning] = _selection_warnings(record)
    assert warning.filename == __file__


@needs_hub
def test_a_user_model_whose_validator_selects_is_named_at_the_validator_line():
    lines = []

    class _UserModel(BaseModel):
        @model_validator(mode="after")
        def _select(self):
            lines.append(sys._getframe().f_lineno + 1)
            iModel(provider="openai", model="gpt-4.1-mini", api_key="test-key")
            return self

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        _UserModel()

    [warning] = _selection_warnings(record)
    assert (warning.filename, warning.lineno) == (__file__, lines[0])


_THROUGH_LIONHUB = """\
import os

import lionhub

# Compiled under a file name inside the lionhub package, this runs as a lionhub module does.
SOURCE = '''
from lionagi.service.imodel import iModel

def build():
    return iModel(provider="openai", model="gpt-4.1-mini", api_key="test-key")
'''
namespace = {}
filename = os.path.join(lionhub.__path__[0], "_selection_probe.py")
exec(compile(SOURCE, filename, "exec"), namespace)
namespace["build"]()
"""

_DIRECT = """\
from lionagi.service.imodel import iModel

iModel(provider="openai", model="gpt-4.1-mini", api_key="test-key")
"""


def _run_as_main(tmp_path, source):
    """Run ``source`` as ``__main__`` under Python's default warning filters; return the
    script's path and its stderr."""
    script = tmp_path / "launcher.py"
    script.write_text(source)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONWARNINGS"}
    env["PYTHONPATH"] = os.pathsep.join(path for path in sys.path if path)
    completed = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return script, completed.stderr


@needs_hub
def test_a_launcher_whose_selection_comes_through_lionhub_prints_nothing(tmp_path):
    _, stderr = _run_as_main(tmp_path, _THROUGH_LIONHUB)

    assert stderr == ""


@needs_hub
def test_a_launcher_that_calls_lionagi_directly_is_named_at_its_line(tmp_path):
    script, stderr = _run_as_main(tmp_path, _DIRECT)

    assert f"{script}:3: DeprecationWarning: {BUNDLED}" in stderr


def test_a_selection_with_no_frame_outside_warns_at_the_outermost_frame(monkeypatch):
    @register_endpoint(provider="runtime-only", endpoint="chat")
    class _RuntimeOnly(Endpoint):
        pass

    # Every file is treated as inside, so no frame on the stack is outside.
    monkeypatch.setattr(registry, "_package_prefixes", lambda: (("",), ()))
    outermost = _outermost_frame()

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        EndpointRegistry.match("runtime-only", "chat")

    [warning] = _deprecations(record)
    assert str(warning.message) == REGISTERED
    assert (warning.filename, warning.lineno) == (
        outermost.f_code.co_filename,
        outermost.f_lineno,
    )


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
