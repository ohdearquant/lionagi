"""The headers a program gives to go with every request to a model (ADR-0158 D6)."""

import base64
import json
import urllib.parse

import httpx
import pytest

from lionagi.backends._call import BackendError
from lionagi.backends.credentials import Key
from tests.wire import answer_with

from .test_another_server import MADE, THERE, ask, make
from .test_conformance import BACKENDS

VALUE = "Bearer not+a/real=word-3f9a77c1"
WORD = VALUE.partition(" ")[2]
KEYS = {"anthropic": "X-Api-Key", "gemini": "x-goog-api-key"}


@pytest.fixture
def backend(name, monkeypatch):
    (row,) = (b for b in BACKENDS if b.name == name)
    monkeypatch.setenv(row.env, row.key)
    return row


@pytest.mark.parametrize("name", MADE)
def test_the_headers_go_with_every_request_beside_the_backends_own(monkeypatch, backend, name):
    sent = []

    def answer(request):
        sent.append(request.headers)
        if len(sent) == 1:
            return httpx.Response(503, text="busy", headers={"retry-after": "0"})
        return httpx.Response(200, json=backend.answer("fine", 40))

    answer_with(monkeypatch, answer)
    given = {"X-Gateway-Auth": VALUE, "X-Trace": "7"}
    model = make(name, headers=given, retries=1)
    given["X-Trace"] = "8"  # the model keeps what it was given
    assert ask(model) == "fine" and len(sent) == 2
    for headers in sent:
        assert headers["x-gateway-auth"] == VALUE and headers["x-trace"] == "7"
        assert headers["content-type"] == "application/json"
        assert backend.key in headers[KEYS.get(name, "Authorization")]
    assert WORD not in repr(model) and WORD not in json.dumps(model.calls)


def test_the_name_openrouter_is_told_is_the_programs_to_give(monkeypatch):
    def titles(**given):
        sent = []

        def answer(request):
            sent.append(request.headers)
            return httpx.Response(200, json={"choices": [{"message": {"content": "fine"}}]})

        answer_with(monkeypatch, answer)
        ask(make("openrouter", credentials=lambda: Key("a.made.up.key"), retries=0, **given))
        return sent[0].get_list("x-title"), sent[0].get_list("http-referer")

    own = (["lionagi"], ["https://github.com/ohdearquant/lionagi"])
    assert titles() == own
    assert titles(headers={"x-title": "mine"}) == (["mine"], own[1])


@pytest.mark.parametrize("name", MADE)
def test_a_header_the_backend_writes_itself_is_refused(monkeypatch, backend, name):
    theirs = KEYS.get(name, "Authorization")
    for header in ("content-type", "Host", *(["Anthropic-Version"] * (name == "anthropic"))):
        with pytest.raises(ValueError, match=f"writes the header '{header}' itself"):
            make(name, headers={header: "x"})
    with pytest.raises(ValueError, match="give the key, or the header and no key") as refused:
        make(name, headers={theirs.upper(): VALUE})
    assert WORD not in str(refused.value)

    sent = []

    def answer(request):
        sent.append(request.headers)
        return httpx.Response(200, json=backend.answer("fine", 40))

    answer_with(monkeypatch, answer)
    alone = make(name, credentials=None, headers={theirs: VALUE})
    assert ask(alone) == "fine" and sent[0].get_list(theirs) == [VALUE]


@pytest.mark.parametrize(
    ("headers", "error"),
    [
        ({"X-A": "two\nlines.made.up"}, ValueError),
        ({"X-A": " made.up"}, ValueError),
        ({"X-A": ""}, ValueError),
        ({"X-A": None}, ValueError),
        ({"X-A": b"made.up"}, ValueError),
        ({"X A": "made.up"}, ValueError),
        ([("X-A", "made.up")], TypeError),
        ("X-A: made.up", TypeError),
    ],
)
def test_a_header_that_cannot_be_sent_is_refused_without_its_value(headers, error):
    with pytest.raises(error) as refused:
        make("openrouter", headers=headers)
    assert "made.up" not in str(refused.value)


def echoes(text):
    return [
        text,
        urllib.parse.quote(text, safe=""),
        base64.b64encode(text.encode()).decode(),
        text.encode().hex(),
    ]


@pytest.mark.parametrize("name", MADE)
@pytest.mark.parametrize("status", [401, 200])
def test_no_error_shows_a_value_a_server_repeats(monkeypatch, backend, name, status):
    told = ", ".join(echoes(VALUE) + echoes(WORD))
    body = {"error": {"code": 401, "message": f"refused {told}"}}
    if (
        name == "gemini" and status == 200
    ):  # its errors come with a status, and this one is a finish
        body = backend.answer("half", 40)
        body["candidates"][0] |= {"finishReason": "OTHER", "finishMessage": f"refused {told}"}
    answer_with(
        monkeypatch,
        lambda _: httpx.Response(status, json=body, headers={"request-id": f"r-{WORD}"}),
    )
    model = make(name, headers={"X-Gateway-Auth": VALUE}, retries=0)
    with pytest.raises(BackendError, match="refused") as refused:
        ask(model)
    shown = f"{refused.value} {refused.value.headers} {json.dumps(model.calls[-1]['error'])}"
    shown += str({k: v for k, v in model.calls[-1].items() if k not in ("message", "error")})
    assert "[header]" in shown
    for echo in echoes(VALUE) + echoes(WORD):
        assert echo not in shown


@pytest.mark.parametrize(
    "value",
    [
        f"token={WORD}; scope=read",
        f"session={WORD}",
        f'Digest username="blue", response="{WORD}", nc=1',
        f"Signed by=blue,signature={WORD}, at=1",
        f"Bearer {WORD}; scope=read",
        f"Bearer {WORD}, scope=read",
        f"Bearer {WORD} scope=read",
        f'Token "{WORD}"; v=1',
        f"{WORD}; v=1",
        f"Basic blue, Bearer {WORD}, v=1",
    ],
)
def test_no_error_shows_a_credential_that_is_one_part_of_a_value(monkeypatch, value):
    answer_with(
        monkeypatch, lambda _: httpx.Response(401, text="refused " + ", ".join(echoes(WORD)))
    )
    with pytest.raises(BackendError, match="refused") as refused:
        ask(make("openrouter", credentials=None, headers={"X-Gateway-Auth": value}, retries=0))
    assert str(refused.value) == f"HTTP 401: refused {', '.join(['[header]'] * 4)}"


def test_a_value_in_quotes_is_one_with_the_spaces_in_it(monkeypatch):
    given = {"credentials": None, "headers": {"X-Gateway-Auth": 'token="made up"; scope=read'}}
    given["headers"]["X-Other"] = 'Digest user="blue", word="made up by hand"'
    assert refusal(monkeypatch, "refused made up by hand, blue", **given) == (
        "HTTP 401: refused [header], blue"
    )


def refusal(monkeypatch, text, status=401, **settings):
    answer_with(monkeypatch, lambda _: httpx.Response(status, text=text))
    model = make("openrouter", retries=0, **settings)
    with pytest.raises(BackendError, match="refused") as refused:
        ask(model)
    assert model.calls[-1]["error"] == str(refused.value)
    return str(refused.value)


SPLIT = "made/up&by+hand-5c1d90"


@pytest.mark.parametrize(
    "written",
    [
        SPLIT.upper(),
        SPLIT.replace("&", r"\u0026").replace("+", r"\u002B"),
        SPLIT.replace("/", r"\/"),
        SPLIT.replace("/", "%2f").replace("&", "%26"),
        SPLIT.encode().hex().upper(),
    ],
)
def test_a_value_is_found_in_any_case_and_where_a_text_escapes_it(monkeypatch, written):
    given = {"credentials": None, "headers": {"X-Gateway-Auth": SPLIT}}
    assert refusal(monkeypatch, f"refused {written}, twice {written}.", **given) == (
        "HTTP 401: refused [header], twice [header]."
    )


def test_a_value_with_an_escape_of_its_own_is_found_where_a_text_escapes_it(monkeypatch):
    value = 'made"up%41by\\hand'
    given = {"credentials": None, "headers": {"X-Gateway-Auth": value}}
    told = f"{value} {json.dumps(value)} {urllib.parse.quote(value)}"
    assert refusal(monkeypatch, f"refused {told}", **given) == (
        'HTTP 401: refused [header] "[header]" [header]'
    )


def test_a_value_that_shares_characters_with_the_key_shows_no_more_of_either(monkeypatch):
    key = "a.made.up.key.5c1d90b7"
    given = {"credentials": lambda: Key(key)}
    run = {**given, "headers": {"X-Part": key[7:15]}}
    assert refusal(monkeypatch, f"refused {key}", **run) == "HTTP 401: refused [key]"
    whole = f"blue-{key}-green"
    around = {**given, "headers": {"X-Whole": whole}}
    assert refusal(monkeypatch, f"refused {whole}", **around) == "HTTP 401: refused [header]"
    body = json.dumps({"error": {"code": 401, "message": f"refused {whole} {key}"}})
    assert refusal(monkeypatch, body, 200, **around) == "error 401: refused [header] [key]"


@pytest.mark.parametrize("name", MADE)
def test_what_is_kept_of_an_answer_holds_no_value_and_the_answer_is_whole(
    monkeypatch, backend, name
):
    body = backend.answer(f"It is {WORD}.", 40)
    for told in ("id", "responseId", "model", "modelVersion"):
        body[told] = f"r-{WORD}"
    answer_with(monkeypatch, lambda _: httpx.Response(200, json=body))
    model = make(name, headers={"X-Gateway-Auth": VALUE})
    assert ask(model) == f"It is {WORD}."
    (call,) = model.calls
    assert "r-[header]" in call.values() and WORD not in json.dumps(call)
    assert call["usage"]["output_tokens"] and call["usage_complete"]


def test_a_value_that_is_a_name_of_the_providers_own_changes_no_bill(monkeypatch):
    body = {
        "choices": [{"message": {"content": "fine"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 2},
    }
    answer_with(monkeypatch, lambda _: httpx.Response(200, json=body))
    model = make("openrouter", credentials=None, headers={"X-Count": "prompt_tokens"}, url=THERE)
    assert ask(model) == "fine"
    assert model.calls[-1]["usage"]["prompt_tokens"] == 40


def test_a_short_value_is_left_where_it_stands_and_an_answer_is_not_touched(monkeypatch):
    given = {"X-Attempt": "1", "X-Title": "the weather of today"}
    made = {"credentials": None, "headers": given, "retries": 0}
    answer_with(monkeypatch, lambda _: httpx.Response(401, text="attempt 1 of 1"))
    with pytest.raises(BackendError, match="HTTP 401: attempt 1 of 1"):
        ask(make("openrouter", **made, url="https://gateway.example/v1/chat/completions"))
    body = {"choices": [{"message": {"content": "This is the weather of today."}}]}
    answer_with(monkeypatch, lambda _: httpx.Response(200, json=body))
    model = make("openrouter", **made, url="https://gateway.example/v1/chat/completions")
    assert ask(model) == "This is the weather of today."
