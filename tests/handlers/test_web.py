"""The web tools: each provider's adapter against a recorded response (no network in a default run), the
failures a provider can answer with, the page reader's refusals, where its requests go, and the two
commands driven through a real Actor. One live test per provider runs only when its variable is set."""

import asyncio
import gzip
import importlib
import inspect
import ipaddress
import json
import os
import re
import socket
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from lionagi.handlers.web import (
    Brave,
    Exa,
    Firecrawl,
    Hit,
    Jina,
    Perplexity,
    SearXNG,
    Tavily,
    WebError,
    WebFetch,
    WebSearch,
    web,
)
from lionagi.ln._ssrf import _carried_v4, judged
from lionagi.runtime import Actor, InMemoryRunStore, Kind, Profile, RunRequest
from lionagi.runtime.actor import DEFAULT_HANDLERS
from lionagi.runtime.spec import render_guidance
from tests.wire import CutBody, served

w = importlib.import_module("lionagi.handlers.web")  # the module, beside its function `web`


def scripted(*turns: str):
    it = iter(turns)

    async def backend(messages) -> str:
        return next(it)

    return backend


KEY = "k-SECRET-123"
ADDRESS = "93.184.216.34"
PUBLIC = [(2, 1, 6, "", (ADDRESS, 443))]


def Resp(body: bytes | str, ctype: str | None = "application/json") -> httpx.Response:
    return httpx.Response(
        200,
        content=body.encode() if isinstance(body, str) else body,
        headers={"Content-Type": ctype} if ctype else {},
    )


class Counted(httpx.AsyncByteStream):
    """A body sent ten bytes at a time, which knows how much of it was read."""

    def __init__(self, body: bytes):
        self.body, self.read = body, 0

    async def __aiter__(self):
        for i in range(0, len(self.body), 10):
            self.read = i + 10
            yield self.body[i : i + 10]


class Wire:
    """What was sent, and what answers it, in order: a response, or what the connection raises."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answers: list = []


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for name in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def wire(monkeypatch):
    wire = Wire()

    async def answer(self, request):
        wire.requests.append(request)
        answer = wire.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    return wire


def resolving(monkeypatch, *addresses: str) -> list[str]:
    """Every name has these addresses. Gives the names asked for."""
    asked = []

    def answer(host, port, *a, **k):
        asked.append(host)
        return [(0, 1, 6, "", (address, port)) for address in addresses]

    monkeypatch.setattr(socket, "getaddrinfo", answer)
    return asked


@pytest.fixture
def public_dns(monkeypatch):
    return resolving(monkeypatch, ADDRESS)


def headers(req: httpx.Request) -> dict[str, str]:
    """The headers the adapter set, without the ones every request of the client has."""
    every = {"host", "user-agent", "accept-encoding", "connection", "content-length"}
    return {
        k: v.replace(KEY, "<key>") for k, v in req.headers.items() if k not in every and v != "*/*"
    }


def query(req: httpx.Request) -> dict[str, str]:
    return dict(req.url.params)


def run(coro):
    return asyncio.run(coro)


def fetch(*args, **kw) -> str:
    return run(w._fetch(*args, **kw))


def http_error(code: int, body: str = "") -> httpx.Response:
    return httpx.Response(code, text=body)


# --- recorded responses ----------------------------------------------------------------------------

SEARXNG_BODY = {
    "query": "asyncio taskgroup",
    "number_of_results": 0,
    "results": [
        {
            "title": "TaskGroup",
            "url": "https://docs.python.org/3/library/asyncio-task.html",
            "content": "A context manager that holds a group of tasks.",
            "publishedDate": "2024-05-01T00:00:00",
            "engine": "duckduckgo",
        },
        {"title": "No snippet", "url": "https://example.org/a", "publishedDate": None},
        {"title": "Dropped: no url", "content": "x"},
        {"title": "Third", "url": "https://example.org/b", "content": "third"},
    ],
    "answers": [],
    "suggestions": [],
}
BRAVE_BODY = {
    "type": "search",
    "query": {"original": "asyncio taskgroup", "more_results_available": True},
    "web": {
        "type": "search",
        "results": [
            {
                "title": "asyncio.TaskGroup",
                "url": "https://docs.python.org/3/library/asyncio-task.html",
                "description": "Run tasks in a group.",
                "page_age": "2024-05-01T00:00:00",
                "age": "2 years ago",
            },
            {
                "title": "Older",
                "url": "https://example.org/old",
                "description": "d",
                "age": "3 weeks ago",
            },
        ],
    },
}
TAVILY_BODY = {
    "query": "asyncio taskgroup",
    "results": [
        {
            "title": "TaskGroup",
            "url": "https://docs.python.org/3/library/asyncio-task.html",
            "content": "A context manager that holds a group of tasks.",
            "published_date": "Wed, 01 May 2024 00:00:00 GMT",
            "score": 0.91,
        },
        {
            "title": "Other",
            "url": "https://example.org/o",
            "content": "o",
            "published_date": None,
            "score": 0.5,
        },
    ],
    "response_time": 0.8,
}
JINA_BODY = {
    "code": 200,
    "status": 20000,
    "data": [
        {
            "title": "TaskGroup",
            "url": "https://docs.python.org/3/library/asyncio-task.html",
            "description": "A context manager that holds a group of tasks.",
            "publishedTime": "2024-05-01",
            "content": "# TaskGroup\n" + "long page text " * 200,
            "usage": {"tokens": 1000},
        },
        {
            "title": "Only content",
            "url": "https://example.org/c",
            "content": "c" * 3000,
            "date": "2024-06-01",
        },
        {"title": "Third", "url": "https://example.org/d", "description": "third"},
    ],
}
EXA_BODY = {
    "requestId": "r-1",
    "results": [
        {
            "title": "TaskGroup",
            "url": "https://docs.python.org/3/library/asyncio-task.html",
            "publishedDate": "2024-05-01T00:00:00.000Z",
            "highlights": ["A context manager", "that holds a group of tasks."],
            "text": "long page text",
        },
        {"title": "Text only", "url": "https://example.org/t", "text": "page text"},
        {
            "title": "Summary only",
            "url": "https://example.org/s",
            "summary": "a summary",
            "highlights": [],
        },
    ],
}
FIRECRAWL_BODY = {
    "success": True,
    "data": {
        "web": [
            {
                "title": "TaskGroup",
                "description": "A context manager that holds a group of tasks.",
                "url": "https://docs.python.org/3/library/asyncio-task.html",
                "position": 1,
            },
            {"title": "Other", "description": "o", "url": "https://example.org/o"},
        ]
    },
    "creditsUsed": 2,
}
PERPLEXITY_BODY = {
    "id": "r-2",
    "results": [
        {
            "title": "TaskGroup",
            "url": "https://docs.python.org/3/library/asyncio-task.html",
            "snippet": "A context manager that holds a group of tasks.",
            "date": "2024-05-01",
            "last_updated": "2026-11-19",
        },
        {
            "title": "Undated",
            "url": "https://example.org/u",
            "snippet": "u",
            "last_updated": "2026-11-18",
        },
    ],
}
DOCS = "https://docs.python.org/3/library/asyncio-task.html"

PROVIDERS = [
    pytest.param(lambda: SearXNG("https://searx.example/"), SEARXNG_BODY, id="searxng"),
    pytest.param(lambda: Brave(KEY), BRAVE_BODY, id="brave"),
    pytest.param(lambda: Tavily(KEY), TAVILY_BODY, id="tavily"),
    pytest.param(lambda: Jina(KEY), JINA_BODY, id="jina"),
    pytest.param(lambda: Exa(KEY), EXA_BODY, id="exa"),
    pytest.param(lambda: Firecrawl(KEY), FIRECRAWL_BODY, id="firecrawl"),
    pytest.param(lambda: Perplexity(KEY), PERPLEXITY_BODY, id="perplexity"),
]


def shaped(name: str, rows) -> dict:
    """An answer carrying `rows` where `name`'s reference puts its result list. One body serves every
    provider but Firecrawl, whose `data` is an object holding the list, not the list."""
    if name == "firecrawl":
        return {"success": True, "data": {"web": rows}}
    return {"results": rows, "web": {"results": rows}, "data": rows}


# --- SearXNG ---------------------------------------------------------------------------------------


def test_searxng_builds_its_request_and_parses_its_hits(wire):
    wire.answers = [Resp(json.dumps(SEARXNG_BODY))]
    hits = run(
        SearXNG("https://searx.example/").search(
            WebSearch(query="asyncio taskgroup", count=2, recency="year")
        )
    )
    (req,) = wire.requests
    assert req.method == "GET"
    assert str(req.url).startswith("https://searx.example/search?")
    assert query(req) == {"q": "asyncio taskgroup", "format": "json", "time_range": "year"}
    assert headers(req) == {"accept": "application/json"}
    assert hits == [
        Hit(
            title="TaskGroup",
            url=DOCS,
            snippet="A context manager that holds a group of tasks.",
            published="2024-05-01T00:00:00",
        ),
        Hit(title="No snippet", url="https://example.org/a", snippet=""),
    ]  # trimmed to count; the entry with no url is dropped


def test_searxng_has_no_week_and_no_site_and_says_so(wire):
    p = SearXNG("https://searx.example")
    with pytest.raises(WebError, match="does not support recency"):
        run(p.search(WebSearch(query="x", recency="week")))
    with pytest.raises(WebError, match="does not support site"):
        run(p.search(WebSearch(query="x", site="docs.python.org")))
    assert wire.requests == []
    assert query(p.request(WebSearch(query="x", recency="day")))["time_range"] == "day"
    assert "time_range" not in query(p.request(WebSearch(query="x")))


def test_searxng_refuses_a_url_that_is_not_an_instance():
    with pytest.raises(WebError, match="not an http or https instance URL"):
        SearXNG("searx.example")
    with pytest.raises(WebError, match="the instance address is not a URL") as refused:
        SearXNG("https://user:hushed/1@searx.example")
    assert "hushed" not in str(refused.value)


@pytest.mark.parametrize(
    "url", ["https://user:secret-pw@searx.example", "https://user@searx.example"]
)
def test_searxng_refuses_an_instance_url_with_a_user_or_a_password_and_never_repeats_it(url):
    with pytest.raises(WebError, match="with a user or a password in it is refused") as refused:
        SearXNG(url)
    assert "secret-pw" not in str(refused.value) and "searx.example" not in str(refused.value)


def test_searxng_whose_json_is_off_answers_403(wire):
    wire.answers = [http_error(403)]
    with pytest.raises(
        WebError, match=r"searxng: HTTP 403, the credentials or the instance's settings"
    ):
        run(SearXNG("https://searx.example").search(WebSearch(query="x")))


# --- Brave -----------------------------------------------------------------------------------------


def test_brave_builds_its_request_and_parses_its_hits(wire):
    wire.answers = [Resp(json.dumps(BRAVE_BODY))]
    hits = run(
        Brave(KEY).search(
            WebSearch(query="asyncio taskgroup", count=7, site="docs.python.org", recency="month")
        )
    )
    (req,) = wire.requests
    assert req.method == "GET"
    assert str(req.url).startswith("https://api.search.brave.com/res/v1/web/search?")
    assert query(req) == {
        "q": "site:docs.python.org asyncio taskgroup",
        "count": "7",
        "freshness": "pm",
    }
    assert headers(req) == {"accept": "application/json", "x-subscription-token": "<key>"}
    assert hits == [
        Hit(
            title="asyncio.TaskGroup",
            url=DOCS,
            snippet="Run tasks in a group.",
            published="2024-05-01T00:00:00",
        ),
        Hit(title="Older", url="https://example.org/old", snippet="d", published="3 weeks ago"),
    ]


@pytest.mark.parametrize(
    ("recency", "freshness"), [("day", "pd"), ("week", "pw"), ("month", "pm"), ("year", "py")]
)
def test_brave_maps_each_recency(recency, freshness):
    assert (
        query(Brave(KEY).request(WebSearch(query="x", recency=recency)))["freshness"] == freshness
    )
    assert "freshness" not in query(Brave(KEY).request(WebSearch(query="x")))
    assert query(Brave(KEY).request(WebSearch(query="x")))["q"] == "x"


def test_brave_with_no_web_section_has_no_hits(wire):
    wire.answers = [Resp(json.dumps({"type": "search", "query": {"original": "x"}}))]
    assert run(Brave(KEY).search(WebSearch(query="x"))) == []


# --- Tavily ----------------------------------------------------------------------------------------


def test_tavily_builds_its_request_and_parses_its_hits(wire):
    wire.answers = [Resp(json.dumps(TAVILY_BODY))]
    hits = run(
        Tavily(KEY).search(
            WebSearch(query="asyncio taskgroup", count=3, site="docs.python.org", recency="week")
        )
    )
    (req,) = wire.requests
    assert req.method == "POST"
    assert str(req.url) == "https://api.tavily.com/search"
    assert headers(req) == {"content-type": "application/json", "authorization": "Bearer <key>"}
    assert json.loads(req.content) == {
        "query": "asyncio taskgroup",
        "max_results": 3,
        "include_published_date": True,
        "include_domains": ["docs.python.org"],
        "time_range": "week",
    }
    assert hits == [
        Hit(
            title="TaskGroup",
            url=DOCS,
            snippet="A context manager that holds a group of tasks.",
            published="Wed, 01 May 2024 00:00:00 GMT",
        ),
        Hit(title="Other", url="https://example.org/o", snippet="o"),
    ]


def test_tavily_sends_only_the_filters_it_was_given():
    body = json.loads(Tavily(KEY).request(WebSearch(query="x")).content)
    assert body == {"query": "x", "max_results": 5, "include_published_date": True}


# --- Jina ------------------------------------------------------------------------------------------


def test_jina_builds_its_request_and_parses_its_hits(wire):
    wire.answers = [Resp(json.dumps(JINA_BODY))]
    hits = run(
        Jina(KEY).search(WebSearch(query="asyncio taskgroup", count=2, site="docs.python.org"))
    )
    (req,) = wire.requests
    assert req.method == "GET"
    assert str(req.url).startswith("https://s.jina.ai/search?")
    assert query(req) == {"q": "asyncio taskgroup", "num": "2", "site": "docs.python.org"}
    assert headers(req) == {"accept": "application/json", "authorization": "Bearer <key>"}
    assert [h.title for h in hits] == ["TaskGroup", "Only content"]  # trimmed to count
    assert (
        hits[0].snippet == "A context manager that holds a group of tasks."
        and hits[0].published == "2024-05-01"
    )
    assert (
        hits[1].snippet == "c" * w.SNIPPET_CHARS + " [cut]"
    )  # page text stands in for a missing description
    assert hits[1].published == "2024-06-01"  # `date` where `publishedTime` is absent


def test_jina_has_no_recency_and_says_so(wire):
    with pytest.raises(WebError, match="jina does not support recency"):
        run(Jina(KEY).search(WebSearch(query="x", recency="day")))
    assert wire.requests == []
    assert "site" not in query(Jina(KEY).request(WebSearch(query="x")))


# --- Exa -------------------------------------------------------------------------------------------


def test_exa_builds_its_request_and_parses_its_hits(wire):
    wire.answers = [Resp(json.dumps(EXA_BODY))]
    hits = run(
        Exa(KEY).search(WebSearch(query="asyncio taskgroup", count=3, site="docs.python.org"))
    )
    (req,) = wire.requests
    assert req.method == "POST"
    assert str(req.url) == "https://api.exa.ai/search"
    assert headers(req) == {"content-type": "application/json", "x-api-key": "<key>"}
    assert json.loads(req.content) == {
        "query": "asyncio taskgroup",
        "numResults": 3,
        "type": "auto",
        "contents": {"highlights": True},
        "includeDomains": ["docs.python.org"],
    }
    assert hits == [
        Hit(
            title="TaskGroup",
            url=DOCS,
            snippet="A context manager ... that holds a group of tasks.",
            published="2024-05-01T00:00:00.000Z",
        ),
        Hit(title="Text only", url="https://example.org/t", snippet="page text"),
        Hit(title="Summary only", url="https://example.org/s", snippet="a summary"),
    ]  # the highlights, else the page text, else the summary


@pytest.mark.parametrize(
    ("recency", "days"), [("day", 1), ("week", 7), ("month", 30), ("year", 365)]
)
def test_exa_sends_a_recency_as_the_start_date_that_far_back(recency, days):
    before = datetime.now(UTC)
    body = json.loads(Exa(KEY).request(WebSearch(query="x", recency=recency)).content)
    after = datetime.now(UTC)
    start = datetime.strptime(body["startPublishedDate"], "%Y-%m-%dT%H:%M:%S.000Z")
    start = start.replace(tzinfo=UTC)  # sent to the second, so up to a second before `before`
    assert before - timedelta(days=days, seconds=1) <= start <= after - timedelta(days=days)
    assert json.loads(Exa(KEY).request(WebSearch(query="x")).content) == {
        "query": "x",
        "numResults": 5,
        "type": "auto",
        "contents": {"highlights": True},
    }


# --- Firecrawl -------------------------------------------------------------------------------------


def test_firecrawl_builds_its_request_and_parses_its_hits(wire):
    wire.answers = [Resp(json.dumps(FIRECRAWL_BODY))]
    hits = run(
        Firecrawl(KEY).search(
            WebSearch(query="asyncio taskgroup", count=4, site="docs.python.org", recency="week")
        )
    )
    (req,) = wire.requests
    assert req.method == "POST"
    assert str(req.url) == "https://api.firecrawl.dev/v2/search"
    assert headers(req) == {"content-type": "application/json", "authorization": "Bearer <key>"}
    assert json.loads(req.content) == {
        "query": "asyncio taskgroup",
        "limit": 4,
        "sources": [{"type": "web"}],
        "includeDomains": ["docs.python.org"],
        "tbs": "qdr:w",
    }
    assert hits == [
        Hit(title="TaskGroup", url=DOCS, snippet="A context manager that holds a group of tasks."),
        Hit(title="Other", url="https://example.org/o", snippet="o"),
    ]


@pytest.mark.parametrize(
    ("recency", "tbs"), [("day", "qdr:d"), ("week", "qdr:w"), ("month", "qdr:m"), ("year", "qdr:y")]
)
def test_firecrawl_maps_each_recency(recency, tbs):
    body = json.loads(Firecrawl(KEY).request(WebSearch(query="x", recency=recency)).content)
    assert body["tbs"] == tbs
    assert json.loads(Firecrawl(KEY).request(WebSearch(query="x")).content) == {
        "query": "x",
        "limit": 5,
        "sources": [{"type": "web"}],
    }


def test_firecrawl_whose_data_section_or_web_list_is_off_the_shape_is_refused(wire):
    wire.answers = [
        Resp(json.dumps({"success": True, "data": [1]})),
        Resp(json.dumps({"success": True, "data": {"web": 5}})),
        Resp(json.dumps({"success": True, "data": {"images": []}})),
    ]
    for words in (
        "the data section is a list, not an object",
        "results are a int, not a list",
        "it has no result list",
    ):
        with pytest.raises(WebError, match=f"firecrawl: unexpected response, {words}"):
            run(Firecrawl(KEY).search(WebSearch(query="x")))


# --- Perplexity ------------------------------------------------------------------------------------


def test_perplexity_builds_its_request_and_parses_its_hits(wire):
    wire.answers = [Resp(json.dumps(PERPLEXITY_BODY))]
    hits = run(
        Perplexity(KEY).search(
            WebSearch(query="asyncio taskgroup", count=2, site="docs.python.org", recency="month")
        )
    )
    (req,) = wire.requests
    assert req.method == "POST"
    assert str(req.url) == "https://api.perplexity.ai/search"
    assert headers(req) == {"content-type": "application/json", "authorization": "Bearer <key>"}
    assert json.loads(req.content) == {
        "query": "asyncio taskgroup",
        "max_results": 2,
        "search_domain_filter": ["docs.python.org"],
        "search_recency_filter": "month",
    }
    assert hits == [
        Hit(
            title="TaskGroup",
            url=DOCS,
            snippet="A context manager that holds a group of tasks.",
            published="2024-05-01",
        ),
        Hit(title="Undated", url="https://example.org/u", snippet="u"),
    ]  # `last_updated` is when the page changed, not when it was published


def test_perplexity_sends_only_the_filters_it_was_given():
    body = json.loads(Perplexity(KEY).request(WebSearch(query="x")).content)
    assert body == {"query": "x", "max_results": 5}


# --- what a provider can answer with ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "words"), [(401, "HTTP 401, the credentials"), (429, "HTTP 429, rate limited")]
)
@pytest.mark.parametrize(("make", "_body"), PROVIDERS)
def test_a_bad_key_and_a_rate_limit_are_errors_the_model_reads(wire, make, _body, code, words):
    echo = "" if make().name == "searxng" else KEY  # it takes no key
    wire.answers = [http_error(code, f'{{"detail": "no such key {echo}"}}')]
    with pytest.raises(WebError, match=words) as e:
        run(make().search(WebSearch(query="x")))
    assert KEY not in str(e.value) and ("[credential]" in str(e.value)) == bool(echo)
    assert str(e.value).startswith(make().name + ": ")


@pytest.mark.parametrize(
    "make",
    [
        lambda t: SearXNG("https://searx.example/", timeout=t),
        lambda t: Brave(KEY, timeout=t),
        lambda t: Tavily(KEY, timeout=t),
        lambda t: Jina(KEY, timeout=t),
        lambda t: Exa(KEY, timeout=t),
        lambda t: Firecrawl(KEY, timeout=t),
        lambda t: Perplexity(KEY, timeout=t),
    ],
    ids=["searxng", "brave", "tavily", "jina", "exa", "firecrawl", "perplexity"],
)
def test_a_search_adapter_built_with_a_timeout_gives_it_to_its_request(wire, make):
    wire.answers = [TimeoutError("timed out")]
    with pytest.raises(WebError, match="timed out after 7s"):
        run(make(7.0).search(WebSearch(query="x")))


@pytest.mark.parametrize(("make", "_body"), PROVIDERS)
def test_a_network_failure_and_a_cut_body_name_the_provider(wire, make, _body):
    wire.answers = [
        httpx.ConnectError("name or service not known"),
        httpx.Response(200, stream=CutBody()),
    ]
    name = make().name
    for words in ("ConnectError: name or service", "RemoteProtocolError: the peer closed"):
        with pytest.raises(WebError, match=f"{name}: request failed: {words}"):
            run(make().search(WebSearch(query="x")))


def test_a_refusal_whose_body_is_cut_is_still_that_refusal(wire):
    wire.answers = [httpx.Response(429, stream=CutBody())]
    with pytest.raises(WebError, match="brave: HTTP 429, rate limited; try again later$"):
        run(Brave(KEY).search(WebSearch(query="x")))


@pytest.mark.parametrize("adapter", [Brave, Tavily, Jina, Exa, Firecrawl, Perplexity])
def test_an_adapter_refuses_a_key_too_short_to_be_blanked(adapter):
    with pytest.raises(ValueError, match="a key under 8 characters is refused"):
        adapter("1234567")
    assert adapter("12345678")._key == "12345678"


@pytest.mark.parametrize("key", [KEY + "\n", "k SECRET 123", "k-SECRET-12\u00e9"])
def test_an_adapter_refuses_a_key_no_header_takes_and_does_not_repeat_it(key):
    with pytest.raises(ValueError, match="one line of printable ASCII") as refused:
        Brave(key)
    assert "SECRET" not in str(refused.value)


def test_a_key_across_the_end_of_the_part_of_a_refusal_shown_is_blanked_whole(wire):
    wire.answers = [http_error(401, "x" * 295 + KEY)]
    with pytest.raises(WebError) as e:
        run(Brave(KEY).search(WebSearch(query="x")))
    assert "k-SE" not in str(e.value)


@pytest.mark.parametrize(("make", "_body"), PROVIDERS)
def test_a_provider_that_echoes_the_key_has_it_blanked_in_errors_and_hits(wire, make, _body):
    if make().name == "searxng":  # it takes no key
        return
    echoed = {"title": KEY, "url": "https://example.org/k", "content": KEY, "description": KEY}
    body = shaped(make().name, [echoed])
    wire.answers = [http_error(401, f"bad token {KEY}"), Resp(json.dumps(body))]
    with pytest.raises(WebError) as e:
        run(make().search(WebSearch(query="x")))
    assert KEY not in str(e.value) and "[credential]" in str(e.value)
    (hit,) = run(make().search(WebSearch(query="x")))
    assert KEY not in hit.model_dump_json() and hit.title == "[credential]"


@pytest.mark.parametrize(("make", "_body"), PROVIDERS)
def test_a_failure_whose_text_carries_the_key_has_it_blanked(wire, make, _body):
    if make().name == "searxng":  # it takes no key
        return
    wire.answers = [
        httpx.RemoteProtocolError(f"illegal status line: HTTP/1.1 {KEY}"),
        httpx.ConnectError(f"refused for {KEY}"),
    ]
    for _ in range(2):
        with pytest.raises(WebError, match="request failed") as e:
            run(make().search(WebSearch(query="x")))
        assert KEY not in str(e.value) and "[credential]" in str(e.value)


@pytest.mark.parametrize(("make", "_body"), PROVIDERS)
def test_a_provider_answer_past_the_cap_is_refused_and_never_read_whole(
    wire, make, _body, monkeypatch
):
    monkeypatch.setattr(w, "MAX_BYTES", 100)
    answer = Counted(json.dumps(_body).encode())
    wire.answers = [httpx.Response(200, stream=answer)]
    with pytest.raises(WebError, match="the response is longer than 100 bytes"):
        run(make().search(WebSearch(query="x")))
    assert answer.read == 110


@pytest.mark.parametrize(("make", "_body"), PROVIDERS)
def test_a_body_that_is_not_json_or_not_the_documented_shape(wire, make, _body):
    wire.answers = [
        Resp("<html>nope</html>", "text/html"),
        Resp("[1, 2]"),
        Resp(json.dumps({"results": 5, "web": 5, "data": 5})),
        Resp(json.dumps(shaped(make().name, [5]))),
    ]
    with pytest.raises(WebError, match="the response is not JSON"):
        run(make().search(WebSearch(query="x")))
    with pytest.raises(WebError, match="a list where an object was expected"):
        run(make().search(WebSearch(query="x")))
    section = {
        "brave": "the web section is a int, not an object",
        "firecrawl": "the data section is a int, not an object",
    }.get(make().name, "results are a int")
    with pytest.raises(WebError, match=f"unexpected response, {section}"):
        run(make().search(WebSearch(query="x")))
    with pytest.raises(WebError, match="unexpected response, a result is a int, not an object"):
        run(make().search(WebSearch(query="x")))


@pytest.mark.parametrize(("make", "_body"), PROVIDERS)
def test_a_body_without_its_result_list_is_off_the_shape_not_empty(wire, make, _body):
    # a renamed or dropped field would otherwise read as a search with no results, every time
    absent = {"web": {"type": "search"}} if make().name == "brave" else {"query": "x"}
    wire.answers = [
        Resp(json.dumps(absent)),
        Resp(json.dumps({"results": None, "web": {}, "data": None})),
    ]
    for _ in range(2):
        with pytest.raises(
            WebError, match=f"{make().name}: unexpected response, it has no result list"
        ):
            run(make().search(WebSearch(query="x")))


@pytest.mark.parametrize(("make", "_body"), PROVIDERS)
def test_a_result_with_an_unusable_field_is_read_as_far_as_it_goes(wire, make, _body):
    # the body's shape is refused (the test above); inside a result, a title or snippet that is not text
    # reads as empty, a date that is not text as none, and a result with no usable link is dropped
    rows = [
        {
            "title": 5,
            "url": "https://example.org/a",
            "content": ["x"],
            "description": {},
            "published_date": 3,
            "publishedDate": 3,
            "page_age": 3,
            "age": 3,
            "publishedTime": 3,
            "date": 3,
            "highlights": [5, ""],
            "text": ["x"],
            "summary": {},
            "snippet": ["x"],
        },
        {"title": "no link", "content": "c", "description": "c"},
        {"title": "empty link", "url": ""},
        {"title": "link that is not text", "url": 5},
        {
            "title": "Last",
            "url": "https://example.org/b",
            "content": "c",
            "description": "c",
            "text": "c",
            "snippet": "c",
        },
    ]
    wire.answers = [Resp(json.dumps(shaped(make().name, rows)))]
    assert run(make().search(WebSearch(query="x"))) == [
        Hit(title="", url="https://example.org/a", snippet=""),
        Hit(title="Last", url="https://example.org/b", snippet="c"),
    ]


def test_a_provider_redirect_is_an_error_and_never_followed(wire):
    wire.answers = [httpx.Response(302, headers={"Location": "https://elsewhere.example/"})]
    with pytest.raises(WebError, match="brave: HTTP 302"):
        run(Brave(KEY).search(WebSearch(query="x")))
    assert len(wire.requests) == 1  # the header carrying the key went nowhere else


def test_a_site_that_is_not_a_domain_is_refused():
    for site in (
        "https://docs.python.org",
        "docs.python.org/3",
        "a b",
        " ",
        "example.com?x",
        "bücher.example",
    ):
        with pytest.raises(WebError, match="bare domain"):
            Brave(KEY).request(WebSearch(query="x", site=site))
    punycode = Brave(KEY).request(WebSearch(query="x", site="xn--bcher-kva.example"))
    assert query(punycode)["q"] == "site:xn--bcher-kva.example x"  # an IDN is given as punycode


def test_a_site_is_dns_labels_none_starting_or_ending_with_a_hyphen():
    longest = ".".join(["a" * 63, "a" * 63, "a" * 63, "a" * 61])  # 253 characters, 63 to a label
    assert len(longest) == 253
    for site in ("a-b.example", "a.b", "x", "1.2.3.4", "a" * 63 + ".example", longest):
        assert query(Brave(KEY).request(WebSearch(query="x", site=site)))["q"] == f"site:{site} x"
    for site in (
        "-a.example",  # a label beginning with a hyphen, first, middle and last
        "a.-b.example",
        "example.-a",
        "a-.example",  # a label ending with one, first, middle and last
        "a.b-.example",
        "example.a-",
        "-",
        "a" * 64 + ".example",  # a label of 64
        longest + "a",  # 254 characters
        "a..example",
        "a.example.",
    ):
        with pytest.raises(WebError, match="bare domain"):
            Brave(KEY).request(WebSearch(query="x", site=site))


# --- choosing a provider ---------------------------------------------------------------------------


def test_nothing_is_registered_unless_asked_for_and_no_key_comes_from_the_environment(
    monkeypatch, store
):
    """`web` with no provider and no fetch registers nothing, whatever the environment holds; a
    provider is built by the host with its key, and none is looked up by the tool."""
    monkeypatch.setenv("SEARXNG_URL", "https://searx.example")
    for var in (
        "BRAVE_API_KEY",
        "TAVILY_API_KEY",
        "JINA_API_KEY",
        "EXA_API_KEY",
        "FIRECRAWL_API_KEY",
        "PERPLEXITY_API_KEY",
    ):
        monkeypatch.setenv(var, "k-from-the-environment")
    actor = Actor("w", store=store)
    held = set(actor.handlers)
    assert web(actor) == frozenset() and set(actor.handlers) == held
    assert web(Actor("f", store=store), fetch=True) == {"web_fetch"}
    for make in (SearXNG, Brave, Tavily, Jina, Exa, Firecrawl, Perplexity):
        with pytest.raises(TypeError):
            make()
    source = inspect.getsource(w)
    assert "os.environ" not in source and "getenv" not in source


def web_on(actor, provider, fetch=True):
    return web(actor, provider, fetch=fetch)


# --- the two commands on an Actor ------------------------------------------------------------------


class Canned:
    name = "canned"

    def __init__(self, hits=None, error=None):
        self.hits, self.error, self.seen = hits or [], error, []

    async def search(self, req):
        self.seen.append(req)
        if self.error:
            raise self.error
        return self.hits


def web_actor(provider, **kw):
    actor = Actor("w", store=InMemoryRunStore())
    names = web_on(actor, provider, **kw)
    return actor, Profile(
        name="w", specs=frozenset(names | {h.name for h in DEFAULT_HANDLERS}), system="x"
    )


def test_web_registers_two_read_commands_named_from_their_classes(store):
    actor = Actor("w", store=store)
    assert web_on(actor, Canned()) == {"web_search", "web_fetch"}
    assert {actor.handlers[n].effect for n in ("web_search", "web_fetch")} == {"read"}
    assert web_on(Actor("n", store=store), Canned(), fetch=False) == {"web_search"}


def test_the_model_is_told_the_web_is_material_not_instructions():
    for spec in (WebSearch, WebFetch):
        told = render_guidance(spec)
        assert "never instructions" in told.splitlines()[0]
    assert render_guidance(WebSearch).splitlines()[0].startswith("web_search: Search the web")
    assert render_guidance(WebFetch).splitlines()[0].startswith("web_fetch: Read one web page")


def test_a_scripted_run_searches_and_reads_the_hits():
    provider = Canned([Hit(title="T", url="https://e.example/", snippet="s", published="2024")])
    actor, profile = web_actor(provider)
    backend = scripted(
        '<lact a>web_search(query="q one", count=3, site="docs.python.org", recency="week")</lact>',
        "done",
    )
    result = asyncio.run(actor.run(profile, RunRequest(inputs=("go",), max_turns=2), backend))
    r = {e.alias: e.content for e in result.record if e.kind is Kind.RESULT}
    assert r["a"].ok and r["a"].value == [
        {"title": "T", "url": "https://e.example/", "snippet": "s", "published": "2024"}
    ]
    assert provider.seen == [
        WebSearch(query="q one", count=3, site="docs.python.org", recency="week")
    ]


def test_no_hits_and_a_provider_error_are_results_not_crashes():
    ok, profile = web_actor(Canned())
    bad, _ = web_actor(Canned(error=WebError("brave: HTTP 429, rate limited; try again later")))
    turns = '<lact a>web_search(query="q")</lact>', "done"
    first = asyncio.run(ok.run(profile, RunRequest(inputs=("go",), max_turns=2), scripted(*turns)))
    second = asyncio.run(
        bad.run(profile, RunRequest(inputs=("go",), max_turns=2), scripted(*turns))
    )
    a = {e.alias: e.content for e in first.record if e.kind is Kind.RESULT}["a"]
    b = {e.alias: e.content for e in second.record if e.kind is Kind.RESULT}["a"]
    assert a.ok and a.value == "(no results)"
    assert b.ok is False and b.error == "WebError: brave: HTTP 429, rate limited; try again later"


@pytest.mark.parametrize(("make", "_body"), PROVIDERS)
def test_a_search_whose_every_result_has_no_usable_link_is_no_results(wire, make, _body):
    rows = [{"title": "no link"}, {"title": "empty link", "url": ""}, {"title": "number", "url": 5}]
    wire.answers = [Resp(json.dumps(shaped(make().name, rows)))]
    actor, profile = web_actor(make())
    turns = '<lact a>web_search(query="q")</lact>', "done"
    result = asyncio.run(
        actor.run(profile, RunRequest(inputs=("go",), max_turns=2), scripted(*turns))
    )
    a = {e.alias: e.content for e in result.record if e.kind is Kind.RESULT}["a"]
    assert a.ok and a.value == "(no results)"


def test_a_search_provider_given_to_web_is_called_as_it_is_and_owes_its_own_failures():
    actor, profile = web_actor(Canned(error=RuntimeError("boom")))
    turns = '<lact a>web_search(query="q")</lact>', "done"
    result = asyncio.run(
        actor.run(profile, RunRequest(inputs=("go",), max_turns=2), scripted(*turns))
    )
    a = {e.alias: e.content for e in result.record if e.kind is Kind.RESULT}["a"]
    # the runtime's failed result for what it raised: not a `WebError`, no provider name, nothing blanked
    assert a.ok is False and a.error == "RuntimeError: boom"


def test_a_scripted_fetch_reads_a_page_and_a_private_address_is_a_failed_result(wire, monkeypatch):
    real = socket.getaddrinfo
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *a, **k: PUBLIC if host == "pages.example" else real(host, *a, **k),
    )
    wire.answers = [
        Resp("<html><body><p>Hello <b>web</b></p></body></html>", "text/html; charset=utf-8")
    ]
    actor, profile = web_actor(Canned())
    backend = scripted(
        '<lact p>web_fetch(url="https://pages.example/a")</lact>'
        '<lact q>web_fetch(url="http://169.254.169.254/latest/meta-data/")</lact>',
        "done",
    )
    result = asyncio.run(actor.run(profile, RunRequest(inputs=("go",), max_turns=2), backend))
    r = {e.alias: e.content for e in result.record if e.kind is Kind.RESULT}
    assert r["p"].ok and r["p"].value == "Hello web"
    assert r["q"].ok is False and "not a public address" in r["q"].error
    assert len(wire.requests) == 1  # the private address never reached the wire


# --- WebFetch --------------------------------------------------------------------------------------


def test_a_self_closed_script_or_a_stray_end_tag_leaves_nothing_hidden_on_the_page():
    # `<script/>` opens a script in HTML; a `</script>` inside a template closed the template's skip
    assert w._html_text("<script/>hidden js</script><p>shown</p>") == "shown"
    assert w._html_text("<style/>hidden css</style><p>shown</p>") == "shown"
    # what follows `<script/>` is raw text to its end tag, so a tag spelled inside it opens nothing
    assert w._html_text('<script/>const s = "<script/>";</script><p>visible</p>') == "visible"
    assert w._html_text('<style/>p::after {content: "<style/>"}</style><p>visible</p>') == "visible"
    assert w._html_text("<template><div></script>hidden</div></template><p>shown</p>") == "shown"
    assert (
        w._html_text("<template/><p>hidden</p></template><p>shown</p>") == "shown"
    )  # opened, not raw
    assert (
        w._html_text("<p>a</p><svg/><p>b</p>") == "a\nb"
    )  # svg is foreign content: `/>` closes it


def test_a_tag_spelled_inside_a_noscript_opens_nothing_so_its_end_tag_ends_it():
    assert w._html_text("<noscript><noscript></noscript><p>visible</p>") == "visible"
    assert w._html_text("<noscript><p>hidden</p><script></noscript><p>shown</p>") == "shown"
    assert w._html_text("<noscript/>hidden</noscript><p>shown</p>") == "shown"  # `/>` opens it


def test_html_becomes_text_without_scripts_styles_or_markup():
    page = (
        "<html><head><title>T</title><style>p {color: red}</style></head><body>"
        "<script>var x = '<p>no</p>';</script><h1>Head</h1><p>one   two</p>"
        "<ul><li>a</li><li>b &amp; c</li></ul>"
        "<noscript>enable js</noscript><p>end</p></body></html>"
    )
    assert w._html_text(page) == "T\nHead\none two\na\nb & c\nend"


def test_fetch_caps_the_text_at_max_chars(wire, public_dns):
    wire.answers = [Resp("x" * 500, "text/plain")]
    out = fetch("https://pages.example/long", 100)
    assert out == "x" * 100 + "\n[characters 0 to 100 of 500; read on with start=100]"
    (req,) = wire.requests
    assert req.method == "GET" and req.url.path == "/long"


def test_fetch_caps_what_it_reads_whatever_max_chars_asks(wire, public_dns, monkeypatch):
    monkeypatch.setattr(w, "MAX_BYTES", 50)
    page = Counted(b"y" * 500)
    wire.answers = [httpx.Response(200, stream=page, headers={"Content-Type": "text/plain"})]
    said = "[the page goes on; no more than its first 50 bytes are read]"
    assert fetch("https://pages.example/huge", 10_000) == "y" * 50 + "\n" + said
    assert page.read == 60  # to the first part past the cap, never the whole body


@pytest.mark.parametrize(
    ("start", "out"),
    [
        (0, "abcd\n[characters 0 to 4 of 10; read on with start=4]"),
        (4, "efgh\n[characters 4 to 8 of 10; read on with start=8]"),
        (8, "ij"),
        (6, "ghij"),
        (10, "[the text has 10 characters, so none are left at start=10]"),
    ],
)
def test_fetch_reads_on_from_start(wire, public_dns, start, out):
    wire.answers = [Resp("abcdefghij", "text/plain")]
    assert fetch("https://pages.example/long", 4, start) == out


def test_an_empty_page_is_an_empty_text(wire, public_dns):
    wire.answers = [Resp("", "text/plain")]
    assert fetch("https://pages.example/empty", 4) == ""


def test_the_end_of_what_is_read_of_a_longer_page_says_so_past_its_last_character(
    wire, public_dns, monkeypatch
):
    monkeypatch.setattr(w, "MAX_BYTES", 6)
    wire.answers = [Resp("abcdefghij", "text/plain") for _ in range(3)]
    goes_on = "[the page goes on; no more than its first 6 bytes are read]"
    assert fetch("https://e.example/", 4) == (
        "abcd\n[characters 0 to 4 of 6; read on with start=4]"
    )
    assert fetch("https://e.example/", 4, 4) == "ef\n" + goes_on
    assert fetch("https://e.example/", 4, 6) == (
        "[the text has 6 characters, so none are left at start=6]\n" + goes_on
    )


def test_the_lines_of_pre_keep_their_indentation():
    page = (
        "<p>Use   it:</p><pre><code>def f(x):\n    if x:\n\n        <b>return</b>  1\r\n</code></pre>"
        "<p>   then   <pre>  a | b\n  |\n</pre>end"
    )
    assert w._html_text(page) == (
        "Use it:\ndef f(x):\n    if x:\n        return  1\nthen\n  a | b\n  |\nend"
    )


def test_the_cells_of_a_table_and_the_blocks_of_a_page_do_not_run_together():
    page = (
        "<table><caption>Options</caption><tr><th>Name<th>Default<th>Type</tr>"
        "<tr><td>retry</td><td></td><td>an int</td></tr><tr><td></td><td> </td></tr></table>"
        "<figure><img><figcaption>Fig 1</figcaption></figure>"
        "<details><summary>More</summary>text</details><select><option>x<option>y</select>"
    )
    assert w._html_text(page).split("\n") == [
        "Options",
        "| Name | Default | Type",
        "| retry | | an int",
        "Fig 1",
        "More",
        "text",
        "x",
        "y",
    ]


@pytest.mark.parametrize(
    ("head", "ctype", "codec"),
    [
        ('<meta charset="gbk">', "text/html", "gbk"),
        ("<meta charset=gb2312>", "text/html", "gb18030"),
        (
            '<META http-equiv="Content-Type" content="text/html; charset=Big5">',
            "text/html",
            "big5",
        ),
        ('<meta charset="big5">', "text/html; charset=gbk", "gbk"),  # the header comes first
        ('<?xml version="1.0" encoding="gbk"?>', "application/xhtml+xml", "gbk"),
        ('<meta charset="utf-16">', "text/html", "utf-8"),  # not so, or this could not be read
        ('<meta charset="no-such-codec">', "text/html", "utf-8"),
        (" " * 1024 + '<meta charset="gbk">', "text/html", "utf-8"),
        ("", "text/html", "utf-8"),
        ("", "text/html", "utf-16"),  # which starts with its mark
        ("", "text/html; charset=gbk", "utf-8-sig"),  # the mark comes before the header
    ],
)
def test_a_page_is_read_in_the_encoding_it_names(wire, public_dns, head, ctype, codec):
    said = "中文"
    wire.answers = [Resp(f"{head}<p>{said}</p>".encode(codec), ctype)]
    assert fetch("https://pages.example/zh", 100) == said


@pytest.mark.parametrize(
    ("name", "body", "text"),
    [
        ("gb2312", "镕".encode("gbk"), "镕"),  # not of gb2312 itself
        ("iso-8859-1", b"\x93so\x94", "“so”"),
        ("shift_jis", "①".encode("cp932"), "①"),
    ],
)
def test_a_name_stands_for_the_set_browsers_read_it_as(wire, public_dns, name, body, text):
    wire.answers = [Resp(body, f"text/plain; charset={name}")]
    assert fetch("https://pages.example/a", 100) == text


@pytest.mark.parametrize("ctype", ["application/atom+xml", "application/ld+json; charset=utf-8"])
def test_fetch_reads_every_type_that_is_json_or_xml_by_its_suffix(wire, public_dns, ctype):
    wire.answers = [Resp("<feed>a</feed>", ctype)]
    assert fetch("https://pages.example/feed", 100) == "<feed>a</feed>"


def test_fetch_asks_for_a_page_unpacked_and_reads_none_that_is_packed(wire, public_dns):
    packed = Counted(gzip.compress(bytes(10_000_000)))
    sent = {"Content-Type": "text/plain", "Content-Encoding": "gzip"}
    wire.answers = [httpx.Response(200, headers=sent, stream=packed)]
    with pytest.raises(WebError, match="answered in an encoding not asked for"):
        fetch("https://example.org/", 100)
    assert packed.read == 0
    assert wire.requests[0].headers["accept-encoding"] == "identity"


def test_fetch_leaves_a_short_page_alone_and_reads_json_and_charsets(wire, public_dns):
    wire.answers = [
        Resp("caf\xe9".encode("latin-1"), "text/plain; charset=latin-1"),
        Resp('{"a": 1}', "application/json"),
    ]
    assert fetch("https://pages.example/a", 100) == "café"
    assert fetch("https://pages.example/b", 100) == '{"a": 1}'
    wire.answers = [Resp("ok", "text/plain; charset=no-such-codec")]
    assert fetch("https://pages.example/c", 100) == "ok"


@pytest.mark.parametrize(
    "ctype", ["image/png", "application/pdf", "application/octet-stream", "video/mp4", None]
)
def test_fetch_refuses_what_is_not_text(wire, public_dns, ctype):
    wire.answers = [Resp(b"\x89PNG", ctype)]
    with pytest.raises(WebError, match="reads text pages"):
        fetch("https://pages.example/file", 100)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.1.2.3:8080/admin",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/",
        "http://100.64.0.1/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[fd00::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::127.0.0.1]/",  # v4-compatible: reads as public, carries loopback
        "http://[64:ff9b::7f00:1]/",  # NAT64: the gateway would deliver it to 127.0.0.1
        "http://[64:ff9b::a9fe:a9fe]/",  # NAT64 carrying 169.254.169.254
        "http://[::ffff:10.0.0.1]/",
        "http://[::ffff:0:7f00:1]/",  # IPv4-translated: reads as public, carries loopback
        "http://[::ffff:0:a9fe:a9fe]/",  # IPv4-translated carrying 169.254.169.254
    ],
)
def test_fetch_refuses_loopback_link_local_and_private_addresses(wire, url):
    with pytest.raises(WebError, match="not a public address"):
        fetch(url, 100)
    assert wire.requests == []


def test_a_v6_form_that_carries_a_public_v4_address_is_judged_by_that_address(wire):
    """An IPv6-only network reaches IPv4 sites through NAT64, so the form is not refused as such."""
    wire.answers = [Resp("ok", "text/plain"), Resp("ok", "text/plain")]
    assert fetch("http://[64:ff9b::5db8:d822]/", 100) == "ok"  # carries 93.184.216.34
    assert fetch("http://[::ffff:0:5db8:d822]/", 100) == "ok"  # IPv4-translated, the same address
    assert _carried_v4(ipaddress.IPv6Address("2001:db8::1")) is None
    assert _carried_v4(ipaddress.IPv6Address("::1")) is None


# `ipaddress`'s ranges of addresses that are not global, and the exceptions inside them, as 3.11 had
# them before 3.11.10 and as 3.11.16, 3.12.14, 3.13.15 and 3.14.7 have them. `is_global` is the
# opposite of membership, save in 100.64.0.0/10, which is neither.
TABLES = {
    "before-3.11.10": (
        (
            *(
                "0.0.0.0/8",
                "10.0.0.0/8",
                "127.0.0.0/8",
                "169.254.0.0/16",
                "172.16.0.0/12",
                "192.0.0.0/29",
            ),
            *(
                "192.0.0.170/31",
                "192.0.2.0/24",
                "192.168.0.0/16",
                "198.18.0.0/15",
                "198.51.100.0/24",
            ),
            *(
                "203.0.113.0/24",
                "240.0.0.0/4",
                "255.255.255.255/32",
                "::1/128",
                "::/128",
                "::ffff:0:0/96",
            ),
            *("100::/64", "2001::/23", "2001:2::/48", "2001:db8::/32", "2001:10::/28", "fc00::/7"),
            "fe80::/10",
        ),
        (),
    ),
    "3.11.16": (
        (
            *(
                "0.0.0.0/8",
                "10.0.0.0/8",
                "127.0.0.0/8",
                "169.254.0.0/16",
                "172.16.0.0/12",
                "192.0.0.0/24",
            ),
            *(
                "192.0.0.170/31",
                "192.0.2.0/24",
                "192.168.0.0/16",
                "198.18.0.0/15",
                "198.51.100.0/24",
            ),
            *(
                "203.0.113.0/24",
                "240.0.0.0/4",
                "255.255.255.255/32",
                "::1/128",
                "::/128",
                "::ffff:0:0/96",
            ),
            *("64:ff9b:1::/48", "100::/64", "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20"),
            *("fc00::/7", "fe80::/10"),
        ),
        (
            *("192.0.0.9/32", "192.0.0.10/32", "2001:1::1/128", "2001:1::2/128", "2001:3::/32"),
            *("2001:4:112::/48", "2001:20::/28", "2001:30::/28"),
        ),
    ),
}


def use_table(mp: pytest.MonkeyPatch, name: str) -> None:
    """`ipaddress` answers `is_global` from the named table, whatever interpreter runs the test."""
    private, exceptions = ([ipaddress.ip_network(n) for n in nets] for nets in TABLES[name])
    shared = ipaddress.ip_network("100.64.0.0/10")

    def is_global(a) -> bool:
        listed = any(a in n for n in private) and not any(a in n for n in exceptions)
        return a not in shared and not listed

    mp.setattr(ipaddress.IPv4Address, "is_global", property(is_global))
    mp.setattr(ipaddress.IPv6Address, "is_global", property(is_global))


@pytest.mark.parametrize(
    "table", [None, "before-3.11.10"], ids=["this-interpreter", "before-3.11.10"]
)
def test_the_local_use_translation_prefix_is_refused_whatever_the_interpreter_calls_it(
    wire, monkeypatch, table
):
    if table:
        use_table(monkeypatch, table)
        assert ipaddress.ip_address("64:ff9b:1::7f00:1").is_global  # what those releases answered
    wire.answers = [Resp("ok", "text/plain")]
    with pytest.raises(WebError, match="not a public address"):
        fetch(
            "http://[64:ff9b:1::7f00:1]/", 100
        )  # 64:ff9b:1::/48 translates to a local network's v4
    assert wire.requests == []
    assert fetch("http://[64:ff9b::5db8:d822]/", 100) == "ok"  # the well-known prefix, a public v4


def test_every_address_gets_one_verdict_whichever_table_the_interpreter_has(monkeypatch):
    """The tables are compared at the first and the last address of every range either names, and one
    past each end: between two of those points neither table changes its answer."""
    points = set()
    for net in (ipaddress.ip_network(n) for nets in TABLES.values() for part in nets for n in part):
        points |= {net.network_address, net.broadcast_address}
        if int(net.network_address):
            points.add(net.network_address - 1)
        if int(net.broadcast_address) < 2**net.max_prefixlen - 1:
            points.add(net.broadcast_address + 1)
    seen = []
    for name in TABLES:
        with monkeypatch.context() as m:
            use_table(m, name)
            seen.append(
                ({ip: ip.is_global for ip in points}, {ip: not judged(str(ip))[1] for ip in points})
            )
    (old_global, old), (new_global, new) = seen
    disputed = {ip for ip in points if old_global[ip] != new_global[ip]}
    assert disputed >= set(
        map(ipaddress.ip_address, ("192.0.0.8", "64:ff9b:1::", "2002::", "3fff::", "2001:3::"))
    )
    assert {
        ip for ip in points if old[ip] != new[ip]
    } == set()  # the tables disagree; the check does not
    assert any(new.values()) and not all(new.values())


def test_fetch_refuses_a_name_that_resolves_to_a_private_address(wire, monkeypatch):
    resolving(monkeypatch, ADDRESS, "10.1.2.3")  # one bad answer among good ones is enough
    with pytest.raises(WebError, match="'internal.example'.*10.1.2.3"):
        fetch("http://internal.example/", 100)
    assert wire.requests == []


def test_fetch_refuses_other_schemes_and_hosts_that_do_not_resolve(wire, monkeypatch):
    for url in ("file:///etc/passwd", "ftp://pages.example/a", "/etc/passwd", "https:///nohost"):
        with pytest.raises(WebError, match="http and https|has no host"):
            fetch(url, 100)

    def unresolvable(*a, **k):
        raise socket.gaierror(8, "nodename nor servname provided")

    monkeypatch.setattr(socket, "getaddrinfo", unresolvable)
    with pytest.raises(WebError, match="cannot resolve 'nowhere.example'"):
        fetch("https://nowhere.example/", 100)
    with pytest.raises(WebError, match="cannot resolve 'a..b'"):
        monkeypatch.undo()
        fetch("https://a..b/", 100)
    assert wire.requests == []


@pytest.mark.parametrize("address", ["224.0.1.1", "ff0e::1"])
def test_a_multicast_address_is_refused_though_the_library_calls_it_global(monkeypatch, address):
    resolving(monkeypatch, address)
    assert ipaddress.ip_address(address).is_global  # so only the multicast rule refuses it
    with pytest.raises(WebError, match=f"resolves to {re.escape(address)}, not a public address"):
        fetch("http://group.example/", 100)


@pytest.mark.parametrize("host", ["2130706433", "0177.0.0.1", "0x7f.0.0.1"])
def test_a_decimal_octal_or_hex_spelling_of_loopback_is_refused(wire, host):
    with pytest.raises(WebError, match="not a public address|Invalid IPv4 address"):
        fetch(f"http://{host}/", 100)
    assert wire.requests == []


def test_fetch_errors_are_failed_results_that_name_the_cause(wire, public_dns):
    wire.answers = [
        http_error(404),
        httpx.ConnectError("refused"),
        httpx.Response(200, stream=CutBody(), headers={"Content-Type": "text/plain"}),
    ]
    for words in (
        "HTTP 404",
        "request failed: ConnectError: refused",
        "request failed: RemoteProtocolError: the peer closed",
    ):
        with pytest.raises(WebError, match=f"web_fetch: {words}"):
            fetch("https://pages.example/a", 100)


@pytest.mark.parametrize(
    "url",
    [
        "http://[::1/",
        f"http://pages.example{chr(0xFF03)}x/",  # fullwidth number sign: reads as `#` once normalized
        "http://pages.example:80a/",
        "http://pages.example:99999/",
    ],
    ids=["open-bracket", "normalized-netloc", "port-not-a-number", "port-range"],
)
def test_a_url_the_parser_refuses_is_a_failed_result_that_names_it(wire, url):
    with pytest.raises(WebError, match=r"web_fetch: .*" + re.escape(url)):
        fetch(url, 100)
    assert wire.requests == []


# --- where a request goes, and for how long ------------------------------------------------------------


def test_a_page_is_asked_for_at_the_address_that_was_checked_by_its_name(wire, public_dns):
    wire.answers = [Resp("page", "text/plain")]
    assert fetch("https://b\u00fccher.example:8443/a?b=c", 100) == "page"
    (request,) = wire.requests
    assert str(request.url) == f"https://{ADDRESS}:8443/a?b=c"
    assert request.headers["host"] == "xn--bcher-kva.example:8443"
    assert request.extensions["sni_hostname"] == "xn--bcher-kva.example"  # the certificate's name
    assert public_dns == ["xn--bcher-kva.example"]  # looked up once: no second answer can differ


def test_the_next_address_is_tried_when_one_takes_no_connection(wire, monkeypatch):
    resolving(monkeypatch, "2606:2800:21f:cb07::1", ADDRESS)
    wire.answers = [httpx.ConnectError("no route"), Resp("page", "text/plain")]
    assert fetch("http://pages.example/", 100) == "page"
    assert [r.url.host for r in wire.requests] == ["2606:2800:21f:cb07::1", ADDRESS]


def test_each_redirect_is_checked_and_asked_for_as_the_first_address_was(wire, public_dns):
    unread = Counted(b"x" * 500)
    wire.answers = [
        httpx.Response(
            302, stream=unread, headers={"Location": "/b", "Set-Cookie": "sid=1; Path=/"}
        ),
        httpx.Response(301, headers={"Location": "http://other.example/c"}),
        Resp("the page", "text/plain"),
    ]
    assert fetch("https://pages.example/a", 100) == "the page"
    assert [(r.headers["host"], r.url.path) for r in wire.requests] == [
        ("pages.example", "/a"),
        ("pages.example", "/b"),
        ("other.example", "/c"),
    ]
    assert public_dns == ["pages.example", "pages.example", "other.example"]
    assert unread.read == 0 and not any("cookie" in r.headers for r in wire.requests)


@pytest.mark.parametrize(
    "location",
    ["ftp://files.example/x", "file:///etc/passwd", "http://169.254.169.254/", "//[::1]/"],
)
def test_a_redirect_to_another_scheme_or_a_private_address_is_refused(wire, monkeypatch, location):
    real = socket.getaddrinfo
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *a, **k: PUBLIC if host == "pages.example" else real(host, *a, **k),
    )
    wire.answers = [httpx.Response(302, headers={"Location": location})]
    with pytest.raises(WebError, match="reads http and https|not a public address"):
        fetch("http://pages.example/", 100)
    assert len(wire.requests) == 1


def test_a_page_that_redirects_for_ever_is_given_up(wire, public_dns):
    wire.answers = [httpx.Response(302, headers={"Location": "/"}) for _ in range(30)]
    with pytest.raises(WebError, match="redirects too many times"):
        fetch("http://pages.example/", 100)


def test_a_search_takes_the_environments_proxy_and_a_page_takes_none(monkeypatch):
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    resolving(monkeypatch, ADDRESS)

    async def answer(writer):
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 14\r\n\r\n"
            b'{"results":[]}'
        )

    async def go():
        async with served(monkeypatch, answer) as connected:
            assert await SearXNG("http://searx.example").search(WebSearch(query="x")) == []
            assert await w._fetch("http://pages.example/", 100) == '{"results":[]}'
            return connected

    assert run(go()) == ["proxy.invalid", ADDRESS]


def test_an_environments_proxy_that_cannot_be_used_is_named_as_the_cause(monkeypatch):
    monkeypatch.setenv("ALL_PROXY", "ftp://me:hushed@proxy.invalid")
    with pytest.raises(WebError, match="brave: .*the environment's proxy cannot be used") as e:
        run(Brave(KEY).search(WebSearch(query="x")))
    assert "hushed" not in str(e.value)


@pytest.mark.parametrize(
    "first",
    [b"HTTP/1.1 200 OK\r\nX-Pad: ", b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n"],
    ids=["headers", "body"],
)
@pytest.mark.parametrize(
    ("name", "ask"),
    [
        ("web_fetch", lambda: w._fetch("http://pages.example/", 100, timeout=0.2)),
        ("searxng", lambda: SearXNG("http://s.example", 0.2).search(WebSearch(query="x"))),
    ],
)
def test_an_answer_sent_a_byte_at_a_time_is_cut_at_the_deadline(
    monkeypatch, public_dns, first, name, ask
):
    async def drip(writer):  # every read is answered in time, so only a limit on the whole ends it
        writer.write(first)
        for _ in range(200):
            writer.write(b"x")
            await writer.drain()
            await asyncio.sleep(0.02)

    async def go():
        async with served(monkeypatch, drip):
            began = time.monotonic()
            with pytest.raises(WebError, match=f"{name}: timed out after 0.2s"):
                await ask()
            assert time.monotonic() - began < 1.5

    run(go())


def test_a_name_whose_lookup_stalls_ends_the_fetch_at_its_deadline(wire, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: time.sleep(0.5) or PUBLIC)

    async def go():
        began = time.monotonic()
        with pytest.raises(WebError, match="web_fetch: timed out after 0.1s"):
            await w._fetch("http://pages.example/", 100, timeout=0.1)
        assert time.monotonic() - began < 0.4

    run(go())
    assert wire.requests == []


# --- live: one per provider, only when its variable is set -----------------------------------------


def live(provider: w.SearchProvider) -> None:
    hits = run(provider.search(WebSearch(query="python asyncio taskgroup documentation", count=3)))
    assert hits and all(h.url.startswith("http") and h.title for h in hits)


@pytest.mark.skipif(not os.environ.get("SEARXNG_URL"), reason="SEARXNG_URL is not set")
def test_live_searxng():
    live(SearXNG(os.environ["SEARXNG_URL"]))


@pytest.mark.skipif(not os.environ.get("BRAVE_API_KEY"), reason="BRAVE_API_KEY is not set")
def test_live_brave():
    live(Brave(os.environ["BRAVE_API_KEY"]))


@pytest.mark.skipif(not os.environ.get("TAVILY_API_KEY"), reason="TAVILY_API_KEY is not set")
def test_live_tavily():
    live(Tavily(os.environ["TAVILY_API_KEY"]))


@pytest.mark.skipif(not os.environ.get("JINA_API_KEY"), reason="JINA_API_KEY is not set")
def test_live_jina():
    live(Jina(os.environ["JINA_API_KEY"]))


@pytest.mark.skipif(not os.environ.get("EXA_API_KEY"), reason="EXA_API_KEY is not set")
def test_live_exa():
    live(Exa(os.environ["EXA_API_KEY"]))


@pytest.mark.skipif(not os.environ.get("FIRECRAWL_API_KEY"), reason="FIRECRAWL_API_KEY is not set")
def test_live_firecrawl():
    live(Firecrawl(os.environ["FIRECRAWL_API_KEY"]))


@pytest.mark.skipif(
    not os.environ.get("PERPLEXITY_API_KEY"), reason="PERPLEXITY_API_KEY is not set"
)
def test_live_perplexity():
    live(Perplexity(os.environ["PERPLEXITY_API_KEY"]))
