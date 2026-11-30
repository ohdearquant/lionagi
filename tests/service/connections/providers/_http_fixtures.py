# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""In-memory HTTP transport for provider endpoint wire-format tests."""

import httpx
import pytest

from lionagi.service.connections.endpoint import Endpoint


@pytest.fixture
def run_server(monkeypatch):
    async def _run(handler):
        def transport_handler(request):
            return handler(request)

        def create_client(self, *args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(transport_handler))

        monkeypatch.setattr(Endpoint, "_create_http_session", create_client)
        monkeypatch.setattr(Endpoint, "_assert_ssrf_safe_url", lambda self: None)
        return object()

    return _run
