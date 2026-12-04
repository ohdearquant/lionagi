# Copyright (c) 2026, HaiyangLi
# SPDX-License-Identifier: Apache-2.0
"""Playbook argument warnings and strict-mode validation."""

from __future__ import annotations

import pytest

from lionhub.orchestration import console
from lionhub.orchestration.flow.spec import validate_flow_spec_fields
from lionhub.serve.cli.orchestrate import _interpolate_prompt


def test_legacy_placeholder_warns_and_keeps_its_original_text(monkeypatch):
    warnings = []
    monkeypatch.setattr(console, "warn", warnings.append)
    assert _interpolate_prompt("{known} {missing}", None, {"known": 0}) == "0 {missing}"
    assert warnings == ["undeclared playbook placeholder 'missing'"]
    assert _interpolate_prompt("No placeholders", "argument", {}) == "No placeholders\n\nargument"
    assert _interpolate_prompt("{text}", None, {"text": "{other}", "other": "inner"}) == "{other}"


@pytest.mark.parametrize(("declared", "reason"), [(set(), "undeclared"), ({"topic"}, "unbound")])
def test_strict_rejects_unbound_placeholders(declared, reason):
    assert validate_flow_spec_fields({"strict_args": True}) is None
    assert validate_flow_spec_fields({"strict_args": "yes"}) is not None
    with pytest.raises(ValueError, match=reason):
        _interpolate_prompt("Process {topic}", None, {}, strict=True, declared=declared)
    assert _interpolate_prompt("{input}:{flag}", "", {"flag": False}, strict=True) == ":False"
