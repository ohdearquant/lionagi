# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a flow request may hold, and the schema a model is shown."""

from __future__ import annotations

import base64
import json
import pickle
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from lionagi.protocols import flow_requests
from lionagi.protocols.generic.element import Element

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "flow_requests"
CORE_MODULE = "lionagi.protocols.flow_requests"


@pytest.fixture(scope="module")
def request_schemas():
    return json.loads((FIXTURES / "request_schemas.json").read_text(encoding="utf-8"))


def test_allowed_operations_are_one_frozen_vocabulary():
    allowed = flow_requests.SPAWN_ALLOWED_OPERATIONS
    assert isinstance(allowed, frozenset)
    assert allowed == {"operate", "chat", "communicate", "ReAct"}


@pytest.mark.parametrize("name", ["EscalationRequest", "SpawnRequest"], ids=["escalation", "spawn"])
def test_request_schema_matches_the_captured_base(name, request_schemas):
    actual = getattr(flow_requests, name).model_json_schema()
    assert json.dumps(actual, sort_keys=True) == json.dumps(request_schemas[name], sort_keys=True)


@pytest.mark.parametrize("name", ["EscalationRequest", "SpawnRequest"], ids=["escalation", "spawn"])
def test_request_defaults_and_payload_roundtrip(name):
    model = getattr(flow_requests, name)
    if name == "EscalationRequest":
        request = model(reason="needs input")
        expected = {
            "reason": "needs input",
            "context": {},
            "urgency": "blocked",
            "from_role": None,
        }
        other = model(reason="another request")
        request.context["task"] = "first"
        assert other.context == {}
        request.context.clear()
        assert request.blocking is True
    else:
        request = model(instruction="inspect sample")
        expected = {
            "instruction": "inspect sample",
            "assignee": None,
            "operation": "operate",
            "independent": False,
            "reason": None,
        }

    assert request.model_dump() == expected
    assert model.model_validate(expected).model_dump() == expected
    assert model.model_validate_json(request.model_dump_json()).model_dump() == expected


@pytest.mark.parametrize("name", ["EscalationRequest", "SpawnRequest"], ids=["escalation", "spawn"])
def test_requests_refuse_extra_fields(name):
    payload = {"reason": "needs input"} if name == "EscalationRequest" else {"instruction": "work"}
    payload["unexpected"] = True
    with pytest.raises(ValidationError, match="extra_forbidden"):
        getattr(flow_requests, name).model_validate(payload)


@pytest.mark.parametrize(
    ("legacy", "urgency"),
    [("false", "blocked"), ([], "fyi")],
    ids=["truthy-text", "falsy-list"],
)
def test_legacy_blocking_keeps_truthiness_without_mutating_input(legacy, urgency):
    payload = {"reason": "needs input", "blocking": legacy}
    request = flow_requests.EscalationRequest.model_validate(payload)

    assert request.urgency == urgency
    assert request.blocking is (urgency == "blocked")
    assert payload == {"reason": "needs input", "blocking": legacy}
    assert "blocking" not in request.model_dump()


def test_explicit_urgency_wins_and_blocking_remains_read_only():
    request = flow_requests.EscalationRequest(reason="continuing", urgency="fyi", blocking="false")
    assert request.urgency == "fyi"
    assert request.blocking is False
    with pytest.raises(AttributeError):
        request.blocking = True
