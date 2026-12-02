# Copyright (c) 2023-2026, LionAGI contributors
# SPDX-License-Identifier: Apache-2.0

"""A resumed API agent sends the request a fresh one would send, and it prices."""

from __future__ import annotations

import json
import socket

import httpx
import pytest

from lionagi.operations.chat._prepare import _prepare_run_kwargs
from lionagi.operations.types import ChatParam
from lionagi.protocols.messages.action_response import ActionResponse
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.imodel import iModel
from lionagi.session.branch import Branch
from lionhub.orchestration.runs import find_branch
from lionhub.providers.anthropic.accounts._pricing import request_ttls
from lionhub.providers.anthropic.messages import AnthropicMessagesEndpoint
from tests.service.accounts import test_routed_endpoint as routed

from . import test_agent_api_provider as api_provider

scripted_run = api_provider.leg

MODEL = "claude-sonnet-5-5"


def _agent_model() -> iModel:
    """The chat model an Anthropic API agent is built with: effort and prompt caching."""
    model = iModel(provider="anthropic", model=MODEL, output_config={"effort": "high"})
    model.endpoint.config.prompt_caching = True
    return model


async def _branch_with_history(model: iModel) -> Branch:
    branch = Branch(system="You are a careful agent.", chat_model=model)
    branch.msgs.add_message(instruction="Read the file.")
    branch.msgs.add_message(assistant_response="I will read it.")
    request = await branch.msgs.a_add_message(
        action_function="reader", action_arguments={"path": "a.py"}
    )
    await branch.msgs.a_add_message(action_request=request, action_output="print('a')")
    return branch


def _routed_payload(branch: Branch, monkeypatch) -> dict:
    """The final request the next turn sends when account routing is on."""
    model = branch.chat_model
    monkeypatch.setattr(model.endpoint, "_account_routing_enabled", lambda: True)
    _, kw, _ = _prepare_run_kwargs(
        branch,
        "Now summarize it.",
        ChatParam(imodel=model, imodel_kw={}),
        imodel=model,
    )
    payload, _ = model.endpoint.create_payload(kw)
    # The router names the tier for a request that names none.
    if payload.get("service_tier") is None:
        payload = {**payload, "service_tier": "standard_only"}
    return payload


async def test_resumed_agent_request_matches_a_fresh_one_and_prices(monkeypatch):
    fresh = await _branch_with_history(_agent_model())
    restored = Branch.from_dict(json.loads(json.dumps(fresh.to_dict(mode="json"))))

    fresh_payload = _routed_payload(fresh, monkeypatch)
    restored_payload = _routed_payload(restored, monkeypatch)

    assert restored_payload == fresh_payload
    assert request_ttls(restored_payload) == request_ttls(fresh_payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_reads", [1, 9])
async def test_resume_after_final_transport_error(
    scripted_run, monkeypatch, tmp_path, request, prior_reads
):
    def response(body):
        body["model"] = routed.MODEL
        body["usage"].update(cache_creation_input_tokens=0, cache_read_input_tokens=0)
        return routed.StubResponse(body=body)

    # Capture the final request body after the account router has priced it.
    transport = routed.StubTransport(
        [response(api_provider._read_round("notes.txt")) for _ in range(prior_reads)]
        + [routed._FailingResponse(httpx.ReadError("scripted read failed"))]
    )

    def resolve_test_host(host, *args, **kwargs):
        assert host == "api.anthropic.com"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.7", 443))]

    async def call_once(endpoint, *args, **kwargs):
        endpoint.config.max_retries = 0
        return await Endpoint.call(endpoint, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve_test_host)
    monkeypatch.setattr(AnthropicMessagesEndpoint, "call", call_once)
    monkeypatch.setattr(
        AnthropicMessagesEndpoint, "_create_http_session", staticmethod(transport.session)
    )
    monkeypatch.delenv("LIONAGI_API_ACCOUNT", raising=False)
    request.addfinalizer(routed._cleanup_router)
    ledger = routed._install_accounts(
        monkeypatch,
        tmp_path,
        accounts=[{"name": "primary", "key_env": routed.KEY_NAME, "budget_usd": "20"}],
    )
    profile = api_provider._profile(api_tools="read", prompt_caching=True, max_extensions=12)
    model = f"anthropic/{routed.MODEL}"
    with pytest.raises(Exception, check=lambda exc: exc is scripted_run.exception):
        await scripted_run.run(profile, model=model)

    assert scripted_run.status == "failed"
    attempts = routed._attempts(ledger)
    assert len(attempts) == len(transport.calls) == prior_reads + 1
    assert all(row[2] == "settled" for row in attempts[:-1])
    assert attempts[-1][4] == "transport_error"
    branch_id = str(scripted_run.branch.id)
    _, path = find_branch(branch_id)
    saved = json.loads(path.read_text())
    assert saved["metadata"]["api_launch"]["tools"] == "read"
    assert profile.raw_body in json.dumps(saved["system"])
    saved_reads = [
        message for message in scripted_run.branch.messages if isinstance(message, ActionResponse)
    ]
    assert len(saved_reads) == prior_reads
    assert all("hello from the notes" in json.dumps(m.content.to_dict()) for m in saved_reads)
    assert "hello from the notes" in json.dumps(saved["messages"])

    first = len(transport.calls)
    transport.responses.extend(
        [response(api_provider._last_round()), response(api_provider._answer("resumed"))]
    )
    answer, _, resumed_id, status, _ = await scripted_run.run(
        profile, "continue", resume=branch_id, model=model
    )
    assert (answer, resumed_id, status) == ("resumed", branch_id, "completed")
    resumed = transport.calls[first]["json"]
    assert profile.raw_body in json.dumps(resumed["system"])
    assert "hello from the notes" in json.dumps(resumed["messages"])
    assert request_ttls(resumed)
    assert len(routed._attempts(ledger)) == len(transport.calls) == first + 2
