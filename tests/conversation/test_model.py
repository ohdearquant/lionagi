"""`iModel`, the way to name a model (ADR-0158 D6)."""

import copy
import json
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, SecretStr

from lionagi import Branch, Builder, Session
from lionagi.backends import CATALOG, CatalogError
from lionagi.backends._call import BackendError
from lionagi.backends.credentials import CredentialError, Key
from lionagi.config import settings
from lionagi.conversation.model import iModel
from lionagi.ln import _http
from lionagi.runtime.actor import Message

from ._programs import settle

ASKED = [Message(role="system", content="S"), Message(role="user", content="hi")]
VARIABLES = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY")


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch):
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)


def body(made, /, **options):
    return made.backend(options).body(ASKED)


# naming


@pytest.mark.parametrize(
    ("given", "provider", "model"),
    [
        ({"model": "openai/gpt-4.1-nano"}, "openai", "gpt-4.1-nano"),
        ({"provider": "openai", "model": "gpt-4o"}, "openai", "gpt-4o"),
        ({"model": "gpt-4o"}, "openai", "gpt-4o"),  # the settings name the provider
        ({}, "openai", "gpt-4.1-mini"),  # and the model
        ({"provider": "openai"}, "openai", "gpt-4.1-mini"),
        ({"model": "openrouter/deepseek/deepseek-v4"}, "openrouter", "deepseek/deepseek-v4"),
        ({"provider": "open-router", "model": "a/b"}, "openrouter", "a/b"),
        ({"provider": "nim", "model": "meta/llama"}, "nvidia_nim", "meta/llama"),
        ({"provider": "anthropic", "model": "claude-opus-5-5"}, "anthropic", "claude-opus-5-5"),
        ({"model": "ollama/deepseek-r1:1.5b"}, "ollama", "deepseek-r1:1.5b"),
        (
            {"provider": "openai", "endpoint": "response", "model": "gpt-4o"},
            "openai_responses",
            "gpt-4o",
        ),
        ({"provider": "anthropic", "endpoint": "messages", "model": "m"}, "anthropic", "m"),
    ],
)
def test_a_model_is_named_the_ways_1x_names_it(given, provider, model):
    made = iModel(**given)
    assert (made.provider, made.model, made.model_name) == (provider, model, model)
    assert not made.is_cli
    assert made.backend().model == model


def test_the_first_four_arguments_keep_their_places():
    made = iModel("openai", "http://localhost:8080/v1", "chat", "a.made.up.key", model="m")
    assert made.backend().url == "http://localhost:8080/v1/chat/completions"
    assert made.backend().credentials() == Key(
        "a.made.up.key", source="the api_key given to iModel"
    )


def test_a_wrong_name_fails_where_the_model_is_named():
    with pytest.raises(CatalogError, match="no provider 'nope' in this catalog"):
        iModel(model="nope/m")
    with pytest.raises(ValueError, match="no model named for groq"):
        iModel(provider="groq")
    with pytest.raises(ValueError, match="a model is named by text"):
        iModel(model=" ")
    with pytest.raises(ValueError, match="openai has no endpoint 'embeddings'"):
        iModel(provider="openai", endpoint="embeddings", model="m")
    with pytest.raises(TypeError, match="takes the name of an endpoint"):
        iModel(provider="openai", endpoint=object(), model="m")
    with pytest.raises(CatalogError, match=r"'exa' is not in lionagi 2: use the web tools"):
        iModel(provider="exa", endpoint="chat", model="m")
    with pytest.raises(CatalogError, match="'pi' is not in lionagi 2: lionagi 1.x runs it"):
        iModel(provider="pi", model="m")


# another server


def test_a_known_provider_at_another_address_is_sent_that_providers_requests(monkeypatch):
    made = iModel(provider="openai", base_url="http://localhost:8080/v1/", model="my-model")
    backend = made.backend()
    assert backend.url == "http://localhost:8080/v1/chat/completions"
    assert backend.credentials is None  # no key is set, and none is made up
    assert body(made, max_tokens=5)["max_completion_tokens"] == 5
    monkeypatch.setenv("OPENAI_API_KEY", "a.made.up.key")
    again = iModel(provider="openai", base_url="https://gateway.example/v1", model="m").backend()
    assert again.credentials.variable == "OPENAI_API_KEY"
    whole = iModel(
        provider="openai", base_url="https://gateway.example/v1/chat/completions", model="m"
    )
    assert whole.backend().url == "https://gateway.example/v1/chat/completions"


def test_the_key_of_ollama_is_sent_to_ollamas_own_server_alone(monkeypatch):
    def asked(**given):
        return iModel(provider="ollama", model="m", **given).backend().credentials

    hosted = {"base_url": "https://ollama.com/v1"}
    assert asked(**hosted) is None
    monkeypatch.setenv("OLLAMA_API_KEY", "a.made.up.key")
    assert asked(**hosted)().value == "a.made.up.key"
    assert asked(**hosted, api_key="another.key")().value == "another.key"
    assert asked() is None
    for url in (
        "http://127.0.0.1:11500/v1",
        "https://ollama.example/v1",
        "https://ollama.com.example/v1",
    ):
        assert asked(base_url=url) is None, url
        assert asked(base_url=url, api_key="OLLAMA_API_KEY")().value == "a.made.up.key", url
    stored = iModel(provider="ollama", model="m", **hosted).to_dict()
    assert iModel.from_dict(stored).backend().credentials is None


@pytest.mark.parametrize(
    ("provider", "path", "own"),
    [
        ("anthropic", "/messages", "https://api.anthropic.com/v1/messages"),
        ("openai_responses", "/responses", "https://api.openai.com/v1/responses"),
        ("gemini", "/models", "https://generativelanguage.googleapis.com/v1beta/models"),
    ],
)
def test_a_gateway_that_speaks_a_providers_own_protocol_is_named_by_its_address(
    monkeypatch, provider, path, own
):
    there = {"provider": provider, "model": "m", "base_url": "https://gateway.example/v1"}
    at = iModel(**there, max_tokens=5)
    assert at.backend().url == f"https://gateway.example/v1{path}"
    assert at.backend().credentials is None  # no key is set, and none is made up
    assert body(at) == body(iModel(provider=provider, model="m", max_tokens=5))
    whole = iModel(**there | {"base_url": f"http://127.0.0.1:8000{path}/"})
    assert whole.backend().url == f"http://127.0.0.1:8000{path}"

    # the provider's own variable is sent there, as with every provider, and no key to a stored address
    variable = iModel(provider=provider, model="m").backend().credentials.variable
    monkeypatch.setenv(variable, "a.made.up.key")
    assert iModel(**there).backend().credentials.variable == variable
    assert iModel.from_dict(iModel(**there).to_dict()).backend().credentials is None
    given = iModel(**there, api_key="another.key")
    assert given.backend().credentials().value == "another.key" and given.copy().base_url
    server = own.partition("/v1")[0]
    assert iModel(**there | {"base_url": server}).backend().url == own


def test_openrouters_key_is_never_sent_to_another_address(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "a.made.up.key")
    with pytest.raises(
        ValueError, match="credentials are given for any url but the provider's own"
    ):
        iModel(provider="openrouter", base_url="https://gateway.example/v1", model="m")


def test_a_provider_the_catalog_does_not_hold_needs_to_be_said_to_be_compatible():
    given = {"base_url": "http://127.0.0.1:8000/v1", "model": "meta-llama/Llama-3.1-8B"}
    with pytest.raises(
        ValueError, match="'meta-llama' is no provider the catalog holds: pass openai_"
    ):
        iModel(**given)
    with pytest.raises(ValueError, match="'vllm' is no provider the catalog holds"):
        iModel(provider="vllm", **given)
    named = iModel(provider="vllm", openai_compatible=True, **given)
    assert (named.provider, named.model) == ("vllm", "meta-llama/Llama-3.1-8B")
    unnamed = iModel(openai_compatible=True, **given)  # its models keep a slash of their own
    assert unnamed.model == "meta-llama/Llama-3.1-8B"
    assert unnamed.backend().credentials is None and unnamed.backend().routing is False
    keyed = iModel(openai_compatible=True, api_key="EMPTY", **given)
    assert keyed.backend().credentials().value == "EMPTY"


def test_an_address_that_cannot_be_used_is_refused_when_the_model_is_named():
    for address in ("ftp://gateway.example/v1", "http://a:b@10.0.0.7/v1", "10.0.0.7:8000/v1"):
        with pytest.raises(ValueError, match="url is an https address, or http address") as refused:
            iModel(provider="openai", base_url=address, model="m")
        assert "a:b" not in str(refused.value)
    for ending in ("?k=v", "#there", "?", "#"):
        with pytest.raises(ValueError, match="no query and no fragment"):
            iModel(provider="openai", base_url=f"https://gateway.example/v1{ending}", model="m")


# keys


def test_a_key_is_the_text_a_variables_name_or_a_function(monkeypatch):
    monkeypatch.setenv("MY_KEY", "a.made.up.key")
    held = iModel(model="openai/m", api_key="MY_KEY").backend().credentials
    assert held.variable == "MY_KEY"
    for given in ("another.key", SecretStr("another.key")):
        assert (
            iModel(model="openai/m", api_key=given).backend().credentials().value == "another.key"
        )

    async def ask():
        return "asked.for"

    assert iModel(model="openai/m", api_key=ask).backend().credentials is ask
    for none in (None, ""):
        own = iModel(model="openai/m", api_key=none).backend().credentials
        assert own.variable == "OPENAI_API_KEY"
    with pytest.raises(TypeError, match="api_key is a key, the name"):
        iModel(model="openai/m", api_key=3)


@pytest.fixture
def dotenv(monkeypatch, tmp_path):
    """Two dotenv files the settings are read from, not written yet: the second overrides the first."""
    files = (tmp_path / "home.env", tmp_path / "here.env")
    monkeypatch.setattr(settings, "_dotenv_files", files)
    return files


def key(made):
    return made.backend().credentials()


def test_a_key_is_read_from_a_dotenv_file_when_the_environment_has_none(monkeypatch, dotenv):
    home, here = dotenv
    made = iModel(model="openai/m")
    with pytest.raises(CredentialError, match="OPENAI_API_KEY: not in the environment, nor in a"):
        key(made)
    home.write_text("OPENAI_API_KEY=of.home\nMINE=of.mine\n")
    assert key(made).value == "of.home"
    here.write_text("openai_api_key='of.here'\n")
    assert (key(made).value, key(made).source) == ("of.here", "OPENAI_API_KEY in a dotenv file")
    assert key(iModel(model="openai/m", api_key="MINE")).value == "of.mine"
    assert "of.here" not in repr(vars(made)) + repr(made.backend()) + json.dumps(made.to_dict())
    monkeypatch.setenv("OPENAI_API_KEY", "of.environment")
    assert key(made).value == "of.environment"
    monkeypatch.setenv("OPENAI_API_KEY", "")  # set to nothing, it still overrides the files
    with pytest.raises(CredentialError, match="OPENAI_API_KEY: not in the environment"):
        key(made)


def test_another_server_is_sent_the_key_a_dotenv_file_holds(dotenv):
    given = {"provider": "openai", "base_url": "https://gateway.example/v1", "model": "m"}
    assert iModel(**given).backend().credentials is None
    dotenv[0].write_text("OPENAI_API_KEY=of.home\n")
    made = iModel(**given)
    assert key(made).value == "of.home"
    assert iModel.from_dict(made.to_dict()).backend().credentials is None


def test_the_name_of_a_providers_variable_is_never_sent_as_a_key(dotenv):
    made = iModel(model="openai/m", api_key="GROQ_API_KEY")
    with pytest.raises(CredentialError, match="GROQ_API_KEY: not in the environment"):
        key(made)


@pytest.mark.parametrize("where", ["environment", "dotenv"])
def test_accounts_with_budgets_are_refused_and_not_ignored(monkeypatch, dotenv, where):
    def say(accounts):
        if where == "environment":
            monkeypatch.setenv("ANTHROPIC_ACCOUNTS", accounts)
        else:
            dotenv[0].write_text(f"ANTHROPIC_ACCOUNTS='{accounts}'\n")

    say('[{"name": "a", "key_env": "KEY_A", "budget_usd": "5"}]')
    with pytest.raises(ValueError, match="ANTHROPIC_ACCOUNTS is set, and lionagi 2 neither"):
        iModel(model="anthropic/m")
    assert key(iModel(model="anthropic/m", api_key="a.made.up.key")).value == "a.made.up.key"
    iModel(model="openai/m")
    say("[]")
    iModel(model="anthropic/m")


def test_a_key_is_never_shown_or_written():
    made = iModel(model="openai/m", api_key="a.made.up.key", temperature=0.2)
    shown = [repr(made), repr(made.backend()), json.dumps(made.to_dict()), repr(vars(made))]
    assert not [text for text in shown if "made.up" in text]


# options


def test_a_plain_request_holds_what_1x_sends_and_no_limit_unless_one_is_asked_for():
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}]
    assert body(iModel(model="openai/gpt-4o")) == {"model": "gpt-4o", "messages": messages}
    responses = iModel(provider="openai", endpoint="responses", model="m")
    typed = [{"type": "message", **m} for m in messages]
    assert body(responses) == {"model": "m", "input": typed, "store": False}
    assert body(iModel(model="gemini/m"))["generationConfig"] == {}
    # Anthropic refuses a request without one
    assert body(iModel(model="anthropic/m"))["max_tokens"] == 32768


def test_an_option_is_the_backends_setting_or_a_field_of_the_request():
    made = iModel(model="openai/m", temperature=0.2, timeout=9, max_retries=1, seed=7, stop="X")
    backend = made.backend({"top_p": 0.5})
    assert (backend.temperature, backend.timeout, backend.retries) == (0.2, 9, 1)
    sent = backend.body(ASKED)
    assert (sent["temperature"], sent["seed"], sent["top_p"], sent["stop"]) == (0.2, 7, 0.5, ["X"])
    assert "timeout" not in sent and "max_retries" not in sent
    assert "top_p" not in body(made)  # an option of one chat is that chat's


def test_an_option_of_one_chat_goes_over_the_models_and_none_takes_it_back():
    made = iModel(model="openai/m", temperature=0.2, seed=7)
    sent = body(made, temperature=0.9, seed=None, model="other")
    assert (sent["temperature"], sent["model"]) == (0.9, "other") and "seed" not in sent
    assert "temperature" not in body(made, temperature=None)
    assert body(made)["seed"] == 7


def test_a_providers_own_names_reach_the_setting_they_stand_for():
    for name in ("max_tokens", "max_completion_tokens"):
        assert body(iModel(model="openai/m", **{name: 5}))["max_completion_tokens"] == 5
    assert body(iModel(model="groq/m", max_tokens=5))["max_tokens"] == 5
    responses = iModel(provider="openai", endpoint="response", model="m", max_output_tokens=5)
    assert body(responses)["max_output_tokens"] == 5
    claude = iModel(model="anthropic/m", max_tokens=5, stop_sequences=["X"], top_k=3)
    sent = body(claude)
    assert (sent["max_tokens"], sent["stop_sequences"], sent["top_k"]) == (5, ["X"], 3)
    search = [
        {"type": "web_search_20260209", "name": "web_search"}
    ]  # a tool the provider runs itself
    assert body(iModel(model="anthropic/m", tools=search))["tools"] == search
    # a server that is not OpenRouter may have a `reasoning` of its own
    assert body(iModel(model="groq/m", reasoning={"a": 1}))["reasoning"] == {"a": 1}
    gemini = iModel(model="gemini/m", max_tokens=5, generationConfig={"topP": 0.9})
    assert body(gemini)["generationConfig"] == {"maxOutputTokens": 5, "topP": 0.9}


def test_prompt_caching_is_on_for_anthropic_unless_it_is_turned_off():
    def marks(**options):
        return json.dumps(body(iModel(model="anthropic/m", **options))).count("cache_control")

    assert marks() == marks(prompt_caching=True) == 2
    assert marks(prompt_caching=False) == 0
    assert "prompt_caching" not in body(iModel(model="openai/m", prompt_caching=True))


@pytest.mark.parametrize(
    ("options", "error", "match"),
    [
        ({"messages": []}, ValueError, "extra names messages, which the backend writes itself"),
        ({"stream": True}, ValueError, "extra asks for a stream"),
        ({"hook_registry": {}}, TypeError, "hook_registry is not an option .* `before`"),
        ({"limit_requests": 5}, TypeError, "concurrency_limit bounds the calls"),
        ({"provider_catalog": {}}, TypeError, "give the Branch a backend"),
        (
            {"liveness_timeout": 5},
            TypeError,
            "liveness_timeout is not .* the `timeout` of the model",
        ),
        ({"idle_timeout": 5}, TypeError, "idle_timeout is not .* the `timeout` of the model"),
        ({"auth_type": "bearer"}, TypeError, "a setting of a 1.x connection"),
        ({"allow_local_network": True}, TypeError, "leave it out, an address of the local network"),
        ({"headers": [("a", "b")]}, TypeError, "headers are a mapping of names to values"),
        ({"headers": {"Host": "b"}}, ValueError, "the client writes the header 'Host' itself"),
        ({"url": "https://x"}, TypeError, "url is not an option of a request"),
        ({"cache_control": True}, TypeError, "lionagi 2 keeps none"),
    ],
)
def test_an_option_that_cannot_be_sent_is_refused_when_the_model_is_named(options, error, match):
    with pytest.raises(error, match=match):
        iModel(model="openai/m", **options)
    with pytest.raises(error, match=match):
        iModel(model="openai/m").backend(options)


def test_a_1x_argument_left_at_none_is_no_option():
    made = iModel(model="openai/m", hook_registry=None, limit_requests=None, auth_type=None)
    assert made.options == {}


@pytest.mark.parametrize("name", ["headers", "extra_headers", "default_headers"])
def test_headers_go_with_the_requests_of_a_model_and_a_call_adds_its_own(name):
    made = iModel(model="openai/m", **{name: {"X-Team": "blue", "X-Trace": "1"}})
    assert made.backend().headers == {"X-Team": "blue", "X-Trace": "1"}
    assert "headers" not in body(made) and name not in body(made)
    of_a_call = made.backend({"extra_headers": {"x-trace": "2"}}).headers
    assert of_a_call == {"X-Team": "blue", "x-trace": "2"}
    assert made.backend({name: None}).headers is None
    assert made.backend({name: {}}).headers == made.options["headers"]
    assert made.backend().headers == made.copy().backend().headers == made.options["headers"]
    both = iModel(model="openai/m", default_headers={"a": "1", "b": "1"}, extra_headers={"B": "2"})
    assert both.backend().headers == {"a": "1", "B": "2"}


@pytest.mark.parametrize(
    "name, other, value",
    [("headers", "extra_headers", {"X-Trace": "2"}), ("max_tokens", "max_completion_tokens", 5)],
)
def test_a_none_under_another_name_takes_nothing_from_what_was_given(name, other, value):
    for options in (
        {name: value, other: None},
        {other: None, name: value},
        {other: value, name: None},
    ):
        assert getattr(iModel(model="openai/m", **options).backend(), name) == value
        assert getattr(iModel(model="openai/m").backend(options), name) == value


def test_a_description_holds_the_names_of_the_headers_and_is_refused_without_their_values():
    given = {"X-Gateway-Auth": "a.made.up.word", "X-Team": "blue"}
    data = iModel(model="openai/m", headers=given, temperature=0.5).to_dict()
    assert data["options"] == {"temperature": 0.5, "headers": ["X-Gateway-Auth", "X-Team"]}
    kept = json.loads(json.dumps(data))
    with pytest.raises(ValueError, match="give headers= with X-Gateway-Auth, X-Team"):
        iModel.from_dict(data)
    assert data == kept  # what was read is left as it was
    assert iModel.from_dict(data, headers=given).backend().headers == given
    assert iModel.from_dict(data, headers={}).backend().headers is None  # asked for without them
    plain = iModel(model="openai/m").to_dict()
    assert iModel.from_dict(plain, headers=given).backend().headers == given
    # no value is taken from a description, under any name
    for name in ("headers", "extra_headers", "default_headers"):
        with pytest.raises(ValueError, match=name) as refused:
            iModel.from_dict({**plain, "options": {name: {"X-A": "a.made.up.word"}}})
        assert "made.up" not in str(refused.value)


def test_a_command_line_agent_takes_no_headers():
    with pytest.raises(TypeError, match="Codex does not take headers; it takes"):
        iModel(model="codex/m", headers={"X-Team": "blue"})


def test_numbers_that_bound_something_are_checked():
    for name in ("max_input_tokens", "concurrency_limit"):
        for bad in (0, True, 2.0, "5"):
            with pytest.raises(ValueError, match=f"{name} is an integer of 1 or more"):
                iModel(model="openai/m", **{name: bad})
    with pytest.raises(ValueError, match="tool_result_max_chars is an integer of 1024 or more"):
        iModel(model="openai/m", tool_result_max_chars=1000)


def test_a_call_may_take_as_long_as_in_1x_unless_the_model_says_otherwise(tmp_path):
    for name in ("openai/m", "anthropic/m", "gemini/m"):
        assert iModel(model=name).backend().timeout == 600
    agent = iModel(model="codex/m", cli=str(tmp_path / "agent"))
    assert agent.backend().timeout == 3600 and agent.backend({"timeout": 9}).timeout == 9


def test_the_input_ceiling_is_the_callers_and_none_is_checked_without_one():
    assert iModel(model="anthropic/claude-opus-5-5").backend().max_input_tokens is None
    assert iModel(model="openai/m", max_input_tokens=900).backend().max_input_tokens == 900


# one backend per run


def test_each_run_has_its_own_calls_and_what_a_run_learned_is_kept():
    made = iModel(model="openai/m")
    first, second = made.backend(), made.backend()
    first.calls.append({})
    assert second.calls == [] and made.backend().calls == []
    first._input_scale = 1.4
    made.learned(first)
    made.learned(second)  # which counted nothing
    assert made.backend()._input_scale == 1.4
    made.learned(lambda messages: "")  # any backend may be a function


@pytest.mark.parametrize("provider", ["openai", "openai_responses", "anthropic", "gemini"])
def test_native_tools_offers_the_profiles_specs(provider):
    class Look(BaseModel):
        """Looks."""

        at: str

    made = iModel(model=f"{provider}/m", native_tools=True)
    assert "tools" not in body(made)
    assert "Looks." in str(made.backend(specs=(Look,)).body(ASKED)["tools"])
    assert "tools" not in iModel(model=f"{provider}/m").backend(specs=(Look,)).body(ASKED)


# command-line agents


def test_a_command_line_agent_is_named_without_its_program_being_there(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    for name in ("claude_code", "claude-code", "claude"):
        made = iModel(provider=name, model="sonnet")
        assert (made.provider, made.model, made.is_cli) == ("claude_code", "sonnet", True)
    for name in ("codex", "openai-codex"):
        assert iModel(provider=name).provider == "codex"
    with pytest.raises(RuntimeError, match="claude CLI not found on PATH"):
        iModel(provider="claude").backend()


def test_a_command_line_agents_model_may_end_in_an_effort(tmp_path):
    program = str(tmp_path / "agent")
    made = iModel(model="codex/gpt-6-luna-high", cli=program)
    assert (made.model, made.options["effort"]) == ("gpt-6-luna", "high")
    assert made.backend().effort == "high" and made.backend().cli == program
    given = iModel(model="claude_code/opus-xhigh", effort="low", cli=program)
    assert (given.model, given.backend().effort) == ("opus", "low")
    assert iModel(provider="codex", reasoning_effort="max").options == {"effort": "max"}
    # a provider's model is sent as it is written
    assert iModel(model="openai/some-model-high").model == "some-model-high"


def test_a_command_line_agent_refuses_what_it_does_not_take():
    with pytest.raises(
        TypeError, match="ClaudeCode does not take top_p; it takes cli, effort, env"
    ):
        iModel(provider="claude", top_p=0.5)
    for given in ({"base_url": "https://x"}, {"max_input_tokens": 5}, {"native_tools": True}):
        with pytest.raises(ValueError, match="is a command-line agent and takes no"):
            iModel(provider="codex", **given)
    with pytest.raises(ValueError, match="codex signs in by itself"):
        iModel(provider="codex", api_key="a.made.up.key")
    with pytest.raises(ValueError, match="codex has no endpoint 'responses'"):
        iModel(provider="codex", endpoint="responses")


def test_three_calls_of_an_agent_go_at_once_unless_the_model_says_otherwise():
    assert iModel(provider="codex")._slots.limit == 3
    assert iModel(provider="codex", concurrency_limit=1)._slots.limit == 1
    assert iModel(model="openai/m")._slots is None  # a provider bounds its own


@pytest.mark.parametrize("limit", [1, 2])
@pytest.mark.parametrize("kind", ["agent", "provider", "read-back"])
async def test_the_operations_of_a_flow_stay_in_the_limit_of_their_model(monkeypatch, kind, limit):
    """Each runs on a clone, and the clones of an agent's Branch had a limit each."""
    under_way = most = 0

    async def backend(_):
        nonlocal under_way, most
        under_way += 1
        most = max(most, under_way)
        await settle()
        under_way -= 1
        return "ok"

    monkeypatch.setattr(iModel, "backend", lambda *_, **__: backend)
    name = "codex/m" if kind == "agent" else "openai/m"
    branch = Branch(chat_model=iModel(model=name, concurrency_limit=limit))
    if kind == "read-back":
        branch = Branch.from_dict(branch.to_dict())
    builder = Builder()
    asked = [
        builder.add_operation("communicate", instruction="Go", depends_on=[]) for _ in range(5)
    ]
    told = await Session(default_branch=branch).flow(builder.get_graph())
    assert [told["operation_results"][uid] for uid in asked] == ["ok"] * 5 and most == limit


def test_clones_on_several_threads_ask_first_and_get_one_model(monkeypatch):
    read = iModel.from_dict

    def slowly(data):
        time.sleep(0.02)
        return read(data)

    monkeypatch.setattr(iModel, "from_dict", slowly)
    saved = Branch(chat_model=iModel(model="openai/m", concurrency_limit=1)).to_dict()
    branch = Branch.from_dict(saved)
    clones = [branch.clone() for _ in range(4)]
    with ThreadPoolExecutor(4) as threads:
        made = list(threads.map(lambda clone: clone.chat_model, clones))
    assert {id(model) for model in made} == {id(branch.chat_model)}


def test_what_a_run_read_of_the_agents_program_is_kept(tmp_path):
    made = iModel(provider="codex", cli=str(tmp_path / "agent"))
    ran = made.backend()
    ran._checked = program = object()
    made.learned(ran)
    assert made.backend()._checked is program


# written and read back


def test_a_description_is_plain_data_and_comes_back():
    made = iModel(
        provider="openai",
        endpoint="response",
        model="m",
        max_input_tokens=9_000,
        concurrency_limit=2,
        provider_metadata={"a": 1},
        temperature=0.2,
        top_p=0.9,
    )
    data = json.loads(json.dumps(made.to_dict()))
    assert data["options"] == {"temperature": 0.2, "top_p": 0.9}
    back = iModel.from_dict(data)
    assert back.to_dict() == made.to_dict() and back.id == made.id
    assert back.backend().body(ASKED) == made.backend().body(ASKED)
    for given in ({}, {"model": "codex/gpt-6-luna-high"}, {"model": "anthropic/claude-opus-5-5"}):
        made = iModel(**given)
        assert iModel.from_dict(made.to_dict()).to_dict() == made.to_dict()


@pytest.mark.parametrize("user", ["someone:a-made-up-word", "a-made-up-word"])
@pytest.mark.parametrize("provider", ["openai", "mine", "anthropic", "gemini", "codex"])
def test_no_model_has_an_address_with_a_user_in_it(provider, user, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "a.made.up.key")
    given = {"model": "m", "openai_compatible": provider == "mine"}
    with pytest.raises(ValueError) as refused:
        iModel(provider=provider, base_url=f"https://{user}@gateway.example/v1", **given)
    assert "a-made-up-word" not in "".join(traceback.format_exception(refused.value))
    if provider != "codex":  # it is the user that is refused there
        iModel(provider=provider, base_url="https://gateway.example/v1", **given)


def test_a_stored_address_is_sent_no_key_it_was_not_given(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "a.made.up.key")
    made = iModel(provider="openai", base_url="https://gateway.example/v1", model="m")
    data = made.to_dict()
    assert made.backend().credentials.variable == "OPENAI_API_KEY"
    assert iModel.from_dict(data).backend().credentials is None
    assert iModel.from_dict(data).copy().backend().credentials is None
    named = iModel.from_dict(data, api_key="OPENAI_API_KEY")
    assert named.backend().credentials.variable == "OPENAI_API_KEY"
    moved = iModel.from_dict(data, base_url="https://api.openai.com/v1")
    assert moved.backend().credentials.variable == "OPENAI_API_KEY"


@pytest.mark.parametrize(
    "provider, variable",
    [
        ("openai", "OPENAI_API_KEY"),
        ("openai_responses", "OPENAI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("gemini", "GEMINI_API_KEY"),
    ],
)
def test_the_providers_own_key_is_not_sent_over_plain_http(monkeypatch, provider, variable):
    there = {"provider": provider, "model": "m", "base_url": "http://10.0.0.7:8000/v1"}
    monkeypatch.delenv(variable, raising=False)
    assert iModel(**there).backend().credentials is None
    monkeypatch.setenv(variable, "a.made.up.key")
    for empty in (None, ""):
        with pytest.raises(
            ValueError, match=f"the key in {variable} would go to http://10.0.0.7:8000"
        ):
            iModel(**there, api_key=empty)
    with pytest.raises(ValueError, match="over plain http"):
        iModel.from_dict({"provider": provider, "model": "m"}, base_url=there["base_url"])
    # given by the program it is sent, and so is a key of that server's own
    assert iModel(**there, api_key=variable).backend().credentials().value == "a.made.up.key"
    given = iModel(**there, api_key="another.made.up.key")
    assert given.backend().credentials().value == "another.made.up.key"
    assert iModel.from_dict(given.to_dict()).backend().credentials is None
    at_home = iModel(**{**there, "base_url": "http://127.0.0.1:8000/v1"})
    assert at_home.backend().credentials.variable == variable


@pytest.mark.parametrize("copied", [replace, copy.deepcopy, lambda b, **_: b])
@pytest.mark.parametrize("provider", ["openai", "openai_responses", "anthropic", "gemini", "groq"])
async def test_a_backend_moved_afterwards_does_not_send_it_either(monkeypatch, provider, copied):
    monkeypatch.setenv(f"{provider.removesuffix('_responses').upper()}_API_KEY", "a.made.up.key")
    monkeypatch.setattr(_http, "client", lambda: pytest.fail("a request was made"))
    backend = iModel(provider=provider, model="m", base_url="https://gateway.example/v1").backend()
    with pytest.raises(ValueError, match="credentials are given for any url but"):
        replace(backend, url="http://10.0.0.7:8000/v1")
    moved = copied(backend)
    moved.url = "http://10.0.0.7:8000/v1"
    with pytest.raises(BackendError, match="url is another: give the backend credentials for it"):
        await moved([Message("user", "hi")])


def test_a_server_of_the_local_network_is_asked(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "a.made.up.key")
    made = iModel(model="m", base_url="http://gpu-box:8000/v1", openai_compatible=True)
    assert made.backend().url == "http://gpu-box:8000/v1/chat/completions"
    assert made.backend().credentials is None


@pytest.mark.parametrize("empty", [None, "", SecretStr("")])
@pytest.mark.parametrize(
    "provider, variable",
    [
        ("openai", "OPENAI_API_KEY"),
        ("openai_responses", "OPENAI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("gemini", "GEMINI_API_KEY"),
    ],
)
def test_an_empty_key_is_none_given_to_a_stored_address(monkeypatch, provider, variable, empty):
    monkeypatch.setenv(variable, "a.made.up.key")
    data = iModel(provider=provider, base_url="https://gateway.example/v1", model="m").to_dict()
    read = iModel.from_dict(data, api_key=empty)
    for model in (read, read.copy()):
        assert model.base_url == "https://gateway.example/v1"
        assert model.backend().credentials is None
    at_home = iModel.from_dict({"provider": provider, "model": "m"}, api_key=empty)
    assert at_home.backend().credentials.variable == variable


@pytest.mark.parametrize(
    "data",
    [
        {"provider": "openai", "model": "m", "options": {"base_url": "https://gateway.example"}},
        {"provider": "openai", "model": "m", "options": {"api_key": "PATH"}},
        {"provider": "openai", "model": "m", "api_key": "PATH"},
        {"provider": "codex", "options": {"cli": "/some/program"}},
        {"provider": "codex", "options": {"env": {"A": "B"}}},
        {"endpoint": "chat", "model": "m", "processor_config": {}},
    ],
)
def test_a_description_chooses_no_key_and_no_program(data):
    with pytest.raises(ValueError, match="not an iModel's description"):
        iModel.from_dict(data)


def test_nothing_of_the_machine_is_written(tmp_path):
    made = iModel(
        provider="claude",
        cli=str(tmp_path / "agent"),
        env={"SOME_TOKEN": "a.made.up.key"},
        effort="low",
    )
    assert made.to_dict()["options"] == {"effort": "low"}
    assert "made.up" not in repr(made)


def test_a_copy_is_the_same_model_under_its_own_id():
    made = iModel(model="openai/m", api_key="a.made.up.key", temperature=0.2, concurrency_limit=1)
    other = made.copy()
    assert other.id != made.id and other.backend().credentials().value == "a.made.up.key"
    assert {**other.to_dict(), "id": 0, "created_at": 0} == {
        **made.to_dict(),
        "id": 0,
        "created_at": 0,
    }
    assert other._slots is not made._slots


def test_a_copy_may_share_the_count_of_its_calls_and_no_agents_session():
    made = iModel(model="openai/m", concurrency_limit=1)
    assert made.copy(share_executor=True)._slots is made._slots
    assert made.copy(False, True)._slots is made._slots  # the places 1.x gave them
    with pytest.raises(TypeError, match="share_session is not in lionagi 2"):
        made.copy(share_session=True)


def test_a_copy_knows_what_its_model_learned():
    made = iModel(model="openai/m")
    made.learned(SimpleNamespace(_input_scale=1.5))
    assert made.copy().backend()._input_scale == 1.5


@pytest.mark.asyncio
async def test_a_model_may_be_used_as_a_context():
    async with iModel(model="openai/m") as made:
        assert made.backend().model == "m"


def test_every_provider_of_the_catalog_can_be_named():
    for row in CATALOG.providers:
        assert iModel(provider=row.key, model="m").provider == row.key


def test_a_1x_argument_with_the_value_1x_gives_it_is_no_option():
    given = {"exit_hook": False, "capacity_refresh_time": 60, "cache_control": False}
    model = iModel(provider="openai", model="m", api_key="a.made.up.key", **given)
    assert not given.keys() & model.options.keys()
    for name, value in {
        "exit_hook": True,
        "capacity_refresh_time": 61,
        "cache_control": True,
    }.items():
        with pytest.raises((TypeError, ValueError), match=name):
            iModel(provider="openai", model="m", api_key="a.made.up.key", **{name: value})


async def test_a_model_is_closed_as_in_1x_and_goes_on():
    model = iModel(provider="openai", model="m", api_key="a.made.up.key")
    await model.close()
    await model.close()
    assert model.backend().model == "m"
