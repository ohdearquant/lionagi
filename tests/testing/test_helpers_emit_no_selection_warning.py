# SPDX-License-Identifier: Apache-2.0

"""lionagi's test helpers build or name their endpoints, so none of them warns its caller
about the automatic endpoint selection that lionagi 2.0.0 removes: the caller could not
change that selection.

The legacy factory selects from the bundled catalog, which lionhub ships, so its tests are
skipped when lionhub cannot be imported; the scripted helpers need only the core.
"""

from __future__ import annotations

import warnings

import pytest

from lionagi.service.connections.registry import _NO_CATALOG_REASON
from lionagi.testing import LionAGIMockFactory, TestBranch, scripted_imodel
from lionagi.testing._endpoint import ScriptedEndpoint

try:
    import lionhub.providers  # noqa: F401
except ImportError:
    _HUB = False
else:
    _HUB = True

needs_hub = pytest.mark.skipif(
    not _HUB, reason="the legacy factory selects from the bundled catalog, which lionhub ships"
)


def _selection_warnings(call):
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        result = call()
    selection = [w for w in record if _NO_CATALOG_REASON in str(w.message)]
    return result, selection


def test_scripted_imodel_emits_no_selection_warning():
    model, selection = _selection_warnings(
        lambda: scripted_imodel([{"type": "text", "content": "hi"}], temperature=0.2)
    )

    assert selection == []
    assert isinstance(model.endpoint, ScriptedEndpoint)
    assert model.model_name == "scripted-test"
    # A keyword iModel does not take still configures the endpoint.
    assert model.endpoint.config.kwargs["temperature"] == 0.2


def test_test_branch_emits_no_selection_warning():
    branch, selection = _selection_warnings(lambda: TestBranch.from_text("hi"))

    assert selection == []
    assert isinstance(TestBranch.scripted(branch), ScriptedEndpoint)


@needs_hub
def test_create_mocked_imodel_emits_no_selection_warning():
    model, selection = _selection_warnings(
        lambda: LionAGIMockFactory.create_mocked_imodel(provider="openai", model="gpt-4o-mini")
    )

    assert selection == []
    assert model.endpoint.config.provider == "openai"


@needs_hub
def test_create_mocked_branch_emits_no_selection_warning():
    branch, selection = _selection_warnings(
        lambda: LionAGIMockFactory.create_mocked_branch(response="hello")
    )

    assert selection == []
    assert branch.chat_model is branch.parse_model
