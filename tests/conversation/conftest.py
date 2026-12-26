import pytest

from lionagi.operations import _defaults
from lionagi.session import branch as branch_1x

from ._programs import New, Old


@pytest.fixture(params=[Old, New], ids=["1.x", "2"])
def program(request):
    return request.param


@pytest.fixture(autouse=True)
def _default_model_1x(monkeypatch):
    """A 1.x Branch given no model takes a scripted one: the one of the settings is found through lionhub,
    and these tests pass without it."""
    build = branch_1x._build_models

    def built(chat, parse, **given):
        return build(chat or Old().branch.chat_model, parse, **given)

    monkeypatch.setattr(branch_1x, "_build_models", built)


@pytest.fixture(autouse=True)
def _repairs_at_once(monkeypatch):
    at_once = _defaults.get_default_parse_call().with_updates(
        retry_initial_delay=0, throttle_period=0
    )
    monkeypatch.setattr(_defaults, "_PARSE_CALL", at_once)
