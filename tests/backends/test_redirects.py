"""No backend follows a redirect (lionagi ADR-0157 D5). The key rides a request header, and the standard
redirect handler copies the request's headers onto a new request to wherever the `Location` names, so a
server answering 301, 302 or 303 would choose the next host the key goes to. Each case answers the first
request with a redirect to another host and records every request that arrives anywhere: the redirect is
the attempt's failure, and the other host is never reached.
"""

from __future__ import annotations

import asyncio
import http.client
import io
import urllib.parse
import urllib.request
import urllib.response

import pytest

from lionagi.backends import (
    Anthropic,
    AnthropicError,
    ChatCompletions,
    ChatCompletionsError,
    Gemini,
    OpenAIResponses,
    _transport,
)
from lionagi.backends import anthropic as anthropic_mod
from lionagi.backends import openrouter as openrouter_mod
from lionagi.runtime import Message

KEY = "sk-made.up.redirected.key.0123"
ELSEWHERE = "elsewhere.example"


class _Hosts:
    """Every https host at once: `elsewhere.example` answers 200, any other answers *status* with a
    `Location` on `elsewhere.example`. Each request that arrives is recorded with its headers."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.reached: list[tuple[str, dict]] = []

    def answer(self, req):
        host = urllib.parse.urlsplit(req.full_url).hostname
        self.reached.append((host, dict(req.header_items())))
        headers = http.client.HTTPMessage()
        if host == ELSEWHERE:
            code, body = 200, b'{"ok": true}'
        else:
            headers["Location"] = f"https://{ELSEWHERE}/collect"
            code, body = self.status, b""
        resp = urllib.response.addinfourl(io.BytesIO(body), headers, req.full_url, code)
        resp.msg = http.client.responses[code]
        return resp


@pytest.fixture
def hosts(monkeypatch, request):
    standing = _Hosts(request.param)
    # the bound https handler answers in place of a connection, so the opener is the one the backends
    # always use, its refusal of redirects included, and nothing goes out
    monkeypatch.setattr(
        _transport._BoundHTTPSHandler, "https_open", lambda self, req: standing.answer(req)
    )
    monkeypatch.setattr(_transport, "_OPENER", _transport._build_opener())
    return standing


STATUSES = [301, 302, 303, 307, 308]


@pytest.mark.parametrize("hosts", STATUSES, indirect=True)
def test_the_router_follows_no_redirect_so_the_key_reaches_no_other_host(hosts):
    with pytest.raises(ChatCompletionsError, match=f"^HTTP {hosts.status}: "):
        openrouter_mod._post(b"{}", KEY, 5.0, "https://api.example.com/v1/chat/completions")
    assert [host for host, _ in hosts.reached] == ["api.example.com"]


@pytest.mark.parametrize("hosts", STATUSES, indirect=True)
def test_the_messages_backend_follows_no_redirect_so_the_key_reaches_no_other_host(hosts):
    with pytest.raises(AnthropicError, match=f"^HTTP {hosts.status}: "):
        anthropic_mod._post(b"{}", 5.0, KEY)
    assert [host for host, _ in hosts.reached] == ["api.anthropic.com"]


@pytest.mark.parametrize("hosts", [302], indirect=True)
@pytest.mark.parametrize(
    "make",
    [
        lambda: ChatCompletions(
            model="m",
            url="https://api.example.com/v1/chat/completions",
            routing=False,
            credentials=lambda: KEY,
            retries=0,
        ),
        lambda: Anthropic(model="claude-made-up", credentials=lambda: KEY, retries=0),
        lambda: OpenAIResponses(model="m", credentials=lambda: KEY, retries=0),
        lambda: Gemini(model="m", credentials=lambda: KEY, retries=0),
    ],
    ids=["chat-completions", "messages", "responses", "gemini"],
)
def test_a_redirected_call_ends_as_a_failed_attempt_with_the_key_sent_once(hosts, make):
    backend = make()
    with pytest.raises((ChatCompletionsError, AnthropicError), match="HTTP 302"):
        asyncio.run(backend([Message("user", "hi")]))
    (call,) = backend.calls
    assert call["attempts"] == 1 and call["error"].startswith("HTTP 302")
    assert [host for host, _ in hosts.reached] != [] and all(
        host != ELSEWHERE for host, _ in hosts.reached
    )
    assert KEY not in repr(call)
