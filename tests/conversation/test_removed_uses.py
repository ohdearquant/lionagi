# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Whatever a 1.x program loses on the classes of `lionagi.conversation`, 1.x says when it is used, and it says no more.

The two are compared from the classes and the catalog themselves, so a difference nobody listed fails here.
"""

import inspect

import pytest
from pydantic import PydanticUserError

from lionagi import Branch, Session, _removed, iModel
from lionagi.conversation import branch as new_branch
from lionagi.conversation import model as new_model
from lionagi.conversation import session as new_session
from lionagi.protocols.action.tool import Tool
from tests.test_removed_uses import KEY, USES, a_branch, a_model, heard, needs_hub

if needs_hub.args[0]:
    PROVIDERS = []
else:
    from tests.test_removed_uses import a_catalog

    PROVIDERS = [
        (provider.key, endpoint.key)
        for provider in a_catalog().providers
        for endpoint in provider.endpoints
    ]

CLASSES = [
    pytest.param(iModel, new_model.iModel, id="iModel"),
    pytest.param(Branch, new_branch.Branch, id="Branch"),
    pytest.param(Session, new_session.Session, id="Session"),
]
# ADR-0145 D1 removes these, and 1.x has warned of them since before
WARNED_BEFORE = {
    ("Session", "concat_messages", "exclude_clone"),
    ("Session", "concat_messages", "exclude_load"),
    ("Session", "remove_branch", "delete"),
    ("Session", "to_df", "exclude_clone"),
    ("Session", "to_df", "exclude_load"),
}


def refused(call):
    """Whether 2.0.0 refuses something, as it does when it is asked for and not later."""
    try:
        call()
    except (PydanticUserError, TypeError, ValueError):
        return True
    return False


def public(cls):
    names = {name for name in dir(cls) if not name.startswith("_")}
    return names | set(getattr(cls, "model_fields", ()))


def said_names():
    """The names the programs of `tests/test_removed_uses.py` show 1.x to say, each at its own line."""
    said = {name for use in USES for name in (use.values[1].get("name"),) if name}
    return said | {"acts", "connect"}


@pytest.mark.parametrize(("old", "new"), CLASSES)
def test_a_name_a_class_does_not_have_is_said_when_1x_uses_it(old, new):
    gone = public(old) - public(new)
    attributes = {
        name
        for name in public(old)
        if isinstance(inspect.getattr_static(old, name, None), _removed.OldAttribute)
    }
    assert gone - attributes <= said_names()
    if old is iModel:  # an attribute that is only set in the constructor is not on the class
        held = {name for name in vars(a_model()) if not name.startswith("_")}
        there = {
            name for name in vars(new_model.iModel(provider="ollama", model="m")) if name[0] != "_"
        }
        assert held - there - public(new) - attributes == set()


@pytest.mark.parametrize(("old", "new"), CLASSES)
def test_an_argument_a_method_does_not_take_is_said_when_1x_is_given_it(old, new):
    listed = {
        *_removed._MODEL_ARGUMENTS,
        *_removed._ARGUMENTS,
        "allow_local_network",
        "include_processor_config",
        "include_request_options",
        "kwargs",  # the options, which are compared below
        "provider_catalog",
    }
    lost = set()
    for name in ["__init__", *sorted(public(old) & public(new))]:
        one, other = (inspect.getattr_static(cls, name, None) for cls in (old, new))
        one, other = (getattr(method, "__func__", method) for method in (one, other))
        if inspect.isfunction(one) and one is not other:
            taken = inspect.signature(other).parameters
            lost |= {
                (old.__name__, name, argument)
                for argument in inspect.signature(one).parameters
                if argument not in taken and argument[0] != "_" and argument not in listed
            }
    assert lost <= WARNED_BEFORE


def test_the_options_of_a_model_are_the_same_list():
    said = {*_removed._MODEL_ARGUMENTS, *_removed._OPTIONS, "provider_catalog"}
    assert said == {*new_model._REMOVED, *new_model._CONNECTION}


def test_the_arguments_of_a_call_are_the_same_list():
    said = {*_removed._ARGUMENTS} - {"include_token_usage_to_model"}  # refused by its own words
    assert said == {*new_branch._1X_ARGUMENTS}


@needs_hub
@pytest.mark.parametrize(("provider", "endpoint"), PROVIDERS)
def test_an_endpoint_is_said_exactly_when_it_is_gone(provider, endpoint):
    given = {"provider": provider, "endpoint": endpoint, "model": "a-model"}
    said = heard(lambda: iModel(**given))
    assert len(said) == refused(lambda: new_model.iModel(**given))


@needs_hub
@pytest.mark.parametrize(
    "base_url",
    [
        "https://server.example/v1",
        "https://server.example:8443/v1/",
        "HTTPS://server.example",
        "http://localhost:8000/v1",
        "http://127.0.0.1:8000/v1",
        "http://[::1]:8000/v1",
        "http://server.example/v1",
        "http://10.0.0.5:8000/v1",
        "https://server.example/v1?key=a",
        "https://server.example/v1#a",
        "https://one@server.example/v1",
        "ftp://localhost/v1",
    ],
)
def test_an_address_is_said_exactly_when_it_is_refused(base_url):
    given = {"provider": "mine", "model": "m", "openai_compatible": True, "base_url": base_url}
    given["api_key"] = KEY
    said = heard(lambda: iModel(**given))
    assert len(said) == refused(lambda: new_model.iModel(**given))


@needs_hub
@pytest.mark.parametrize("provider", ["anthropic", "gemini", "openai", "openrouter"])
@pytest.mark.parametrize("compatible", [None, True], ids=["alone", "compatible"])
@pytest.mark.parametrize("endpoint", ["chat", "responses"])
@pytest.mark.parametrize("own", [True, False], ids=["own server", "another server"])
def test_another_server_is_said_exactly_when_it_is_refused(provider, compatible, endpoint, own):
    if endpoint == "responses" and provider != "openai":
        pytest.skip("has no such endpoint")
    given = {"provider": provider, "model": "m", "endpoint": endpoint, "api_key": KEY}
    where = iModel(**given).endpoint.config.base_url if own else "https://server.example/v1"
    given |= {"base_url": where} | ({"openai_compatible": True} if compatible else {})
    said = heard(lambda: iModel(**given))
    assert len(said) == refused(lambda: new_model.iModel(**given))


# options 1.x's request has no field for
ALSO = ("home", "max_retries", "openai_compatible", "retries", "temperature", "unmeasured")


def _agent_options():
    if needs_hub.args[0]:
        return []
    with _removed.unwarned():
        requests = {
            provider: iModel(provider=provider, model="m").endpoint.request_options
            for provider in ("claude_code", "codex")
        }
    return [
        (provider, name)
        for provider, request in requests.items()
        for name in sorted({*request.model_fields, *ALSO})
    ]


@needs_hub
@pytest.mark.parametrize(("provider", "option"), _agent_options())
def test_an_option_of_an_agent_is_said_exactly_when_it_is_refused(provider, option):
    if option in ("model", "messages"):
        pytest.skip("is not an option")
    value = {"env": {"A": "b"}, "timeout": 30}.get(option, "low")
    given = {"provider": provider, "model": "m", option: value}
    try:
        new_model.iModel(**given)
        gone = False
    except (TypeError, ValueError) as error:
        gone = option.removeprefix("max_") in str(error)
        assert gone, error
    endpoint = iModel(provider=provider, model="m").__dict__["endpoint"]
    said = heard(lambda: _removed._check_options({option: value}, endpoint))
    assert len(said) == gone


# functions that are tools, or cannot be
def _no_hints(a, b=1): ...
def _positional(a, /): ...
def _many(*a): ...
def _named(**a): ...
def _hidden(_a: int): ...
def _config(model_config: int): ...
def _shadows(json: str, model_dump: int = 0): ...
def _unresolved(a: "Nowhere"): ...  # noqa: F821
def _no_schema(a: Branch.chat): ...
def _or_nothing(a: int | None = None): ...


class _Called:
    """A tool."""

    __name__ = "called"

    def __call__(self, a: int) -> int:
        return a

    def method(self, a: int) -> int:
        """A tool."""
        return a


FUNCTIONS = {
    "a value or None": _or_nothing,
    "without annotations": _no_hints,
    "by position": _positional,
    "any number": _many,
    "any name": _named,
    "a leading underscore": _hidden,
    "model_config": _config,
    "names of a model": _shadows,
    "a type that is not there": _unresolved,
    "a type without a schema": _no_schema,
    "a method": _Called().method,
    "an object that is called": _Called(),
}


@pytest.mark.parametrize("function", FUNCTIONS.values(), ids=FUNCTIONS)
def test_a_tool_is_said_exactly_when_it_is_refused(function):
    old = a_branch()
    try:
        said = heard(lambda: old.register_tools(function))
    except Exception:  # noqa: BLE001
        pytest.skip("1.x does not take it either")
    new = new_branch.Branch(chat_model=lambda view: "")
    assert len(said) == refused(lambda: new.register_tools(function))


def test_a_branch_of_2_0_refuses_and_1x_says_nothing_of_it():
    given = {"exclude_fields": ["reason"]}
    new = new_branch.Branch(chat_model=print)
    assert len(heard(lambda: _removed.check_call(a_branch(), "operate", given))) == 1
    assert heard(lambda: _removed.check_call(new, "operate", given)) == []


@pytest.mark.parametrize(
    "made", [dict, lambda server: Tool(mcp_config=server)], ids=["dict", "Tool"]
)
def test_a_server_given_as_a_tool_is_said_as_it_is_refused(made):
    tool = made({"look": {"command": "a-server"}})
    assert len(heard(lambda: a_branch().register_tools(tool))) == 1
    assert refused(lambda: new_branch.Branch(chat_model=print).register_tools(tool))


@pytest.mark.parametrize("argument", ["preprocessor", "postprocessor"])
def test_a_function_around_a_tool_is_said_as_it_is_refused(argument):
    def add(a: int) -> int:
        """Adds."""
        return a

    tool = Tool(func_callable=add, **{argument: dict})
    assert len(heard(lambda: a_branch().register_tools(tool))) == 1
    assert refused(lambda: new_branch.Branch(chat_model=print).register_tools(tool))


@needs_hub
@pytest.mark.parametrize(
    "given",
    [
        {"provider": provider, "endpoint": endpoint, "model": "a-model"}
        | ({} if endpoint == "query_cli" else {"api_key": KEY, "temperature": 0.5, "timeout": 30})
        for provider, endpoint in PROVIDERS
        if endpoint in _removed._KEPT.get(provider, ())
    ],
    ids=lambda given: f"{given['provider']}/{given['endpoint']}",
)
def test_a_model_1x_saved_is_loaded_by_both_and_is_not_said(given):
    saved = iModel(**given).to_dict()
    assert heard(lambda: iModel.from_dict(saved)) == []
    loaded = new_model.iModel.from_dict(saved)
    assert loaded.model_name == "a-model"
    assert loaded.provider.startswith(given["provider"])  # Responses has a name of its own


@needs_hub
def test_a_saved_model_with_what_2_0_leaves_out_is_said_when_1x_loads_it():
    given = {"provider": "openai", "model": "m", "api_key": KEY}
    for options in ({"limit_requests": 3}, {"default_headers": {"x-team": "one"}}):
        saved = iModel(**given, **options).to_dict()
        assert len(heard(lambda saved=saved: iModel.from_dict(saved))) == 1
        assert refused(lambda saved=saved: new_model.iModel.from_dict(saved))
