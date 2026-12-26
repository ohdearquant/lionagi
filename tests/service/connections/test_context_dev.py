# SPDX-License-Identifier: Apache-2.0

"""Exercise Context search through the native endpoint and a real local HTTP server."""

from __future__ import annotations

import importlib
import json
import socket
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lionagi import iModel
from lionagi.service.connections.provider_catalog import compose_provider_catalog
from lionagi.service.resilience import APIClientError
from lionhub.providers.manifest import get_provider_manifest

CANARY = "test-context-key-'\\canary"


@pytest.fixture
def upstream():
    requests = []
    reply = {"status": 200, "body": {"results": [], "query": "test"}, "headers": {}}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            requests.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "payload": json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                }
            )
            body = reply["body"]
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(reply["status"])
            for key, value in reply["headers"].items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", reply, requests
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def endpoint(url, **kwargs):
    module = importlib.import_module("lionhub.providers.context_dev")
    return module.ContextSearchEndpoint(
        base_url=url, api_key=CANARY, allow_local_network=True, max_retries=1, **kwargs
    )


@pytest.mark.asyncio
async def test_native_endpoint_defaults_and_partial_highlights(upstream):
    url, reply, requests = upstream
    result = {
        "url": "https://example.com/source",
        "title": "Source",
        "description": "Snippet",
        "highlights": {"code": "SUCCESS", "highlights": ["Relevant passage"]},
    }
    reply["body"] = {"query": "test", "results": [result]}
    provider = endpoint(url)
    assert await provider.call({"query": "test"}) == reply["body"]
    assert requests == [
        {
            "path": "/v1/web/search",
            "auth": f"Bearer {CANARY}",
            "payload": {
                "query": "test",
                "numResults": 10,
                "highlightsOptions": {"enabled": True, "maxCharacters": 4000},
            },
        }
    ]
    result["highlights"] = {"code": "WEBSITE_ACCESS_ERROR", "highlights": None}
    assert await provider.call({"query": "test"}) == reply["body"]
    result["highlights"] = {"code": "SUCCESS", "highlights": []}
    assert await provider.call({"query": "test"}) == reply["body"]


@pytest.mark.asyncio
async def test_public_imodel_uses_catalog_and_count_alias(upstream):
    url, reply, requests = upstream
    model = iModel(
        provider="context_dev",
        endpoint="search",
        base_url=url,
        api_key=CANARY,
        allow_local_network=True,
        max_retries=1,
    )
    try:
        call = await model.invoke(
            query="test", num_results=1, highlights_options={"enabled": False}
        )
        assert call.response == reply["body"]
        assert requests[0]["payload"] == {
            "query": "test",
            "numResults": 1,
            "highlightsOptions": {"enabled": False, "maxCharacters": 4000},
        }
    finally:
        await model.executor.stop()


def test_catalog_and_key_resolution(monkeypatch):
    catalog = compose_provider_catalog(get_provider_manifest())
    assert catalog.endpoint("context_dev", "search").key == "web/search"
    module = importlib.import_module("lionhub.providers.context_dev")
    monkeypatch.setenv("CONTEXT_DEV_API_KEY", CANARY)
    provider = module.ContextSearchEndpoint()
    assert provider.config._api_key == CANARY
    assert provider.config.full_url == "https://api.context.dev/v1/web/search"
    assert CANARY not in repr(provider.config)
    assert CANARY not in json.dumps(provider.to_dict())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,count", [("", 1), (" ", 1), ("x" * 501, 1), ("test", 0), ("test", 101), ("test", True)]
)
async def test_invalid_input_never_reaches_upstream(upstream, query, count):
    url, _, requests = upstream
    with pytest.raises(ValueError):
        await endpoint(url).call({"query": query, "numResults": count})
    assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 402, 403, 429, 503])
async def test_http_errors_do_not_retain_provider_text_or_credentials(upstream, status):
    url, reply, requests = upstream
    reply.update(
        status=status, body={"error": f"provider echoed {CANARY}"}, headers={"Retry-After": "0"}
    )
    with pytest.raises(APIClientError) as caught:
        await endpoint(url).call({"query": "test"})
    error = caught.value
    assert error.status_code == status
    assert len(requests) == 1
    pending, seen = [error], set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        rendered = repr(current) + str(vars(current)) + "".join(traceback.format_exception(current))
        assert CANARY not in rendered
        assert repr(CANARY)[1:-1] not in rendered
        assert "provider echoed" not in rendered
        pending.extend(x for x in [current.__cause__, current.__context__] if x is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"{bad-json", b"[]", b"", b"x" * (2 * 1024 * 1024 + 1)])
async def test_malformed_and_oversized_responses_fail_closed(upstream, body):
    url, reply, _ = upstream
    reply["body"] = body
    with pytest.raises(APIClientError):
        await endpoint(url).call({"query": "test"})


@pytest.mark.asyncio
async def test_missing_key_fails_before_network(upstream, monkeypatch):
    url, _, requests = upstream
    monkeypatch.delenv("CONTEXT_DEV_API_KEY", raising=False)
    module = importlib.import_module("lionhub.providers.context_dev")
    provider = module.ContextSearchEndpoint(base_url=url, api_key=None, allow_local_network=True)
    with pytest.raises(ValueError, match="CONTEXT_DEV_API_KEY"):
        await provider.call({"query": "test"})
    assert requests == []


@pytest.mark.asyncio
async def test_transport_failure_has_no_request_or_unsafe_cause():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    with pytest.raises(APIClientError) as caught:
        await endpoint(f"http://127.0.0.1:{port}/v1").call({"query": "test"})
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert CANARY not in repr(vars(caught.value))
