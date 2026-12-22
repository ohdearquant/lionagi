"""The OpenAI-compatible backend at a server other than OpenRouter (lionagi ADR-0157 D9)."""

import asyncio
import copy
import dataclasses
import io
import json
import os
import types

import pytest
from pydantic import BaseModel

from lionagi.backends import CATALOG, ChatCompletions, ChatCompletionsError
from lionagi.backends import openrouter as mod
from lionagi.backends.credentials import Environment
from lionagi.runtime import Message


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _ok(text):
    return {
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    }


def _recording(monkeypatch, *answers):
    sent = []
    it = iter(answers)

    def urlopen(req, timeout):
        sent.append(req)
        answer = next(it)
        if isinstance(answer, Exception):
            raise answer
        return _Response(json.dumps(answer).encode())

    monkeypatch.setattr(mod._transport, "_open", urlopen)
    return sent


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com/v1/chat/completions",
        "http://localhost:11434/v1/chat/completions",
        "http://127.0.0.1:8000/v1/chat/completions",
        "http://[::1]:8000/v1/chat/completions",
    ],
)
def test_an_https_address_or_http_to_this_machine_is_taken(url):
    assert ChatCompletions(model="m", url=url, routing=False, credentials=None).url == url


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com/v1/chat/completions",  # a key in the clear over the network
        "http://10.0.0.5/v1/chat/completions",
        "ftp://api.example.com/v1/chat/completions",
        "https://user:secret@api.example.com/v1/chat/completions",
        "https:///v1/chat/completions",
        "api.example.com/v1/chat/completions",
    ],
)
def test_any_other_address_is_refused_when_the_backend_is_built(url):
    with pytest.raises(ValueError, match="url is an https address"):
        ChatCompletions(model="m", url=url, routing=False)


def test_the_default_key_rides_only_openrouters_own_address(monkeypatch):
    # the default reads OpenRouter's variable, so it is refused for any other server unless that
    # server is given its credentials, a provider or None
    other = "https://api.example.com/v1/chat/completions"
    with pytest.raises(ValueError, match="credentials are given for any url but OpenRouter's own"):
        ChatCompletions(model="m", url=other, routing=False)
    assert ChatCompletions(model="m").credentials == Environment("OPENROUTER_API_KEY")
    assert (
        ChatCompletions(model="m", url=other, routing=False, credentials=None).credentials is None
    )
    given = Environment("EXAMPLE_API_KEY")
    assert (
        ChatCompletions(model="m", url=other, routing=False, credentials=given).credentials == given
    )


def test_a_default_key_whose_address_moved_after_construction_is_refused_unsent(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-made.up.router.key.0123456789")
    sent = _recording(monkeypatch, _ok("sent"))  # an answer, so a call that went out returns
    backend = ChatCompletions(model="m", routing=False)
    backend.url = "https://api.example.com/v1/chat/completions"
    with pytest.raises(ChatCompletionsError, match="give the backend credentials for it"):
        asyncio.run(backend([Message("user", "hi")]))
    assert sent == []
    assert backend.calls[-1]["attempts"] == 0


@pytest.mark.parametrize("given", [False, True])
def test_openrouters_key_never_rides_another_address_however_the_backend_got_there(
    monkeypatch, given
):
    # left out or named outright, OPENROUTER_API_KEY is read for OpenRouter alone: a copy moved to
    # another url is refused when it is built, and one whose url is set afterwards when it is called
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-made.up.router.key.0123456789")
    sent = _recording(monkeypatch, _ok("sent"))
    other = "https://api.example.com/v1/chat/completions"
    kw = {"credentials": Environment("OPENROUTER_API_KEY")} if given else {}
    backend = ChatCompletions(model="m", routing=False, **kw)
    with pytest.raises(ValueError, match="credentials are given for any url but OpenRouter's own"):
        dataclasses.replace(backend, url=other)
    with pytest.raises(ValueError, match="credentials are given for any url but OpenRouter's own"):
        ChatCompletions(model="m", url=other, routing=False, **kw)
    moved = copy.deepcopy(backend)
    moved.url = other
    with pytest.raises(ChatCompletionsError, match="give the backend credentials for it"):
        asyncio.run(moved([Message("user", "hi")]))
    assert sent == []
    # another variable at another url is the caller's own choice, and goes out
    mine = dataclasses.replace(backend, url=other, credentials=Environment("EXAMPLE_API_KEY"))
    monkeypatch.setenv("EXAMPLE_API_KEY", "sk-made.up.example.key.0123456789")
    assert asyncio.run(mine([Message("user", "hi")])) == "sent"
    (req,) = sent
    assert req.full_url == other


def test_openrouters_key_from_any_provider_is_refused_at_another_address(monkeypatch):
    # the guard follows the key, not the provider: one written by hand that hands over the value of
    # OPENROUTER_API_KEY, or wraps the default, is refused before anything is sent
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-made.up.router.key.0123456789")
    sent = _recording(monkeypatch, _ok("sent"), _ok("sent"))
    other = "https://api.example.com/v1/chat/completions"
    wrapped = Environment("OPENROUTER_API_KEY")

    async def later():
        return wrapped()

    for provider in (lambda: os.environ["OPENROUTER_API_KEY"], later, lambda: wrapped()):
        backend = ChatCompletions(model="m", url=other, routing=False, credentials=provider)
        with pytest.raises(ChatCompletionsError, match="give the backend credentials for it"):
            asyncio.run(backend([Message("user", "hi")]))
        assert backend.calls[-1]["attempts"] == 0
    assert sent == []
    # another key at the other address goes out, and OpenRouter's key at OpenRouter's own address
    mine = ChatCompletions(
        model="m", url=other, routing=False, credentials=lambda: "sk-made.up.example.key.0123456789"
    )
    assert asyncio.run(mine([Message("user", "hi")])) == "sent"
    home = ChatCompletions(
        model="m", routing=False, credentials=lambda: os.environ["OPENROUTER_API_KEY"]
    )
    assert asyncio.run(home([Message("user", "hi")])) == "sent"
    assert [r.full_url for r in sent] == [other, mod.URL]


@pytest.mark.parametrize("later", ["unset", "changed"])
def test_openrouters_key_kept_by_a_provider_is_refused_after_the_variable_moves(monkeypatch, later):
    # a key in OpenRouter's own form is OpenRouter's wherever it came from: a provider that read it
    # once and kept it cannot carry it elsewhere after the variable is unset or changed
    kept = "sk-or-v1-made.up.router.key.0123456789"
    monkeypatch.setenv("OPENROUTER_API_KEY", kept)
    provider = (lambda key: lambda: key)(os.environ["OPENROUTER_API_KEY"])
    if later == "unset":
        monkeypatch.delenv("OPENROUTER_API_KEY")
    else:
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-made.up.other.key.0123456789")
    sent = _recording(monkeypatch, _ok("sent"))
    other = "https://api.example.com/v1/chat/completions"
    backend = ChatCompletions(model="m", url=other, routing=False, credentials=provider)
    with pytest.raises(ChatCompletionsError, match="is OpenRouter's key"):
        asyncio.run(backend([Message("user", "hi")]))
    assert sent == [] and backend.calls[-1]["attempts"] == 0
    home = ChatCompletions(model="m", routing=False, credentials=provider)
    assert asyncio.run(home([Message("user", "hi")])) == "sent"
    assert [r.full_url for r in sent] == [mod.URL]


@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_on_windows_the_variable_is_named_in_any_case(monkeypatch, platform):
    # Windows reads an environment variable's name in any case, so another spelling there is the same
    # key; elsewhere it is another variable, the caller's to point where they choose
    monkeypatch.setattr(mod, "os", types.SimpleNamespace(name=platform, environ=os.environ))
    other = "https://api.example.com/v1/chat/completions"
    spelled = Environment("openrouter_api_key")
    if platform == "nt":
        with pytest.raises(
            ValueError, match="credentials are given for any url but OpenRouter's own"
        ):
            ChatCompletions(model="m", url=other, routing=False, credentials=spelled)
    else:
        backend = ChatCompletions(model="m", url=other, routing=False, credentials=spelled)
        assert backend.credentials == spelled


def test_an_address_is_checked_again_at_the_request():
    # the endpoint is a field anyone can set after construction
    with pytest.raises(ValueError, match="url is an https address"):
        mod._post(b"{}", "sk-made.up", 5.0, "http://api.example.com/v1/chat/completions")


def test_openrouters_own_fields_are_refused_without_routing():
    with pytest.raises(ValueError, match="routing=True"):
        ChatCompletions(model="m", routing=False, provider={"order": ["DeepSeek"]})
    with pytest.raises(ValueError, match="routing=True"):
        ChatCompletions(model="m", routing=False, reasoning={"enabled": False})


def test_an_unknown_name_for_the_output_limit_is_refused():
    with pytest.raises(ValueError, match="limit_field"):
        ChatCompletions(model="m", limit_field="max_output_tokens")


def test_without_routing_the_request_carries_no_openrouter_field_or_header(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-made.up.deepseek.key.0123456789")
    sent = _recording(monkeypatch, _ok("fine"))
    backend = CATALOG.resolve("deepseek/deepseek-chat").backend
    assert asyncio.run(backend([Message("user", "hi")])) == "fine"
    (req,) = sent
    assert req.full_url == "https://api.deepseek.com/v1/chat/completions"
    body = json.loads(req.data)
    assert body["model"] == "deepseek-chat"
    assert "usage" not in body and "provider" not in body and "reasoning" not in body
    assert body["max_tokens"] == 32768
    headers = {k.lower(): v for k, v in req.header_items()}
    assert headers["authorization"] == "Bearer sk-made.up.deepseek.key.0123456789"
    assert "http-referer" not in headers and "x-title" not in headers


def test_openrouter_still_sends_its_usage_field_and_attribution(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-made.up.router.key.0123456789")
    sent = _recording(monkeypatch, _ok("fine"))
    asyncio.run(CATALOG.resolve("openrouter/x/y").backend([Message("user", "hi")]))
    (req,) = sent
    assert req.full_url == "https://openrouter.ai/api/v1/chat/completions"
    assert json.loads(req.data)["usage"] == {"include": True}
    headers = {k.lower(): v for k, v in req.header_items()}
    assert headers["x-title"] == "lionagi" and "http-referer" in headers


def test_openai_is_sent_the_output_limit_under_its_newer_name(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-made.up.openai.key.0123456789")
    sent = _recording(monkeypatch, _ok("fine"))
    asyncio.run(CATALOG.resolve("openai/gpt-6", max_tokens=1000).backend([Message("user", "hi")]))
    body = json.loads(sent[0].data)
    assert body["max_completion_tokens"] == 1000 and "max_tokens" not in body


def test_a_local_server_is_sent_no_key_and_its_text_is_not_rewritten(monkeypatch):
    # no credential provider is asked, and a variable that happens to be set is not read
    monkeypatch.setenv("OPENAI_API_KEY", "sk-made.up.openai.key.0123456789")
    said = "x" * 40  # with an empty key every run of text would have matched
    sent = _recording(monkeypatch, _ok(said))
    backend = CATALOG.resolve("ollama/llama3.3").backend
    assert backend.credentials is None
    assert asyncio.run(backend([Message("user", "hi")])) == said
    (req,) = sent
    assert req.full_url == "http://localhost:11434/v1/chat/completions"
    assert "authorization" not in {k.lower() for k, _ in req.header_items()}
    assert "key_redacted" not in backend.calls[-1]


def test_a_refusal_from_a_local_server_keeps_its_text_whole(monkeypatch):
    body = io.BytesIO(b"model 'llama3.3' not found, try pulling it first")
    refusal = mod.urllib.error.HTTPError(
        "http://localhost:11434/v1/chat/completions", 404, "Not Found", {}, body
    )
    _recording(monkeypatch, refusal)
    backend = CATALOG.resolve("ollama/llama3.3", retries=0).backend
    with pytest.raises(ChatCompletionsError) as e:
        asyncio.run(backend([Message("user", "hi")]))
    assert str(e.value) == "HTTP 404: model 'llama3.3' not found, try pulling it first"
    assert body.closed


@pytest.mark.parametrize(
    ("name", "url", "variable"),
    [
        ("openai", "https://api.openai.com/v1/chat/completions", "OPENAI_API_KEY"),
        ("deepseek", "https://api.deepseek.com/v1/chat/completions", "DEEPSEEK_API_KEY"),
        ("groq", "https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY"),
        (
            "nvidia_nim",
            "https://integrate.api.nvidia.com/v1/chat/completions",
            "NVIDIA_NIM_API_KEY",
        ),
        ("nvidia", "https://integrate.api.nvidia.com/v1/chat/completions", "NVIDIA_NIM_API_KEY"),
        ("perplexity", "https://api.perplexity.ai/chat/completions", "PERPLEXITY_API_KEY"),
        ("ollama", "http://localhost:11434/v1/chat/completions", None),
        ("openrouter", "https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY"),
    ],
)
def test_each_provider_resolves_to_its_own_server_and_key(name, url, variable):
    backend = CATALOG.resolve(name, "some-model").backend
    assert isinstance(backend, ChatCompletions)
    assert backend.url == url and backend.model == "some-model"
    assert backend.routing is (name == "openrouter")
    if variable is None:
        assert backend.credentials is None
    else:
        assert backend.credentials.variable == variable


def test_a_caller_can_still_hand_a_provider_its_own_credentials():
    from lionagi.backends.credentials import Environment

    mine = Environment("MY_GROQ_KEY")
    assert CATALOG.resolve("groq/m", credentials=mine).backend.credentials is mine


def test_tools_are_specs_each_offered_under_one_name_the_protocol_takes():
    # lionagi ADR-0157 D3: the schemas come from the specs alone, a dotted command offered with `__`
    class Read(BaseModel):
        __spec_name__ = "fs.read"
        path: str

    class Clash(BaseModel):
        __spec_name__ = "fs__read"
        path: str

    class Spaced(BaseModel):
        __spec_name__ = "has space"

    model = ChatCompletions(model="m", tools=[Read])
    assert model.tools == (Read,) and model._names == {"fs__read": "fs.read"}
    assert model._schemas == [
        {
            "type": "function",
            "function": {"name": "fs__read", "parameters": Read.model_json_schema()},
        }
    ]
    with pytest.raises(TypeError, match="tools are specs"):
        ChatCompletions(model="m", tools=(dict,))
    with pytest.raises(ValueError, match="both offered as 'fs__read'"):
        ChatCompletions(model="m", tools=(Read, Clash))
    with pytest.raises(ValueError, match="no name a tool schema takes"):
        ChatCompletions(model="m", tools=(Spaced,))


def test_a_tool_is_offered_only_where_every_call_to_it_is_written_back_as_its_command():
    from pydantic import Field

    class Dashed(BaseModel):
        __spec_name__ = "page-fetch"  # the protocol takes it; the parser reads no such command

    class Reserved(BaseModel):
        __spec_name__ = "unoffered_tool"

    class Unread(BaseModel):
        __spec_name__ = "unread_arguments"

    class Aliased(BaseModel):
        url: str = Field(alias="page-url")

    class Keyworded(BaseModel):
        source: str = Field(alias="from")

    for spec in (Dashed, Reserved, Unread):
        with pytest.raises(ValueError, match="no name a call is written back under"):
            ChatCompletions(model="m", tools=(spec,))
    for spec, field in ((Aliased, "page-url"), (Keyworded, "from")):
        with pytest.raises(ValueError, match=f"cannot name bare: \\['{field}'\\]"):
            ChatCompletions(model="m", tools=(spec,))


def test_a_refused_address_is_named_without_what_could_carry_a_key():
    with pytest.raises(ValueError) as e:
        ChatCompletions(
            model="m",
            url="https://user:hunter2@api.example.com/v1/chat?key=abc123#frag",
            credentials=None,
        )
    said = str(e.value)
    assert "api.example.com/v1/chat" in said
    assert not any(part in said for part in ("hunter2", "user:", "abc123", "frag"))
