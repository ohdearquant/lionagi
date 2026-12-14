# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0027. Check response projections at the actual client boundary."""

import json

import httpx
import pytest

from tests.service.connections.test_http_attempts import _call, _endpoint, _rows, _transport

pytestmark = pytest.mark.asyncio


async def _headers(monkeypatch, items, *, provider="openai", path="chat/completions"):
    _transport(monkeypatch, lambda request: httpx.Response(200, headers=items, json={"ok": True}))
    call = _call(_endpoint(provider, path))
    await call.invoke()
    assert call.response == {"ok": True}
    (row,) = _rows(call)
    assert row["status"] == 200
    return row["response_headers"]


@pytest.mark.parametrize(
    "provider, path, family",
    [
        ("openai", "chat/completions", "openai"),
        ("openai", "responses", "openai"),
        ("anthropic", "messages", "anthropic"),
        ("openai", "embeddings", None),
        ("anthropic", "chat/completions", None),
        ("openrouter", "chat/completions", None),
    ],
)
async def test_only_the_named_provider_and_endpoint_can_project_headers(
    monkeypatch, provider, path, family
):
    retry = {"retry-after": "Sun, 06 Nov 1994 08:49:37 GMT"}
    openai = {"x-request-id": "req.ID_1-2"}
    anthropic = {"request-id": "msg_1"}
    for dimension in ("requests", "tokens", "project-tokens"):
        for field in ("limit", "remaining", "reset"):
            openai[f"x-ratelimit-{field}-{dimension}"] = "250ms" if field == "reset" else "17"
    for dimension in ("requests", "tokens", "input-tokens", "output-tokens"):
        for field in ("limit", "remaining", "reset"):
            anthropic[f"anthropic-ratelimit-{dimension}-{field}"] = (
                "2026-01-01T00:00:01Z" if field == "reset" else "19"
            )
    excluded = {
        "authorization": "response-bearer-marker",
        "cookie": "response-cookie-marker",
        "set-cookie": "response-set-marker",
        "x-api-key": "response-key-marker",
        "api-key": "response-other-marker",
        "x-ratelimit-secret-requests": "response-unknown-marker",
        "anthropic-ratelimit-other-limit": "response-invalid-marker",
    }
    items = [(k.upper(), v) for k, v in (openai | anthropic | retry | excluded).items()]
    observed = await _headers(monkeypatch, items, provider=provider, path=path)
    expected = {"openai": openai | retry, "anthropic": anthropic | retry, None: {}}
    assert observed == expected[family]
    encoded = json.dumps(observed)
    assert not any(name in encoded or marker in encoded for name, marker in excluded.items())


@pytest.mark.parametrize("value", ["1s", "6m0s", "250ms", "1h2m3s4ms"])
async def test_complete_openai_reset_durations(monkeypatch, value):
    reset = {"x-ratelimit-reset-requests": value}
    assert await _headers(monkeypatch, reset) == reset


@pytest.mark.parametrize("value", ["1", "1.5s", "-1s", "1S", "1 s", "1s2s", "1s1m", "1s!"])
async def test_invalid_durations_are_omitted_whole(monkeypatch, value):
    assert await _headers(monkeypatch, {"x-ratelimit-reset-requests": value}) == {}


async def test_duplicate_and_malformed_fields_do_not_hide_valid_siblings(monkeypatch):
    assert await _headers(
        monkeypatch,
        [
            ("X-Request-Id", "a"),
            ("x-request-id", "b"),
            ("X-RateLimit-Limit-Tokens", "-1"),
            ("x-ratelimit-remaining-tokens", "100"),
            ("retry-after", "Wed, 32 Dec 2026 25:99:90 GMT"),
        ],
    ) == {"x-ratelimit-remaining-tokens": "100"}
    assert await _headers(
        monkeypatch,
        [
            ("Request-ID", "ok"),
            ("Anthropic-Ratelimit-Tokens-Reset", "2026-13-40T22:00:00Z"),
            ("Retry-After", "1.75"),
        ],
        provider="anthropic",
        path="messages",
    ) == {"request-id": "ok"}
    assert await _headers(monkeypatch, {"x-request-id": "a" * 128}) == {"x-request-id": "a" * 128}
    for value in ("a" * 129, "", "bad id", "bad:id", "a\tb"):
        assert await _headers(monkeypatch, {"x-request-id": value}) == {}


@pytest.mark.parametrize(
    "field, sent, secret",
    [
        ("x-api-key", "Key42", "Key42"),
        ("api-key", "Key42", "Key42"),
        ("X-Custom-Lab", "Key42", "Key42"),
        ("Authorization", "Bearer Key42", "Key42"),
        ("proxy-authorization", "Basic dTpwQXNz", "dTpwQXNz"),
        ("proxy-authorization", "Basic dTpwQXNz", "pAss"),
        ("cookie", 'first=abc; sid="Key42"; last=xyz', "Key42"),
        ("cookie", 'sid="z"; sid=other', "z"),
    ],
)
@pytest.mark.parametrize("whole", [True, False])
async def test_each_send_excludes_its_own_header_credentials(
    monkeypatch, field, sent, secret, whole
):
    echoed = secret if whole else f"pre{secret}post"
    seen = []

    def handler(request):
        seen.append(request.headers[field])
        return httpx.Response(200, headers={"x-request-id": echoed, "retry-after": "9"}, json={})

    _transport(monkeypatch, handler)
    endpoint = _endpoint()
    first = _call(endpoint, headers={field: sent})
    await first.invoke()
    replacement = {
        "Authorization": "Bearer Other42",
        "proxy-authorization": "Basic Zm9vOmJhcg==",
        "cookie": "sid=other",
    }.get(field, "Other42")
    second = _call(endpoint, headers={field: replacement})
    await second.invoke()
    assert seen == [sent, replacement]
    assert _rows(first)[0]["response_headers"] == {"retry-after": "9"}
    assert _rows(second)[0]["response_headers"] == {"retry-after": "9", "x-request-id": echoed}


@pytest.mark.parametrize("where", ["params", "encoded", "user", "password", "path", "body"])
async def test_url_and_request_body_credentials(monkeypatch, where):
    endpoint = _endpoint()
    options = {}
    if where == "params":
        options["params"] = [("api_key", "one"), ("api_key", "Key42"), ("api_key", "two")]
    if where in {"user", "password", "path"}:
        site = {
            "user": "Key42:other@wire.invalid",
            "password": "other:Key42@wire.invalid",
            "path": "wire.invalid/Key42",
        }[where]
        endpoint.config.base_url = f"https://{site}/v1"
    call = _call(endpoint, call_kwargs=options)
    if where == "body":
        call.payload["nested"] = [{"api_key": ["one", "Key42", "two"]}]
    seen = []

    def handler(request):
        if where == "encoded":
            request.url = request.url.copy_with(query=b"api_key=%4Bey42")
        seen.append(request)
        return httpx.Response(
            200, headers={"x-request-id": "preKey42post", "retry-after": "9"}, json={}
        )

    _transport(monkeypatch, handler)
    await call.invoke()
    (request,) = seen
    if where == "params":
        assert request.url.params.get_list("api_key") == ["one", "Key42", "two"]
    elif where == "encoded":
        assert request.url.params["api_key"] == "Key42"
    elif where == "body":
        assert json.loads(request.content)["nested"][0]["api_key"][1] == "Key42"
    else:
        assert "Key42" in str(request.url)
    assert _rows(call)[0]["response_headers"] == {"retry-after": "9"}


async def test_inspect_final_client_request_including_repeated_fields(monkeypatch):
    async def inject(request):
        request.headers.update([("X-Private", "Key42"), ("x-private", "other")])

    def handler(request):
        assert request.headers.get_list("x-private") == ["Key42", "other"]
        return httpx.Response(
            200, headers={"x-request-id": "preKey42post", "retry-after": "9"}, json={}
        )

    def client(self, **kwargs):
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
            event_hooks={"request": [inject]},
        )

    endpoint = _endpoint()
    monkeypatch.setattr(type(endpoint), "_create_http_session", client)
    monkeypatch.setattr(type(endpoint), "_assert_ssrf_safe_url", lambda self: None)
    call = _call(endpoint)
    await call.invoke()
    assert call.response == {}
    assert _rows(call)[0]["response_headers"] == {"retry-after": "9"}


async def test_uninspectable_sent_request_keeps_status_but_no_fields(monkeypatch):
    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def request(self, **kwargs):
            return httpx.Response(200, headers={"retry-after": "9"}, json={"ok": True})

    endpoint = _endpoint()
    monkeypatch.setattr(type(endpoint), "_create_http_session", lambda *a, **kw: Client())
    monkeypatch.setattr(type(endpoint), "_assert_ssrf_safe_url", lambda self: None)
    call = _call(endpoint)
    await call.invoke()
    assert call.response == {"ok": True}
    (row,) = _rows(call)
    assert row["status"] == 200
    assert row["response_headers"] == {}


@pytest.mark.parametrize("name", ["Bad-Name", "9bad", "Error\u00e9", "X" * 65, "Y" * 64])
async def test_only_short_ascii_exception_class_names(monkeypatch, name):
    failure = type(name, (httpx.ReadError,), {})

    def handler(request):
        raise failure("never-echo-detail", request=request)

    _transport(monkeypatch, handler)
    call = _call(_endpoint())
    with pytest.raises(failure):
        await call._core_invoke()
    (row,) = _rows(call)
    assert row == {
        "exception": name if name == "Y" * 64 else None,
        "status": None,
        "delay_ms": None,
        "response_headers": {},
    }


@pytest.mark.parametrize(
    "body, expected",
    [
        (b'{"model":"z"}', {"retry-after": "9"}),
        (b'{"unknown":"\\u007a","unknown":"other"}', {"retry-after": "9"}),
        (b'{"unknown":["z"]}', {"retry-after": "9"}),
        (b'{"unknown":9}', {"x-request-id": "prezpost"}),
        (b'{"model":"Z"}', {"x-request-id": "prezpost", "retry-after": "9"}),
        (b'{"model":', {}),
    ],
)
async def test_even_one_nonsecret_json_value_can_hide_a_safe_header(monkeypatch, body, expected):
    # A client can give an arbitrary field a credential. Even accidental
    # collisions hide a value regardless of the field name.
    def handler(request):
        assert request.content == body
        return httpx.Response(
            200, headers={"x-request-id": "prezpost", "retry-after": "9"}, json={"ok": True}
        )

    _transport(monkeypatch, handler)
    call = _call(
        _endpoint(),
        headers={"Content-Type": "application/json"},
        call_kwargs={"request_body_factory": lambda: {"content": body}},
    )
    await call.invoke()
    assert call.response == {"ok": True}
    assert _rows(call)[0]["response_headers"] == expected


@pytest.mark.parametrize(
    "sent",
    [
        "token=Key42",
        'token="Key42"',
        "token:'Key42'",
        "one,Key42;other",
        "one Key42\tother",
        'label="one:Key42 two"',
    ],
)
async def test_compound_sent_header_hides_matching_response_value(monkeypatch, sent):
    def handler(request):
        assert request.headers["x-custom-lab"] == sent
        return httpx.Response(
            200, headers={"x-request-id": "preKey42post", "retry-after": "9"}, json={}
        )

    _transport(monkeypatch, handler)
    call = _call(_endpoint(), headers={"X-Custom-Lab": sent})
    await call.invoke()
    assert call.response == {}
    assert _rows(call)[0]["response_headers"] == {"retry-after": "9"}


async def test_json_member_name_hides_matching_response_value(monkeypatch):
    def handler(request):
        assert json.loads(request.content)["nested"] == [{"Key42": "ordinary"}]
        return httpx.Response(
            200, headers={"x-request-id": "preKey42post", "retry-after": "9"}, json={}
        )

    _transport(monkeypatch, handler)
    call = _call(_endpoint())
    call.payload["nested"] = [{"Key42": "ordinary"}]
    await call.invoke()
    assert call.response == {}
    assert _rows(call)[0]["response_headers"] == {"retry-after": "9"}


@pytest.mark.parametrize("sent", ['token="unfinished', r'token="a\"b"', "token=ordinary"])
async def test_unreadable_components_hide_all_fields_but_unrelated_values_survive(
    monkeypatch, sent
):
    selected = {"x-request-id": "req_safe", "retry-after": "9"}
    _transport(monkeypatch, lambda request: httpx.Response(200, headers=selected, json={}))
    call = _call(_endpoint(), headers={"X-Custom-Lab": sent})
    await call.invoke()
    assert call.response == {}
    assert _rows(call)[0]["response_headers"] == (selected if sent == "token=ordinary" else {})


async def test_short_request_components_can_also_hide_unrelated_rate_values(monkeypatch):
    body = b'{"model":"test"}'
    sent = {
        "Content-Type": "application/json; charset=utf-8",
        "user-agent": "ExampleSDK/1.8.0 build:17 (linux)",
        "content-length": str(len(body)),
    }
    kept = {
        "x-request-id": "req_91",
        "retry-after": "2",
        "x-ratelimit-limit-requests": "10000",
        "x-ratelimit-reset-tokens": "250ms",
    }
    hidden = {
        "x-ratelimit-limit-tokens": "16000",  # content length 16
        "x-ratelimit-remaining-requests": "9172",  # build number 17
        "x-ratelimit-reset-requests": "17s",
    }

    def handler(request):
        assert request.content == body and len(body) == 16
        assert {key: request.headers[key] for key in sent} == sent
        return httpx.Response(200, headers=kept | hidden, json={})

    _transport(monkeypatch, handler)
    call = _call(
        _endpoint(),
        headers=sent,
        call_kwargs={"request_body_factory": lambda: {"content": body}},
    )
    await call.invoke()
    assert call.response == {}
    assert _rows(call)[0]["response_headers"] == kept
