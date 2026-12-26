# SPDX-License-Identifier: Apache-2.0

"""lionagi's test helpers build their endpoints themselves, so what they use of 1.x is not said to
their caller, who could not change it.

The legacy factory selects from the bundled catalog, which lionhub ships, so its tests are
skipped when lionhub cannot be imported; the scripted helpers need only the core.
"""

from __future__ import annotations

import warnings

import pytest

from lionagi.testing import TestBranch, scripted_imodel
from lionagi.testing._endpoint import ScriptedEndpoint
from lionagi.testing._legacy import LionAGIMockFactory

try:
    import lionhub.providers  # noqa: F401
except ImportError:
    _HUB = False
else:
    _HUB = True

needs_hub = pytest.mark.skipif(
    not _HUB, reason="the legacy factory selects from the bundled catalog, which lionhub ships"
)


def _warnings_of(call):
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        result = call()
    # What another test left open is collected, and said, at any time.
    return result, [str(w.message) for w in record if w.category is not ResourceWarning]


def test_scripted_imodel_emits_no_warning():
    model, said = _warnings_of(
        lambda: scripted_imodel([{"type": "text", "content": "hi"}], temperature=0.2)
    )

    assert said == []
    assert isinstance(model.endpoint, ScriptedEndpoint)
    assert model.model_name == "scripted-test"
    # A keyword iModel does not take still configures the endpoint.
    assert model.endpoint.config.kwargs["temperature"] == 0.2


def test_test_branch_emits_no_warning():
    branch, said = _warnings_of(lambda: TestBranch.from_text("hi"))

    assert said == []
    assert isinstance(TestBranch.scripted(branch), ScriptedEndpoint)


@needs_hub
def test_create_mocked_imodel_emits_no_warning():
    model, said = _warnings_of(
        lambda: LionAGIMockFactory.create_mocked_imodel(provider="openai", model="gpt-4o-mini")
    )

    assert said == []
    assert model.endpoint.config.provider == "openai"


@needs_hub
def test_create_mocked_branch_emits_no_warning():
    branch, said = _warnings_of(lambda: LionAGIMockFactory.create_mocked_branch(response="hello"))

    assert said == []
    assert branch.chat_model is branch.parse_model
